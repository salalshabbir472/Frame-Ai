"""
autodub_analyze.py - stage 1-3 of auto-dub: WHO says WHAT and WHEN, and who that is on screen.

  1. transcribe()   diarized transcript of the real audio (Gemini, 5 min chunks cut at silences, speaker roster
                    carried from chunk to chunk), then a silence cross-check that drops invented dialogue
  2. match_visual() Gemini watches a small copy of the video and says, per speaker, whether a visible person speaks
                    ("on_screen"), the voice is "off_screen" / narration, or it cannot tell ("unknown")
  3. build_characters()  one persistent character per speaker, fictional name + description + speaking style

Everything Gemini says is validated (autodub_models) and every stage is cached per chunk, so a quota wall or a
crash resumes where it stopped. Uncertain speaker mappings are never forced: they stay REVIEW / UNRESOLVED.

NOT done here: pixel-level person tracking (MediaPipe + ByteTrack). `track_ids` stay empty and the mapping
evidence is Gemini's reading of the video. See README "Auto-dub" > limits.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from google.genai import types

from autodub_models import (OFF_SCREEN, ON_SCREEN, THRESH_AUTO, THRESH_REVIEW, UNKNOWN, RawSegment, ResponseInvalid,
                            SpeakerInfo, VisualVerdict, mapping_status, norm_speaker, plan_chunks, silent_fraction,
                            validate_items)
from config import cached, run
from dub_lang import NAMES, code_of, script_rule, wrong_script
from gemini_client import QuotaExhausted
from media import silence_intervals

log = logging.getLogger("autodub")


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def sh(args, **kw):
    r = run([str(a) for a in args], **kw)
    if r.returncode:
        raise RuntimeError(f"{args[0]} failed: {r.stderr[-500:]}")
    return r.stdout


def probe(src) -> dict:
    j = json.loads(sh(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", src]))
    v = next((s for s in j["streams"] if s["codec_type"] == "video"), None)
    fps = 0.0
    if v and v.get("r_frame_rate", "0/1") != "0/0":
        a, b = v["r_frame_rate"].split("/")
        fps = float(a) / float(b) if float(b) else 0.0
    return dict(duration=float(j["format"]["duration"]), has_video=bool(v),
                has_audio=any(s["codec_type"] == "audio" for s in j["streams"]),
                width=int(v["width"]) if v else 0, height=int(v["height"]) if v else 0, fps=round(fps, 3),
                codec=(v or {}).get("codec_name", ""))


def ask(gem, prompt, check, task, tries=3):
    """Ask Gemini, validate the answer with `check(raw)`; on ResponseInvalid ask again (the Rotator already
    handles quota / overload / unparsable JSON). Never returns unvalidated data."""
    last = None
    for i in range(tries):
        raw = gem.json(prompt, temperature=0.2 if i == 0 else 0.0, task=task)
        try:
            return check(raw)
        except ResponseInvalid as e:
            last = e
            log.warning("  %s answer invalid (%s); asking again (%d/%d)", task, e, i + 1, tries)
    raise last


def chunk_mp3(src, s, e, out: Path):
    sh(["ffmpeg", "-y", "-ss", f"{s:.3f}", "-t", f"{e - s:.3f}", "-i", src, "-vn", "-ac", "1", "-ar", "16000",
        "-b:a", "48k", out])
    return out.read_bytes()


# --------------------------------------------------------------------------- #
# 1. diarized transcript
# --------------------------------------------------------------------------- #
def _diarize_prompt(dur, roster, lang_hint, earlier=""):
    known = json.dumps(list(roster.values()), ensure_ascii=False) if roster else "none yet"
    return (
        f"This audio is {dur:.1f} seconds long. Transcribe ALL spoken dialogue exactly as spoken, in its original language "
        f"({lang_hint or 'detect it'}), and say who speaks each line. Do NOT translate.\n"
        f"{script_rule(lang_hint)}\n"
        "Urdu and Hindi sound alike: decide from the vocabulary and set \"language\" to the one actually spoken.\n"
        + (f"Earlier parts of this video were in {earlier}; say otherwise only if this part clearly differs.\n" if earlier else "") +
        ""
        "Rules:\n"
        "- start/end are real seconds from the start of THIS audio. Never invent dialogue or timestamps; if you are not "
        "sure a line was spoken, leave it out.\n"
        "- One entry per sentence or short turn, in time order. Overlapping speech = separate entries with overlapping times, "
        "each with its own speaker_id.\n"
        "- speaker_id looks like Speaker_01, Speaker_02. Speakers already heard earlier in the video (reuse an ID ONLY if the "
        f"voice clearly is the same person, otherwise take a new number): {known}\n"
        "- A narrator or voice-over is a speaker with role \"narrator\".\n"
        "- Music, laughter, noise etc. go in as kind \"non_speech\" (text = short description), never as dialogue.\n"
        "- emotion: one word (neutral, happy, angry, sad, curious, excited, afraid, ...). confidence 0-1 for the line.\n"
        'Return ONLY JSON: {"language": "English", "speakers": [{"speaker_id": "Speaker_01", "gender": "male|female|unknown", '
        '"age_group": "child|young|adult|elderly|unknown", "voice_description": "short", "role": "character|narrator|unknown"}], '
        '"segments": [{"start": 0.0, "end": 1.0, "speaker_id": "Speaker_01", "text": "...", "emotion": "neutral", '
        '"confidence": 0.9, "kind": "speech"}]}')


def _check_diarize(raw, lang_hint=""):
    if not isinstance(raw, dict):
        raise ResponseInvalid("expected a JSON object")
    segs, bad = validate_items(raw.get("segments") or [], RawSegment, "segments")
    spk, _ = validate_items(raw.get("speakers") or [], SpeakerInfo, "speakers", min_ok=0)
    language = str(raw.get("language") or "").strip()
    why = wrong_script([s.text for s in segs if s.kind == "speech"], lang_hint or language, per_line=False)
    if why:
        raise ResponseInvalid(f"transcript in the wrong script ({why})")
    return dict(language=language, speakers=spk, segments=segs, dropped=len(bad))


def transcribe(gem, src, work: Path, total, lang_hint="") -> dict:
    """-> {language, speakers: {id: SpeakerInfo-dict}, segments: [...], dropped: [...], chunks: [[s, e]...]}"""
    work.mkdir(parents=True, exist_ok=True)
    wav = work / "audio_16k.wav"
    if not wav.exists():
        sh(["ffmpeg", "-y", "-i", src, "-vn", "-ac", "1", "-ar", "16000", wav])   # a copy: the original is never touched
    sil_all = silence_intervals(wav, noise_db=-50, min_dur=0.3)
    chunks = plan_chunks(total, silence_intervals(wav, noise_db=-35, min_dur=0.4))
    roster, segments, spoken, dropped_invalid = {}, [], {}, 0
    cdir = work / "1_chunks"
    cdir.mkdir(exist_ok=True)

    for i, (s, e) in enumerate(chunks):
        def work_one(s=s, e=e, i=i):
            mp3 = chunk_mp3(src, s, e, cdir / f"{i:02d}.mp3")
            earlier = "" if lang_hint or not spoken else max(spoken, key=spoken.get)
            out = ask(gem, [types.Part.from_bytes(data=mp3, mime_type="audio/mp3"),
                            _diarize_prompt(e - s, roster, lang_hint, earlier)],
                      lambda raw: _check_diarize(raw, lang_hint), "diarize")
            return dict(start=s, end=e, language=out["language"], dropped=out["dropped"],
                        speakers=[x.model_dump() for x in out["speakers"]],
                        segments=[x.model_dump() for x in out["segments"]])
        res = cached(cdir / f"{i:02d}.json", work_one)
        if res["language"]:       # weighted by how much was said, so a short intro cannot decide for the whole video
            spoken[res["language"]] = spoken.get(res["language"], 0.0) + sum(
                x["end"] - x["start"] for x in res["segments"] if x["kind"] == "speech")
        dropped_invalid += res["dropped"]
        for sp in res["speakers"]:
            cur = roster.setdefault(sp["speaker_id"], sp)
            for k in ("gender", "age_group", "role"):     # keep the first definite answer
                if cur.get(k, "unknown") == "unknown" and sp.get(k, "unknown") != "unknown":
                    cur[k] = sp[k]
            if not cur.get("voice_description"):
                cur["voice_description"] = sp.get("voice_description", "")
        for sg in res["segments"]:
            sg = dict(sg, start=sg["start"] + s, end=min(sg["end"] + s, e))
            if sg["end"] - sg["start"] >= 0.15:
                segments.append(sg)

    # cross-check with the real waveform: dialogue placed in (almost) pure silence was invented
    kept, dropped = [], []
    for sg in segments:
        if sg["kind"] == "speech" and silent_fraction(sg["start"], sg["end"], sil_all) > 0.9:
            dropped.append(dict(sg, reason="mostly_silent"))
        else:
            kept.append(sg)
    kept.sort(key=lambda x: (x["start"], x["end"], x["speaker_id"]))
    for sg in kept:                                        # a speaker the model forgot to list still gets a row
        roster.setdefault(sg["speaker_id"], SpeakerInfo(speaker_id=sg["speaker_id"]).model_dump())
    for n, sg in enumerate(kept, 1):
        sg["segment_id"] = f"SEG_{n:03d}"
    log.info("transcript: %d segments (%d speech), %d speakers, %d dropped as silent, %d invalid items",
             len(kept), sum(1 for k in kept if k["kind"] == "speech"), len(roster), len(dropped), dropped_invalid)
    lang = lang_hint or (max(spoken, key=spoken.get) if spoken else "")
    lang = NAMES.get(code_of(lang), lang)
    return dict(language=lang, speakers=roster, segments=kept, dropped=dropped, invalid_items=dropped_invalid,
                chunks=[[s, e] for s, e in chunks])


# --------------------------------------------------------------------------- #
# 2. speaker -> person on screen (Gemini watches the video)
# --------------------------------------------------------------------------- #
def _vision_prompt(local, speakers):
    lines = [f'{s["segment_id"]} {s["start"]:.1f}-{s["end"]:.1f}s {s["speaker_id"]}: {s["text"][:140]}' for s in local]
    who = json.dumps([{k: sp[k] for k in ("speaker_id", "gender", "age_group", "voice_description", "role")}
                      for sp in speakers], ensure_ascii=False)
    return (
        "You see a silent, low-resolution copy of a video. Times below are seconds from the start of THIS clip. "
        "The dialogue was transcribed from the audio; speaker labels come from the audio only.\n"
        f"Speakers (audio): {who}\nDialogue:\n" + "\n".join(lines) + "\n\n"
        "For EACH speaker decide whether a visible person is the one speaking:\n"
        "- on_screen: a visible person's mouth / face clearly matches the speech timing. Describe that person (clothes, hair, "
        "build, setting) so they can be recognised in other scenes. Never say who they really are and never guess a real name.\n"
        "- off_screen: the voice has no visible source (speaker not in shot, camera on a listener / reaction shot, phone, "
        "other room).\n- narration: voice-over over unrelated pictures.\n"
        "- unknown: you cannot tell. Use it whenever several people are visible and you cannot tell which one talks.\n"
        "Presence of a person on screen is NOT proof that they are the speaker. A camera cut to a listener does not change "
        "who is speaking. confidence is 0-1 and must be LOW when unsure. evidence = 1-3 short factual observations.\n"
        'Return ONLY JSON: [{"speaker_id": "Speaker_01", "presence": "on_screen|off_screen|narration|unknown", '
        '"appearance": "...", "confidence": 0.0, "evidence": ["..."]}]')


def _check_verdicts(raw):
    if isinstance(raw, dict):
        raw = raw.get("speakers") or raw.get("verdicts") or []
    ok, _ = validate_items(raw, VisualVerdict, "visual verdicts", min_ok=0.5)
    return [v.model_dump() for v in ok]


def _small_video(src, s, e, out: Path):
    for short in (360, 240):
        sh(["ffmpeg", "-y", "-ss", f"{s:.3f}", "-t", f"{e - s:.3f}", "-i", src, "-an",
            "-vf", f"scale=-2:{short}:force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2,fps=2",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "33", out])
        if out.stat().st_size <= 14 * 1024 * 1024:      # inline request limit is 20 MB in total
            return out.read_bytes()
    raise RuntimeError(f"video chunk too large to send inline ({out.stat().st_size / 1e6:.0f} MB)")


def match_visual(gem, src, work: Path, transcript: dict) -> dict:
    """-> {speaker_id: {kind, confidence, status, appearance, evidence, chunks_seen}}. Never raises for a vision
    problem (the dub can still be made from audio only), but a quota wall (QuotaExhausted) is passed on so the run resumes."""
    speech = [s for s in transcript["segments"] if s["kind"] == "speech"]
    vdir = work / "2_vision"
    vdir.mkdir(exist_ok=True)
    per_speaker = {}            # speaker_id -> [(weight_seconds, verdict)]
    failed = []
    for i, (cs, ce) in enumerate(transcript["chunks"]):
        local = [dict(s, start=s["start"] - cs, end=s["end"] - cs) for s in speech if cs <= s["start"] < ce]
        if not local:
            continue
        ids = sorted({s["speaker_id"] for s in local})
        spk = [transcript["speakers"][x] for x in ids]

        def one(cs=cs, ce=ce, i=i, local=local, spk=spk):
            clip = _small_video(src, cs, ce, vdir / f"{i:02d}.mp4")
            return ask(gem, [types.Part.from_bytes(data=clip, mime_type="video/mp4"), _vision_prompt(local, spk)],
                       _check_verdicts, "vision")
        try:
            verdicts = cached(vdir / f"{i:02d}.json", one)
        except QuotaExhausted:
            raise
        except Exception as e:  # noqa: BLE001 - audio-only dubbing is still possible
            log.warning("vision chunk %d failed (%s): its speakers stay UNKNOWN for this part", i, str(e)[:150])
            failed.append(i)
            continue
        for v in verdicts:
            if v["speaker_id"] not in ids:
                continue
            w = sum(s["end"] - s["start"] for s in local if s["speaker_id"] == v["speaker_id"])
            per_speaker.setdefault(v["speaker_id"], []).append((w, v))
    return aggregate_visual(per_speaker, transcript["speakers"], failed)


def aggregate_visual(per_speaker: dict, speakers: dict, failed_chunks=(), auto=THRESH_AUTO, review=THRESH_REVIEW) -> dict:
    out = {}
    for sid, info in speakers.items():
        rows = per_speaker.get(sid) or []
        if not rows:
            out[sid] = dict(kind=UNKNOWN, confidence=0.0, status="unresolved", appearance="", chunks_seen=0,
                            evidence=["no visual evidence" + (" (vision failed for some parts)" if failed_chunks else "")])
            continue
        total = sum(w for w, _ in rows) or 1.0
        by = {}
        for w, v in rows:
            by.setdefault(v["presence"], []).append((w, v))
        top = max(by, key=lambda p: sum(w for w, _ in by[p]))
        grp = by[top]
        gw = sum(w for w, _ in grp) or 1.0
        conf = sum(w * v["confidence"] for w, v in grp) / gw * (gw / total)     # disagreement between scenes lowers it
        kind = {"on_screen": ON_SCREEN, "off_screen": OFF_SCREEN, "narration": OFF_SCREEN}.get(top, UNKNOWN)
        best = max(grp, key=lambda t: t[1]["confidence"])[1]
        ev = []
        for _, v in grp:
            ev += v["evidence"]
        if len(by) > 1:
            ev.append("scenes disagree: " + ", ".join(f"{p} ({sum(w for w, _ in r):.0f}s)" for p, r in by.items()))
        if info.get("role") == "narrator" and kind == OFF_SCREEN:
            conf = max(conf, 0.9)
            ev.append("audio analysis says narrator")
        status = "unresolved" if kind == UNKNOWN else mapping_status(conf, auto, review)
        out[sid] = dict(kind=kind, confidence=round(conf, 3), status=status, chunks_seen=len(rows),
                        appearance=best["appearance"] if kind == ON_SCREEN else "", evidence=ev[:8])
    return out


# --------------------------------------------------------------------------- #
# 3. characters
# --------------------------------------------------------------------------- #
def _name_prompt(rows):
    return ("Give each speaker of a video a FICTIONAL character label: a short invented first name that fits the gender and "
            "voice, plus a one-line description and a speaking style for a voice actor (e.g. 'warm, calm, a little slow'). "
            "Do not use or guess any real person's name; do not identify anyone from looks or voice. Names must be unique "
            "and written in Latin letters. Use the visual description only for the description line.\n"
            f"{json.dumps(rows, ensure_ascii=False)}\n"
            'Return ONLY JSON: [{"speaker_id": "...", "name": "...", "description": "...", "speaking_style": "..."}]')


def build_characters(gem, transcript: dict, mapping: dict, name_gen=True) -> list:
    """One character per speaker, numbered CHAR_001.. by first appearance. IDs never depend on the name."""
    spk, segs = transcript["speakers"], [s for s in transcript["segments"] if s["kind"] == "speech"]
    first, secs, lines = {}, {}, {}
    for s in segs:
        sid = s["speaker_id"]
        first.setdefault(sid, s["start"])
        secs[sid] = secs.get(sid, 0.0) + s["end"] - s["start"]
        lines.setdefault(sid, [])
        if len(lines[sid]) < 3:
            lines[sid].append(s["text"][:120])
    order = sorted(first, key=lambda x: first[x])
    rows = [dict(speaker_id=sid, gender=spk[sid]["gender"], age_group=spk[sid]["age_group"], role=spk[sid]["role"],
                 voice=spk[sid]["voice_description"], visual=mapping.get(sid, {}).get("appearance", ""),
                 sample_lines=lines[sid]) for sid in order if spk[sid]["role"] != "narrator"]
    named = {}
    if rows and name_gen:
        def check(raw):
            if isinstance(raw, dict):
                raw = raw.get("characters") or []
            if not isinstance(raw, list):
                raise ResponseInvalid("names: not a list")
            return {norm_speaker(r.get("speaker_id")): r for r in raw if isinstance(r, dict) and r.get("name")}
        try:
            named = ask(gem, _name_prompt(rows), check, "analyze")
        except QuotaExhausted:
            raise
        except Exception as e:  # noqa: BLE001 - placeholder names are fine, the user can rename
            log.warning("character naming failed (%s); using 'Character N'", str(e)[:120])
    chars, used = [], set()
    for n, sid in enumerate(order, 1):
        info, mp = spk[sid], mapping.get(sid, {})
        if info["role"] == "narrator":
            name, desc, style = "Narrator", "Off-screen narrator", "clear, steady narration"
        else:
            r = named.get(sid, {})
            name = str(r.get("name") or f"Character {n}").strip()[:30]
            while name.lower() in used:
                name += f" {n}"
            desc = str(r.get("description") or mp.get("appearance") or info["voice_description"] or "").strip()[:240]
            style = str(r.get("speaking_style") or info["voice_description"] or "natural").strip()[:120]
        used.add(name.lower())
        chars.append(dict(character_id=f"CHAR_{n:03d}", name=name, description=desc, speaking_style=style,
                          speaker_ids=[sid], track_ids=[], gender=info["gender"], age_group=info["age_group"],
                          role=info["role"], speech_seconds=round(secs.get(sid, 0.0), 2),
                          presence=mp.get("kind", UNKNOWN), mapping_confidence=mp.get("confidence", 0.0),
                          mapping_status=mp.get("status", "unresolved")))
    return chars
