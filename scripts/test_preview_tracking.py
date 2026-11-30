"""Focused tests for bounded on-demand preview tracking analysis without state mutation.

Run with: PYTHONPATH=backend python3 scripts/test_preview_tracking.py -v
"""
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import config  # noqa: E402
import db  # noqa: E402
import pipeline  # noqa: E402
import proc  # noqa: E402
import render  # noqa: E402
import server  # noqa: E402
import styles  # noqa: E402


def _decode_jpeg(ffmpeg: str, data: bytes) -> np.ndarray:
    raw = subprocess.check_output(
        [ffmpeg, "-v", "error", "-f", "mjpeg", "-i", "pipe:0", "-frames:v", "1",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
        input=data,
    )
    ffprobe = shutil.which("ffprobe") or str(proc.FFPROBE)
    info = json.loads(subprocess.check_output(
        [ffprobe, "-v", "error", "-f", "mjpeg", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "json", "pipe:0"],
        input=data,
    ))
    w = int(info["streams"][0]["width"])
    h = int(info["streams"][0]["height"])
    return np.frombuffer(raw, np.uint8).reshape(h, w, 3)


class PreviewTrackingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = shutil.which("ffmpeg") or str(config.FFMPEG)
        cls.ffprobe = shutil.which("ffprobe") or str(proc.FFPROBE)
        if not Path(cls.ffmpeg).exists() and not shutil.which("ffmpeg"):
            raise unittest.SkipTest("ffmpeg required")

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.work = Path(self.tmp.name)
        self.src = self.work / "split.mp4"
        # 12s video with audio: left half red, right half green (320x180)
        subprocess.run([
            self.ffmpeg, "-v", "error", "-f", "lavfi",
            "-i", "color=red:s=320x180:r=10,drawbox=x=160:y=0:w=160:h=180:c=green:t=fill",
            "-f", "lavfi", "-i", "sine=frequency=440", "-t", "12",
            "-c:v", "libx264", "-c:a", "aac", self.src,
        ], check=True)

        self.old_data, self.old_db = db.DATA, db.DB_PATH
        self.old_conn = getattr(db._local, "conn", None)
        if self.old_conn is not None:
            self.old_conn.close()
            db._local.conn = None
        db.DATA = self.work
        db.DB_PATH = self.work / "test.db"
        db.init()
        styles.seed()

        self.sid = "sess-1"
        self.cid = "clip-1"
        db.exec_(
            "INSERT INTO sessions(id, source_type, source_path, title, duration_s, width, height, fps, "
            "provider, model, transcribe_mode, output_dir, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (self.sid, "file", str(self.src), "Demo", 12.0, 320, 180, 10.0,
             "groq", "m", "online", str(self.work), db.now(), db.now()),
        )
        db.exec_(
            "INSERT INTO transcripts(session_id, engine, words, segments, created_at) VALUES(?,?,?,?,?)",
            (self.sid, "test", "[]", "[]", db.now()),
        )
        db.exec_(
            "INSERT INTO clips(id, session_id, rank, start_s, end_s, score_total, score_hook, score_flow, "
            "score_value, hook_title, format, face_tracking, subtitle_on, title_overlay, caption_style_id, "
            "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (self.cid, self.sid, 1, 0.0, 6.0, 90, 90, 90, 90, "Clip", "face916", 1, 0, 0,
             styles.DEFAULT_ID, db.now(), db.now()),
        )
        self.client = TestClient(server.app)
        self.headers = {"X-Klipku-Token": config.TOKEN}

    def tearDown(self):
        c = getattr(db._local, "conn", None)
        if c is not None:
            c.close()
            db._local.conn = None
        db.DATA, db.DB_PATH = self.old_data, self.old_db
        if self.old_conn is not None:
            db._local.conn = self.old_conn
        pipeline._events.pop(self.sid, None)
        self.tmp.cleanup()

    def _patch_bins(self):
        return (
            patch.object(proc, "FFPROBE", self.ffprobe),
            patch.object(render, "FFMPEG", self.ffmpeg),
        )

    def _db_snapshot(self):
        return {
            "clip": db.one("SELECT * FROM clips WHERE id=?", (self.cid,)),
            "tracks": db.all_("SELECT * FROM crop_tracks WHERE clip_id=?", (self.cid,)),
            "revs": db.all_("SELECT * FROM export_revisions WHERE clip_id=?", (self.cid,)),
            "jobs": db.all_("SELECT * FROM export_jobs"),
            "events": list(pipeline._events.get(self.sid, [])),
            "log_exists": (pipeline.work_dir(self.sid, str(self.work)) / "pipeline.log").exists(),
        }

    def test_cached_analysis_used_when_timeline_matches(self):
        cached = {"shots": [{"s": 0.0, "e": 6.0, "tracks": [{"cx": 0.2, "cy": 0.5, "w": 0.12, "h": 0.2}]}],
                  "facecam": None}
        db.exec_("INSERT INTO crop_tracks(clip_id, mode, path, shots, created_at) VALUES(?,?,?,?,?)",
                 (self.cid, "auto", json.dumps(cached), "[0.0]", db.now()))
        before = self._db_snapshot()

        with self._patch_bins()[0], self._patch_bins()[1], \
                patch.object(pipeline, "analyze_segments", side_effect=AssertionError("must use cache")):
            resp = self.client.post(f"/clips/{self.cid}/preview",
                                    json={"timestamp": 1.0, "start_s": 0.0, "end_s": 6.0},
                                    headers=self.headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers["X-Klipku-Provisional"], "false")
        px = _decode_jpeg(self.ffmpeg, resp.content)
        # Left side is red -> high R, low G
        self.assertGreater(px[px.shape[0] // 2, px.shape[1] // 2, 0], 180)
        self.assertLess(px[px.shape[0] // 2, px.shape[1] // 2, 1], 40)
        self.assertEqual(self._db_snapshot(), before)

    def test_unsaved_timeline_runs_exact_analysis_without_mutating_state(self):
        cached_left = {"shots": [{"s": 0.0, "e": 6.0, "tracks": [{"cx": 0.2, "cy": 0.5, "w": 0.12, "h": 0.2}]}],
                       "facecam": None}
        db.exec_("INSERT INTO crop_tracks(clip_id, mode, path, shots, created_at) VALUES(?,?,?,?,?)",
                 (self.cid, "auto", json.dumps(cached_left), "[0.0]", db.now()))
        before = self._db_snapshot()

        def fake_analyze(src, start, dur, w, h, job, fps=30.0, on_progress=None):
            self.assertEqual((start, dur), (2.0, 6.0))
            return {"shots": [{"s": 0.0, "e": dur, "tracks": [{"cx": 0.85, "cy": 0.5, "w": 0.12, "h": 0.2}]}],
                    "facecam": None, "samples": 10}

        with self._patch_bins()[0], self._patch_bins()[1], \
                patch.object(pipeline, "analyze", side_effect=fake_analyze) as mock_analyze:
            resp = self.client.post(f"/clips/{self.cid}/preview",
                                    json={"timestamp": 1.0, "start_s": 2.0, "end_s": 8.0},
                                    headers=self.headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(mock_analyze.call_count, 1)
        self.assertEqual(resp.headers["X-Klipku-Provisional"], "false")
        px = _decode_jpeg(self.ffmpeg, resp.content)
        # Right side is green -> high G, low R
        self.assertGreater(px[px.shape[0] // 2, px.shape[1] // 2, 1], 100)
        self.assertLess(px[px.shape[0] // 2, px.shape[1] // 2, 0], 40)
        # Saved clip, crop_tracks, exports, events, and logs must remain unchanged
        self.assertEqual(self._db_snapshot(), before)

    def test_ineligible_modes_skip_analysis(self):
        cases = [
            {"format": "blurbg916", "start_s": 1.0, "end_s": 7.0},
            {"format": "landscape", "start_s": 1.0, "end_s": 7.0},
            {"format": "face916", "face_tracking": False, "start_s": 1.0, "end_s": 7.0},
            {"format": "face916", "format_options": {"face916": {"mode": "fill", "x": 0.5, "y": 0.5, "zoom": 1}},
             "start_s": 1.0, "end_s": 7.0},
            {"format": "gaming916", "gaming_crop": {"mode": "manual", "facecam": [0, 0, 0.4, 0.4],
                                                    "gameplay": [0.3, 0, 0.4, 1.0]},
             "start_s": 1.0, "end_s": 7.0},
        ]
        with self._patch_bins()[0], self._patch_bins()[1], \
                patch.object(pipeline, "analyze_segments", side_effect=AssertionError("should not analyze")):
            for payload in cases:
                with self.subTest(payload=payload):
                    resp = self.client.post(f"/clips/{self.cid}/preview",
                                            json={"timestamp": 1.0, **payload}, headers=self.headers)
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(resp.headers["X-Klipku-Provisional"], "false")

    def test_duration_bound_timeout_bound_and_concurrency_bound(self):
        before = self._db_snapshot()
        with self._patch_bins()[0], self._patch_bins()[1]:
            # 1. Exceeds max duration -> ineligible, falls back to provisional without running analysis
            with patch.object(server, "PREVIEW_ANALYSIS_MAX_S", 5.0), \
                    patch.object(pipeline, "analyze_segments", side_effect=AssertionError("must skip oversized")):
                resp = self.client.post(f"/clips/{self.cid}/preview",
                                        json={"timestamp": 1.0, "start_s": 1.0, "end_s": 9.0},
                                        headers=self.headers)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers["X-Klipku-Provisional"], "true")

            # 2. Exceeds max segment count -> ineligible, falls back to provisional
            with patch.object(server, "PREVIEW_ANALYSIS_MAX_SEGMENTS", 1), \
                    patch.object(pipeline, "analyze_segments", side_effect=AssertionError("must skip many segs")):
                resp = self.client.post(
                    f"/clips/{self.cid}/preview",
                    json={"timestamp": 0.5, "segments": [{"s": 0.0, "e": 2.0}, {"s": 4.0, "e": 6.0}]},
                    headers=self.headers,
                )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers["X-Klipku-Provisional"], "true")

            # 3. Analysis timeout -> cancelled cleanly, returns provisional frame, releases preview slot
            def slow_analyze(src, start, dur, w, h, job, fps=30.0, on_progress=None):
                job.cancelled.wait(2.0)
                job.check()
                return {"shots": [], "facecam": None}

            with patch.object(server, "PREVIEW_ANALYSIS_TIMEOUT_S", 0.05), \
                    patch.object(pipeline, "analyze", side_effect=slow_analyze):
                resp = self.client.post(f"/clips/{self.cid}/preview",
                                        json={"timestamp": 1.0, "start_s": 1.0, "end_s": 7.0},
                                        headers=self.headers)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers["X-Klipku-Provisional"], "true")

            # 4. Concurrency bound -> 409 when preview slot is busy
            self.assertTrue(server._preview_slot.acquire(blocking=False))
            try:
                resp = self.client.post(f"/clips/{self.cid}/preview",
                                        json={"timestamp": 1.0, "start_s": 1.0, "end_s": 7.0},
                                        headers=self.headers)
                self.assertEqual(resp.status_code, 409)
            finally:
                server._preview_slot.release()

        self.assertEqual(self._db_snapshot(), before)


if __name__ == "__main__":
    unittest.main()
