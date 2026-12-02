import json

import social_copy


def test_generation_batches_short_clip_excerpts_and_limits_output(monkeypatch):
    captured = {}

    def fake_chat(provider, model, key, system, user, job, **kwargs):
        captured.update(provider=provider, model=model, key=key, user=user, **kwargs)
        return json.dumps({"clips": [{
            "id": "clip-1",
            "caption": "Cerita singkat tentang ide ini.",
            "hashtags": ["kreator", "#video", "shorts"],
        }]})

    monkeypatch.setattr(social_copy, "chat", fake_chat)
    words = [
        {"t": "Topik", "s": 0, "e": 1},
        {"t": "khusus", "s": 1, "e": 2},
        {"t": "di luar klip", "s": 20, "e": 22},
    ]
    clips = [{"id": "clip-1", "start_s": 0, "end_s": 2, "hook_title": "Judul", "segments": "[]"}]

    result = social_copy.generate(clips, words, "groq", "test-model", "test-key")

    assert result["clip-1"]["hashtags"] == "#kreator #video #shorts"
    assert "Topik khusus" in captured["user"]
    assert "di luar klip" not in captured["user"]
    assert captured["max_tokens"] <= 900
    assert captured["key"] == "test-key"


def test_generation_fails_explicitly_when_ai_omits_a_clip(monkeypatch):
    monkeypatch.setattr(social_copy, "chat", lambda *args, **kwargs: '{"clips":[]}')
    clip = {"id": "clip-1", "start_s": 0, "end_s": 2, "segments": "[]"}

    try:
        social_copy.generate([clip], [], "groq", "test-model", "test-key")
    except ValueError as exc:
        assert "tidak menghasilkan" in str(exc)
    else:
        raise AssertionError("missing AI output must not be treated as success")


def test_generation_retries_non_json_response_without_json_mode(monkeypatch):
    calls = []

    def fake_chat(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return ""
        return json.dumps({"clips": [{
            "id": "clip-1",
            "caption": "Cerita singkat tentang ide ini.",
            "hashtags": ["kreator", "video", "shorts"],
        }]})

    monkeypatch.setattr(social_copy, "chat", fake_chat)
    clip = {"id": "clip-1", "start_s": 0, "end_s": 2, "segments": "[]"}

    result = social_copy.generate([clip], [], "groq", "test-model", "test-key")

    assert result["clip-1"]["caption"] == "Cerita singkat tentang ide ini."
    assert calls[0]["max_tokens"] >= 400
    assert calls[1]["json_mode"] is False
