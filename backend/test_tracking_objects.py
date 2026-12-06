import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tracking  # noqa: E402


def _frame(x):
    frame = np.full((240, 400, 3), 110, dtype=np.uint8)
    cv2.rectangle(frame, (x, 65), (x + 95, 175), (20, 40, 235), -1)
    return frame


def test_saliency_selects_prominent_product_area():
    obj = tracking._salient_object(_frame(155), None, None)

    assert obj is not None
    assert 0.40 <= obj["cx"] <= 0.65
    assert 0.25 <= obj["cy"] <= 0.75
    assert obj["w"] < 0.55
    assert obj["h"] < 0.7


def test_object_tracking_follows_motion_and_uses_focused_crop():
    first = _frame(130)
    obj = tracking._salient_object(first, None, None)
    moved = tracking._salient_object(_frame(150), first, obj)

    assert moved is not None
    assert moved["cx"] > obj["cx"]

    analysis = {
        "tracking_mode": "object",
        "shots": [{"s": 0.0, "e": 3.0, "tracks": [moved]}],
    }
    seg = tracking.layout_segments(analysis, 9 / 16, 400, 240)[0]
    width, height, x, y = seg["boxes"][0]
    assert seg["kind"] == "single"
    assert width < 400
    assert x < moved["cx"] * 400 < x + width
    assert y < moved["cy"] * 240 < y + height


def test_tracking_cache_mode_mismatch_is_not_reused():
    import json
    from pipeline import read_tracking_cache

    analysis = json.dumps({"shots": [], "tracking_mode": "object"})
    assert read_tracking_cache(analysis, "face916", [(0.0, 3.0)], "face") is None
    assert read_tracking_cache(analysis, "face916", [(0.0, 3.0)], "object") is not None
    legacy = json.dumps({"shots": [{"s": 0.0, "e": 3.0, "tracks": []}]})
    assert read_tracking_cache(legacy, "face916", [(0.0, 3.0)], "face") is not None
