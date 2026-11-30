"""Run with PYTHONPATH=backend python -m unittest discover -s scripts -p test_timeline.py."""
import json
import unittest
from unittest.mock import patch

from render import clip_segments
from server import clip_words


class ClipTimelineTest(unittest.TestCase):
    def setUp(self):
        self.clip = dict(start_s=10, end_s=30, segments="[]", peak_s=25,
                         hook_clip_on=True, session_id="session", caption_style_id="style",
                         caption_overrides='{"0":"edited","1":""}')
        self.transcript = [{"s": 24.5, "e": 25.5, "t": "original"},
                           {"s": 26, "e": 27, "t": "deleted"}]

    def preview(self, **draft):
        rows = [self.clip, dict(width=100, height=100, duration_s=60),
                dict(words=json.dumps(self.transcript)), None]
        with patch("server.db.one", side_effect=rows), patch("server.styles.get"):
            result = clip_words("clip", **draft)
        effective = {**self.clip, **draft}
        self.assertEqual([(s["s"], s["e"]) for s in result["timeline"]],
                         clip_segments(effective, 60))
        return result

    def test_saved_hook(self):
        result = self.preview()
        self.assertEqual(result["timeline"], [
            {"s": 25, "e": 30, "offset": 0}, {"s": 10, "e": 25, "offset": 5}])
        self.assertEqual([(w["seg"], w["i"], w["s"], w["e"]) for w in result["words"]],
                         [(0, 0, 0, .5), (0, 1, 1, 2), (1, 0, 19.5, 20)])

    def test_unsaved_trim_toggle_and_peak(self):
        normal = self.preview(start_s=20, end_s=29, hook_clip_on=False)
        self.assertEqual(normal["words"][0]["s"], 4.5)
        changed = self.preview(start_s=5, end_s=35, peak_s=26)
        self.assertEqual(changed["timeline"][0]["s"], 26)
        self.assertEqual(self.clip["peak_s"], 25)

    def test_compiled_teaser_repeats_source_identity(self):
        segments = json.dumps([{"s": 4, "e": 8}, {"s": 23, "e": 28}])
        result = self.preview(segments=segments)
        self.assertEqual([sg["offset"] for sg in result["timeline"]], [0, 3, 7])
        self.assertEqual([(w["i"], w["t"], w["src_s"], w["s"]) for w in result["words"]],
                         [(0, "edited", 25, 0), (1, "", 26, 1),
                          (0, "edited", 24.5, 8.5), (1, "", 26, 10)])
        self.assertEqual(len(self.preview(segments=segments, peak_s=6)["timeline"]), 2)
