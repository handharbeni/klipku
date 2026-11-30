import server


def test_create_session_normalizes_current_sources(monkeypatch):
    received = {}

    def create_session(params):
        received.update(params)
        return {"id": "test-session"}

    monkeypatch.setattr(server.pipeline, "create_session", create_session)
    body = server.SessionIn(sources=[server.SourceIn(url=" https://example.com/video ")])

    result = server.create_session(body)

    assert result == {"id": "test-session"}
    assert received["sources"] == [{"url": "https://example.com/video", "file_path": None}]
    assert received["urls"] == ["https://example.com/video"]


def test_create_session_keeps_legacy_url_list_support(monkeypatch):
    received = {}

    def create_session(params):
        received.update(params)
        return {"id": "test-session"}

    monkeypatch.setattr(server.pipeline, "create_session", create_session)
    body = server.SessionIn(urls=[" https://example.com/one ", "https://example.com/two"])

    server.create_session(body)

    assert received["sources"] == [
        {"url": "https://example.com/one", "file_path": None},
        {"url": "https://example.com/two", "file_path": None},
    ]
