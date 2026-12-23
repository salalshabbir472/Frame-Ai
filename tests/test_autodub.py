"""
Offline tests for auto-dub (no API key, no network): `python tests/test_autodub.py`  or  `pytest tests/test_autodub.py`

Gemini and TTS are replaced by small fakes that live ONLY in this file. They return fixed, valid answers, so these
tests prove the plumbing (validation, speaker/character/voice consistency, timing, mixing, resume, edits) - they say
nothing about how good the real Gemini answers are. Real ffmpeg is used on a generated test video.
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import autodub                                    # noqa: E402
import autodub_dub as dub                         # noqa: E402
from autodub_analyze import aggregate_visual      # noqa: E402
from autodub_models import (RawSegment, ResponseInvalid, SpeakerInfo, mapping_status, norm_speaker,   # noqa: E402
                            plan_chunks, silent_fraction, validate_items)
from autodub_voices import assign_voices, catalog  # noqa: E402

HAVE_FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")


# --------------------------------------------------------------------------- #
# fakes
# --------------------------------------------------------------------------- #
class FakeGem:
    """Answers like a well-behaved Gemini for the 20 s test video (speech at 1-4, 6-9, 11-14 s)."""

    def __init__(self, long_line=False, stubborn=False, bad_first=False):
        self.calls, self.long_line, self.stubborn, self.bad_first = [], long_line, stubborn, bad_first
        self.n_diarize = 0

    def json(self, prompt, temperature=0.4, task="analyze"):
        text = prompt if isinstance(prompt, str) else next(p for p in prompt if isinstance(p, str))
        self.calls.append(task)
        if task == "diarize":
            self.n_diarize += 1
            if self.bad_first and self.n_diarize == 1:
                return {"segments": "this is not a list"}              # must be rejected and asked again
            return dict(language="English", speakers=[
                dict(speaker_id="speaker 1", gender="female", age_group="adult", voice_description="warm", role="character"),
                dict(speaker_id="Speaker_02", gender="male", age_group="elderly", voice_description="deep", role="narrator")],
                segments=[
                    dict(start=1.0, end=4.0, speaker_id="Speaker_01", text="Where are you going?", emotion="curious", confidence=0.9),
                    dict(start=6.0, end=9.0, speaker_id="Speaker_02", text="Night fell over the town.", emotion="calm", confidence=0.9),
                    dict(start=11.0, end=14.0, speaker_id="Speaker_01", text="I am going home.", emotion="sad", confidence=0.9),
                    dict(start=16.0, end=18.0, speaker_id="Speaker_01", text="Invented line in silence", confidence=0.9),
                    dict(start=5.0, end=4.0, speaker_id="Speaker_01", text="end before start", confidence=0.9)])
        if task == "vision":
            return [dict(speaker_id="Speaker_01", presence="on_screen", appearance="woman in a red jacket", confidence=0.95,
                         evidence=["mouth moves in time"]),
                    dict(speaker_id="Speaker_02", presence="narration", appearance="", confidence=0.9, evidence=["no source"])]
        if task == "analyze":
            return [dict(speaker_id="Speaker_01", name="Sarah", description="A woman in a red jacket", speaking_style="warm, calm")]
        if task == "dub_translate":
            if "Rewrite this" in text:
                return {"text": "ی" * 200 if self.stubborn else "ی" * 30}
            ids = [x["id"] for x in json.loads(text.split("Lines: ")[1].split("\nReturn ONLY")[0])]
            return [dict(id=i, text=("ک" * 120 if (self.long_line and i == "SEG_002") else f"یہ ترجمہ شدہ سطر ہے {i[-3:]}")) for i in ids]
        raise AssertionError(f"unexpected task {task}")


class FakeTTS:
    """Writes a sine tone: frequency follows the voice, length follows the text (0.06 s per character)."""

    def __init__(self):
        self.calls = []

    @staticmethod
    def freq(voice):
        return 200 + (sum(map(ord, voice)) % 30) * 30

    def speak(self, text, cfg, out_wav, allow_cloud=True):
        self.calls.append((cfg.voice, text))
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                        f"sine=frequency={self.freq(cfg.voice)}:duration={0.06 * len(text):.3f}:sample_rate=24000",
                        "-ac", "1", str(out_wav)], check=True)


def make_video(path: Path):
    expr = "0.5*sin(2*PI*440*t)*(between(t,1,4)+between(t,6,9)+between(t,11,14))"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=20",
                    "-f", "lavfi", "-i", f"aevalsrc='{expr}':s=48000:d=20", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(path)], check=True)


def dominant(path, t0, t1):
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t0), "-t", str(t1 - t0), "-i", str(path), "-f", "f32le", "-ac", "1",
                        "-ar", "16000", "-"], capture_output=True, check=True)
    x = np.frombuffer(r.stdout, np.float32)
    spec = np.abs(np.fft.rfft(x * np.hanning(len(x))))
    return float(np.argmax(spec) * 16000 / len(x)), float(np.sqrt(np.mean(x ** 2)))


def setup(tmp):
    tmp = Path(tmp)
    dub.TTS_CACHE = tmp / "tts_cache"
    src = tmp / "in.mp4"
    make_video(src)
    return src


# --------------------------------------------------------------------------- #
# pure tests
# --------------------------------------------------------------------------- #
def test_validation_drops_bad_items_and_rejects_garbage():
    ok, bad = validate_items([dict(start=1, end=2, text="hi"), dict(start=3, end=2, text="x"), dict(start="a", end=2, text="x"),
                              dict(start=1, end=2, text="")], RawSegment, "t", min_ok=0.2)
    assert len(ok) == 1 and len(bad) == 3
    for garbage in ("text", {"a": 1}, [dict(start=3, end=2, text="x")] * 4):
        try:
            validate_items(garbage, RawSegment, "t")
            raise AssertionError("garbage accepted")
        except ResponseInvalid:
            pass
    assert norm_speaker("speaker 2") == "Speaker_02" and norm_speaker("SPEAKER-12") == "Speaker_12"
    assert SpeakerInfo(speaker_id="s1", gender="robot", age_group="??").gender == "unknown"


def test_confidence_policy():
    assert [mapping_status(c) for c in (0.95, 0.90, 0.89, 0.70, 0.69, 0.0)] == ["auto", "auto", "review", "review", "unresolved", "unresolved"]


def test_chunks_cut_in_silence_and_cover_everything():
    sil = [(298.0, 302.0), (610.0, 612.0)]
    ch = plan_chunks(900.0, sil)
    assert ch[0][0] == 0 and ch[-1][1] == 900.0
    assert all(abs(a[1] - b[0]) < 1e-9 for a, b in zip(ch, ch[1:]))
    assert 299.9 < ch[0][1] < 300.1                          # cut in the middle of the pause
    assert plan_chunks(100.0, []) == [(0.0, 100.0)]
    hard = plan_chunks(900.0, [])                           # no pauses -> hard cuts, still no gap
    assert hard[0][1] == 300.0 and hard[-1][1] == 900.0


def test_silent_fraction():
    assert silent_fraction(16, 18, [(15, 20)]) == 1.0
    assert silent_fraction(1, 4, [(15, 20)]) == 0.0
    assert abs(silent_fraction(0, 10, [(0, 5)]) - 0.5) < 1e-9


def test_voices_are_deterministic_distinct_and_persistent():
    chars = [dict(character_id="CHAR_001", gender="female", age_group="adult", role="character", speech_seconds=50),
             dict(character_id="CHAR_002", gender="female", age_group="adult", role="character", speech_seconds=40),
             dict(character_id="CHAR_003", gender="male", age_group="elderly", role="narrator", speech_seconds=30)]
    a, b = assign_voices(chars), assign_voices(chars)
    assert a == b                                            # no randomness
    assert len(set(a.values())) == 3                         # everybody sounds different
    cat = catalog()
    assert cat[a["CHAR_001"]][0] == "female" and cat[a["CHAR_003"]][0] == "male"
    pinned = assign_voices(chars, pinned={"CHAR_002": "Kore"}, saved={"CHAR_001": "Zephyr"})
    assert pinned["CHAR_002"] == "Kore" and pinned["CHAR_001"] == "Zephyr"
    assert "Kore" not in (pinned["CHAR_001"], pinned["CHAR_003"])
    # a new character joining later never changes the voices already given
    more = assign_voices(chars + [dict(character_id="CHAR_004", gender="male", age_group="young", role="character", speech_seconds=99)],
                         saved=a)
    assert all(more[k] == a[k] for k in a)


def test_fit_plan():
    p = dub.fit_plan(2.0, 3.0, 5.0)                          # fits: untouched
    assert p["tempo"] == 1.0 and p["overflow"] == 0
    p = dub.fit_plan(4.1, 3.4, 3.5)                          # the spec's example: 4.1 s into 3.4 s -> slight speed-up
    assert p["room"] == 3.5 and 1.17 < p["tempo"] < 1.18 and p["overflow"] == 0   # sped up just enough to fit the free gap
    assert abs(p["out"] - 3.5) < 0.01
    p = dub.fit_plan(8.0, 3.0, 3.2)                          # impossible: capped tempo, overflow reported, nothing cut
    assert p["tempo"] == 1.3 and p["too_long_for_tempo"] and p["overflow"] > 0
    p = dub.fit_plan(3.0, 2.0, None)                         # last line may use the extension
    assert p["room"] == 3.5 and p["tempo"] == 1.0


def test_mix_places_clip_and_ducks_original():
    sr = dub.SR
    orig = np.full((sr * 6, 2), 0.3, dtype=np.float32)
    env = dub.duck_envelope(len(orig), sr, [(2.0, 3.0)], duck=0.1)
    out = dub.apply_envelope(orig, env, sr)
    at = lambda t: float(out[int(t * sr), 0])                # noqa: E731
    assert abs(at(0.5) - 0.3) < 1e-3 and abs(at(2.5) - 0.03) < 1e-3 and abs(at(5.0) - 0.3) < 1e-3
    assert 0.03 < at(1.95) < 0.3                             # smooth ramp, no click


def test_edits_merge_apply_and_remap():
    chars = [dict(character_id="CHAR_001", name="A", description="", speaking_style="x", speaker_ids=["Speaker_01"], track_ids=[],
                  speech_seconds=10.0, presence="ON_SCREEN", mapping_confidence=0.95, mapping_status="auto"),
             dict(character_id="CHAR_002", name="B", description="", speaking_style="y", speaker_ids=["Speaker_03"], track_ids=[],
                  speech_seconds=5.0, presence="UNKNOWN", mapping_confidence=0.0, mapping_status="unresolved")]
    e = autodub.merge_edits({"characters": {"CHAR_001": {"name": "Sarah"}}}, {"characters": {"CHAR_001": {"voice": "Kore"}},
                                                                             "merge": [["CHAR_001", "CHAR_002"]],
                                                                             "speakers": {"Speaker_01": {"presence": "off_screen"}}})
    assert e["characters"]["CHAR_001"] == {"name": "Sarah", "voice": "Kore"}
    out = autodub.apply_character_edits(chars, e)
    assert len(out) == 1 and out[0]["name"] == "Sarah" and out[0]["speaker_ids"] == ["Speaker_01", "Speaker_03"]
    assert out[0]["presence"] == "OFF_SCREEN" and out[0]["mapping_status"] == "confirmed"
    assert chars[0]["name"] == "A"                           # input untouched
    old = [dict(segment_id="SEG_001", start=1.0, end=4.0, original_text="Where are you going?"),
           dict(segment_id="SEG_002", start=6.0, end=9.0, original_text="Night fell over the town.")]
    new = [dict(segment_id="SEG_001", start=0.5, end=1.0, original_text="Hello"),
           dict(segment_id="SEG_002", start=1.1, end=4.2, original_text="Where are you going?"),
           dict(segment_id="SEG_003", start=6.0, end=9.0, original_text="Something else entirely")]
    moved, orphan = autodub.remap_edits(old, new, {"dialogues": {"SEG_001": {"translated_text": "mine"}, "SEG_002": {"translated_text": "x"}}})
    assert moved["dialogues"] == {"SEG_002": {"translated_text": "mine"}} and orphan == ["SEG_002"]   # doubtful match is NOT applied


def test_visual_aggregation():
    sp = {"Speaker_01": dict(role="character"), "Speaker_02": dict(role="narrator"), "Speaker_03": dict(role="character")}
    v = lambda p, c: dict(speaker_id="x", presence=p, appearance="red jacket", confidence=c, evidence=["e"])   # noqa: E731
    m = aggregate_visual({"Speaker_01": [(10, v("on_screen", 0.95))],
                          "Speaker_02": [(20, v("narration", 0.5))],
                          "Speaker_03": [(10, v("on_screen", 0.9)), (10, v("off_screen", 0.9))]}, sp)
    assert m["Speaker_01"]["status"] == "auto" and m["Speaker_01"]["kind"] == "ON_SCREEN"
    assert m["Speaker_02"]["kind"] == "OFF_SCREEN" and m["Speaker_02"]["status"] == "auto"   # audio says narrator
    assert m["Speaker_03"]["status"] != "auto"               # scenes disagree -> never automatic
    none = aggregate_visual({}, {"Speaker_09": dict(role="character")}, failed_chunks=[0])
    assert none["Speaker_09"]["kind"] == "UNKNOWN" and none["Speaker_09"]["status"] == "unresolved"


def test_wrong_script_is_rejected():
    from dub_lang import code_of, voice_style, wrong_script
    assert code_of("Urdu (Pakistan)") == "ur" and code_of("ur-PK") == "ur" and code_of("Klingon") == ""
    assert wrong_script(["aap kaise hain"], "ur") and wrong_script(["आप कैसे हैं"], "Urdu")
    assert not wrong_script(["آپ کیسے ہیں"], "ur") and not wrong_script(["OK", "یہ machine learning ہے"], "ur")
    english = ["آج ہم سونے کی قیمت پر بات کریں گے", "let us begin now"]
    assert wrong_script(english, "ur") and not wrong_script(english, "ur", per_line=False)
    assert voice_style("match the original speaker", "ur").startswith("natural conversational Pakistani Urdu")


def test_one_tts_model_per_video():
    from dub_lang import one_model
    from gemini_client import QuotaExhausted
    seen = []

    def work(model):
        seen.append(model)
        if model == "a":
            raise QuotaExhausted("out")
        return model
    assert one_model(["a", "b", "c"], work, QuotaExhausted) == "b" and seen == ["a", "b"]


# --------------------------------------------------------------------------- #
# end to end (needs ffmpeg)
# --------------------------------------------------------------------------- #
def run_e2e(tmp, gem=None, tts=None, **kw):
    src = Path(tmp) / "in.mp4"
    gem, tts = gem or FakeGem(), tts or FakeTTS()
    res = autodub.dub_video(gem, tts, src, Path(tmp) / "work", Path(tmp) / "out" / "dubbed.mp4", "ur", **kw)
    return res, gem, tts


def test_end_to_end_characters_voices_timing_and_resume():
    if not HAVE_FFMPEG:
        return
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        bad = FakeGem(bad_first=True)
        res, gem, tts = run_e2e(tmp, gem=bad)
        assert bad.n_diarize == 2                            # invalid answer was rejected and asked again
        master = json.loads(Path(res["master"]).read_text(encoding="utf-8"))
        d = [x for x in master["dialogues"] if x["kind"] == "speech"]
        assert len(d) == 3, "invented line in silence and invalid item must be dropped"
        assert [x["original_text"] for x in d][0] == "Where are you going?" and all(x["translated_text"] for x in d)
        assert master["languages"]["target"] == "Urdu" and master["schema_version"] == 1 and master["analysis_version"] == 1
        # same speaker -> same character -> same voice, different character -> different voice
        voice = lambda i: d[i]["voice_id"]                   # noqa: E731
        assert voice(0) == voice(2) and voice(0) != voice(1)
        assert {v for v, _ in tts.calls if True} == {voice(0), voice(1)}
        chars = {c["character_id"]: c for c in master["characters"]}
        assert chars[d[0]["character_id"]]["name"] == "Sarah" and chars[d[1]["character_id"]]["name"] == "Narrator"
        assert chars[d[1]["character_id"]]["presence"] == "OFF_SCREEN"          # narrator is never put on a visible person
        assert chars[d[0]["character_id"]]["presence"] == "ON_SCREEN" and chars[d[0]["character_id"]]["mapping_status"] == "auto"
        assert all(x["original_text"] and x["tts_status"] == "completed" for x in d)
        # real video / audio checks
        out = res["final"]
        info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(out)],
                                         capture_output=True, text=True, check=True).stdout)
        assert abs(float(info["format"]["duration"]) - 20.0) < 0.3
        assert {s["codec_name"] for s in info["streams"]} >= {"h264", "aac"}
        f1, e1 = dominant(out, 1.5, 3.0)
        f2, e2 = dominant(out, 6.5, 8.0)
        f_gap, e_gap = dominant(out, 4.6, 5.6)
        assert abs(f1 - FakeTTS.freq(voice(0))) < 20 and abs(f2 - FakeTTS.freq(voice(1))) < 20, (f1, f2)   # dub, not the 440 Hz original
        assert e_gap < 0.01 < e1                              # silence stays silent, dub is audible
        _, e_tail = dominant(out, 3.0, 4.0)                   # dub (1.2 s) is over, original line (until 4 s) must stay quiet
        assert e_tail < 0.05, e_tail                          # regression: original used to return at full volume (0.35 rms)
        assert Path(res["srt"]).read_text(encoding="utf-8").count("-->") == 3
        # resume: nothing is asked / spoken again
        n_gem, n_tts = len(gem.calls), len(tts.calls)
        res2, gem2, tts2 = run_e2e(tmp, gem=gem, tts=tts)
        assert len(gem.calls) == n_gem and len(tts.calls) == n_tts


def test_too_long_line_is_shortened_not_cut_and_flagged_when_it_cannot_be():
    if not HAVE_FFMPEG:
        return
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        res, _, _ = run_e2e(tmp, gem=FakeGem(long_line=True))
        m = json.loads(Path(res["master"]).read_text(encoding="utf-8"))
        s2 = next(x for x in m["dialogues"] if x["segment_id"] == "SEG_002")
        assert "shortened" in s2["flags"] and s2["translated_text"] == "ی" * 30 and s2["translated_text_before_shortening"] == "ک" * 120
        assert s2["original_text"] == "Night fell over the town."       # original untouched
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        res, _, _ = run_e2e(tmp, gem=FakeGem(long_line=True, stubborn=True))
        m = json.loads(Path(res["master"]).read_text(encoding="utf-8"))
        s2 = next(x for x in m["dialogues"] if x["segment_id"] == "SEG_002")
        assert "shortened" not in s2["flags"] and "overflow" in s2["flags"] and s2["overflow"] > 0   # flagged, words kept
        assert s2["translated_text"] == "ک" * 120
        rep = json.loads(Path(res["report"]).read_text(encoding="utf-8"))
        assert [x["segment_id"] for x in rep["segments_needing_review"]] == ["SEG_002"]


def test_user_edits_are_applied_and_survive_regeneration():
    if not HAVE_FFMPEG:
        return
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        edits = {"characters": {"CHAR_001": {"name": "Zara", "voice": "Kore"}},
                 "dialogues": {"SEG_001": {"translated_text": "My own words"}}}
        res, _, tts = run_e2e(tmp, edits=edits, voice_map={})
        m = json.loads(Path(res["master"]).read_text(encoding="utf-8"))
        s1 = next(x for x in m["dialogues"] if x["segment_id"] == "SEG_001")
        assert s1["translated_text"] == "My own words" and s1["user_edited"] == ["translated_text"]
        assert next(c for c in m["characters"] if c["character_id"] == "CHAR_001")["name"] == "Zara"
        assert s1["voice_id"] == "Kore" and ("Kore", "My own words") in tts.calls
        # the user's translation is stored in edits.json: even after the translation cache is dropped it comes back
        (Path(tmp) / "work" / "4_translation_ur.json").unlink()
        res2, _, _ = run_e2e(tmp)
        m2 = json.loads(Path(res2["master"]).read_text(encoding="utf-8"))
        assert next(x for x in m2["dialogues"] if x["segment_id"] == "SEG_001")["translated_text"] == "My own words"
        # voices.json keeps the voices even if nothing is pinned any more
        assert json.loads((Path(tmp) / "work" / "voices.json").read_text())["CHAR_001"] == "Kore"


def test_no_speech_and_no_audio_give_clear_errors():
    if not HAVE_FFMPEG:
        return
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        silent = tmp / "mute.mp4"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=25:duration=3", "-c:v", "libx264",
                        "-pix_fmt", "yuv420p", str(silent)], check=True)
        try:
            autodub.dub_video(FakeGem(), FakeTTS(), silent, tmp / "w", tmp / "o.mp4", "ur")
            raise AssertionError("no error for a video without audio")
        except autodub.NoSpeech as e:
            assert "no audio" in str(e).lower()


def test_long_audio_is_chunked_at_silences_with_roster_and_absolute_times():
    if not HAVE_FFMPEG:
        return
    import re
    from autodub_analyze import transcribe

    class ChunkGem:
        def __init__(self):
            self.prompts = []

        def json(self, prompt, temperature=0.4, task="analyze"):
            text = next(p for p in prompt if isinstance(p, str))
            self.prompts.append(text)
            dur = float(re.search(r"audio is ([\d.]+) seconds", text).group(1))
            return dict(language="English", speakers=[dict(speaker_id="Speaker_01", gender="male")],
                        segments=[dict(start=2.0, end=dur - 2.0, speaker_id="Speaker_01", text="a long talk", confidence=0.9)])

    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "long.wav"        # continuous tone with real pauses at 299-301 s and 599-601 s
        expr = "0.5*sin(2*PI*440*t)*(1-between(t,299,301)-between(t,599,601))"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"aevalsrc='{expr}':s=16000:d=900", str(wav)], check=True)
        gem = ChunkGem()
        tr = transcribe(gem, wav, Path(tmp) / "w", 900.0)
        assert len(tr["chunks"]) == 3 and tr["chunks"][0][0] == 0 and tr["chunks"][-1][1] == 900.0
        assert all(abs(a[1] - b[0]) < 1e-6 for a, b in zip(tr["chunks"], tr["chunks"][1:]))       # no gap, no overlap
        assert all(298.5 < c[1] < 301.5 or 598.5 < c[1] < 601.5 for c in tr["chunks"][:-1])      # cut inside a pause
        starts = [round(s["start"], 1) for s in tr["segments"]]
        assert starts == [round(c[0] + 2.0, 1) for c in tr["chunks"]]                           # chunk-relative -> absolute
        assert "none yet" in gem.prompts[0] and "Speaker_01" in gem.prompts[1]                   # roster carried over
        assert list(tr["speakers"]) == ["Speaker_01"] and [s["segment_id"] for s in tr["segments"]] == ["SEG_001", "SEG_002", "SEG_003"]


def test_options_are_validated():
    for bad in (dict(original="loud"), dict(max_tempo=3.0), dict(nope=1)):
        try:
            autodub.make_opts(**bad)
            raise AssertionError(f"accepted {bad}")
        except ValueError:
            pass
    assert autodub.job_options({"voice": {"original": "remove"}, "autodub": {"voiceMap": {"CHAR_001": "Kore"}}})["voice_map"] == {"CHAR_001": "Kore"}


# --------------------------------------------------------------------------- #
# the Drive job flow the frontend uses (translate_runner), with a folder standing in for Drive
# --------------------------------------------------------------------------- #
class FakeDrive:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def find(self, name, parent=None, mime=None):
        return {"id": name} if (self.root / name).exists() else None

    def download(self, file_id, path):
        shutil.copy(self.root / file_id, path)

    def upload(self, path, name, parent):
        shutil.copy(path, self.root / name)
        return f"https://drive.google.com/file/d/{name}/view"


def test_frontend_job_clips_captions_and_corrections_survive_a_fresh_run():
    if not HAVE_FFMPEG:
        return
    import translate_runner as tr
    with tempfile.TemporaryDirectory() as tmp:
        src = setup(tmp)
        src = src.resolve()
        drive, gem, tts = FakeDrive(Path(tmp) / "drive"), FakeGem(), FakeTTS()
        job = dict(video=dict(title="Demo", fileId="f1"), languages=["ur"], parts=[dict(start=0, end=10)], output="full",
                   voice=dict(enabled=True, timing="fit", original="duck", duckPercent=12),
                   captions=dict(mode="translated", burnIn=True, srt=True, position="bottom", size="medium"),
                   banner=dict(enabled=True, text="Hello", color="#4560e6", start=0, seconds=0), metadata={},
                   autodub=dict(enabled=True, edits={}))

        def run():
            job["outputs"] = []
            work = Path(tmp) / "work"
            shutil.rmtree(work, ignore_errors=True)               # like a new GitHub Actions machine
            work.mkdir()
            tr.run_autodub(drive, gem, tts, {}, job, src, work, "dest", 20.0)
            out = next(o for o in job["outputs"] if o.get("kind") == "master")
            name = out["link"].split("/d/")[1].rsplit("/view", 1)[0]
            return out, json.loads((drive.root / name).read_text(encoding="utf-8"))

        out, master = run()
        speech = [d for d in master["dialogues"] if d["kind"] == "speech"]
        assert len(speech) == 2 and max(d["start"] for d in speech) < 10          # only the lines inside the clip
        assert (drive.root / "Demo [ur].mp4").exists()

        asked = gem.calls.count("diarize")
        job["autodub"]["edits"] = {out["key"]: {"characters": {"CHAR_001": {"voice": "Sulafat"}},
                                                "text": {"ur": {speech[0]["segment_id"]: "my own line"}}}}
        _, again = run()
        assert gem.calls.count("diarize") == asked                                # analysis came back from Drive
        assert again["dialogues"][0]["translated_text"] == "my own line"
        assert ("Sulafat", "my own line") in tts.calls

        job.update(sourceLanguage="en")                                          # the frontend's choice reaches Gemini
        _, chosen = run()
        assert chosen["languages"]["source"] == "English" and gem.calls.count("diarize") == asked + 1

        job.update(output="separate", autodub=dict(enabled=True, edits={}))       # the clip is cut out, then dubbed
        job["parts"] = [dict(start=0, end=10, title="First")]
        _, cut = run()
        assert abs(cut["video"]["duration"] - 10) < 0.3 and (drive.root / "First [ur].mp4").exists()


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok    {name}")
            except Exception as e:  # noqa: BLE001
                fails += 1
                import traceback
                traceback.print_exc()
                print(f"FAIL  {name}: {e}")
    print("ffmpeg tests", "ran" if HAVE_FFMPEG else "SKIPPED (no ffmpeg)")
    sys.exit(1 if fails else 0)
