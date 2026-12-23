"""
autodub.py - AUTO-DUB: one video in, the same video dubbed into another language out, every character with ITS OWN voice.

    video -> diarized transcript (who speaks when) -> who is that on screen (Gemini watches the video)
          -> characters (fictional name, description, speaking style) -> one persistent voice each
          -> context-aware translation -> Gemini TTS per line -> fit to the original timing
          -> original audio ducked under the dub -> MP4 (+ .srt, master JSON, review report)

Compared with translate_runner (one voice, cuts and holds the picture) this keeps the ORIGINAL video timeline,
tells the speakers apart and keeps each character's voice the same from the first line to the last.

CLI
    python autodub.py movie.mp4 --target ur
    python autodub.py clip.mp4 --target en --voice-map '{"CHAR_001": "Kore"}' --original remove
    python autodub.py clip.mp4 --target ur --edits my_edits.json      # your corrections (see README) are re-applied
    python autodub.py --list-voices

Work folder (default build/autodub/<video name>-<target>) holds every stage as JSON, so a crash / quota wall resumes:
    1_transcript.json  2_mapping.json  3_characters.json  4_translation_<lang>.json  voices.json  edits.json
    master_<lang>.json (the canonical result)  report_<lang>.json (what needs your review)

Your corrections live in edits.json and are NEVER overwritten by a re-analysis:
    {"characters": {"CHAR_001": {"name": "Sarah", "voice": "Kore", "speaking_style": "warm", "description": "..."}},
     "merge": [["CHAR_001", "CHAR_003"]],                       # CHAR_003 is the same person as CHAR_001
     "speakers": {"Speaker_02": {"presence": "OFF_SCREEN"}},    # confirm a speaker mapping yourself
     "dialogues": {"SEG_004": {"translated_text": "...", "character_id": "CHAR_002", "start": 12.0, "end": 14.5,
                               "emotion": "angry", "deleted": false}}}
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import logging
import shutil
import sys
import time
from pathlib import Path

from autodub_analyze import build_characters, match_visual, probe, transcribe
from autodub_dub import (lang_code, lang_name, mix_and_mux, synthesize, translate, write_srt)
from autodub_models import (OFF_SCREEN, SCHEMA_VERSION, UNKNOWN, overlap, sim)
from autodub_voices import assign_voices, catalog
from config import cached, load_json, save_json
from dub_lang import NAMES, code_of
from gemini_client import QuotaExhausted

log = logging.getLogger("autodub")

PROMPT_VERSION = 2          # raise it when a prompt changes, so old saved analysis / translations are rebuilt

DEFAULTS = dict(
    source="",              # source language name/code; "" = what Gemini hears
    vision=True,            # let Gemini watch the video to map speakers to people on screen
    original="duck",        # duck = original audio stays quietly under the dub (music / effects survive) | remove
    duck_percent=8,         # loudness of the original under the dub, in percent
    dub_gain=1.0,
    max_tempo=1.3,          # fastest speed-up of a dubbed line (1.0 = never speed up)
    max_extend=1.5,         # seconds a dubbed line may run past its original slot when the next line starts later
    shorten=True,           # ask Gemini once for a shorter wording when a line is too long even at max_tempo
    glossary="", notes="", wording="everyday",
    voice_map={},           # {"CHAR_001": "Kore"}  pin voices
    bilingual_srt=False,
    name_characters=True,
    edits={},               # same shape as edits.json; wins over the file
    ranges=[],              # [(start, end)] seconds: dub only speech inside these; [] = the whole video
)


class NoSpeech(RuntimeError):
    pass


def make_opts(**kw) -> dict:
    bad = set(kw) - set(DEFAULTS)
    if bad:
        raise ValueError(f"unknown auto-dub option(s) {sorted(bad)}. Valid: {sorted(DEFAULTS)}")
    o = {**copy.deepcopy(DEFAULTS), **kw}
    if o["original"] not in ("duck", "remove"):
        raise ValueError("original must be duck | remove")
    if not 1.0 <= float(o["max_tempo"]) <= 2.0:
        raise ValueError("max_tempo must be between 1.0 and 2.0 (more than that ruins the voice)")
    return o


# --------------------------------------------------------------------------- #
# user edits (pure functions, tested offline)
# --------------------------------------------------------------------------- #
EDITABLE = ("translated_text", "character_id", "start", "end", "emotion", "deleted")


def merge_edits(base: dict, top: dict) -> dict:
    """Combine two edits dicts; `top` wins field by field. Lists (merge pairs) are joined without duplicates."""
    out = copy.deepcopy(base or {})
    for section, val in (top or {}).items():
        if section == "merge":
            out["merge"] = list(out.get("merge", [])) + [p for p in val if p not in out.get("merge", [])]
        elif section in ("characters", "dialogues", "speakers"):
            for key, fields in val.items():
                out.setdefault(section, {}).setdefault(key, {}).update(fields)
        else:
            out[section] = val
    return out


def apply_character_edits(chars: list, edits: dict) -> list:
    chars = copy.deepcopy(chars)
    by = {c["character_id"]: c for c in chars}
    for cid, e in (edits.get("characters") or {}).items():
        c = by.get(cid)
        if not c:
            continue
        for k in ("name", "description", "speaking_style"):
            if e.get(k):
                c[k] = str(e[k])[:240]
    for pair in edits.get("merge") or []:
        keep, drop = by.get(pair[0]), by.get(pair[1])
        if keep and drop and keep is not drop:
            keep["speaker_ids"] = keep["speaker_ids"] + [s for s in drop["speaker_ids"] if s not in keep["speaker_ids"]]
            keep["track_ids"] = keep["track_ids"] + [t for t in drop["track_ids"] if t not in keep["track_ids"]]
            keep["speech_seconds"] = round(keep["speech_seconds"] + drop["speech_seconds"], 2)
            keep.setdefault("merged_from", []).append(drop["character_id"])
            chars.remove(drop)
            by.pop(drop["character_id"])
    for sid, e in (edits.get("speakers") or {}).items():
        want = str(e.get("presence", "")).upper()
        for c in chars:
            if sid in c["speaker_ids"] and want in ("ON_SCREEN", OFF_SCREEN, UNKNOWN):
                c.update(presence=want, mapping_status="confirmed", mapping_confidence=1.0, confirmed_by_user=True)
    return chars


def apply_dialogue_edits(dialogues: list, edits: dict, valid_chars: set) -> list:
    de = edits.get("dialogues") or {}
    for d in dialogues:
        e = de.get(d["segment_id"])
        if not e:
            continue
        touched = []
        for k in EDITABLE:
            if k not in e:
                continue
            v = e[k]
            if k == "character_id" and v not in valid_chars:
                continue
            if k in ("start", "end"):
                v = float(v)
            d[k] = v
            touched.append(k)
        if d["end"] <= d["start"]:
            raise ValueError(f"{d['segment_id']}: edited end must be after start")
        if touched:
            d["user_edited"] = sorted(set(d.get("user_edited", []) + touched))
    return dialogues


def remap_edits(old: list, new: list, edits: dict):
    """After a re-analysis the segment ids change. Move each dialogue edit to the new segment that covers the same
    time AND says (about) the same thing. -> (edits, orphaned ids). An edit is never applied to a doubtful match."""
    de, moved, orphan = (edits.get("dialogues") or {}), {}, []
    oldmap = {d["segment_id"]: d for d in old}
    for sid, e in de.items():
        o = oldmap.get(sid)
        best, score = None, 0.0
        if o:
            for n in new:
                ov = overlap(o["start"], o["end"], n["start"], n["end"])
                if ov / max(0.1, min(o["end"] - o["start"], n["end"] - n["start"])) < 0.5:
                    continue
                s = sim(o["original_text"], n["original_text"])
                if s > score:
                    best, score = n, s
        if best is not None and score >= 0.6:
            moved[best["segment_id"]] = e
        else:
            orphan.append(sid)
    out = copy.deepcopy(edits)
    out["dialogues"] = moved
    return out, orphan


# --------------------------------------------------------------------------- #
# master JSON
# --------------------------------------------------------------------------- #
def sig(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def build_dialogues(transcript: dict, chars: list) -> list:
    spk2char = {s: c["character_id"] for c in chars for s in c["speaker_ids"]}
    out = []
    for s in transcript["segments"]:
        out.append(dict(
            segment_id=s["segment_id"], start=round(s["start"], 3), end=round(s["end"], 3), speaker_id=s["speaker_id"],
            character_id=spk2char.get(s["speaker_id"]) if s["kind"] == "speech" else None, kind=s["kind"],
            original_text=s["text"], translated_text="", emotion=s["emotion"], confidence=s["confidence"],
            translation_status="pending" if s["kind"] == "speech" else "not_needed",
            tts_status="pending" if s["kind"] == "speech" else "not_needed", flags=[]))
    return out


def review_list(dialogues, chars, transcript, orphaned) -> dict:
    needs, adjusted = [], []
    for d in dialogues:
        if d["kind"] != "speech":
            continue
        serious = [f for f in d["flags"] if f not in ("shortened", "sped_up")]
        if serious or d.get("tts_status") == "failed":
            needs.append(dict(segment_id=d["segment_id"], start=d["start"], flags=d["flags"], error=d.get("error", ""),
                              overflow=d.get("overflow", 0), tempo=d.get("tempo", 1.0), status=d.get("tts_status")))
        elif d["flags"]:
            adjusted.append(dict(segment_id=d["segment_id"], flags=d["flags"]))
    return dict(
        segments_needing_review=needs, adjusted_for_timing=adjusted,
        speaker_mappings_to_review=[dict(character_id=c["character_id"], name=c["name"], presence=c["presence"],
                                         confidence=c["mapping_confidence"], status=c["mapping_status"])
                                    for c in chars if c["mapping_status"] in ("review", "unresolved")],
        dropped_as_silent=[dict(start=d["start"], end=d["end"], text=d["text"]) for d in transcript["dropped"]],
        orphaned_edits=orphaned)


def stage(work: Path, name: str, cb=None, **extra):
    save_json(work / "status.json", dict(stage=name, at=time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()), **extra))
    log.info("== %s", name)
    if cb:
        cb(name)


# --------------------------------------------------------------------------- #
# the pipeline
# --------------------------------------------------------------------------- #
def dub_video(gem, tts, src, work, final, target, models=None, on_stage=None, **options) -> dict:
    """Dub `src` into `target` (language code or name). Returns paths + the report. Raises NoSpeech / QuotaExhausted /
    RuntimeError with a clear message; every finished stage is cached in `work`, so calling it again resumes."""
    opts, models = make_opts(**options), dict(models or {})
    src, work, final = Path(src), Path(work), Path(final)
    work.mkdir(parents=True, exist_ok=True)
    tgt, tcode = lang_name(target), lang_code(target)
    info = probe(src)
    if not info["has_video"]:
        raise RuntimeError("auto-dub needs a video file (this one has no video stream)")
    if not info["has_audio"]:
        raise NoSpeech("This video has no audio track, so there is nothing to dub.")
    total = info["duration"]

    source = NAMES.get(code_of(opts["source"]), opts["source"])
    want = dict(prompts=PROMPT_VERSION, source=source)
    if load_json(work / "analysis.json") != want:      # made with other prompts or another spoken language
        for name in ("1_transcript.json", "2_mapping.json", "3_characters.json"):
            (work / name).unlink(missing_ok=True)
        for name in ("1_chunks", "2_vision"):
            shutil.rmtree(work / name, ignore_errors=True)
        save_json(work / "analysis.json", want)

    stage(work, "transcribing", on_stage)
    transcript = cached(work / "1_transcript.json", lambda: transcribe(gem, src, work, total, source))
    if not any(s["kind"] == "speech" for s in transcript["segments"]):
        raise NoSpeech("No speech was found in this video.")
    src_lang = source or transcript["language"] or "the original language"

    stage(work, "matching speakers to people on screen", on_stage)
    if opts["vision"]:
        mapping = cached(work / "2_mapping.json", lambda: match_visual(gem, src, work, transcript))
    else:
        mapping = {sid: dict(kind=UNKNOWN, confidence=0.0, status="unresolved", appearance="", evidence=["vision disabled"])
                   for sid in transcript["speakers"]}

    stage(work, "characters", on_stage)
    base_chars = cached(work / "3_characters.json", lambda: build_characters(gem, transcript, mapping, opts["name_characters"]))

    # user edits: file + options. If the transcript was regenerated, move the edits to the new segment ids first.
    edits = merge_edits(load_json(work / "edits.json", {}), opts["edits"])
    dialogues = build_dialogues(transcript, base_chars)
    if opts["ranges"]:      # lines outside the chosen clips keep their original sound and get no caption
        for d in dialogues:
            mid = (d["start"] + d["end"]) / 2
            if d["kind"] == "speech" and not any(s <= mid < e for s, e in opts["ranges"]):
                d.update(kind="outside_clips", translation_status="not_needed", tts_status="not_needed")
        if not any(d["kind"] == "speech" for d in dialogues):
            raise NoSpeech("No speech was found inside the chosen clips.")
    prev = load_json(work / f"master_{tcode}.json")
    version = (prev or {}).get("analysis_version", 0)
    tsig = sig([(d["start"], d["end"], d["speaker_id"], d["original_text"]) for d in dialogues])
    orphaned = []
    if prev and prev.get("transcript_sig") != tsig:
        version += 1
        edits, orphaned = remap_edits(prev["dialogues"], dialogues, edits)
        log.warning("transcript changed (analysis_version %d): %d edit(s) moved, %d could not be matched", version,
                    len(edits.get("dialogues", {})), len(orphaned))
    elif not prev:
        version = 1
    if edits:
        save_json(work / "edits.json", edits)

    chars = apply_character_edits(base_chars, edits)
    valid = {c["character_id"] for c in chars}
    spk2char = {s: c["character_id"] for c in chars for s in c["speaker_ids"]}
    for d in dialogues:     # characters can be merged by the user
        if d["kind"] == "speech":
            d["character_id"] = spk2char.get(d["speaker_id"], d["character_id"])

    pinned = {cid: e["voice"] for cid, e in (edits.get("characters") or {}).items() if e.get("voice")}
    pinned.update(opts["voice_map"])
    saved = load_json(work / "voices.json", {})
    voices = assign_voices(chars, pinned, {k: v for k, v in saved.items() if k in valid})   # the same character keeps its voice
    save_json(work / "voices.json", voices)
    for c in chars:
        c["voice"] = dict(provider="gemini", voice_name=voices[c["character_id"]], style=c["speaking_style"], language=tgt)

    stage(work, f"translating to {tgt}", on_stage)
    speaker_char = {s: dict(name=c["name"], gender=c["gender"]) for c in chars for s in c["speaker_ids"]}
    speech = [d for d in dialogues if d["kind"] == "speech"]
    tkey = sig([PROMPT_VERSION, tgt, src_lang, opts["glossary"], opts["notes"], opts["wording"], [(d["segment_id"], d["original_text"]) for d in speech]])
    tr = load_json(work / f"4_translation_{tcode}.json")
    if not tr or tr.get("sig") != tkey:
        tr = dict(sig=tkey, text=translate(gem, speech, speaker_char, src_lang, tgt, opts["glossary"], opts["notes"], opts["wording"]))
        save_json(work / f"4_translation_{tcode}.json", tr)
    for d in dialogues:
        if d["kind"] == "speech":
            d["translated_text"], d["translation_status"] = tr["text"][d["segment_id"]], "completed"
    dialogues = apply_dialogue_edits(dialogues, edits, valid)
    spk2char_final = {c["character_id"]: c for c in chars}
    for d in dialogues:
        if d.get("character_id") in spk2char_final and d["kind"] == "speech":
            d["voice_id"] = voices[d["character_id"]]

    stage(work, "speaking (TTS) and fitting the timeline", on_stage)
    placements = synthesize(gem, tts, dialogues, chars, voices, models, tgt, work, total, opts)
    failed = [d["segment_id"] for d in dialogues if d.get("tts_status") == "failed"]
    if not placements:
        raise RuntimeError("no dialogue line could be spoken (TTS failed for all): " + "; ".join(
            sorted({d.get("error", "")[:100] for d in dialogues if d.get("error")})))

    stage(work, "mixing and rendering", on_stage)
    stats = mix_and_mux(src, placements, work, final, total, info["has_audio"], opts["original"], opts["duck_percent"], opts["dub_gain"])
    srt = final.with_suffix(".srt")
    write_srt(dialogues, srt, opts["bilingual_srt"])

    master = dict(
        schema_version=SCHEMA_VERSION, analysis_version=version, transcript_sig=tsig,
        project_id=work.name, created=time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
        video=dict(duration=total, fps=info["fps"], width=info["width"], height=info["height"], codec=info["codec"]),
        languages=dict(source=src_lang, target=tgt),
        speakers=transcript["speakers"],
        characters=chars,
        speaker_person_mapping=[dict(speaker_id=s, track_id=None, **m) for s, m in mapping.items()],
        dialogues=dialogues, render=dict(output=str(final), subtitles=str(srt), **stats),
        limits=["person tracking (MediaPipe/ByteTrack) is not used: track_id is null and `evidence` is Gemini's reading of the video"])
    save_json(work / f"master_{tcode}.json", master)
    report = review_list(dialogues, chars, transcript, orphaned)
    report["summary"] = dict(segments=len([d for d in dialogues if d["kind"] == "speech"]), spoken=len(placements), failed=failed,
                             characters=len(chars), needs_review=len(report["segments_needing_review"]),
                             mixing=stats)
    save_json(work / f"report_{tcode}.json", report)
    stage(work, "done", on_stage, failed=failed)
    return dict(final=final, srt=srt, master=work / f"master_{tcode}.json", report=work / f"report_{tcode}.json",
                summary=report["summary"])


# --------------------------------------------------------------------------- #
# entry point for the Drive runner (translate_runner calls this when a job has autodub.enabled)
# --------------------------------------------------------------------------- #
def job_options(job: dict) -> dict:
    ad, vo, cap = job.get("autodub") or {}, job.get("voice") or {}, job.get("captions") or {}
    o = dict(glossary=job.get("glossary") or "", notes=job.get("notes") or "", wording=vo.get("wording") or "everyday",
             original="remove" if vo.get("original") == "remove" else "duck", duck_percent=vo.get("duckPercent", DEFAULTS["duck_percent"]),
             bilingual_srt=cap.get("mode") == "bilingual")
    if vo.get("timing") == "fit":      # "speak a bit faster": never reword the line
        o["shorten"] = False
    for k in ("vision", "voice_map", "max_tempo", "max_extend", "shorten", "source", "edits", "name_characters"):
        if k in ad:
            o[k] = ad[k]
    if job.get("sourceLanguage"):       # the frontend's "Spoken language in the video"
        o["source"] = job["sourceLanguage"]
    if "voiceMap" in ad:
        o["voice_map"] = ad["voiceMap"]
    return o


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_services(models: dict):
    from config import VideoConfig, csv, env_list
    from gemini_client import Gemini
    from tts import TTS
    probe_cfg = VideoConfig(topic="autodub", **models)
    keys = env_list("GEMINI_API_KEYS", "GEMINI_API_KEY", "GOOGLE_API_KEY")
    if not keys:
        sys.exit("No Gemini keys. Set GEMINI_API_KEYS=key1,key2,... (env or .env)")
    gem = Gemini(keys, csv(probe_cfg.light_models), csv(probe_cfg.code_models), probe_cfg.rpm, probe_cfg.max_wait,
                 medium_models=csv(probe_cfg.medium_models))
    return gem, TTS(keys, probe_cfg.tts_rpm, probe_cfg.max_wait, [])


def main():
    from config import load_env
    load_env()
    ap = argparse.ArgumentParser(description="Auto-dub: dub a video into another language, one voice per character")
    ap.add_argument("video", nargs="?")
    ap.add_argument("--target", help="target language, e.g. ur, en, hi, es or a name")
    ap.add_argument("--source", default="", help="source language (default: detected)")
    ap.add_argument("--out", default="output")
    ap.add_argument("--workdir", default="")
    ap.add_argument("--edits", help="JSON file with your corrections (see the top of autodub.py)")
    ap.add_argument("--voice-map", default="", help='pin voices, e.g. \'{"CHAR_001": "Kore"}\'')
    ap.add_argument("--no-vision", action="store_true", help="audio only: skip the speaker -> person-on-screen step")
    ap.add_argument("--original", default="duck", choices=["duck", "remove"])
    ap.add_argument("--duck", type=float, default=DEFAULTS["duck_percent"], help="original loudness under the dub, percent")
    ap.add_argument("--max-tempo", type=float, default=DEFAULTS["max_tempo"])
    ap.add_argument("--no-shorten", action="store_true")
    ap.add_argument("--glossary", default="")
    ap.add_argument("--notes", default="")
    ap.add_argument("--wording", default="everyday", choices=["everyday", "pure", "formal", "kids"])
    ap.add_argument("--bilingual-srt", action="store_true")
    ap.add_argument("--list-voices", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    if a.list_voices:
        for n, (g, t) in sorted(catalog().items()):
            print(f"{n:15s} {g:7s} {t}")
        return
    if not a.video or not a.target:
        sys.exit("Give a video and --target (e.g. python autodub.py movie.mp4 --target ur)")
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            sys.exit(f"'{tool}' not found on PATH")
    src = Path(a.video)
    if not src.exists():
        sys.exit(f"{src} not found")
    work = Path(a.workdir or Path("build") / "autodub" / f"{src.stem}-{lang_code(a.target)}")
    final = Path(a.out) / f"{src.stem} [{lang_code(a.target)}].mp4"
    edits = json.loads(Path(a.edits).read_text(encoding="utf-8")) if a.edits else {}
    gem, tts = build_services({})
    try:
        res = dub_video(gem, tts, src, work, final, a.target, source=a.source, vision=not a.no_vision, original=a.original,
                        duck_percent=a.duck, max_tempo=a.max_tempo, shorten=not a.no_shorten, glossary=a.glossary,
                        notes=a.notes, wording=a.wording, bilingual_srt=a.bilingual_srt, edits=edits,
                        voice_map=json.loads(a.voice_map) if a.voice_map else {})
    except QuotaExhausted as e:
        sys.exit(f"QUOTA: {e}\nRe-run the same command later; finished stages are cached in {work}")
    except NoSpeech as e:
        sys.exit(str(e))
    s = res["summary"]
    print(f"\nDubbed video : {res['final']}\nSubtitles    : {res['srt']}\nMaster JSON  : {res['master']}\nReview report: {res['report']}")
    print(f"{s['spoken']}/{s['segments']} lines spoken, {s['characters']} characters, {s['needs_review']} line(s) need review, "
          f"{len(s['failed'])} failed")
    sys.exit(1 if s["failed"] else 0)


if __name__ == "__main__":
    main()
