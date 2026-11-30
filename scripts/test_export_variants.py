"""Run with python3 scripts/test_export_variants.py (backend dependencies and FFmpeg)."""
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import web
import db
import pipeline
import proc
import render
import styles
import variants

server = web.server
TOKEN = "export-variants-test"


class ExportVariants(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(server, "TOKEN", TOKEN))
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, value in {"DATA": self.work, "DB_PATH": self.work / "test.db",
                            "_local": threading.local()}.items():
            self.enterContext(patch.object(db, name, value))
        self.queue_variant = pipeline.queue_variant
        self.enqueue = self.enterContext(patch.object(pipeline, "queue_variant"))
        db.init()
        styles.seed()
        self.source = self.work / "source.mp4"
        self.source.write_bytes(b"fixture")
        now = db.now()
        db.exec_("INSERT INTO sessions(id,source_type,source_path,duration_s,width,height,fps,provider,model,"
                 "transcribe_mode,stage,output_dir,created_at,updated_at) VALUES "
                 "('s','file',?,5,160,90,10,'groq','test','offline','done',?,?,?)",
                 (str(self.source), str(self.work), now, now))
        db.exec_("INSERT INTO transcripts VALUES('s','test',?,'[]',?)",
                 ('[{"t":"hello","s":0.1,"e":0.2}]', now))
        db.exec_("INSERT INTO clips(id,session_id,rank,start_s,end_s,score_total,score_hook,score_flow,score_value,"
                 "hook_title,status,caption_style_id,created_at,updated_at) "
                 "VALUES('c','s',1,0,3,1,1,1,1,'Original','done','builtin-tegas-kuning',?,?)", (now, now))
        self.client = TestClient(server.app, headers={"X-Klipku-Token": TOKEN})
        self.addCleanup(self.client.close)

    def create(self, *choices):
        response = self.client.post("/clips/c/exports", json={"variants": [
            {"format": fmt, "resolution": res} for fmt, res in choices
        ]})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["ids"]

    def jobs(self):
        return {job["id"]: job for job in self.client.get("/clips/c/exports").json()}

    def test_snapshot_analysis_and_retry(self):
        old_style = styles.get("builtin-tegas-kuning")
        db.set_setting("watermark", {"mode": "text", "text": "original watermark"})
        a, b = self.create(("face916", "720p"), ("square", "1080p"), ("face916", "720p"))
        self.assertEqual(self.enqueue.call_count, 2)
        self.assertEqual(self.client.post(f"/exports/{a}/cancel").status_code, 200)
        self.assertEqual(self.jobs()[a]["status"], "cancelled")
        self.assertEqual(self.client.post(f"/exports/{a}/retry").status_code, 200)
        variants.run(a, 1)
        self.assertEqual(self.jobs()[a]["status"], "queued")

        changed = self.client.patch("/clips/c", json={"start_s": 1, "end_s": 4, "hook_title": "New"})
        self.assertEqual(changed.status_code, 200, changed.text)
        db.update("caption_styles", old_style["id"], {"font_size": old_style["font_size"] + 1})
        db.set_setting("watermark", {"mode": "off"})
        db.exec_("UPDATE transcripts SET words='[]' WHERE session_id='s'")
        analysis = {"shots": [], "facecam": None}

        def encode(src, width, height, clip, words, out, work, job, **settings):
            self.assertEqual((clip["start_s"], clip["end_s"], clip["hook_title"]), (0, 3, "Original"))
            self.assertEqual(words[0]["t"], "hello")
            self.assertEqual(settings["style"], old_style)
            self.assertEqual(settings["watermark"]["text"], "original watermark")
            self.assertEqual(settings["analysis"], analysis)
            out.write_text(clip["format"])
            if clip["format"] == "square" and self.jobs()[a]["status"] != "done":
                raise OSError("render failed")

        with patch.object(variants, "probe", return_value={"width": 160, "height": 90}), \
                patch.object(variants, "render_clip", side_effect=encode), \
                patch.object(pipeline, "compute_analysis", return_value=analysis) as compute:
            variants.run(b, 1)
            self.assertEqual(self.jobs()[b]["status"], "failed")
            self.assertFalse(list(self.work.rglob("*.part.mp4")))
            self.assertFalse([p for p in self.work.rglob("*.mp4") if p != self.source])
            self.assertEqual(self.client.post(f"/exports/{b}/retry").status_code, 200)
            variants.run(a, 2)
            variants.run(b, 2)
            compute.assert_called_once()

        self.assertEqual([self.jobs()[vid]["status"] for vid in (a, b)], ["done", "done"])
        self.assertEqual(db.one("SELECT output_path FROM clips WHERE id='c'")["output_path"], None)
        client = TestClient(web.app, base_url="http://localhost")
        self.addCleanup(client.close)
        self.assertEqual(client.get(f"/api/exports/{a}/download").status_code, 401)
        for vid, fmt in ((a, "face916"), (b, "square")):
            response = client.get(f"/api/exports/{vid}/download?t={TOKEN}")
            self.assertEqual(response.text, fmt)
            self.assertIn(f"{vid}.mp4", response.headers["content-disposition"])

    def test_running_cancellation_and_restart(self):
        a, b = self.create(("landscape", "720p"), ("square", "720p"))

        def cancel_during_render(*args, **kwargs):
            self.assertEqual(self.jobs()[a]["status"], "running")
            self.assertEqual(self.client.post(f"/exports/{a}/cancel").status_code, 200)
            args[5].write_bytes(b"finished but cancelled")

        with patch.object(variants, "probe", return_value={"width": 160, "height": 90}), \
                patch.object(variants, "render_clip", side_effect=cancel_during_render):
            variants.run(a, 1)
        self.assertEqual(self.jobs()[a]["status"], "cancelled")
        self.assertEqual(self.client.get(f"/exports/{a}/download").status_code, 404)
        self.assertEqual(list(self.work.rglob("01-*.mp4")), [])
        db.init()
        self.assertEqual(self.jobs()[b]["status"], "failed")

    def test_real_render_sizes_and_desktop_token(self):
        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            self.skipTest("FFmpeg and FFprobe required")
        subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=blue:s=160x90:r=10",
                        "-f", "lavfi", "-i", "sine=frequency=440", "-t", "3",
                        "-c:v", "libx264", "-c:a", "aac", self.source], check=True)
        db.update("clips", "c", {"subtitle_on": 0, "face_tracking": 0})
        self.enqueue.side_effect = self.queue_variant
        desktop = TestClient(server.app)
        self.addCleanup(desktop.close)
        with patch.object(proc, "FFPROBE", ffprobe), patch.object(render, "FFMPEG", ffmpeg):
            pipeline.start_worker()
            ids = self.create(("square", "720p"), ("landscape", "1080p"))
            deadline = time.monotonic() + 30
            statuses = self.jobs()
            while any(job["status"] in ("queued", "running") for job in statuses.values()):
                self.assertLess(time.monotonic(), deadline, statuses)
                time.sleep(0.05)
                statuses = self.jobs()
            for vid, expected in zip(ids, [(720, 720), (1920, 1080)]):
                self.assertEqual(statuses[vid]["status"], "done", statuses[vid]["error"])
                path = db.one("SELECT output FROM export_jobs WHERE id=?", (vid,))["output"]
                info = proc.probe(path)
                self.assertEqual((info["width"], info["height"]), expected)
                self.assertEqual(desktop.get(f"/exports/{vid}/download").status_code, 401)
                response = desktop.get(f"/exports/{vid}/download?t={TOKEN}")
                self.assertEqual(response.content, Path(path).read_bytes())


if __name__ == "__main__":
    unittest.main()
