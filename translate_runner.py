"""Runs the frontend's translate jobs: Drive  Frame AI/Translate/tr-*.json  (status Waiting)."""
import hashlib, json, logging, re, shutil, subprocess, time, zipfile
from pathlib import Path

from google.genai import types
from googleapiclient.http import MediaInMemoryUpload
from config import VideoConfig, csv
from autodub_analyze import ask
from autodub_models import ResponseInvalid
from dub_lang import NAMES, code_of, one_model, script_rule, voice_style, wrong_script
from gemini_client import QuotaExhausted
from tts import TTS_CACHE, cache_key

log = logging.getLogger("translate")
WORDING = dict(everyday="everyday spoken language; keep common technical English words",
               pure="pure language, avoid borrowed words", formal="formal and polite", kids="very simple, for children")


def sh(args, cwd=None):
    r = subprocess.run([str(a) for a in args], cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"{args[0]} failed: {r.stderr[-600:]}")
    return r.stdout


def probe(path):
    j = json.loads(sh(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path]))
    v = next((s for s in j["streams"] if s["codec_type"] == "video"), {})
    if not any(s["codec_type"] == "audio" for s in j["streams"]):
        raise RuntimeError("This video has no audio track to translate.")
    return float(j["format"]["duration"]), int(v.get("width", 1280)), int(v.get("height", 720))


def length(path):
    return float(sh(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path]))


def plan(job, dur):
    """[(output name, [(start, end, translate?)])]"""
    title = job["video"]["title"]
    parts = [(max(0, p["start"]), min(dur, p["end"]), p.get("title", "")) for p in job.get("parts", [])]
    parts = [p for p in parts if p[1] > p[0]]
    if not parts:
        return [(title, [(0, dur, True)])]
    mode = job.get("output", "merge")
    if mode == "separate":
        return [(n or f"{title} - clip {i}", [(s, e, True)]) for i, (s, e, n) in enumerate(parts, 1)]
    if mode == "merge":
        return [(title, [(s, e, True) for s, e, _ in parts])]
    segs, at = [], 0
    for s, e, _ in sorted(parts):
        if s > at:
            segs.append((at, s, False))
        segs.append((s, e, True))
        at = e
    if dur - at > 0.1:
        segs.append((at, dur, False))
    return [(title, segs)]


def listen(gem, src, s, e, lang, job, work):
    """Transcribe + translate one chunk; returns merged speech blocks with times relative to the chunk."""
    mp3 = work / "chunk.mp3"
    sh(["ffmpeg", "-y", "-ss", s, "-t", e - s, "-i", src, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", mp3])
    vo = job["voice"]
    short = " Keep each translation short enough to be spoken in the same time." if vo.get("timing") == "shorten" else ""
    spoken = NAMES.get(code_of(job.get("sourceLanguage")), "")
    prompt = (f"Transcribe the speech in this audio{f' (it is spoken in {spoken})' if spoken else ''} and translate it "
              f"into {NAMES[lang]}. {script_rule(spoken)} For the translation: {script_rule(lang)} "
              "Urdu and Hindi sound alike: decide from the vocabulary which one is spoken. Style: "
              f"{WORDING.get(vo.get('wording'), WORDING['everyday'])}.{short} Never translate these words: "
              f"{job.get('glossary') or 'none'}. User notes: {job.get('notes') or 'none'}. Return only JSON "
              '{"language": "spoken language", "lines": [{"start": seconds, "end": seconds, "original": "...", '
              '"text": "translation"}]}, one line per sentence, in order.')

    def check(raw):
        heard = spoken or (str(raw.get("language") or "") if isinstance(raw, dict) else "")
        rows = raw.get("lines") if isinstance(raw, dict) else raw
        if not isinstance(rows, list) or not all(isinstance(r, dict) and "start" in r and "end" in r for r in rows):
            raise ResponseInvalid("expected a list of timed lines")
        why = (wrong_script([str(r.get("original") or "") for r in rows], heard, per_line=False)
               or wrong_script([str(r.get("text") or "") for r in rows], lang))
        if why:
            raise ResponseInvalid(f"wrong script ({why})")
        return rows

    raw = ask(gem, [types.Part.from_bytes(data=mp3.read_bytes(), mime_type="audio/mp3"), prompt], check, "listen")
    blocks = []
    for c in sorted(raw, key=lambda c: float(c["start"])):
        a, b = max(0.0, float(c["start"])), min(e - s, float(c["end"]))
        if b - a < 0.2 or not str(c.get("text", "")).strip():
            continue
        last = blocks[-1] if blocks else None
        if last and a - last["end"] < 0.8 and b - last["start"] <= 12:     # fewer TTS calls, smoother voice
            last["end"] = b
            last["cues"].append(c)
            continue
        if last:
            a = max(a, last["end"])
        if b - a >= 0.2:
            blocks.append(dict(start=a, end=b, cues=[c]))
    return blocks


def speak(tts, cfg, text, work):
    TTS_CACHE.mkdir(parents=True, exist_ok=True)
    wav = TTS_CACHE / f"{cache_key(cfg, text)}.wav"
    if not wav.exists():
        tmp = work / "tts.wav"
        tts.speak(text, cfg, tmp, allow_cloud=False)
        shutil.move(tmp, wav)
    return wav.resolve()


def piece(src, s, e, out, job, dub=None):
    """One slice of the output. The dub is sped up at most 1.6x; if still too long the picture is held."""
    vo, span = job["voice"], e - s
    tempo, total = 1.0, span
    if dub:
        d = length(dub)
        if vo.get("timing") != "extend":
            tempo = min(1.6, max(1.0, d / span))
        total = max(span, d / tempo)
    vol = 1.0 if not dub else 0.0 if vo.get("original") == "remove" else vo.get("duckPercent", 12) / 100
    graph = (f"[0:v]fps=30,scale=trunc(iw/2)*2:trunc(ih/2)*2,tpad=stop_mode=clone:stop_duration={total - span:.3f},"
             f"format=yuv420p[v];[0:a]aresample=48000,volume={vol},apad[o]")
    graph += f";[1:a]atempo={tempo:.3f},aresample=48000[d];[o][d]amix=inputs=2:duration=first:normalize=0[a]" if dub else ""
    sh(["ffmpeg", "-y", "-ss", f"{s:.3f}", "-t", f"{span:.3f}", "-i", src, *(["-i", dub] if dub else []),
        "-filter_complex", graph, "-map", "[v]", "-map", "[a]" if dub else "[o]", "-t", f"{total:.3f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-ar", "48000", "-ac", "2", out])
    return total


def stamp(t, ass=False):
    h, rem = divmod(int(round(t * 1000)), 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h}:{m:02}:{s:02}.{ms // 10:02}" if ass else f"{h:02}:{m:02}:{s:02},{ms:03}"


def write_ass(path, job, cues, banner, total, w, h):
    c, b = job["captions"], job["banner"]
    size = int(h * dict(small=.038, medium=.05, large=.065).get(c.get("size"), .05))
    rgb = b.get("color", "#4560e6").lstrip("#")
    color = f"&H00{rgb[4:6]}{rgb[2:4]}{rgb[0:2]}"
    style = "Style: {},Noto Sans,{},&H00FFFFFF,{},{},3,4,0,{},40,40,{},1\n"
    top = c.get("position") == "top"
    out = (f"[Script Info]\nScriptType: v4.00+\nPlayResX: {w}\nPlayResY: {h}\n[V4+ Styles]\n"
           "Format: Name,Fontname,Fontsize,PrimaryColour,OutlineColour,BackColour,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
           + style.format("cap", size, "&H40321014", "&H40321014", 8 if top else 2, int(h * (.06 if top else .2 if banner else .05)))
           + style.format("ban", size, color, color, 2, int(h * .07))
           + "[Events]\nFormat: Layer,Start,End,Style,Text\n")
    clean = lambda t: t.replace("{", "(").replace("}", ")").replace("\n", "\\N")
    if c.get("burnIn") and c.get("mode") != "off":
        out += "".join(f"Dialogue: 0,{stamp(a, True)},{stamp(z, True)},cap,{clean(t)}\n" for a, z, t in cues)
    if banner:
        a = min(float(b.get("start", 0)), total)
        z = min(total, a + float(b["seconds"])) if b.get("seconds") else total
        out += f"Dialogue: 1,{stamp(a, True)},{stamp(z, True)},ban,{clean(banner)}\n"
    path.write_text(out, encoding="utf-8")


def render(gem, tts, cfg, job, src, segs, lang, banner, work, final, size, heard=None):
    """-> (srt text, script text). `heard` keeps what was already transcribed, so a TTS restart does not ask again."""
    heard = {} if heard is None else heard
    pieces, cues, script, t = [], [], [], 0.0

    def add(s, e, dub=None):
        nonlocal t
        p = work / f"p{len(pieces):04}.mp4"
        took = piece(src, s, e, p, job, dub)
        pieces.append(p)
        t += took
        return took

    for start, end, translate in segs:
        if not translate:
            add(start, end)
            continue
        s = start
        while s < end - 0.1:                      # 5 minute chunks keep the timestamps accurate
            e = min(end, s + 300)
            if (s, e) not in heard:
                heard[(s, e)] = listen(gem, src, s, e, lang, job, work)
            blocks = heard[(s, e)]
            script += [f"[{stamp(s + float(c['start']))}]\n{c.get('original', '')}\n{c['text']}\n"
                       for b in blocks for c in b["cues"]]
            if not blocks:
                add(s, e)
            elif blocks[0]["start"] > 0.05:
                add(s, s + blocks[0]["start"])
            for i, b in enumerate(blocks):
                until = blocks[i + 1]["start"] if i + 1 < len(blocks) else e - s
                text = " ".join(c["text"].strip() for c in b["cues"])
                dub = speak(tts, cfg, text, work) if job["voice"]["enabled"] else None
                at = t
                took = add(s + b["start"], s + until, dub)
                spoken = min(took, max(b["end"] - b["start"], length(dub) if dub else 0))
                chars = sum(len(c["text"]) for c in b["cues"])
                for c in b["cues"]:               # share the block's time between its sentences
                    d = spoken * len(c["text"]) / chars
                    line = c["text"] if job["captions"]["mode"] != "bilingual" else f"{c.get('original', '')}\n{c['text']}"
                    cues.append((at, at + d, line))
                    at += d
            s = e
    (work / "list.txt").write_text("".join(f"file '{p.name}'\n" for p in pieces))
    sh(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "list.txt", "-c", "copy", "joined.mp4"], cwd=work)
    write_ass(work / "text.ass", job, cues, banner, t, *size)
    burn = banner or (job["captions"].get("burnIn") and job["captions"]["mode"] != "off")
    if burn:
        sh(["ffmpeg", "-y", "-i", "joined.mp4", "-vf", "ass=text.ass", "-c:v", "libx264", "-preset", "veryfast",
            "-crf", "20", "-c:a", "copy", final.name], cwd=work)
    else:
        (work / "joined.mp4").rename(final)
    srt = "".join(f"{i}\n{stamp(a)} --> {stamp(z)}\n{x}\n\n" for i, (a, z, x) in enumerate(cues, 1))
    return srt, "\n".join(script)


def meta_text(gem, job, lang):
    v, m, b = job["video"], job["metadata"], job["banner"]
    want = {k: val for k, on, val in (("title", m.get("title"), v.get("title")),
                                      ("description", m.get("description"), v.get("description")),
                                      ("thumbnailText", m.get("thumbnailText"), v.get("thumbText")),
                                      ("banner", b.get("enabled") and b.get("autoTranslate"), b.get("text"))) if on and val}
    if not want:
        return {}
    return gem.json(f"Translate the values of this JSON into {NAMES[lang]}. Keep the keys, links and these words: "
                    f"{job.get('glossary') or 'none'}. {script_rule(lang)} Return JSON only.\n{json.dumps(want, ensure_ascii=False)}", task="analyze")


def save(dr, fid, job):
    job["updated"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    body = MediaInMemoryUpload(json.dumps(job, ensure_ascii=False, indent=2).encode(), mimetype="application/json")
    dr.d.files().update(fileId=fid, media_body=body, fields="id").execute(num_retries=5)


def run_job(dr, gem, tts, models, job, folder):
    work = Path("build/translate") / job["id"]
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    src, v = (work / "source.mp4").resolve(), job["video"]
    if v["source"] == "youtube":          # your own videos only
        sh(["yt-dlp", "-f", "bv*[height<=1080]+ba/b", "--merge-output-format", "mp4", "-o", src,
            f"https://www.youtube.com/watch?v={v['youtubeId']}"])
        v.setdefault("description", sh(["yt-dlp", "--print", "description", "--", v["youtubeId"]]).strip())
    else:
        dr.download(v["fileId"], src)
    dur, w, h = probe(src)
    w, h = w // 2 * 2, h // 2 * 2
    vo = job["voice"]
    cfg = VideoConfig(topic="translate", **{**models, "voice": vo.get("name", "Kore"),
                                            "tts_style": vo.get("tone", ""), "tts_engine": "gemini"})
    dest = dr.folder(job["id"], folder)
    job["outputs"] = []
    if (job.get("autodub") or {}).get("enabled") and vo.get("enabled", True):   # multi-speaker dub: one voice per character
        return run_autodub(dr, gem, tts, models, job, src, work, dest, dur)
    for lang in job["languages"]:
        meta = meta_text(gem, job, lang)
        banner = (meta.get("banner") or job["banner"]["text"]) if job["banner"].get("enabled") else ""
        for n, (name, segs) in enumerate(plan(job, dur), 1):
            part = work / f"{lang}-{n}"
            part.mkdir()
            final = part / "final.mp4"
            heard = {}

            def attempt(model):
                for old in part.glob("p*.mp4"):
                    old.unlink()
                c = VideoConfig(topic="translate", **{**models, "voice": cfg.voice, "tts_engine": "gemini",
                                                      "tts_style": voice_style(vo.get("tone"), lang), "tts_models": model})
                return render(gem, tts, c, job, src, segs, lang, banner, part, final, (w, h), heard)

            srt, script = one_model(csv(cfg.tts_models), attempt, QuotaExhausted)
            clean = re.sub(r'[\\/:*?"<>|]+', " ", name).strip()[:120]
            base = f"{clean} [{lang}]"
            job["outputs"].append(dict(name=base, link=dr.upload(final, base + ".mp4", dest)))
            if script:                       # always kept, also with captions off: what was heard and what was said
                (part / "script.txt").write_text(script, encoding="utf-8")
                job["outputs"].append(dict(name=f"Script: {base}", link=dr.upload(part / "script.txt", base + " script.txt", dest)))
            if job["captions"].get("srt") and job["captions"]["mode"] != "off" and srt:
                (part / "c.srt").write_text(srt, encoding="utf-8")
                job["outputs"].append(dict(name=base + " .srt", link=dr.upload(part / "c.srt", base + ".srt", dest)))
        if meta:
            (work / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            job["outputs"].append(dict(name=f"Title and text [{lang}]", link=dr.upload(work / "meta.json", f"meta [{lang}].json", dest)))
    shutil.rmtree(work, ignore_errors=True)


def dub_targets(job, dur):
    """[(key, output name, cuts, ranges)]. cuts = slices to cut out and join before dubbing ([] = keep the whole video);
    ranges = the only times to dub in a whole video ([] = everything). `key` names the saved analysis and the user's
    corrections: it changes when the source or the cuts change, so old corrections never land on the wrong lines."""
    v = job["video"]
    whole = not job.get("parts") or job.get("output", "merge") == "full"
    for name, segs in plan(job, dur):
        chosen = [(s, e) for s, e, translate in segs if translate]
        cuts = [] if whole else chosen
        ranges = chosen if whole and any(not t for _, _, t in segs) else []
        ident = [v.get("fileId") or v.get("youtubeId"), [[round(s, 1), round(e, 1)] for s, e in cuts]]
        yield hashlib.md5(json.dumps(ident).encode()).hexdigest()[:10], name, cuts, ranges


def cut_source(src, cuts, folder, job):
    folder.mkdir(parents=True, exist_ok=True)
    names = []
    for i, (s, e) in enumerate(cuts):
        p = folder / f"c{i:03}.mp4"
        piece(src, s, e, p, job)
        names.append(p.name)
    (folder / "list.txt").write_text("".join(f"file '{n}'\n" for n in names))
    sh(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "list.txt", "-c", "copy", "joined.mp4"], cwd=folder)
    return (folder / "joined.mp4").resolve()


def lang_edits(job, key, lang):
    """The frontend's corrections for one output and one language, in the shape of autodub's edits.json."""
    e = ((job.get("autodub") or {}).get("edits") or {}).get(key) or {}
    out = {k: e[k] for k in ("characters", "merge") if e.get(k)}
    lines = {sid: dict(v) for sid, v in (e.get("dialogues") or {}).items()}
    for sid, text in ((e.get("text") or {}).get(lang) or {}).items():
        if str(text).strip():
            lines.setdefault(sid, {})["translated_text"] = str(text).strip()
    if lines:
        out["dialogues"] = lines
    return out


def restore_state(dr, dest, name, folder) -> bool:
    """Every run starts on a clean machine: bring back the analysis JSON of an earlier run from Drive."""
    old = dr.find(name, dest)
    if not old:
        return False
    z = folder.parent / name
    dr.download(old["id"], z)
    with zipfile.ZipFile(z) as f:
        f.extractall(folder)
    z.unlink()
    return True


def save_state(dr, dest, name, folder):
    files = [p for p in folder.rglob("*.json") if p.name not in ("edits.json", "status.json")]
    if not files:
        return
    z = folder.parent / name
    try:
        with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as f:
            for p in files:
                f.write(p, p.relative_to(folder))
        dr.upload(z, name, dest)
    except Exception:  # noqa: BLE001 - runs inside `finally`: must not hide the real error (e.g. a quota wall)
        log.exception("could not save the dub analysis")


def dress(job, res, banner):
    """Burn the captions / title strip into an auto-dubbed video, same look as the single-narrator path."""
    final, c = Path(res["final"]), job.get("captions") or {}
    if not (banner or (c.get("burnIn") and c.get("mode") != "off")):
        return final
    m = json.loads(Path(res["master"]).read_text(encoding="utf-8"))
    cues = [(d["start"], d["start"] + max(d.get("audio_duration") or 0, d["end"] - d["start"]),
             d["translated_text"] if c.get("mode") != "bilingual" else f"{d['original_text']}\n{d['translated_text']}")
            for d in m["dialogues"] if d["kind"] == "speech" and d.get("translated_text") and not d.get("deleted")]
    w, h = m["video"]["width"] // 2 * 2, m["video"]["height"] // 2 * 2
    write_ass(final.parent / "text.ass", job, cues, banner, length(final), w, h)
    sh(["ffmpeg", "-y", "-i", final.name, "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2,ass=text.ass", "-c:v", "libx264",
        "-preset", "veryfast", "-crf", "20", "-c:a", "copy", "burned.mp4"], cwd=final.parent)
    return final.parent / "burned.mp4"


def run_autodub(dr, gem, tts, models, job, src, work, dest, dur):
    """job.autodub.enabled: see autodub.py. Uploads the dubbed video(s), .srt, master JSON and the review report."""
    import autodub
    opts = autodub.job_options(job)
    job.pop("autodubSummary", None)
    safe = lambda t: re.sub(r'[\\/:*?"<>|]+', " ", t).strip()[:120]      # noqa: E731
    saved_edits = (job.get("autodub") or {}).get("edits") or {}
    metas = {lang: meta_text(gem, job, lang) for lang in job["languages"]}
    notes, made = [], 0
    for key, name, cuts, ranges in dub_targets(job, dur):
        aw = work / f"autodub-{key}"           # one analysis for all languages: same characters, ids and voices
        aw.mkdir(parents=True, exist_ok=True)
        state = f"dub-state {key}.zip"
        if not restore_state(dr, dest, state, aw) and saved_edits.get(key):
            raise RuntimeError("The saved dub analysis is missing from Drive, so your corrections cannot be matched to "
                               "lines. Press 'Discard corrections' and send the job again.")
        clip = cut_source(src, cuts, work / f"cut-{key}", job) if cuts else src
        for lang in job["languages"]:
            (aw / "edits.json").unlink(missing_ok=True)      # the job is the only source of corrections
            final = work / f"out-{key}-{lang}" / "final.mp4"
            try:
                res = autodub.dub_video(gem, tts, clip, aw, final, lang, models=models,
                                        **{**opts, "edits": lang_edits(job, key, lang), "ranges": ranges})
            except autodub.NoSpeech as e:
                notes.append(f"{safe(name)}: {e}")
                break
            finally:
                save_state(dr, dest, state, aw)
            made += 1
            banner = ((metas[lang].get("banner") or job["banner"]["text"])
                      if (job.get("banner") or {}).get("enabled") else "")
            base = f"{safe(name)} [{lang}]"
            job["outputs"].append(dict(name=base, link=dr.upload(dress(job, res, banner), base + ".mp4", dest)))
            if job.get("captions", {}).get("srt") and job["captions"].get("mode") != "off":
                job["outputs"].append(dict(name=base + " .srt", link=dr.upload(res["srt"], base + ".srt", dest)))
            for kind, label in (("master", "Master JSON"), ("report", "Review report")):
                job["outputs"].append(dict(
                    name=f"{label}: {base}", kind=kind, key=key, lang=lang,
                    link=dr.upload(res[kind], f"{safe(name)} {kind} [{lang}].json", dest)))
            s = res["summary"]
            notes.append(f"{base}: {s['spoken']}/{s['segments']} lines, {s['characters']} characters, {s['needs_review']} to review"
                         + (f", {len(s['failed'])} FAILED" if s["failed"] else ""))
    if not made:
        raise RuntimeError(" | ".join(notes)[:400] or "nothing to dub")
    for lang, meta in metas.items():
        if meta:
            f = work / "meta.json"
            f.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            job["outputs"].append(dict(name=f"Title and text [{lang}]", link=dr.upload(f, f"meta [{lang}].json", dest)))
    job["autodubSummary"] = " | ".join(notes)[:400]     # shown by the frontend; `error` stays for real errors
    shutil.rmtree(work, ignore_errors=True)


def run_waiting(dr, gem, tts, models, root, deadline):
    """Called by drive_runner: finish every waiting translate job before new videos are built."""
    folder = (dr.find("Translate", root, "application/vnd.google-apps.folder") or {}).get("id")
    if not folder:
        return
    q = f"'{folder}' in parents and mimeType='application/json' and trashed=false"
    files = dr.d.files().list(q=q, orderBy="modifiedTime", pageSize=200, fields="files(id,name)").execute(num_retries=5).get("files", [])
    for f in files:
        if not f["name"].startswith("tr-") or time.time() > deadline:
            continue
        job = {}
        try:
            job = dr.read_json(f["id"])
            if job.get("status") not in ("Waiting", "In Process"):     # In Process = an earlier run died on it
                continue
            import multiuser
            key = multiuser.key_of("translate", f["id"])
            allowed, why = multiuser.claim(key)
            if not allowed:
                job.update(status="Waiting", error=why)
                save(dr, f["id"], job)
                return
            job.update(status="In Process", error="")
            log.info("▶ Translating a video")
            save(dr, f["id"], job)
            run_job(dr, gem, tts, models, job, folder)
            job["status"] = "Completed"
            log.info("✅ Translation ready")
            multiuser.report("done", key)
        except QuotaExhausted:
            job.update(status="Waiting", error="API quota used up; it will continue on the next run.")
            save(dr, f["id"], job)
            return
        except Exception as e:  # noqa: BLE001 - one broken job must not stop the others
            log.exception("❌ Translation failed (%s)", f["name"])
            if not job:          # could not even read it: leave the file as it is
                continue
            job.update(status="Failed", error=str(e)[:400])
            multiuser.report("release", key)
        save(dr, f["id"], job)
