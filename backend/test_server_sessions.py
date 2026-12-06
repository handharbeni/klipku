import server


def test_create_session_normalizes_current_sources(monkeypatch):
    received = {}

    def create_session(params):
        received.update(params)
        return {"id": "test-session"}

    monkeypatch.setattr(server.pipeline, "create_session", create_session)
    monkeypatch.setattr(server.db, "one", lambda *_args, **_kwargs: {
        "id": "niche-test",
        "platforms": '["youtube"]',
        "schedules": '{"youtube":[{"day":0,"time":"09:00"}]}',
    })
    body = server.SessionIn(niche_id="niche-test", sources=[server.SourceIn(url=" https://example.com/video ")])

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
    monkeypatch.setattr(server.db, "one", lambda *_args, **_kwargs: {
        "id": "niche-test",
        "platforms": '["youtube"]',
        "schedules": '{"youtube":[{"day":0,"time":"09:00"}]}',
    })
    body = server.SessionIn(niche_id="niche-test", urls=[" https://example.com/one ", "https://example.com/two"])

    server.create_session(body)

    assert received["sources"] == [
        {"url": "https://example.com/one", "file_path": None},
        {"url": "https://example.com/two", "file_path": None},
    ]


def test_create_session_accepts_all_and_viral_count_sentinels(monkeypatch):
    received = []
    monkeypatch.setattr(server.pipeline, "create_session", lambda params: received.append(params) or {"id": "test"})
    monkeypatch.setattr(server.db, "one", lambda *_args, **_kwargs: {
        "id": "niche-test",
        "platforms": '["youtube"]',
        "schedules": '{"youtube":[{"day":0,"time":"09:00"}]}',
    })

    for count in (0, "-"):
        server.create_session(server.SessionIn(
            niche_id="niche-test", url="https://example.com/video", clip_count=count, face_tracking=False,
        ))

    assert [params["clip_count"] for params in received] == [0, "-"]
    assert all(params["face_tracking"] is False for params in received)


def test_publishing_records_platforms_for_rendered_clip(monkeypatch):
    updates = []
    monkeypatch.setattr(server.db, "all_", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(server.db, "one", lambda sql, args=(): (
        {"id": args[0], "status": "done"} if "SELECT id, status" in sql
        else {"publish_status": "posted", "posted_platforms": '["youtube","tiktok"]'}
    ))
    monkeypatch.setattr(server.db, "update", lambda *args, **kwargs: updates.append(args))

    result = server.update_publishing(
        "clip-1", server.PublishingPatch(status="posted", platforms=["youtube", "tiktok"])
    )

    assert result["publish_status"] == "posted"
    assert updates[0][2]["publish_status"] == "posted"
    assert updates[0][2]["posted_platforms"] == '["youtube", "tiktok"]'


def test_publishing_rejects_unrendered_clip(monkeypatch):
    monkeypatch.setattr(server.db, "one", lambda *_args, **_kwargs: {"id": "clip-1", "status": "pending"})

    try:
        server.update_publishing("clip-1", server.PublishingPatch(status="ready"))
    except server.HTTPException as exc:
        assert exc.status_code == 400
    else:
        raise AssertionError("unrendered clips must not be marked ready")


def test_create_session_rejects_niche_without_scheduled_platform(monkeypatch):
    monkeypatch.setattr(server.db, "one", lambda *_args, **_kwargs: {
        "id": "niche-test", "platforms": '["youtube"]', "schedules": "{}",
    })
    body = server.SessionIn(niche_id="niche-test", urls=["https://example.com/video"])

    try:
        server.create_session(body)
    except server.HTTPException as exc:
        assert exc.status_code == 400
        assert "slot jadwal" in exc.detail
    else:
        raise AssertionError("niche must have at least one configured posting slot")


def test_check_duplicate_sources_matches_single_and_multi_source_sessions(monkeypatch):
    rows = [
        {
            "id": "session-one",
            "title": "Video satu",
            "source_url": "https://example.com/one",
            "source_path": None,
            "opts": '{"sources":[{"url":"https://example.com/two"}]}',
            "created_at": "2026-01-02T00:00:00Z",
        },
        {
            "id": "session-file",
            "title": "File lokal",
            "source_url": None,
            "source_path": "/videos/source.mp4",
            "opts": "{}",
            "created_at": "2026-01-01T00:00:00Z",
        },
    ]
    monkeypatch.setattr(server.db, "all_", lambda *_args, **_kwargs: rows)
    body = server.DuplicateCheckIn(sources=[
        server.SourceIn(url=" https://example.com/two "),
        server.SourceIn(file_path="/videos/source.mp4"),
        server.SourceIn(url="https://example.com/new"),
    ])

    result = server.check_duplicate_sources(body)

    assert [item["session_id"] for item in result["duplicates"]] == ["session-one", "session-file"]
    assert [item["source"] for item in result["duplicates"]] == [
        "https://example.com/two",
        "/videos/source.mp4",
    ]
