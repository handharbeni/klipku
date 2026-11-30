"""Antrian kerja + pipeline fetch -> transcribe -> detect -> render.

Satu worker thread: satu pekerjaan jalan pada satu waktu supaya laptop tetap ringan.
Progres dikirim sebagai event (dibaca UI lewat SSE).
"""
import json
import queue
import shutil
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

import db
import keys
from config import DATA, DEFAULT_OUTPUT, FFMPEG
from detect import detect
from fetch import download, safe_name
from proc import Cancelled, Job, probe
from render import clip_segments, render_clip
import styles
from tracking import analyze
from transcribe import transcribe_online

_q: "queue.Queue[tuple]" = queue.Queue()
_jobs: dict[str, Job] = {}
_events: dict[str, list] = {}
_cond = threading.Condition()


# ---------- event ----------

def emit(session_id, kind, **data):
    with _cond:
        lst = _events.setdefault(session_id, [])
        lst.append({"seq": len(lst), "kind": kind, "ts": time.time(), **data})
        if len(lst) > 2000:
            del lst[:500]
            for i, e in enumerate(lst):
                e["seq"] = i
        _cond.notify_all()


_last_prog = {}


def progress(session_id, stage, pct, detail=None, force=False):
    """Kirim progres maksimal 4x per detik per sesi (kecuali force)."""
    now_ = time.time()
    if not force and now_ - _last_prog.get(session_id, 0) < 0.25:
        return
    _last_prog[session_id] = now_
    emit(session_id, "progress", stage=stage, pct=round(max(0.0, min(100.0, pct)), 1), detail=detail)


def events_since(session_id, seq, timeout=15.0):
    with _cond:
        lst = _events.get(session_id, [])
        if len(lst) <= seq:
            _cond.wait(timeout)
            lst = _events.get(session_id, [])
        return lst[seq:]


def log_line(session_id, text):
    emit(session_id, "log", text=text)
    s = db.one("SELECT output_dir FROM sessions WHERE id=?", (session_id,))
    if s:
        try:
            p = work_dir(session_id, s["output_dir"])
            p.mkdir(parents=True, exist_ok=True)
            with open(p / "pipeline.log", "a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%H:%M:%S} {text}\n")
        except OSError:
            pass


# ---------- path ----------

def output_root() -> Path:
    d = db.get_settings().get("output_dir")
    return Path(d) if d else DEFAULT_OUTPUT


def work_dir(session_id, output_dir) -> Path:
    return Path(output_dir) / ".work" / session_id


def result_dir(session) -> Path:
    # tanggal lokal laptop (created_at disimpan UTC)
    created = datetime.fromisoformat(session["created_at"].replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d")
    return Path(session["output_dir"]) / f"{created} {safe_name(session['title'] or 'video', 50)} ({session['id'][:4]})"


# ---------- API dipanggil server ----------

def _ensure_output_dir(requested: str | None, st: dict) -> Path:
    """Pastikan folder hasil bisa ditulis; jika folder default diblokir (mis. Controlled Folder Access), fallback ke DATA/output."""
    custom = bool(requested or st.get("output_dir"))
    target = Path(requested or st.get("output_dir") or DEFAULT_OUTPUT)

    def _try_dir(p: Path):
        p.mkdir(parents=True, exist_ok=True)
        probe_f = p / ".klipku-write-test"
        probe_f.write_text("ok", encoding="utf-8")
        probe_f.unlink(missing_ok=True)

    try:
        _try_dir(target)
        return target
    except OSError as e:
        if not custom:
            fallback = DATA / "output"
            try:
                _try_dir(fallback)
                return fallback
            except OSError:
                pass
        raise ValueError(
            f"Folder hasil tidak bisa ditulis ({target}): {e}. Buka Pengaturan → Folder hasil → Ganti ke folder lain."
        ) from None


def create_session(params: dict) -> dict:
    st = db.get_settings()
    sid = db.new_id()
    out = _ensure_output_dir(params.get("output_dir"), st)
    sources = params.get("sources") or [{"url": params.get("url"), "file_path": params.get("file_path")}]
    first_source = sources[0]
    src_type = "url" if first_source.get("url") else "file"
    first_path = first_source.get("file_path")
    first_url = first_source.get("url")
    provider = params.get("provider") or st.get("provider") or "groq"
    model = params.get("model") or st.get("model") or "openai/gpt-oss-120b"
    tmode = params.get("transcribe_mode") or st.get("transcribe_mode") or "online"
    if tmode not in ("offline", "online"):
        tmode = "online"
    clip_count = max(1, min(10, int(params.get("clip_count") or st.get("clip_count") or 5)))
    clip_dur = params.get("clip_duration") or st.get("clip_duration") or "30-60"
    if clip_dur not in ("30", "60", "90", "30-60", "60-90"):
        clip_dur = "30-60"
    db.exec_(
        "INSERT INTO sessions(id, source_type, source_url, source_path, title, provider, model, transcribe_mode, "
        "clip_count, clip_duration, stage, output_dir, language, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            sid, src_type, first_url, first_path,
            Path(first_path).stem if first_path else None,
            provider, model, tmode, clip_count, clip_dur, "queued", str(out),
            params.get("language"), db.now(), db.now(),
        ),
    )
    opts = {
        "format": params.get("format") or "face916",
        "resolution": params.get("resolution") or st.get("resolution") or "1080p",
        "subtitle_on": 1 if params.get("subtitle_on", True) else 0,
        "gaming_split": float(params.get("gaming_split") or 0.40),
        "caption_style_id": params.get("caption_style_id") or st.get("caption_style_id") or styles.DEFAULT_ID,
        "title_overlay": 1 if params.get("title_overlay") else 0,
        "hook_clip_on": 1 if params.get("hook_clip_on") else 0,
        "prompt": (params.get("prompt") or "").strip()[:300],
        "include_brief": (params.get("include_brief") or "").strip()[:10000],
        "exclude_brief": (params.get("exclude_brief") or "").strip()[:10000],
        "promo_text": (params.get("promo_text") or "").strip()[:1000],
        "compile_mode": 1 if params.get("compile_mode") else 0,
        "sources": sources,
    }
    db.update("sessions", sid, {"opts": json.dumps(opts)})
    _jobs[sid] = Job()
    _q.put(("pipeline", sid, opts))
    emit(sid, "stage", stage="queued")
    return db.one("SELECT * FROM sessions WHERE id=?", (sid,))


def retry(session_id):
    """Ulangi pipeline sesi yang gagal/dibatalkan dengan pilihan yang sama."""
    s = db.one("SELECT * FROM sessions WHERE id=?", (session_id,))
    opts = json.loads(s.get("opts") or "{}")
    st = db.get_settings()
    opts = {"format": "face916", "resolution": st["resolution"], "subtitle_on": 1, "gaming_split": 0.40,
            "caption_style_id": st.get("caption_style_id") or styles.DEFAULT_ID, "title_overlay": 0,
            "hook_clip_on": 0, "prompt": "", "compile_mode": 0, **opts}
    # pakai pengaturan terbaru: biasanya user baru memperbaiki key/mode/provider sebelum Coba lagi
    db.update("sessions", session_id, {"stage": "queued", "error": None, "transcribe_mode": st["transcribe_mode"],
                                       "provider": st["provider"], "model": st["model"]})
    _jobs[session_id] = Job()
    _q.put(("pipeline", session_id, opts))
    emit(session_id, "stage", stage="queued")


def render_again(session_id, clip_ids=None):
    _jobs[session_id] = Job()
    _q.put(("render", session_id, {"clip_ids": clip_ids}))


def cancel(session_id):
    job = _jobs.get(session_id)
    if job:
        job.cancel()


def start_worker():
    threading.Thread(target=_worker, name="klipku-worker", daemon=True).start()


# ---------- worker ----------

def _worker():
    while True:
        kind, sid, opts = _q.get()
        job = _jobs.get(sid) or Job()
        try:
            if kind == "pipeline":
                _run_pipeline(sid, opts, job)
            else:
                _run_render(sid, opts.get("clip_ids"), job)
        except Cancelled:
            db.update("sessions", sid, {"stage": "cancelled", "error": None})
            db.exec_("UPDATE clips SET status='cancelled' WHERE session_id=? AND status IN ('pending','rendering')", (sid,))
            emit(sid, "stage", stage="cancelled")
            log_line(sid, "Dibatalkan.")
        except Exception as e:  # noqa: BLE001
            msg = str(e) or e.__class__.__name__
            db.update("sessions", sid, {"stage": "error", "error": msg})
            emit(sid, "stage", stage="error", error=msg)
            log_line(sid, "ERROR " + msg + "\n" + traceback.format_exc()[-1500:])
        finally:
            _q.task_done()


def _stage(sid, stage):
    db.update("sessions", sid, {"stage": stage})
    emit(sid, "stage", stage=stage)
    log_line(sid, f"== {stage}")


def _run_pipeline(sid, opts, job: Job):
    s = db.one("SELECT * FROM sessions WHERE id=?", (sid,))
    work = work_dir(sid, s["output_dir"])
    work.mkdir(parents=True, exist_ok=True)
    def ev(kind, **d):
        if kind == "progress":
            progress(sid, d["stage"], d.get("pct", 0), d.get("detail") or STAGE_DETAIL.get(d["stage"]))
        else:
            emit(sid, kind, **d)

    sources = opts.get("sources") or []
    if len(sources) > 1:
        _run_multi_source_pipeline(sid, s, work, sources, opts, job, ev)
        return

    # 1. fetch
    _stage(sid, "fetch")
    heatmap = []
    if s["source_type"] == "url":
        got = download(s["source_url"], work, opts["resolution"], job, ev, language=s.get("language"))
        src, title, heatmap = got["path"], got["title"], got.get("heatmap") or []
    else:
        src, title = Path(s["source_path"]), s["title"]
        if not src.exists():
            raise RuntimeError(f"File tidak ditemukan: {src}")
    info = probe(src)
    db.update("sessions", sid, {
        "source_path": str(src), "title": title, "duration_s": info["duration"],
        "width": info["width"], "height": info["height"], "fps": info["fps"],
        "heatmap": json.dumps(heatmap),
    })
    log_line(sid, f"Video: {title} | {info['width']}x{info['height']} | {info['duration']:.0f} detik"
                  + (f" | Heatmap YouTube: {len(heatmap)} segmen" if heatmap else ""))

    # 2. transcribe
    _stage(sid, "transcribe")
    if s["transcribe_mode"] == "offline":
        from whisper_local import transcribe_offline
        tr = transcribe_offline(src, info["duration"], db.get_settings().get("whisper_model") or "small",
                                s["language"], job, ev)
    else:
        tr = transcribe_online(src, info["duration"], work, keys.get("groq"), s["language"], job, ev)
    db.exec_("INSERT OR REPLACE INTO transcripts(session_id, engine, words, segments, created_at) VALUES(?,?,?,?,?)",
             (sid, tr["engine"], json.dumps(tr["words"]), json.dumps(tr["segments"]), db.now()))
    if tr.get("language") and not s["language"]:
        db.update("sessions", sid, {"language": tr["language"]})
    log_line(sid, f"Transkrip: {len(tr['words'])} kata")

    # 3. detect
    _stage(sid, "detect")
    prompt = (opts.get("prompt") or "").strip()
    include_brief = (opts.get("include_brief") or "").strip()
    exclude_brief = (opts.get("exclude_brief") or "").strip()
    compile_mode = bool(opts.get("compile_mode"))
    if prompt or compile_mode:
        log_line(sid, ("Mode kompilasi (1 klip)" if compile_mode else "Fokus momen")
                      + (f": {prompt}" if prompt else ""))
    found = detect(tr, info["duration"], s["clip_count"], s["clip_duration"],
                   s["provider"], s["model"], keys.get(s["provider"]), job, ev,
                   heatmap=heatmap, prompt=prompt, compile_mode=compile_mode,
                   include_brief=include_brief, exclude_brief=exclude_brief)
    db.exec_("DELETE FROM clips WHERE session_id=?", (sid,))
    for rank, c in enumerate(found, 1):
        db.exec_(
            "INSERT INTO clips(id, session_id, rank, start_s, end_s, score_total, score_hook, score_flow, score_value, "
            "heat_score, reason, hook_title, format, subtitle_on, gaming_split, resolution, status, caption_style_id, "
            "title_overlay, hook_clip_on, peak_s, segments, promo_text, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (db.new_id(), sid, rank, c["start_s"], c["end_s"], c["score_total"], c["score_hook"], c["score_flow"],
             c["score_value"], c.get("heat_score", 0), c["reason"], c["hook_title"], opts["format"],
             opts["subtitle_on"], opts["gaming_split"], opts["resolution"], "pending", opts["caption_style_id"],
             opts["title_overlay"], opts.get("hook_clip_on", 0), c.get("peak_s"),
             json.dumps(c.get("segments") or [], ensure_ascii=False), opts.get("promo_text", ""),
             db.now(), db.now()),
        )
    log_line(sid, f"Momen ditemukan: {len(found)}")
    emit(sid, "clips")

    # 4. render
    _run_render(sid, None, job)


def _run_multi_source_pipeline(sid, session, work, sources, opts, job, emit_event):
    """Analisis per sumber, lalu rangkai momen terbaik pada satu timeline video."""
    prepared = []
    _stage(sid, "fetch")
    for i, source in enumerate(sources):
        job.check()
        source_work = work / f"source_{i + 1:02d}"
        source_work.mkdir(parents=True, exist_ok=True)
        if source.get("url"):
            got = download(source["url"], source_work, opts["resolution"], job,
                           _source_progress(emit_event, i, len(sources)), language=session.get("language"),
                           cookies_path=work.parent.parent / "cookies.txt")
            src, title, heatmap = got["path"], got["title"], got.get("heatmap") or []
        else:
            src = Path(source["file_path"])
            title, heatmap = src.stem, []
            if not src.is_file():
                raise RuntimeError(f"File tidak ditemukan: {src}")
        info = probe(src)
        prepared.append({"path": src, "title": title, "heatmap": heatmap, "info": info, "work": source_work})
        log_line(sid, f"Sumber {i + 1}/{len(sources)}: {title} | {info['duration']:.0f} detik")

    _stage(sid, "transcribe")
    offset = 0.0
    words, transcript_segments, engines = [], [], []
    for i, source in enumerate(prepared):
        job.check()
        info = source["info"]
        if session["transcribe_mode"] == "offline":
            from whisper_local import transcribe_offline
            tr = transcribe_offline(source["path"], info["duration"],
                                   db.get_settings().get("whisper_model") or "small",
                                   session["language"], job, _source_progress(emit_event, i, len(prepared)))
        else:
            tr = transcribe_online(source["path"], info["duration"], source["work"],
                                  keys.get("groq"), session["language"], job,
                                  _source_progress(emit_event, i, len(prepared)))
        engines.append(tr["engine"])
        words.extend({**w, "s": round(float(w["s"]) + offset, 3), "e": round(float(w["e"]) + offset, 3)}
                     for w in tr["words"])
        transcript_segments.extend(
            {**seg, "s": round(float(seg["s"]) + offset, 3), "e": round(float(seg["e"]) + offset, 3)}
            for seg in tr["segments"]
        )
        if tr.get("language") and not session["language"]:
            db.update("sessions", sid, {"language": tr["language"]})
        source["offset"] = offset
        offset += info["duration"]
    db.exec_("INSERT OR REPLACE INTO transcripts(session_id, engine, words, segments, created_at) VALUES(?,?,?,?,?)",
             (sid, ", ".join(dict.fromkeys(engines)), json.dumps(words, ensure_ascii=False),
              json.dumps(transcript_segments, ensure_ascii=False), db.now()))
    log_line(sid, f"Transkrip gabungan: {len(words)} kata dari {len(prepared)} video")

    _stage(sid, "detect")
    found = []
    for i, source in enumerate(prepared):
        job.check()
        try:
            detected = detect(
                transcribe_source_words(words, source["offset"], source["info"]["duration"]),
                source["info"]["duration"], 1, session["clip_duration"], session["provider"], session["model"],
                keys.get(session["provider"]), job, _source_progress(emit_event, i, len(prepared), 80),
                heatmap=source["heatmap"], prompt=opts.get("prompt"),
                include_brief=opts.get("include_brief"), exclude_brief=opts.get("exclude_brief"),
            )
        except RuntimeError as exc:
            if str(exc).startswith("AI tidak menemukan momen yang cocok"):
                log_line(sid, f"Sumber {i + 1} dilewati: tidak ada momen yang sesuai brief.")
                continue
            raise
        found.append((source, detected[0]))
    if not found:
        raise RuntimeError("AI tidak menemukan momen yang sesuai brief di semua video sumber.")

    merged_path = work / "sources_compiled.mp4"
    _concat_video_sources(prepared, merged_path, job,
                          lambda frac: progress(sid, "detect", 80 + frac * 20, "Menggabungkan sumber video"))
    merged_info = probe(merged_path)
    segments, peaks = [], []
    for source, clip in found:
        base = source["offset"]
        if clip.get("segments"):
            for seg in clip["segments"]:
                segments.append({"s": round(base + seg["s"], 3), "e": round(base + seg["e"], 3),
                                 "note": seg.get("note") or clip["hook_title"]})
        else:
            segments.append({"s": round(base + clip["start_s"], 3), "e": round(base + clip["end_s"], 3),
                             "note": clip["hook_title"]})
        peaks.append(base + (clip.get("peak_s") or clip["start_s"]))

    avg = round(sum(c["score_total"] for _, c in found) / len(found))
    combined = [{
        "start_s": segments[0]["s"],
        "end_s": segments[-1]["e"],
        "score_total": avg,
        "score_hook": round(sum(c["score_hook"] for _, c in found) / len(found)),
        "score_flow": round(sum(c["score_flow"] for _, c in found) / len(found)),
        "score_value": round(sum(c["score_value"] for _, c in found) / len(found)),
        "heat_score": max(c.get("heat_score", 0) for _, c in found),
        "reason": f"Kompilasi momen terbaik dari {len(found)} video berdasarkan brief",
        "hook_title": f"Kompilasi {len(found)} video",
        "peak_s": peaks[0],
        "segments": segments,
    }]
    db.update("sessions", sid, {
        "source_type": "file", "source_url": None, "source_path": str(merged_path),
        "title": f"Kompilasi {len(found)} video", "duration_s": merged_info["duration"],
        "width": merged_info["width"], "height": merged_info["height"], "fps": merged_info["fps"],
        "heatmap": "[]",
    })
    db.exec_("DELETE FROM clips WHERE session_id=?", (sid,))
    c = combined[0]
    db.exec_(
        "INSERT INTO clips(id, session_id, rank, start_s, end_s, score_total, score_hook, score_flow, score_value, "
        "heat_score, reason, hook_title, format, subtitle_on, gaming_split, resolution, status, caption_style_id, "
        "title_overlay, hook_clip_on, peak_s, segments, promo_text, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (db.new_id(), sid, 1, c["start_s"], c["end_s"], c["score_total"], c["score_hook"], c["score_flow"],
         c["score_value"], c["heat_score"], c["reason"], c["hook_title"], opts["format"], opts["subtitle_on"],
         opts["gaming_split"], opts["resolution"], "pending", opts["caption_style_id"], opts["title_overlay"],
         opts.get("hook_clip_on", 0), c["peak_s"], json.dumps(c["segments"], ensure_ascii=False),
         opts.get("promo_text", ""), db.now(), db.now()),
    )
    log_line(sid, f"Momen terbaik dari {len(found)} sumber dirangkai menjadi 1 klip.")
    emit_event("clips")
    _run_render(sid, None, job)


def _source_progress(emit_event, index, count, scale=100):
    def emit(kind, **data):
        if kind == "progress":
            data["pct"] = (index * scale + float(data.get("pct", 0)) * scale / 100) / count
            data["detail"] = f"Video {index + 1}/{count}" + (
                f" · {data['detail']}" if data.get("detail") else "")
        emit_event(kind, **data)
    return emit


def transcribe_source_words(combined_words, offset, duration):
    end = offset + duration
    return {"words": [{**w, "s": round(w["s"] - offset, 3), "e": round(w["e"] - offset, 3)}
                      for w in combined_words if offset <= w["s"] < end]}


def _concat_video_sources(sources, output, job, on_progress=None):
    """Normalisasi rasio dan audio setiap sumber agar aman digabung dengan FFmpeg concat."""
    first = sources[0]["info"]
    ratio = first["width"] / first["height"]
    if ratio >= 1:
        width = min(1920, max(2, first["width"] // 2 * 2))
        height = max(2, round(width / ratio / 2) * 2)
    else:
        height = min(1920, max(2, first["height"] // 2 * 2))
        width = max(2, round(height * ratio / 2) * 2)
    args, filters, labels = [], [], []
    for i, source in enumerate(sources):
        args.extend(["-i", str(source["path"])])
        filters.append(
            f"[{i}:v:0]scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,setpts=PTS-STARTPTS,format=yuv420p[v{i}]"
        )
        filters.append(
            f"[{i}:a:0]aresample=48000:async=1:first_pts=0,"
            f"aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS[a{i}]"
        )
        labels.extend((f"[v{i}]", f"[a{i}]"))
    filters.append("".join(labels) + f"concat=n={len(sources)}:v=1:a=1[outv][outa]")
    total_dur = sum(x["info"]["duration"] for x in sources)
    job.run([
        FFMPEG, "-hide_banner", "-nostats", "-progress", "pipe:1", "-y", *args,
        "-filter_complex", ";".join(filters), "-map", "[outv]", "-map", "[outa]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(output),
    ], on_progress=on_progress, total_s=total_dur)


def _run_render(sid, clip_ids, job: Job):
    s = db.one("SELECT * FROM sessions WHERE id=?", (sid,))
    tr = db.one("SELECT words FROM transcripts WHERE session_id=?", (sid,))
    if not tr:
        raise RuntimeError("Transkrip sesi ini tidak ada")
    words = json.loads(tr["words"])
    clips = db.all_("SELECT * FROM clips WHERE session_id=? ORDER BY rank", (sid,))
    if clip_ids:
        clips = [c for c in clips if c["id"] in clip_ids]
    _stage(sid, "render")
    src = Path(s["source_path"])
    if not src.exists():
        raise RuntimeError(f"Video sumber sudah tidak ada: {src}")
    work = work_dir(sid, s["output_dir"])
    work.mkdir(parents=True, exist_ok=True)
    res = result_dir(s)
    res.mkdir(parents=True, exist_ok=True)
    failed = 0
    for i, c in enumerate(clips):
        job.check()
        db.update("clips", c["id"], {"status": "rendering", "error": None})
        emit(sid, "clip", id=c["id"], status="rendering")
        n = len(clips)
        label = f"Klip {i + 1} dari {n}"
        manual_gaming = c["format"] == "gaming916" and json.loads(c.get("gaming_crop") or "{}").get("mode") == "manual"
        use_track = bool(c["face_tracking"]) and c["format"] in TRACKED and not manual_gaming
        needs_track = use_track and not db.one("SELECT 1 FROM crop_tracks WHERE clip_id=?", (c["id"],))
        split = 0.35 if needs_track else 0.0

        def track_prog(frac, i=i, n=n, label=label, split=split):
            progress(sid, "render", (i + frac * split) * 100 / n, f"{label} · mencari wajah")

        def enc_prog(frac, i=i, n=n, label=label, split=split):
            progress(sid, "render", (i + split + frac * (1 - split)) * 100 / n, f"{label} · render")

        progress(sid, "render", i * 100 / n, f"{label} · {'mencari wajah' if needs_track else 'render'}", force=True)
        out = res / f"{c['rank']:02d} - {safe_name(c['hook_title'], 60)}.mp4"
        old = c.get("output_path")
        try:
            t0 = time.time()
            analysis = None
            if use_track:
                analysis = _analysis(sid, s, c, src, job, track_prog)
                db.update("clips", c["id"], {"status": "rendering"})
                emit(sid, "clip", id=c["id"], status="rendering")
            thumb = render_clip(src, s["width"], s["height"], c, words, out, work, job,
                                style=styles.get(c["caption_style_id"]), analysis=analysis,
                                watermark=watermark_settings(), on_progress=enc_prog,
                                source_dur=s.get("duration_s"))
            if old and old != str(out) and Path(old).exists():
                Path(old).unlink(missing_ok=True)
            db.update("clips", c["id"], {"status": "done", "output_path": str(out), "thumb_path": str(thumb)})
            emit(sid, "clip", id=c["id"], status="done")
            log_line(sid, f"Klip {c['rank']} selesai ({time.time() - t0:.0f} dtk): {out.name}")
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001  satu klip gagal tidak membatalkan yang lain
            failed += 1
            db.update("clips", c["id"], {"status": "failed", "error": str(e)[-500:]})
            emit(sid, "clip", id=c["id"], status="failed", error=str(e)[-300:])
            log_line(sid, f"Klip {c['rank']} gagal: {e}")
    progress(sid, "render", 100, f"{len(clips)} klip selesai", force=True)
    db.update("sessions", sid, {"stage": "done", "error": f"{failed} klip gagal" if failed else None})
    emit(sid, "stage", stage="done", failed=failed)
    log_line(sid, "Selesai.")


TRACKED = {"face916", "square", "gaming916"}
STAGE_DETAIL = {"fetch": "Mengunduh video", "transcribe": "Mengubah suara jadi teks", "detect": "AI membaca transkrip"}
WATERMARK_IMG = DATA / "watermark.png"


def watermark_settings():
    wm = dict(db.get_settings().get("watermark") or {})
    wm["image"] = str(WATERMARK_IMG)
    return wm


def _analysis(sid, s, c, src, job, on_progress=None):
    """Ambil analisis wajah dari cache, atau hitung (status klip: tracking)."""
    row = db.one("SELECT path FROM crop_tracks WHERE clip_id=?", (c["id"],))
    if row:
        return json.loads(row["path"])
    db.update("clips", c["id"], {"status": "tracking"})
    emit(sid, "clip", id=c["id"], status="tracking")
    t0 = time.time()
    segs = clip_segments(c, s.get("duration_s"))
    try:
        if len(segs) == 1:
            ss, se = segs[0]
            a = analyze(src, ss, se - ss, s["width"], s["height"], job, s["fps"] or 30.0, on_progress)
        else:
            # Hook 5 detik di depan + segmen cerita utama: analisis keduanya lalu gabungkan timeline shot
            tot = sum(max(0.1, se - ss) for ss, se in segs)
            shots, samples, fc = [], 0, None
            offset = 0.0
            for ss, se in segs:
                d = max(0.1, se - ss)
                sub_cb = (lambda frac, off=offset, d=d: on_progress((off + frac * d) / tot)) if on_progress else None
                part = analyze(src, ss, d, s["width"], s["height"], job, s["fps"] or 30.0, sub_cb)
                for sh in part["shots"]:
                    shots.append({**sh, "s": round(sh["s"] + offset, 4), "e": round(sh["e"] + offset, 4)})
                samples += part.get("samples", 0)
                if part.get("facecam"):
                    fc = part["facecam"]
                offset += d
            a = {"shots": shots, "facecam": fc, "samples": samples}
    except Cancelled:
        raise
    except Exception as e:  # noqa: BLE001  tracking gagal: render tetap jalan dengan crop tengah
        log_line(sid, f"Klip {c['rank']}: deteksi wajah gagal ({e}), pakai crop tengah.")
        return None
    db.exec_("INSERT OR REPLACE INTO crop_tracks(clip_id, mode, path, shots, created_at) VALUES(?,?,?,?,?)",
             (c["id"], "auto", json.dumps(a), json.dumps([sh["s"] for sh in a["shots"]]), db.now()))
    n2 = sum(1 for sh in a["shots"] if len(sh["tracks"]) >= 2)
    log_line(sid, f"Klip {c['rank']}: {len(a['shots'])} shot, {n2} shot 2 orang, "
                  f"facecam {'ketemu' if a.get('facecam') else 'tidak ketemu'} ({time.time() - t0:.0f} dtk)")
    return a


def cleanup_work(session_id):
    s = db.one("SELECT output_dir FROM sessions WHERE id=?", (session_id,))
    if s:
        shutil.rmtree(work_dir(session_id, s["output_dir"]), ignore_errors=True)
