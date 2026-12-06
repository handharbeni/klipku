import json
from unittest.mock import patch

import detect


def _transcript():
    return {
        "words": [
            {"t": f"kata{i}.", "s": i * 2.0, "e": i * 2.0 + 1.0}
            for i in range(45)
        ]
    }


def _response():
    clips = []
    for start, end, score in [(0, 10, 70), (15, 25, 85), (30, 40, 95)]:
        clips.append({
            "start": start, "end": end, "peak": start + 5,
            "hook": score, "flow": score, "value": score,
            "title": f"Momen {start}", "reason": "Poin utama",
        })
    return json.dumps({"clips": clips})


def _detect(clip_count, clip_mode="count", **kwargs):
    with patch.object(detect, "chat", return_value=_response()):
        return detect.detect(
            _transcript(), 100, clip_count, "30", "groq", "test-model", "test-key",
            job=None, emit=lambda *_args, **_kwargs: None, clip_mode=clip_mode, **kwargs,
        )


def test_all_mode_returns_all_non_overlapping_moments_and_searches_products():
    with patch.object(detect, "chat", return_value=_response()) as chat:
        clips = detect.detect(
            _transcript(), 100, 1, "30", "groq", "test-model", "test-key",
            job=None, emit=lambda *_args, **_kwargs: None, clip_mode="all",
            product_hint="Klipku",
        )

    assert len(clips) == 3
    assert "semua poin penting" in chat.call_args.args[3]
    assert "Klipku" in chat.call_args.args[4]


def test_viral_mode_selects_only_highest_scoring_clip():
    clips = _detect(clip_count=8, clip_mode="viral")

    assert len(clips) == 1
    assert clips[0]["score_total"] == 95


def test_fixed_count_mode_keeps_requested_limit():
    assert len(_detect(clip_count=2)) == 2
