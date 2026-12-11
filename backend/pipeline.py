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
from config import COOKIES_FILE, DATA, DEFAULT_OUTPUT, FFMPEG, FFMPEG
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
_jobs_lock = threading.Lock()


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
    video_format = params.get("format") or "face916"
    if params.get("object_tracking") and video_format not in {"face916", "square"}:
        raise ValueError("Smart product/object tracking tersedia untuk format Face 9:16 dan Square")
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
    requested_count = params.get("clip_count")
    clip_mode = params.get("clip_mode") or (
        "all" if requested_count == 0 else "viral" if requested_count == "-" else "count"
    )
    if clip_mode not in ("count", "all", "viral"):
        raise ValueError("Mode jumlah klip tidak dikenal")
    clip_count = (
        max(1, min(10, int(requested_count if requested_count is not None else st.get("clip_count") or 5)))
        if clip_mode == "count" else 1
    )
    clip_dur = params.get("clip_duration") or st.get("clip_duration") or "30-60"
    if clip_dur not in ("30", "60", "90", "30-60", "60-90"):
        clip_dur = "30-60"
    db.exec_(
        "INSERT INTO sessions(id, niche_id, source_type, source_url, source_path, title, provider, model, transcribe_mode, "
        "clip_count, clip_duration, stage, output_dir, language, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            sid, params["niche_id"], src_type, first_url, first_path,
            Path(first_path).stem if first_path else None,
            provider, model, tmode, clip_count, clip_dur, "queued", str(out),
            params.get("language"), db.now(), db.now(),
        ),
    )
    sub_lang = (params.get("subtitle_lang") or "").strip().lower()
    if sub_lang not in ("", "id", "en", "ms", "ja", "ko"):
        sub_lang = ""
    raw_urls = [str(u).strip() for u in (params.get("urls") or []) if str(u).strip()]
    opts = {
        "format": video_format,
        "resolution": params.get("resolution") or st.get("resolution") or "1080p",
        "subtitle_on": 1 if params.get("subtitle_on", True) else 0,
        "subtitle_lang": sub_lang,
        "gaming_split": float(params.get("gaming_split") or 0.40),
        "caption_style_id": params.get("caption_style_id") or st.get("caption_style_id") or styles.DEFAULT_ID,
        "title_overlay": 1 if params.get("title_overlay") else 0,
        "hook_clip_on": 1 if params.get("hook_clip_on") else 0,
        "prompt": (params.get("prompt") or "").strip()[:300],
        "include_brief": (params.get("include_brief") or "").strip()[:10000],
        "exclude_brief": (params.get("exclude_brief") or "").strip()[:10000],
        "podcast_mode": bool(params.get("podcast_mode")),
        "podcast_focus": params.get("podcast_focus") if params.get("podcast_focus") in ("host", "everyone") else "host",
        "promo_text": (params.get("promo_text") or "").strip()[:1000],
        "compile_mode": 1 if (params.get("compile_mode") or len(raw_urls) > 1) else 0,
        "clip_mode": clip_mode,
        "face_tracking": 1 if params.get("face_tracking", True) and not params.get("object_tracking") else 0,
        "object_tracking": 1 if params.get("object_tracking") else 0,
        "sources": sources,
        "urls": raw_urls if len(raw_urls) > 1 else [],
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
    opts = {"format": "face916", "resolution": st["resolution"], "subtitle_on": 1, "subtitle_lang": "",
            "gaming_split": 0.40,
            "caption_style_id": st.get("caption_style_id") or styles.DEFAULT_ID, "title_overlay": 0,
            "hook_clip_on": 0, "face_tracking": 1, "object_tracking": 0, "prompt": "", "compile_mode": 0,
            "urls": [], **opts}
    # pakai pengaturan terbaru: biasanya user baru memperbaiki key/mode/provider sebelum Coba lagi
    with _jobs_lock:
        if session_id in _jobs:
            raise SessionBusy("Sesi ini masih dalam proses, tunggu hingga selesai.")
        db.update("sessions", session_id, {"stage": "queued", "error": None,
                                           "transcribe_mode": st["transcribe_mode"],
                                           "provider": st["provider"], "model": st["model"]})
        _jobs[session_id] = Job()
        emit(session_id, "stage", stage="queued")
        _q.put(("pipeline", session_id, opts))


class SessionBusy(RuntimeError):
    pass


def render_again(session_id, clip_ids=None):
    with _jobs_lock:
        if session_id in _jobs:
            raise SessionBusy("Sesi ini masih dalam proses, tunggu hingga selesai.")
        conn = db.conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            active_youtube = conn.execute(
                "SELECT p.id FROM scheduled_posts p JOIN clips c ON c.id=p.clip_id "
                "WHERE c.session_id=? AND p.status='scheduled' AND ("
                "(p.platform='youtube' AND (p.youtube_status='uploading' OR p.youtube_session_url IS NOT NULL "
                "OR (p.youtube_video_id IS NOT NULL AND p.youtube_status!='published'))) OR "
                "(p.platform='tiktok' AND (p.tiktok_status IN ('uploading','processing','inbox') "
                "OR p.tiktok_upload_url IS NOT NULL "
                "OR (p.tiktok_publish_id IS NOT NULL "
                "AND p.tiktok_status NOT IN ('published','failed'))))) LIMIT 1",
                (session_id,),
            ).fetchone()
            if active_youtube:
                raise SessionBusy("Tidak dapat render ulang selama video menunggu di YouTube atau TikTok.")
            db.update("sessions", session_id, {"stage": "queued", "error": None}, transaction=conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        _jobs[session_id] = Job()
        _q.put(("render", session_id, {"clip_ids": clip_ids}))


def cancel(session_id):
    job = _jobs.get(session_id)
    if job:
        job.cancel()


def queue_variant(vid, attempt):
    _q.put(("variant", vid, {"attempt": attempt}))


def start_worker():
    threading.Thread(target=_worker, name="klipku-worker", daemon=True).start()


# ---------- worker ----------

def _worker():
    while True:
        kind, sid, opts = _q.get()
        if kind == "variant":
            import variants
            try:
                variants.run(sid, opts["attempt"])
            except Exception:
                traceback.print_exc()
            finally:
                _q.task_done()
            continue
        job = _jobs.get(sid) or Job()
        try:
            if kind == "pipeline":
                _run_pipeline(sid, opts, job)
            else:
                _run_render(sid, opts.get("clip_ids"), job)
        except Cancelled:
            db.update("sessions", sid, {"stage": "cancelled", "error": None})
            db.exec_("UPDATE clips SET status='cancelled' WHERE session_id=? AND status IN ('pending','tracking','rendering')", (sid,))
            emit(sid, "stage", stage="cancelled")
            log_line(sid, "Dibatalkan.")
        except Exception as e:  # noqa: BLE001
            msg = str(e) or e.__class__.__name__
            db.update("sessions", sid, {"stage": "error", "error": msg})
            emit(sid, "stage", stage="error", error=msg)
            log_line(sid, "ERROR " + msg + "\n" + traceback.format_exc()[-1500:])
        finally:
            with _jobs_lock:
                if _jobs.get(sid) is job:
                    _jobs.pop(sid)
            _q.task_done()


def _stage(sid, stage):
    db.update("sessions", sid, {"stage": stage})
    emit(sid, "stage", stage=stage)
    log_line(sid, f"== {stage}")


def _maybe_translate_clips(sid, s, opts, words, total_dur, job: Job):
    sub_lang = (opts.get("subtitle_lang") or "").strip().lower()
    if not (sub_lang and opts.get("subtitle_on")):
        return
    from translate import TARGET_LANGUAGES, translate_clip_words
    if sub_lang not in TARGET_LANGUAGES:
        return
    clip_rows = db.all_("SELECT * FROM clips WHERE session_id=? ORDER BY rank", (sid,))
    log_line(sid, f"Menerjemahkan subtitle ke {TARGET_LANGUAGES[sub_lang]} ({len(clip_rows)} klip)")
    for ci, crow in enumerate(clip_rows):
        job.check()
        progress(sid, "detect", round(90 + (ci / max(1, len(clip_rows))) * 10, 1),
                 f"Menerjemahkan subtitle klip {ci + 1} dari {len(clip_rows)}", force=True)
        try:
            segs = clip_segments(crow, total_dur)
            res_tr = translate_clip_words(
                words, segs, sub_lang,
                s["provider"], s["model"], keys.get(s["provider"]), job,
                hook_title=crow["hook_title"],
            )
            upd = {}
            if res_tr["overrides"]:
                upd["caption_overrides"] = json.dumps(res_tr["overrides"], ensure_ascii=False)
            if res_tr.get("hook_title"):
                upd["hook_title"] = res_tr["hook_title"]
            if upd:
                db.update("clips", crow["id"], upd)
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001
            log_line(sid, f"Klip {crow['rank']}: terjemahan subtitle dilewati ({e}), pakai teks asli.")


def _run_multilink_pipeline(sid, s, opts, work: Path, job: Job, ev):
    """Unduh, transkrip, cari momen terbaik dari beberapa link, lalu gabungkan jadi 1 video sumber & klip kompilasi."""
    urls = [str(u).strip() for u in (opts.get("urls") or []) if str(u).strip()]
    n = len(urls)
    st_cur = db.get_settings()
    ck_mode = st_cur.get("cookies_mode") or "off"
    ck_browser = st_cur.get("cookies_browser") or "firefox"
    log_line(sid, f"Mode Multi-Link: {n} video sumber akan digabung menjadi 1 klip kompilasi")

    # 1. fetch semua sumber
    _stage(sid, "fetch")
    sources = []
    for i, url in enumerate(urls):
        job.check()
        sub_work = work / f"src_{i:02d}"
        sub_work.mkdir(parents=True, exist_ok=True)
        def sub_ev(kind, i=i, n=n, **d):
            if kind == "progress":
                pct = ((i + (d.get("pct", 0) / 100.0)) / n) * 100.0
                progress(sid, "fetch", pct, f"Mengunduh video {i + 1} dari {n}")
            else:
                emit(sid, kind, **d)
        progress(sid, "fetch", round(i * 100 / n, 1), f"Mengunduh video {i + 1} dari {n}", force=True)
        got = download(
            url, sub_work, opts["resolution"], job, sub_ev,
            language=s.get("language"),
            cookies_mode=ck_mode, cookies_browser=ck_browser, cookies_file=COOKIES_FILE,
        )
        inf = probe(got["path"])
        sources.append({
            "url": url, "path": got["path"], "title": got["title"],
            "heatmap": got.get("heatmap") or [], "info": inf, "work": sub_work,
        })
        log_line(sid, f"Sumber {i + 1}/{n}: {got['title']} ({inf['duration']:.0f} dtk)")

    # 2. transcribe semua sumber
    _stage(sid, "transcribe")
    for i, item in enumerate(sources):
        job.check()
        def sub_ev_tr(kind, i=i, n=n, **d):
            if kind == "progress":
                pct = ((i + (d.get("pct", 0) / 100.0)) / n) * 100.0
                progress(sid, "transcribe", pct, f"Transkrip video {i + 1} dari {n}")
            else:
                emit(sid, kind, **d)
        progress(sid, "transcribe", round(i * 100 / n, 1), f"Transkrip video {i + 1} dari {n}", force=True)
        if s["transcribe_mode"] == "offline":
            from whisper_local import transcribe_offline
            tr = transcribe_offline(
                item["path"], item["info"]["duration"],
                st_cur.get("whisper_model") or "small", s["language"], job, sub_ev_tr,
            )
        else:
            tr = transcribe_online(
                item["path"], item["info"]["duration"], item["work"],
                keys.get("groq"), s["language"], job, sub_ev_tr,
            )
        item["tr"] = tr
        log_line(sid, f"Transkrip sumber {i + 1}/{n}: {len(tr['words'])} kata")

    # 3. detect momen terbaik dari masing-masing sumber
    _stage(sid, "detect")
    prompt = (opts.get("prompt") or "").strip()
    target_total = {"30": 35.0, "60": 65.0, "90": 90.0, "30-60": 55.0, "60-90": 85.0}.get(s["clip_duration"], 60.0)
    per_src_cap = max(8.0, min(35.0, (target_total / max(1, n)) * 1.15))
    per_src_dur = "30" if per_src_cap <= 35.0 else "30-60"
    picks = []
    for i, item in enumerate(sources):
        job.check()
        progress(sid, "detect", round(i * 75 / n, 1), f"AI mencari momen video {i + 1} dari {n}", force=True)
        try:
            found = detect(
                item["tr"], item["info"]["duration"], 1, per_src_dur,
                s["provider"], s["model"], keys.get(s["provider"]), job, ev,
                heatmap=item["heatmap"], prompt=prompt, compile_mode=False,
            )
            chosen = found[0]
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001
            log_line(sid, f"Sumber {i + 1}/{n}: deteksi AI dilewati ({e}), pakai potongan awal.")
            dur_s = float(item["info"]["duration"] or 15.0)
            chosen = {
                "start_s": 0.0, "end_s": min(dur_s, per_src_cap),
                "score_total": 75, "score_hook": 75, "score_flow": 75, "score_value": 75,
                "heat_score": 0, "hook_title": item["title"][:80], "reason": "",
            }
        ss = max(0.0, float(chosen["start_s"]))
        ee = min(float(item["info"]["duration"] or chosen["end_s"]), float(chosen["end_s"]))
        if ee - ss > per_src_cap:
            ee = ss + per_src_cap
        if ee - ss < 1.5:
            ee = min(float(item["info"]["duration"] or ss + 5.0), ss + 5.0)
        picks.append((item, chosen, round(ss, 3), round(ee, 3)))

    # 4. potong & normalisasi tiap segmen lalu gabungkan jadi 1 master video sumber
    progress(sid, "detect", 80.0, f"Menggabungkan {len(picks)} potongan sumber", force=True)
    out_w, out_h = (1280, 720) if opts["resolution"] == "720p" else (1920, 1080)
    parts = []
    merged_words = []
    merged_tr_segs = []
    clip_segs = []
    offset = 0.0

    for i, (item, chosen, ss, ee) in enumerate(picks):
        job.check()
        seg_dur = max(1.0, ee - ss)
        part = work / f"merged_part_{i:02d}.mp4"
        vf = (f"scale={out_w}:{out_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
              f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30")
        job.run([
            FFMPEG, "-hide_banner", "-y",
            "-ss", f"{ss:.3f}", "-t", f"{seg_dur:.3f}", "-i", item["path"],
            "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k",
            "-movflags", "+faststart", part,
        ])
        pinfo = probe(part)
        actual_dur = max(0.5, float(pinfo.get("duration") or seg_dur))
        parts.append(part)
        for w in item["tr"]["words"]:
            if w["e"] <= ss or w["s"] >= ee:
                continue
            ws = max(0.0, max(w["s"], ss) - ss)
            we = min(actual_dur, min(w["e"], ee) - ss)
            if we > ws:
                merged_words.append({"t": w["t"], "s": round(offset + ws, 3), "e": round(offset + we, 3)})
        for ts in item["tr"].get("segments") or []:
            if ts["e"] <= ss or ts["s"] >= ee:
                continue
            ts_s = max(0.0, max(ts["s"], ss) - ss)
            ts_e = min(actual_dur, min(ts["e"], ee) - ss)
            if ts_e > ts_s:
                merged_tr_segs.append({"s": round(offset + ts_s, 3), "e": round(offset + ts_e, 3), "text": ts["text"]})
        clip_segs.append({"s": round(offset, 3), "e": round(offset + actual_dur, 3), "note": item["title"][:70]})
        offset += actual_dur

    concat_list = work / "concat_sources.txt"
    concat_lines = [f"file '{str(p.resolve()).replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'" for p in parts]
    concat_list.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
    merged_src = work / "source_merged.mp4"
    job.run([
        FFMPEG, "-hide_banner", "-y", "-f", "concat", "-safe", "0", "-i", concat_list,
        "-c", "copy", "-movflags", "+faststart", merged_src,
    ])
    merged_info = probe(merged_src)
    total_dur = max(1.0, float(merged_info.get("duration") or offset))
    session_title = f"Kompilasi {len(picks)} video · {sources[0]['title'][:42]}"
    db.update("sessions", sid, {
        "source_path": str(merged_src), "title": session_title, "duration_s": total_dur,
        "width": merged_info["width"], "height": merged_info["height"], "fps": merged_info["fps"],
        "heatmap": "[]",
    })
    engine_lbl = sources[0]["tr"].get("engine") or "multi"
    db.exec_("INSERT OR REPLACE INTO transcripts(session_id, engine, words, segments, created_at) VALUES(?,?,?,?,?)",
             (sid, engine_lbl, json.dumps(merged_words), json.dumps(merged_tr_segs), db.now()))

    avg_sc = round(sum(p[1].get("score_total", 80) for p in picks) / max(1, len(picks)))
    avg_hook = round(sum(p[1].get("score_hook", avg_sc) for p in picks) / max(1, len(picks)))
    avg_flow = round(sum(p[1].get("score_flow", avg_sc) for p in picks) / max(1, len(picks)))
    avg_val = round(sum(p[1].get("score_value", avg_sc) for p in picks) / max(1, len(picks)))
    hook_title = (picks[0][1].get("hook_title") or session_title)[:80]
    reason = f"Gabungan momen terbaik dari {len(picks)} link video ({round(total_dur)} dtk)" + (f" · {prompt}" if prompt else "")

    db.exec_("DELETE FROM clips WHERE session_id=?", (sid,))
    db.exec_(
        "INSERT INTO clips(id, session_id, niche_id, rank, start_s, end_s, score_total, score_hook, score_flow, score_value, "
        "heat_score, reason, hook_title, format, face_tracking, object_tracking, subtitle_on, gaming_split, resolution, status, caption_style_id, "
        "title_overlay, hook_clip_on, peak_s, segments, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (db.new_id(), sid, s["niche_id"], 1, 0.0, round(total_dur, 3), avg_sc, avg_hook, avg_flow, avg_val,
         0, reason[:300], hook_title, opts["format"], opts["face_tracking"], opts["object_tracking"], opts["subtitle_on"], opts["gaming_split"],
         opts["resolution"], "pending", opts["caption_style_id"], opts["title_overlay"],
         opts.get("hook_clip_on", 0), clip_segs[0]["s"],
         json.dumps(clip_segs, ensure_ascii=False), db.now(), db.now()),
    )
    log_line(sid, f"Multi-Link siap: {len(picks)} segmen digabung ({total_dur:.1f} dtk, {len(merged_words)} kata)")
    _maybe_translate_clips(sid, s, opts, merged_words, total_dur, job)
    emit(sid, "clips")

    # 5. render
    _run_render(sid, None, job, merged_info)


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

    if s["source_type"] == "url" and len(opts.get("urls") or []) >= 2:
        _run_multilink_pipeline(sid, s, opts, work, job, ev)
        return

    # 1. fetch
    _stage(sid, "fetch")
    heatmap = []
    if s["source_type"] == "url":
        st_cur = db.get_settings()
        ck_mode = st_cur.get("cookies_mode") or "off"
        ck_browser = st_cur.get("cookies_browser") or "firefox"
        if ck_mode == "file" and COOKIES_FILE.is_file():
            log_line(sid, "Cookies YouTube: file cookies.txt")
        elif ck_mode == "browser":
            log_line(sid, f"Cookies YouTube: browser {ck_browser}")
        got = download(
            s["source_url"], work, opts["resolution"], job, ev,
            language=s.get("language"),
            cookies_mode=ck_mode, cookies_browser=ck_browser, cookies_file=COOKIES_FILE,
        )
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
    if opts.get("podcast_mode"):
        from podcast import analyze as analyze_podcast
        analysis = analyze_podcast(
            tr, s["provider"], s["model"], keys.get(s["provider"]), job,
            focus=opts.get("podcast_focus", "host"), emit=ev,
        )
        opts["podcast_analysis"] = analysis
        db.update("sessions", sid, {"opts": json.dumps(opts, ensure_ascii=False)})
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
                   include_brief=include_brief, exclude_brief=exclude_brief,
                   clip_mode=opts.get("clip_mode", "count"), product_hint=opts.get("promo_text", ""),
                   object_tracking=bool(opts.get("object_tracking")),
                   podcast_mode=bool(opts.get("podcast_mode")),
                   podcast_focus=opts.get("podcast_focus", "host"))
    db.exec_("DELETE FROM clips WHERE session_id=?", (sid,))
    for rank, c in enumerate(found, 1):
        db.exec_(
            "INSERT INTO clips(id, session_id, niche_id, rank, start_s, end_s, score_total, score_hook, score_flow, score_value, "
            "heat_score, reason, hook_title, format, face_tracking, object_tracking, subtitle_on, gaming_split, resolution, status, caption_style_id, "
            "title_overlay, hook_clip_on, peak_s, segments, promo_text, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (db.new_id(), sid, s["niche_id"], rank, c["start_s"], c["end_s"], c["score_total"], c["score_hook"], c["score_flow"],
             c["score_value"], c.get("heat_score", 0), c["reason"], c["hook_title"], opts["format"], opts["face_tracking"], opts["object_tracking"],
             opts["subtitle_on"], opts["gaming_split"], opts["resolution"], "pending", opts["caption_style_id"],
             opts["title_overlay"], opts.get("hook_clip_on", 0), c.get("peak_s"),
             json.dumps(c.get("segments") or [], ensure_ascii=False), opts.get("promo_text", ""),
             db.now(), db.now()),
        )
    log_line(sid, f"Momen ditemukan: {len(found)}")
    _maybe_translate_clips(sid, s, opts, tr["words"], info["duration"], job)
    emit(sid, "clips")

    # 4. render
    _run_render(sid, None, job, info)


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
        "INSERT INTO clips(id, session_id, niche_id, rank, start_s, end_s, score_total, score_hook, score_flow, score_value, "
        "heat_score, reason, hook_title, format, face_tracking, object_tracking, subtitle_on, gaming_split, resolution, status, caption_style_id, "
        "title_overlay, hook_clip_on, peak_s, segments, promo_text, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (db.new_id(), sid, session["niche_id"], 1, c["start_s"], c["end_s"], c["score_total"], c["score_hook"], c["score_flow"],
         c["score_value"], c["heat_score"], c["reason"], c["hook_title"], opts["format"], opts["face_tracking"], opts["object_tracking"], opts["subtitle_on"],
         opts["gaming_split"], opts["resolution"], "pending", opts["caption_style_id"], opts["title_overlay"],
         opts.get("hook_clip_on", 0), c["peak_s"], json.dumps(c["segments"], ensure_ascii=False),
         opts.get("promo_text", ""), db.now(), db.now()),
    )
    log_line(sid, f"Momen terbaik dari {len(found)} sumber dirangkai menjadi 1 klip.")
    emit_event("clips")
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
        "INSERT INTO clips(id, session_id, niche_id, rank, start_s, end_s, score_total, score_hook, score_flow, score_value, "
        "heat_score, reason, hook_title, format, face_tracking, object_tracking, subtitle_on, gaming_split, resolution, status, caption_style_id, "
        "title_overlay, hook_clip_on, peak_s, segments, promo_text, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (db.new_id(), sid, session["niche_id"], 1, c["start_s"], c["end_s"], c["score_total"], c["score_hook"], c["score_flow"],
         c["score_value"], c["heat_score"], c["reason"], c["hook_title"], opts["format"], opts["face_tracking"], opts["object_tracking"], opts["subtitle_on"],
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


def _run_render(sid, clip_ids, job: Job, info=None):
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
    # Older sessions stored coded dimensions. Rebuild tracks made from stretched frames.
    info = info or probe(src)
    if (s["width"], s["height"]) != (info["width"], info["height"]):
        with db.conn() as conn:
            conn.execute("DELETE FROM crop_tracks WHERE clip_id IN (SELECT id FROM clips WHERE session_id=?)", (sid,))
            conn.execute("UPDATE sessions SET width=?, height=?, updated_at=? WHERE id=?",
                         (info["width"], info["height"], db.now(), sid))
        s.update(width=info["width"], height=info["height"])
    work = work_dir(sid, s["output_dir"])
    work.mkdir(parents=True, exist_ok=True)
    res = result_dir(s)
    res.mkdir(parents=True, exist_ok=True)
    for i, c in enumerate(clips):
        job.check()
        db.update("clips", c["id"], {"status": "rendering", "error": None})
        emit(sid, "clip", id=c["id"], status="rendering")
        n = len(clips)
        label = f"Klip {i + 1} dari {n}"
        manual_gaming = c["format"] == "gaming916" and json.loads(c.get("gaming_crop") or "{}").get("mode") == "manual"
        object_tracking = bool(c.get("object_tracking")) and c["format"] in {"face916", "square"}
        use_track = (bool(c["face_tracking"]) or object_tracking) and c["format"] in TRACKED and not manual_gaming
        track_row = db.one("SELECT path FROM crop_tracks WHERE clip_id=?", (c["id"],)) if use_track else None
        needs_track = use_track and read_tracking_cache(
            track_row["path"] if track_row else None, c["format"], clip_segments(c, s.get("duration_s")),
            "object" if object_tracking else "face"
        ) is None
        split = 0.35 if needs_track else 0.0

        def track_prog(frac, i=i, n=n, label=label, split=split):
            progress(sid, "render", (i + frac * split) * 100 / n,
                     f"{label} · {'mencari objek' if object_tracking else 'mencari wajah'}")

        def enc_prog(frac, i=i, n=n, label=label, split=split):
            progress(sid, "render", (i + split + frac * (1 - split)) * 100 / n, f"{label} · render")

        progress(sid, "render", i * 100 / n,
                 f"{label} · {'mencari objek' if object_tracking else 'mencari wajah'}" if needs_track else f"{label} · render",
                 force=True)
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
            updates = {"status": "done", "output_path": str(out), "thumb_path": str(thumb)}
            if c.get("publish_status") not in ("ready", "posted"):
                updates["publish_status"] = "rendered"
            db.update("clips", c["id"], updates)
            emit(sid, "clip", id=c["id"], status="done")
            log_line(sid, f"Klip {c['rank']} selesai ({time.time() - t0:.0f} dtk): {out.name}")
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001  satu klip gagal tidak membatalkan yang lain
            db.update("clips", c["id"], {"status": "failed", "error": str(e)[-500:]})
            emit(sid, "clip", id=c["id"], status="failed", error=str(e)[-300:])
            log_line(sid, f"Klip {c['rank']} gagal: {e}")
    try:
        import scheduling
        scheduled = scheduling.schedule_session(sid)
        if scheduled["scheduled"] or scheduled["skipped"]:
            log_line(sid, f"Jadwal otomatis: {scheduled['scheduled']} posting masuk antrean."
                           + (f" Belum ada slot untuk: {', '.join(scheduled['skipped'])}." if scheduled["skipped"] else ""))
    except Exception as e:  # noqa: BLE001  kegagalan jadwal tidak boleh membatalkan hasil render
        log_line(sid, f"Penjadwalan otomatis gagal: {e}. Coba jadwalkan ulang dari Kanban.")
    progress(sid, "render", 100, "Membuat caption & hashtag AI", force=True)
    try:
        _generate_social_copy(sid, s, words, job)
    except Cancelled:
        raise
    except Exception as e:  # noqa: BLE001  metadata tidak boleh membatalkan hasil render
        log_line(sid, f"Caption & hashtag AI gagal dibuat: {e}. Coba ulangi dari Kanban.")
    progress(sid, "render", 100, f"{len(clips)} klip selesai", force=True)
    counts = db.one("SELECT COUNT(*) AS total, SUM(status='failed') AS failed "
                    "FROM clips WHERE session_id=?", (sid,))
    failed, total = counts["failed"] or 0, counts["total"]
    if failed and failed == total:
        db.update("sessions", sid, {"stage": "error", "error": f"Semua {failed} klip gagal dirender"})
        emit(sid, "stage", stage="error", error=f"Semua {failed} klip gagal dirender")
        log_line(sid, f"ERROR: semua {failed} klip gagal.")
    elif failed:
        db.update("sessions", sid, {"stage": "done", "error": f"{failed} dari {total} klip gagal"})
        emit(sid, "stage", stage="done", failed=failed)
        log_line(sid, f"Selesai dengan {failed} dari {total} klip gagal.")
    else:
        db.update("sessions", sid, {"stage": "done", "error": None})
        emit(sid, "stage", stage="done", failed=0)
        log_line(sid, "Selesai.")


def _generate_social_copy(sid, session, words, job):
    clips = db.all_(
        "SELECT * FROM clips WHERE session_id=? AND status='done' "
        "AND social_generated_at IS NULL ORDER BY rank", (sid,),
    )
    if not clips:
        return
    import social_copy

    log_line(sid, f"Membuat caption & hashtag untuk {len(clips)} klip dalam satu permintaan AI")
    generated = social_copy.generate(
        clips, words, session["provider"], session["model"],
        keys.get(session["provider"]), job,
    )
    for clip in clips:
        item = generated[clip["id"]]
        db.update("clips", clip["id"], {
            "social_caption": item["caption"],
            "social_hashtags": item["hashtags"],
            "social_generated_at": db.now(),
        })
    emit(sid, "social-copy")


TRACKED = {"face916", "square", "gaming916"}
STAGE_DETAIL = {"fetch": "Mengunduh video", "transcribe": "Mengubah suara jadi teks", "detect": "AI membaca transkrip"}
WATERMARK_IMG = DATA / "watermark.png"


def watermark_settings():
    wm = dict(db.get_settings().get("watermark") or {})
    wm["image"] = str(WATERMARK_IMG)
    return wm


def read_tracking_cache(raw, fmt, segments, tracking_mode="face"):
    if not raw:
        return None
    try:
        analysis = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(analysis, dict):
        return None
    if analysis.get("tracking_mode", "face") != tracking_mode:
        return None
    if fmt == "gaming916" and len(segments) > 1:
        cameras = analysis.get("facecams")
        if (not isinstance(cameras, list) or len(cameras) != len(segments)
                or any(not isinstance(camera, dict) or not {"s", "e", "facecam"} <= camera.keys()
                       for camera in cameras)):
            return None
    return analysis


def _analysis(sid, s, c, src, job, on_progress=None):
    """Ambil analisis tracking dari cache, atau hitung (status klip: tracking)."""
    timeline = clip_segments(c, s.get("duration_s"))
    with db.conn() as conn:
        conn.execute("BEGIN")
        current = db.one("SELECT * FROM clips WHERE id=?", (c["id"],))
        row = db.one("SELECT path FROM crop_tracks WHERE clip_id=?", (c["id"],))
        if row and current and clip_segments(current, s.get("duration_s")) == timeline:
            tracking_mode = "object" if c.get("object_tracking") and c.get("format") in {"face916", "square"} else "face"
            cached = read_tracking_cache(row["path"], c["format"], timeline, tracking_mode)
            if cached is not None:
                return cached
    db.update("clips", c["id"], {"status": "tracking"})
    emit(sid, "clip", id=c["id"], status="tracking")
    t0 = time.time()
    a = compute_analysis(sid, s, c, src, job, on_progress)
    if a is None:
        return None
    with db.conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = db.one("SELECT * FROM clips WHERE id=?", (c["id"],))
        if current and clip_segments(current, s.get("duration_s")) == timeline:
            conn.execute(
                "INSERT OR REPLACE INTO crop_tracks(clip_id, mode, path, shots, created_at) VALUES(?,?,?,?,?)",
                (c["id"], "auto", json.dumps(a), json.dumps([sh["s"] for sh in a["shots"]]), db.now()))
    n2 = sum(1 for sh in a["shots"] if len(sh["tracks"]) >= 2)
    if a.get("tracking_mode") == "object":
        detail = f"{sum(bool(sh['tracks']) for sh in a['shots'])} shot dengan objek utama"
    else:
        detail = f"{n2} shot 2 orang, facecam {'ketemu' if a.get('facecam') else 'tidak ketemu'}"
    log_line(sid, f"Klip {c['rank']}: {len(a['shots'])} shot, {detail} ({time.time() - t0:.0f} dtk)")
    return a


def analyze_segments(src, width, height, fps, segs, job, on_progress=None, tracking_mode="face"):
    """Analyze faces or salient objects and shots without reading or writing DB state."""
    analyze_part = analyze_objects if tracking_mode == "object" else analyze
    if len(segs) == 1:
        ss, se = segs[0]
        return analyze_part(src, ss, se - ss, width, height, job, fps or 30.0, on_progress)
    # Hook 5 detik di depan + segmen cerita utama: analisis keduanya lalu gabungkan timeline shot
    tot = sum(max(0.1, se - ss) for ss, se in segs)
    shots, samples, fc = [], 0, None
    facecams = []
    offset = 0.0
    for ss, se in segs:
        d = max(0.1, se - ss)
        sub_cb = (lambda frac, off=offset, d=d: on_progress((off + frac * d) / tot)) if on_progress else None
        part = analyze_part(src, ss, d, width, height, job, fps or 30.0, sub_cb)
        for sh in part["shots"]:
            shots.append({**sh, "s": round(sh["s"] + offset, 4), "e": round(sh["e"] + offset, 4)})
        facecams.append({"s": offset, "e": offset + d, "facecam": part.get("facecam")})
        samples += part.get("samples", 0)
        if part.get("facecam"):
            fc = part["facecam"]
        offset += d
    result = {"shots": shots, "facecam": fc, "facecams": facecams, "samples": samples}
    if tracking_mode == "object":
        result["tracking_mode"] = "object"
    return result


def compute_analysis(sid, s, c, src, job, on_progress=None):
    segs = clip_segments(c, s.get("duration_s"))
    tracking_mode = "object" if c.get("object_tracking") and c.get("format") in {"face916", "square"} else "face"
    try:
        return analyze_segments(src, s["width"], s["height"], s["fps"] or 30.0, segs, job, on_progress,
                                tracking_mode=tracking_mode)
    except Cancelled:
        raise
    except Exception as e:  # noqa: BLE001  tracking gagal: render tetap jalan dengan crop tengah
        log_line(sid, f"Klip {c['rank']}: analisis tracking gagal ({e}), pakai crop tengah.")
        return None


def cleanup_work(session_id):
    s = db.one("SELECT output_dir FROM sessions WHERE id=?", (session_id,))
    if s:
        shutil.rmtree(work_dir(session_id, s["output_dir"]), ignore_errors=True)
