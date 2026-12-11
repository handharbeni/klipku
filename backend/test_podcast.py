import json
from unittest.mock import patch

import podcast


def test_analyze_returns_timestamped_highlights_and_focus_instruction():
    transcript = {
        "words": [
            {"t": "Poin", "s": 2.0, "e": 2.3},
            {"t": "penting.", "s": 2.3, "e": 2.8},
        ]
    }
    response = json.dumps({"highlights": [{"line": 0, "point": "Poin penting"}]})

    with patch.object(podcast, "chat", return_value=response) as chat:
        highlights = podcast.analyze(
            transcript, "groq", "test-model", "test-key", job=None, focus="host",
        )

    assert highlights == [{"s": 2.0, "text": "Poin penting"}]
    assert "Fokus host" in chat.call_args.args[4]


def test_analyze_ignores_highlights_outside_the_current_window():
    transcript = {"words": [{"t": "Poin.", "s": 4.0, "e": 4.5}]}
    response = json.dumps({"highlights": [{"line": 10, "point": "Poin penting"}]})

    with patch.object(podcast, "chat", return_value=response):
        assert podcast.analyze(
            transcript, "groq", "test-model", "test-key", job=None,
        ) == []
