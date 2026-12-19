"""Runs the frontend's translate jobs: Drive  Frame AI/Translate/tr-*.json  (status Waiting)."""
import json, logging, re, shutil, subprocess, time
from pathlib import Path

from google.genai import types
from googleapiclient.http import MediaInMemoryUpload
from config import VideoConfig
from gemini_client import QuotaExhausted
from tts import TTS_CACHE, cache_key

log = logging.getLogger("translate")
NAMES = dict(ur="Urdu", hi="Hindi", en="English", ar="Arabic", es="Spanish", fr="French", de="German",
             pt="Portuguese", id="Indonesian", bn="Bengali", ru="Russian")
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
    prompt = (f"Transcribe the speech in this audio and translate it into {NAMES[lang]}. Style: "
              f"{WORDING.get(vo.get('wording'), WORDING['everyday'])}.{short} Never translate these words: "
              f"{job.get('glossary') or 'none'}. User notes: {job.get('notes') or 'none'}. Return only a JSON list of "
              '{"start": seconds, "end": seconds, "original": "...", "text": "translation"}, one per sentence, in order.')
    raw = gem.json([types.Part.from_bytes(data=mp3.read_bytes(), mime_type="audio/mp3"), prompt], task="analyze")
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


def render(gem, tts, cfg, job, src, segs, lang, banner, work, final, size):
    pieces, cues, t = [], [], 0.0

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
            blocks = listen(gem, src, s, e, lang, job, work)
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
    return "".join(f"{i}\n{stamp(a)} --> {stamp(z)}\n{x}\n\n" for i, (a, z, x) in enumerate(cues, 1))


def meta_text(gem, job, lang):
    v, m, b = job["video"], job["metadata"], job["banner"]
    want = {k: val for k, on, val in (("title", m.get("title"), v.get("title")),
                                      ("description", m.get("description"), v.get("description")),
                                      ("thumbnailText", m.get("thumbnailText"), v.get("thumbText")),
                                      ("banner", b.get("enabled") and b.get("autoTranslate"), b.get("text"))) if on and val}
    if not want:
        return {}
    return gem.json(f"Translate the values of this JSON into {NAMES[lang]}. Keep the keys, links and these words: "
                    f"{job.get('glossary') or 'none'}. Return JSON only.\n{json.dumps(want, ensure_ascii=False)}", task="analyze")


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
    if (job.get("autodub") or {}).get("enabled"):      # multi-speaker dub: one voice per character, original timeline kept
        return run_autodub(dr, gem, tts, models, job, src, work, dest)
    for lang in job["languages"]:
        meta = meta_text(gem, job, lang)
        banner = (meta.get("banner") or job["banner"]["text"]) if job["banner"].get("enabled") else ""
        for n, (name, segs) in enumerate(plan(job, dur), 1):
            part = work / f"{lang}-{n}"
            part.mkdir()
            final = part / "final.mp4"
            srt = render(gem, tts, cfg, job, src, segs, lang, banner, part, final, (w, h))
            clean = re.sub(r'[\\/:*?"<>|]+', " ", name).strip()[:120]
            base = f"{clean} [{lang}]"
            job["outputs"].append(dict(name=base, link=dr.upload(final, base + ".mp4", dest)))
            if job["captions"].get("srt") and job["captions"]["mode"] != "off" and srt:
                (part / "c.srt").write_text(srt, encoding="utf-8")
                job["outputs"].append(dict(name=base + " .srt", link=dr.upload(part / "c.srt", base + ".srt", dest)))
        if meta:
            (work / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            job["outputs"].append(dict(name=f"Title and text [{lang}]", link=dr.upload(work / "meta.json", f"meta [{lang}].json", dest)))
    shutil.rmtree(work, ignore_errors=True)


def run_autodub(dr, gem, tts, models, job, src, work, dest):
    """job.autodub.enabled: see autodub.py. Uploads the dubbed video, .srt, master JSON and the review report."""
    import autodub
    opts = autodub.job_options(job)
    title = re.sub(r'[\\/:*?"<>|]+', " ", job["video"]["title"]).strip()[:120]
    notes = []
    for lang in job["languages"]:
        aw = work / f"autodub-{lang}"
        final = aw / "final.mp4"
        res = autodub.dub_video(gem, tts, src, aw / "work", final, lang, models=models, **opts)
        base = f"{title} [{lang}]"
        job["outputs"].append(dict(name=base, link=dr.upload(res["final"], base + ".mp4", dest)))
        if job.get("captions", {}).get("srt") and job["captions"].get("mode") != "off":
            job["outputs"].append(dict(name=base + " .srt", link=dr.upload(res["srt"], base + ".srt", dest)))
        job["outputs"].append(dict(name=f"Master JSON [{lang}]", link=dr.upload(res["master"], f"{title} master [{lang}].json", dest)))
        job["outputs"].append(dict(name=f"Review report [{lang}]", link=dr.upload(res["report"], f"{title} review [{lang}].json", dest)))
        s = res["summary"]
        notes.append(f"{lang}: {s['spoken']}/{s['segments']} lines, {s['characters']} characters, {s['needs_review']} to review"
                     + (f", {len(s['failed'])} FAILED" if s["failed"] else ""))
    job["autodubSummary"] = " | ".join(notes)[:400]     # extra field; the frontend may ignore it, `error` stays for real errors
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
            job.update(status="In Process", error="")
            save(dr, f["id"], job)
            run_job(dr, gem, tts, models, job, folder)
            job["status"] = "Completed"
        except QuotaExhausted:
            job.update(status="Waiting", error="API quota used up; it will continue on the next run.")
            save(dr, f["id"], job)
            return
        except Exception as e:  # noqa: BLE001 - one broken job must not stop the others
            log.exception("translate job %s failed", f["name"])
            if not job:          # could not even read it: leave the file as it is
                continue
            job.update(status="Failed", error=str(e)[:400])
        save(dr, f["id"], job)
