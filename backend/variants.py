"""Independent exports share an immutable revision and the pipeline's single worker."""
import base64
import json
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

import db
import pipeline
import styles
from proc import Cancelled, Job, probe
from render import render_clip

router = APIRouter()
_lock = threading.Lock()
_active = {}
_progress = {}


Format = Literal["face916", "gaming916", "blurbg916", "square", "landscape"]
Resolution = Literal["720p", "1080p", "2k", "4k"]


class Variant(BaseModel):
    format: Format
    resolution: Resolution


class Batch(BaseModel):
    variants: list[Variant] = Field(min_length=1, max_length=20)


@router.post("/clips/{cid}/exports")
def create(cid: str, body: Batch):
    rev = db.new_id()
    ids = []
    with db.conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        clip = db.one("SELECT * FROM clips WHERE id=?", (cid,))
        if not clip:
            raise HTTPException(404, "Klip tidak ada")
        session = db.one("SELECT * FROM sessions WHERE id=?", (clip["session_id"],))
        transcript = db.one("SELECT words FROM transcripts WHERE session_id=?", (session["id"],))
        if not transcript or not session["source_path"]:
            raise HTTPException(409, "Sumber dan transkrip belum tersedia")
        watermark = pipeline.watermark_settings()
        logo = Path(watermark.pop("image"))
        if watermark.get("mode") == "image" and logo.exists():
            watermark["png"] = base64.b64encode(logo.read_bytes()).decode("ascii")
        snap = dict(clip=clip, session=session, words=json.loads(transcript["words"]),
                    style=styles.get(clip["caption_style_id"]), watermark=watermark)
        source = Path(session["source_path"]).absolute()
        session["source_path"] = str(source)
        try:
            snap["source_signature"] = source_signature(source)
        except OSError as exc:
            raise HTTPException(409, "Video sumber tidak tersedia") from exc
        track = db.one("SELECT path FROM crop_tracks WHERE clip_id=?", (cid,))
        conn.execute("INSERT INTO export_revisions(id,clip_id,snapshot,analysis) VALUES(?,?,?,?)",
                     (rev, cid, json.dumps(snap), track["path"] if track else None))
        for fmt, resolution in dict.fromkeys((v.format, v.resolution) for v in body.variants):
            vid = db.new_id()
            conn.execute("INSERT INTO export_jobs(id,revision,format,resolution,status) VALUES(?,?,?,?,'queued')",
                         (vid, rev, fmt, resolution))
            ids.append(vid)
    for vid in ids:
        pipeline.queue_variant(vid, 1)
    return {"revision": rev, "ids": ids}


@router.get("/clips/{cid}/exports")
def listing(cid: str):
    rows = db.all_("SELECT j.id,revision,format,resolution,status,error FROM export_jobs j "
                   "JOIN export_revisions r ON j.revision=r.id WHERE r.clip_id=? ORDER BY j.rowid DESC", (cid,))
    with _lock:
        for row in rows:
            row["progress"] = 100 if row["status"] == "done" else _progress.get(row["id"], 0)
    return rows


@router.post("/exports/{vid}/cancel")
def cancel(vid: str):
    with _lock:
        with db.conn() as conn:
            if not conn.execute(
                "UPDATE export_jobs SET status='cancelled' WHERE id=? AND status IN ('queued','running')",
                (vid,),
            ).rowcount:
                raise HTTPException(409, "Status ekspor sudah berubah")
        if vid in _active:
            _active[vid].cancel()
    return {"ok": True}


@router.post("/exports/{vid}/retry")
def retry(vid: str):
    with db.conn() as conn:
        row = conn.execute(
            "UPDATE export_jobs SET status='queued',error=NULL,attempt=attempt+1 "
            "WHERE id=? AND status IN ('failed','cancelled') RETURNING attempt",
            (vid,),
        ).fetchone()
        if not row:
            raise HTTPException(409, "Status ekspor sudah berubah")
    pipeline.queue_variant(vid, row["attempt"])
    return {"ok": True}


@router.get("/exports/{vid}/download")
def download(vid: str):
    row = db.one("SELECT output FROM export_jobs WHERE id=? AND status='done'", (vid,))
    if not row or not Path(row["output"]).is_file():
        raise HTTPException(404, "Hasil ekspor belum tersedia")
    path = Path(row["output"])
    return FileResponse(path, filename=path.name, media_type="video/mp4")


def source_signature(src):
    stat = src.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def run(vid, attempt):
    job = Job()
    with _lock, db.conn() as conn:
        if not conn.execute(
            "UPDATE export_jobs SET status='running' WHERE id=? AND status='queued' AND attempt=?",
            (vid, attempt),
        ).rowcount:
            return
        _active[vid] = job
        _progress[vid] = 0
    def on_progress(frac):
        with _lock:
            _progress[vid] = min(99, round(frac * 100))

    try:
        row = db.one("SELECT j.*,r.snapshot,r.analysis,r.analysis_key FROM export_jobs j "
                     "JOIN export_revisions r ON j.revision=r.id WHERE j.id=?", (vid,))
        if row is None:
            return
        snap = json.loads(row["snapshot"])
        session = snap["session"]
        src = Path(session["source_path"])
        if source_signature(src) != snap["source_signature"]:
            raise RuntimeError("Video sumber berubah. Buat ekspor baru.")
        job.check()
        info = probe(src)
        same_geometry = (session["width"], session["height"]) == (info["width"], info["height"])
        session.update(width=info["width"], height=info["height"])
        clip = dict(snap["clip"], format=row["format"], resolution=row["resolution"])
        results = pipeline.result_dir(session).absolute()
        results.mkdir(parents=True, exist_ok=True)
        name = f"{clip['rank']:02d}-{clip['format']}-{clip['resolution']}-{vid}.mp4"
        with TemporaryDirectory(dir=results) as tmp:
            work = Path(tmp)
            wm = snap["watermark"]
            if "png" in wm:
                logo = work / "watermark.png"
                logo.write_bytes(base64.b64decode(wm.pop("png")))
                wm["image"] = str(logo)
            analysis = None
            manual = clip["format"] == "gaming916" and json.loads(clip["gaming_crop"]).get("mode") == "manual"
            if clip["face_tracking"] and clip["format"] in pipeline.TRACKED and not manual:
                segments = pipeline.clip_segments(clip, session["duration_s"])
                key = json.dumps([str(src), snap["source_signature"], info["width"], info["height"],
                                  session["fps"], segments])
                raw = row["analysis"] if same_geometry and row["analysis_key"] in (None, key) else None
                tracking_mode = "object" if clip.get("object_tracking") and clip["format"] in {"face916", "square"} else "face"
                analysis = pipeline.read_tracking_cache(raw, clip["format"], segments, tracking_mode)
                if analysis is None:
                    previous = db.one(
                        "SELECT analysis FROM export_revisions WHERE clip_id=? AND analysis_key=? "
                        "AND id<>? ORDER BY rowid DESC",
                        (clip["id"], key, row["revision"]),
                    )
                    analysis = pipeline.read_tracking_cache(previous["analysis"] if previous else None,
                                                            clip["format"], segments, tracking_mode)
                if analysis is None:
                    analysis = pipeline.compute_analysis(session["id"], session, clip, src, job)
                if analysis is not None:
                    db.exec_("UPDATE export_revisions SET analysis=?,analysis_key=? WHERE id=?",
                             (json.dumps(analysis), key, row["revision"]))
            render_clip(src, session["width"], session["height"], clip, snap["words"], work / name, work, job,
                        style=snap["style"], analysis=analysis, watermark=wm, on_progress=on_progress,
                        source_dur=session["duration_s"])
            with _lock:
                job.check()
                if source_signature(src) != snap["source_signature"]:
                    raise RuntimeError("Video sumber berubah. Buat ekspor baru.")
                (work / name).replace(results / name)
                try:
                    with db.conn() as conn:
                        if not conn.execute("UPDATE export_jobs SET status='done',output=? WHERE id=? AND status='running'",
                                            (str(results / name), vid)).rowcount:
                            raise RuntimeError("Ekspor sudah dihapus")
                except Exception:
                    (results / name).unlink(missing_ok=True)
                    raise
    except Cancelled:
        pass  # cancel() already persisted the transition
    except Exception as exc:
        with _lock:
            if not job.cancelled.is_set():
                db.exec_("UPDATE export_jobs SET status='failed',error=? WHERE id=? AND status='running'",
                         (str(exc)[-500:] or type(exc).__name__, vid))
    finally:
        with _lock:
            _active.pop(vid, None)
            _progress.pop(vid, None)
