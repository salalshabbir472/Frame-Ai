"""
autodub_dub.py - stage 4-7 of auto-dub: translate, speak with the character's own voice, fit to the timeline, mix, mux.

  translate()      context-aware translation in batches (speaker, gender, emotion, time budget, glossary)
  synthesize()     one TTS call per dialogue segment with the CHARACTER's voice; measures the real duration;
                   fits it into the original timing (see fit_plan) - words are never cut
  mix_and_mux()    original audio ducked (or removed) under the dub, dub clips placed at their timestamps,
                   video stream copied untouched (re-encoded only if the dub runs past the end of the video)

Timing policy for one segment (cfg: max_tempo 1.3, max_extend 1.5 s)
   room   = original length, or up to `max_extend` more if the next line starts later
   fits   -> placed as is
   too long -> speed up by at most `max_tempo` (extreme stretching ruins the voice)
   still too long -> ask Gemini once for a shorter translation and speak it again
   still too long -> sped up by max_tempo, the rest flows into the following gap / overlaps, and the segment is
                     flagged `needs_review` (overflow seconds recorded). Nothing is ever truncated.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import wave
from pathlib import Path

import numpy as np

from autodub_analyze import ask, sh
from autodub_models import ResponseInvalid
from config import VideoConfig, csv, duration, run
from dub_lang import NAMES as LANG_NAMES, one_model, script_rule, voice_style, wrong_script
from gemini_client import QuotaExhausted
from tts import TTS_CACHE, cache_key

log = logging.getLogger("autodub")

CPS = dict(en=15.0, ur=13.0, hi=13.0, ar=13.0, es=16.0, fr=16.0, de=14.0, pt=16.0, ru=14.0, tr=14.0)   # speakable chars / second
WORDING = dict(everyday="everyday spoken language; keep common technical English words", pure="pure language, avoid borrowed words",
               formal="formal and polite", kids="very simple, for children")
SR = 48000


def lang_name(code_or_name: str) -> str:
    c = (code_or_name or "").strip()
    return LANG_NAMES.get(c.lower(), c)


def lang_code(name: str) -> str:
    n = (name or "").strip().lower()
    for k, v in LANG_NAMES.items():
        if n == k or n == v.lower():
            return k
    return n[:2]


# --------------------------------------------------------------------------- #
# translation
# --------------------------------------------------------------------------- #
def max_chars(seconds: float, tgt: str) -> int:
    return max(8, int(seconds * CPS.get(lang_code(tgt), 14.0)))


def _translate_prompt(batch, context, src, tgt, glossary, notes, wording):
    return (f"Translate this dialogue from {src} into {lang_name(tgt)} for DUBBING (it will be spoken by voice actors over the "
            f"original video). Style: {WORDING.get(wording, WORDING['everyday'])}.\n"
            f"{script_rule(tgt)}\n"
            "Rules: keep the meaning, personality and emotion of each speaker; natural spoken language, not word-for-word; "
            "respect the speaker's gender in verb forms and keep relationships consistent; keep character names and these "
            f"words untranslated: {glossary or 'none'}. Each line must be speakable in about max_chars characters (its time "
            "slot) - shorten the wording, never drop meaning that matters. Never merge or split lines; one output per id. "
            f"User notes: {notes or 'none'}.\n"
            f"Earlier lines for context (do not translate): {json.dumps(context, ensure_ascii=False)}\n"
            f"Lines: {json.dumps(batch, ensure_ascii=False)}\n"
            'Return ONLY JSON: [{"id": "SEG_001", "text": "translation"}]')


def translate(gem, segments, speaker_char, src, tgt, glossary="", notes="", wording="everyday", batch_size=25) -> dict:
    """segments: speech dialogue dicts. -> {segment_id: translated_text}. Raises if any line stays untranslated."""
    out, done_ctx = {}, []
    segs = [s for s in segments if s["kind"] == "speech"]
    for i in range(0, len(segs), batch_size):
        part = segs[i:i + batch_size]
        batch = [dict(id=s["segment_id"], speaker=speaker_char.get(s["speaker_id"], {}).get("name", s["speaker_id"]),
                      gender=speaker_char.get(s["speaker_id"], {}).get("gender", "unknown"), emotion=s["emotion"],
                      text=s["original_text"], max_chars=max_chars(s["end"] - s["start"], tgt)) for s in part]
        ids = {b["id"] for b in batch}

        def check(raw, ids=ids):
            if isinstance(raw, dict):
                raw = raw.get("translations") or raw.get("lines") or []
            if not isinstance(raw, list):
                raise ResponseInvalid("translation: not a list")
            got = {str(r.get("id")): str(r.get("text") or "").strip() for r in raw if isinstance(r, dict)}
            missing = sorted(x for x in ids if not got.get(x))
            if missing:
                raise ResponseInvalid(f"translation missing {missing[:5]}")
            why = wrong_script([got[x] for x in ids], tgt)
            if why:
                raise ResponseInvalid(f"translation in the wrong script ({why})")
            return {k: got[k] for k in ids}

        res = ask(gem, _translate_prompt(batch, done_ctx[-4:], src, tgt, glossary, notes, wording), check, "dub_translate")
        out.update(res)
        done_ctx += [dict(speaker=b["speaker"], original=b["text"], translation=res[b["id"]]) for b in batch]
    return out


def shorten(gem, text, tgt, limit) -> str:
    def check(raw):
        t = str((raw or {}).get("text") if isinstance(raw, dict) else "").strip()
        if not t:
            raise ResponseInvalid("empty")
        why = wrong_script([t], tgt)
        if why:
            raise ResponseInvalid(f"wrong script ({why})")
        return t
    return ask(gem, f"Rewrite this {lang_name(tgt)} dubbing line shorter, at most {limit} characters, same meaning, tone and "
                    f'speaker voice, natural speech. {script_rule(tgt)} Text: "{text}"\nReturn ONLY JSON: {{"text": "..."}}', check, "dub_translate")


# --------------------------------------------------------------------------- #
# TTS + timeline fit
# --------------------------------------------------------------------------- #
def char_cfg(models: dict, voice: str, style: str) -> VideoConfig:
    return VideoConfig(topic="autodub", **{**models, "voice": voice, "tts_style": style, "tts_engine": "gemini"})


def speak(tts, cfg: VideoConfig, text: str, work: Path) -> Path:
    TTS_CACHE.mkdir(parents=True, exist_ok=True)
    wav = TTS_CACHE / f"{cache_key(cfg, text)}.wav"
    if not (wav.exists() and wav.stat().st_size > 0):
        tmp = work / "tts_tmp.wav"
        tts.speak(text, cfg, tmp, allow_cloud=False)
        shutil.move(str(tmp), wav)
    return wav.resolve()


def fit_plan(d, orig, next_gap, max_tempo=1.3, max_extend=1.5):
    """Pure timing decision. d = generated length, orig = original slot, next_gap = free seconds until the next line starts
    (None = end of video). Returns dict(room, tempo, out, overflow, fits_without_stretch, too_long_for_tempo)."""
    room = orig + max_extend if next_gap is None else max(orig, min(next_gap, orig + max_extend))
    tempo = min(max_tempo, max(1.0, d / room)) if room > 0 else 1.0
    out = d / tempo
    return dict(room=round(room, 3), tempo=round(tempo, 3), out=round(out, 3), overflow=round(max(0.0, out - room), 3),
                too_long_for_tempo=d / room > max_tempo + 1e-6)


def _atempo(src: Path, tempo: float, out: Path):
    sh(["ffmpeg", "-y", "-i", src, "-filter:a", f"atempo={tempo:.4f}", "-ar", "24000", "-ac", "1", out])
    return out


def _synthesize(gem, tts, dialogues, characters, voices, models, tgt, work: Path, total, opts) -> list:
    """dialogues: speech dialogue dicts with translated_text (modified in place: tts_status, audio_*, flags).
    -> placements [{segment_id, pos, wav, out}]"""
    chars = {c["character_id"]: c for c in characters}
    cfgs = {}
    speech = sorted((d for d in dialogues if d["kind"] == "speech" and not d.get("deleted")),
                    key=lambda d: (d["start"], d["end"]))
    seg_dir = work / "tts"
    seg_dir.mkdir(exist_ok=True)
    placements = []
    for i, d in enumerate(speech):
        d.setdefault("flags", [])
        text = (d.get("translated_text") or "").strip()
        ch = chars.get(d["character_id"])
        if not text or not any(c.isalnum() for c in text):
            d.update(tts_status="skipped", error="no speakable translated text")
            d["flags"].append("no_translation")
            continue
        if not ch or d["character_id"] not in voices:
            d.update(tts_status="failed", error="no character / voice")
            continue
        voice = voices[d["character_id"]]
        style = f"{ch['speaking_style']}; {d['emotion']}" if d["emotion"] != "neutral" else ch["speaking_style"]
        style = voice_style(style, tgt)
        cfg = cfgs.setdefault((voice, style), char_cfg(models, voice, style))
        nxt = next((x for x in speech[i + 1:] if x["start"] > d["start"] + 0.05), None)
        gap = None if nxt is None else nxt["start"] - d["start"] - 0.08
        orig = d["end"] - d["start"]
        try:
            wav = speak(tts, cfg, text, work)
            dur = duration(wav)
            plan = fit_plan(dur, orig, gap, opts["max_tempo"], opts["max_extend"])
            if (plan["too_long_for_tempo"] and opts.get("shorten", True) and "shortened" not in d["flags"]
                    and "translated_text" not in d.get("user_edited", [])):     # never reword a line the user wrote
                limit = int(len(text) * plan["room"] * opts["max_tempo"] * 0.95 / dur)
                if 6 <= limit < len(text):
                    short = shorten(gem, text, tgt, limit)
                    if len(short) < len(text):
                        d["translated_text_before_shortening"] = text
                        text = d["translated_text"] = short
                        d["flags"].append("shortened")
                        wav = speak(tts, cfg, text, work)
                        dur = duration(wav)
                        plan = fit_plan(dur, orig, gap, opts["max_tempo"], opts["max_extend"])
            out = seg_dir / f"{d['segment_id']}.wav"
            if plan["tempo"] > 1.01:
                _atempo(wav, plan["tempo"], out)
            else:
                shutil.copy(wav, out)
            end_at = d["start"] + plan["out"]
            if plan["tempo"] > 1.15:
                d["flags"].append("sped_up")
            if plan["overflow"] > 0.05:
                d["flags"].append("overflow")
            if nxt is not None and end_at > nxt["start"] + 0.05:
                d["flags"].append("overlaps_next")
            d.update(tts_status="completed", audio_file=str(out), audio_duration=round(duration(out), 3), generated_duration=round(dur, 3),
                     tempo=plan["tempo"], overflow=plan["overflow"], voice=voice, error="")
            if end_at > total + 0.05:
                d["flags"].append("past_video_end")
            placements.append(dict(segment_id=d["segment_id"], pos=d["start"], wav=out, out=d["audio_duration"], slot_end=d["end"]))
        except QuotaExhausted:
            raise
        except Exception as e:  # noqa: BLE001 - one failed line must not lose the other 200; it is reported
            log.error("TTS failed for %s: %s", d["segment_id"], str(e)[:200])
            d.update(tts_status="failed", error=str(e)[:300])
    return placements


def synthesize(gem, tts, dialogues, characters, voices, models, tgt, work: Path, total, opts) -> list:
    """_synthesize() with a single TTS model for every line of this video."""
    start = [dict(d, flags=list(d.get("flags", []))) for d in dialogues]

    def attempt(model):
        for d, before in zip(dialogues, start):       # a restart begins from the untouched lines
            d.clear()
            d.update(before, flags=list(before["flags"]))
        return _synthesize(gem, tts, dialogues, characters, voices, {**models, "tts_models": model}, tgt, work, total, opts)

    return one_model(csv(char_cfg(models, "Kore", "").tts_models), attempt, QuotaExhausted)


# --------------------------------------------------------------------------- #
# mixing
# --------------------------------------------------------------------------- #
def read_pcm(path, sr=SR, ch=2) -> np.ndarray:
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "f32le", "-ac", str(ch), "-ar", str(sr), "-"],
                       capture_output=True)
    if r.returncode:
        raise RuntimeError(f"ffmpeg decode failed: {r.stderr.decode(errors='replace')[-300:]}")
    return np.frombuffer(r.stdout, dtype=np.float32).reshape(-1, ch).copy()


def duck_envelope(n_samples, sr, intervals, duck=0.08, w_ms=150) -> np.ndarray:
    """Gain curve at 1 kHz: `duck` inside every interval, smooth ramps of ~w_ms around it, 1.0 elsewhere."""
    ms = int(n_samples / sr * 1000) + 3
    mask = np.zeros(ms, dtype=np.float32)
    for a, b in intervals:
        mask[max(0, int(a * 1000)):max(0, int(b * 1000)) + 1] = 1.0
    if not mask.any():
        return np.ones(ms, dtype=np.float32)
    dil = (np.convolve(mask, np.ones(2 * w_ms + 1, dtype=np.float32), "same") > 0).astype(np.float32)
    smooth = np.convolve(dil, np.ones(w_ms, dtype=np.float32) / w_ms, "same")
    return (1.0 - (1.0 - duck) * np.clip(smooth, 0, 1)).astype(np.float32)


def apply_envelope(audio: np.ndarray, env_ms: np.ndarray, sr=SR) -> np.ndarray:
    out = np.empty_like(audio)
    xs = np.arange(len(env_ms), dtype=np.float64)
    B = 1 << 20
    for i in range(0, len(audio), B):
        t = np.arange(i, min(len(audio), i + B), dtype=np.float64) / sr * 1000.0
        out[i:i + B] = audio[i:i + B] * np.interp(t, xs, env_ms).astype(np.float32)[:, None]
    return out


def level(clip: np.ndarray, target_db=-20.0) -> np.ndarray:
    """Same loudness for every character's line (RMS), never past the peak limit."""
    rms = float(np.sqrt(np.mean(clip ** 2))) if clip.size else 0.0
    if rms < 1e-5:
        return clip
    g = 10 ** (target_db / 20) / rms
    peak = float(np.max(np.abs(clip))) * g
    return clip * (g if peak <= 0.95 else g * 0.95 / peak)


def mix(original: np.ndarray, placements, duck=0.08, sr=SR, dub_gain=1.0):
    """-> (stereo float32 array, stats). `original` may be shorter/longer than the dub: the result covers both."""
    end = max([len(original)] + [int((p["pos"] + p["out"]) * sr) + sr // 20 for p in placements]) if placements else len(original)
    dub = np.zeros((end, 2), dtype=np.float32)
    spans = []
    for p in placements:
        clip = level(read_pcm(p["wav"], sr, 1)[:, 0])
        a = int(p["pos"] * sr)
        dub[a:a + len(clip), :] += clip[:, None] * dub_gain
        # the ORIGINAL line is quietened for its whole slot, not only while the dub speaks (else it comes back after a short dub)
        spans.append((p["pos"], max(p["pos"] + len(clip) / sr, p.get("slot_end", 0.0))))
    base = np.zeros((end, 2), dtype=np.float32)
    base[:len(original)] = original
    out = apply_envelope(base, duck_envelope(end, sr, spans, duck), sr) + dub
    peak = float(np.max(np.abs(out))) if out.size else 0.0
    limited = peak > 0.99
    if limited:
        out *= 0.99 / peak
    return out, dict(duration=end / sr, peak_before_limit=round(peak, 3), limited=limited, clips=len(placements))


def write_wav(path: Path, audio: np.ndarray, sr=SR):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(audio.shape[1])
        w.setsampwidth(2)
        w.setframerate(sr)
        for i in range(0, len(audio), 1 << 20):
            w.writeframes((np.clip(audio[i:i + (1 << 20)], -1, 1) * 32767).astype("<i2").tobytes())


def mix_and_mux(src, placements, work: Path, final: Path, video_dur, has_audio, original="duck", duck_percent=8, dub_gain=1.0) -> dict:
    """The dubbed MP4. The original file is only read."""
    orig = read_pcm(src, SR, 2) if has_audio else np.zeros((int(video_dur * SR), 2), dtype=np.float32)
    gain = 0.0 if original == "remove" else max(0.0, min(1.0, duck_percent / 100.0))
    mixed, stats = mix(orig, placements, gain, SR, dub_gain)
    wav = work / "dub_mix.wav"
    write_wav(wav, mixed)
    total = len(mixed) / SR
    final.parent.mkdir(parents=True, exist_ok=True)
    extend = total - video_dur
    if extend > 0.05:                      # the dub runs past the last frame: hold the last picture, never cut speech
        stats["video_extended"] = round(extend, 2)
        sh(["ffmpeg", "-y", "-i", src, "-i", wav, "-map", "0:v:0", "-map", "1:a:0", "-vf",
            f"tpad=stop_mode=clone:stop_duration={extend:.3f},format=yuv420p", "-c:v", "libx264", "-preset", "veryfast",
            "-crf", "18", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "-t", f"{total:.3f}", final])
        return stats
    cmd = ["ffmpeg", "-y", "-i", src, "-i", wav, "-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-b:a", "192k",
           "-movflags", "+faststart", "-t", f"{max(video_dur, total):.3f}"]
    r = run([str(c) for c in cmd + ["-c:v", "copy", final]])
    if r.returncode:                       # e.g. a webm/vp9 stream cannot go into mp4 by copy
        log.info("video stream copy not possible (%s); re-encoding", r.stderr.strip().splitlines()[-1][:100] if r.stderr else "")
        sh(cmd + ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", final])
        stats["video_reencoded"] = True
    return stats


def srt_stamp(t):
    h, rem = divmod(int(round(t * 1000)), 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def write_srt(dialogues, path: Path, bilingual=False):
    rows = [d for d in sorted(dialogues, key=lambda d: d["start"]) if d["kind"] == "speech" and d.get("translated_text") and not d.get("deleted")]
    txt = ""
    for i, d in enumerate(rows, 1):
        end = d["start"] + max(d.get("audio_duration") or 0, d["end"] - d["start"])
        line = d["translated_text"] if not bilingual else f"{d['original_text']}\n{d['translated_text']}"
        txt += f"{i}\n{srt_stamp(d['start'])} --> {srt_stamp(end)}\n{line}\n\n"
    path.write_text(txt, encoding="utf-8")
