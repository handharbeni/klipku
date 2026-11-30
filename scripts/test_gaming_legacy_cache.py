"""Focused tests for legacy Gaming compilation cache rebuild when per-segment facecam data is absent.

Run with: PYTHONPATH=backend python3 scripts/test_gaming_legacy_cache.py -v
"""
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import db  # noqa: E402
import pipeline  # noqa: E402
import proc  # noqa: E402
import server  # noqa: E402
import styles  # noqa: E402
import variants  # noqa: E402

TOKEN = "legacy-gaming-cache-test"


class LegacyGamingCacheTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(server, "TOKEN", TOKEN))
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, value in {"DATA": self.work, "DB_PATH": self.work / "test.db", "_local": threading.local()}.items():
            self.enterContext(patch.object(db, name, value))
        self.enqueue = self.enterContext(patch.object(pipeline, "queue_variant"))
        db.init()
        styles.seed()
        self.source = self.work / "source.mp4"
        self.source.write_bytes(b"fixture")
        now = db.now()
        db.exec_(
            "INSERT INTO sessions(id,source_type,source_path,duration_s,width,height,fps,provider,model,"
            "transcribe_mode,stage,output_dir,created_at,updated_at) VALUES "
            "('s','file',?,20,1280,720,30,'groq','test','offline','done',?,?,?)",
            (str(self.source), str(self.work), now, now),
        )
        db.exec_("INSERT INTO transcripts VALUES('s','test','[]','[]',?)", (now,))
        self.segs = [{"s": 0.0, "e": 4.0}, {"s": 10.0, "e": 14.0}]
        self.legacy_analysis = {
            "shots": [
                {"s": 0.0, "e": 4.0, "tracks": []},
                {"s": 4.0, "e": 8.0, "tracks": []},
            ],
            "facecam": {"cx": 0.12, "cy": 0.2, "w": 0.08, "h": 0.12},
            "samples": 64,
        }
        self.rebuilt_analysis = {
            **self.legacy_analysis,
            "facecams": [
                {"s": 0.0, "e": 4.0, "facecam": {"cx": 0.12, "cy": 0.2, "w": 0.08, "h": 0.12}},
                {"s": 4.0, "e": 8.0, "facecam": None},
            ],
        }
        db.exec_(
            "INSERT INTO clips(id,session_id,rank,start_s,end_s,score_total,score_hook,score_flow,score_value,"
            "hook_title,format,face_tracking,subtitle_on,segments,caption_style_id,created_at,updated_at) "
            "VALUES('c','s',1,0,14,90,90,90,90,'Compiled','gaming916',1,0,?,'builtin-tegas-kuning',?,?)",
            (json.dumps(self.segs), now, now),
        )
        db.exec_(
            "INSERT INTO crop_tracks(clip_id,mode,path,shots,created_at) VALUES(?,?,?,?,?)",
            ("c", "auto", json.dumps(self.legacy_analysis), json.dumps([0.0, 4.0]), now),
        )
        self.client = TestClient(server.app, headers={"X-Klipku-Token": TOKEN})
        self.addCleanup(self.client.close)

    def test_pipeline_analysis_rebuilds_only_gaming_compilation_legacy_cache(self):
        s = db.one("SELECT * FROM sessions WHERE id='s'")

        # face916 compilation reuses legacy cache without rebuilding
        db.update("clips", "c", {"format": "face916"})
        c_face = db.one("SELECT * FROM clips WHERE id='c'")
        with patch.object(pipeline, "compute_analysis") as compute:
            res_face = pipeline._analysis("s", s, c_face, self.source, proc.Job())
        compute.assert_not_called()
        self.assertEqual(res_face, self.legacy_analysis)

        # Single-segment gaming916 reuses legacy cache without rebuilding
        db.update("clips", "c", {"format": "gaming916", "segments": "[]"})
        c_single = db.one("SELECT * FROM clips WHERE id='c'")
        with patch.object(pipeline, "compute_analysis") as compute:
            res_single = pipeline._analysis("s", s, c_single, self.source, proc.Job())
        compute.assert_not_called()
        self.assertEqual(res_single, self.legacy_analysis)

        # Multi-segment gaming916 compilation rebuilds legacy cache and updates crop_tracks
        db.update("clips", "c", {"format": "gaming916", "segments": json.dumps(self.segs)})
        c_comp = db.one("SELECT * FROM clips WHERE id='c'")
        with patch.object(pipeline, "compute_analysis", return_value=self.rebuilt_analysis) as compute:
            res_comp = pipeline._analysis("s", s, c_comp, self.source, proc.Job())
            compute.assert_called_once()
        self.assertEqual(res_comp, self.rebuilt_analysis)
        stored = json.loads(db.one("SELECT path FROM crop_tracks WHERE clip_id='c'")["path"])
        self.assertEqual(stored, self.rebuilt_analysis)

        # Next call reuses rebuilt crop_tracks without recomputing
        with patch.object(pipeline, "compute_analysis") as compute:
            res_again = pipeline._analysis("s", s, c_comp, self.source, proc.Job())
        compute.assert_not_called()
        self.assertEqual(res_again, self.rebuilt_analysis)

    def test_variant_exports_rebuild_legacy_gaming_compilation_cache_once(self):
        resp = self.client.post("/clips/c/exports", json={"variants": [
            {"format": "face916", "resolution": "720p"},
            {"format": "gaming916", "resolution": "720p"},
            {"format": "gaming916", "resolution": "1080p"},
        ]})
        self.assertEqual(resp.status_code, 200, resp.text)
        rev = resp.json()["revision"]
        vid_face, vid_g720, vid_g1080 = resp.json()["ids"]

        seen = {}

        def fake_render(src, sw, sh, clip, words, out, work, job, **kwargs):
            seen[clip["format"] + ":" + clip["resolution"]] = kwargs["analysis"]
            out.write_bytes(b"mp4")

        with patch.object(variants, "probe", return_value={"width": 1280, "height": 720}), \
                patch.object(variants, "render_clip", side_effect=fake_render), \
                patch.object(pipeline, "compute_analysis", return_value=self.rebuilt_analysis) as compute:
            variants.run(vid_face, 1)
            compute.assert_not_called()
            self.assertEqual(seen["face916:720p"], self.legacy_analysis)

            variants.run(vid_g720, 1)
            compute.assert_called_once()
            self.assertEqual(seen["gaming916:720p"], self.rebuilt_analysis)

            variants.run(vid_g1080, 1)
            compute.assert_called_once()
            self.assertEqual(seen["gaming916:1080p"], self.rebuilt_analysis)

        rev_row = db.one("SELECT analysis FROM export_revisions WHERE id=?", (rev,))
        self.assertEqual(json.loads(rev_row["analysis"]), self.rebuilt_analysis)

        # Even if a previous revision stored a legacy analysis with matching analysis_key,
        # a new revision for gaming916 rebuilds instead of reusing the legacy cache.
        db.exec_("DELETE FROM crop_tracks WHERE clip_id='c'")
        resp2 = self.client.post("/clips/c/exports", json={"variants": [{"format": "gaming916", "resolution": "720p"}]})
        self.assertEqual(resp2.status_code, 200)
        vid2 = resp2.json()["ids"][0]
        rev2 = resp2.json()["revision"]
        db.exec_(
            "UPDATE export_revisions SET analysis=? WHERE id=?",
            (json.dumps(self.legacy_analysis), rev),
        )
        with patch.object(variants, "probe", return_value={"width": 1280, "height": 720}), \
                patch.object(variants, "render_clip", side_effect=fake_render), \
                patch.object(pipeline, "compute_analysis", return_value=self.rebuilt_analysis) as compute:
            variants.run(vid2, 1)
            compute.assert_called_once()
        rev2_row = db.one("SELECT analysis FROM export_revisions WHERE id=?", (rev2,))
        self.assertEqual(json.loads(rev2_row["analysis"]), self.rebuilt_analysis)

    def test_layout_and_preview_do_not_use_legacy_gaming_compilation_cache(self):
        lay_face = self.client.post("/clips/c/layout", json={
            "format": "face916", "face_tracking": True, "gaming_split": 0.4,
            "start_s": 0.0, "end_s": 14.0, "segments": self.segs,
        })
        self.assertEqual(lay_face.status_code, 200)
        self.assertFalse(lay_face.json()["provisional"])

        lay_gaming = self.client.post("/clips/c/layout", json={
            "format": "gaming916", "face_tracking": True, "gaming_split": 0.4,
            "start_s": 0.0, "end_s": 14.0, "segments": self.segs,
        })
        self.assertEqual(lay_gaming.status_code, 200)
        self.assertTrue(lay_gaming.json()["provisional"])

        with patch.object(proc, "probe", return_value={"width": 1280, "height": 720, "fps": 30.0}), \
                patch.object(server, "_preview_analysis", return_value=self.rebuilt_analysis) as prev_an, \
                patch("render.render_preview", return_value=b"jpeg") as rp:
            p_face = self.client.post("/clips/c/preview", json={"format": "face916", "timestamp": 1.0})
            self.assertEqual(p_face.status_code, 200)
            prev_an.assert_not_called()
            self.assertEqual(rp.call_args.args[9], self.legacy_analysis)

            p_gaming = self.client.post("/clips/c/preview", json={"format": "gaming916", "timestamp": 1.0})
            self.assertEqual(p_gaming.status_code, 200)
            prev_an.assert_called_once()
            self.assertEqual(rp.call_args.args[9], self.rebuilt_analysis)
            self.assertEqual(p_gaming.headers["x-klipku-provisional"], "false")

        # Preview must not mutate crop_tracks
        stored = json.loads(db.one("SELECT path FROM crop_tracks WHERE clip_id='c'")["path"])
        self.assertEqual(stored, self.legacy_analysis)


if __name__ == "__main__":
    unittest.main()
