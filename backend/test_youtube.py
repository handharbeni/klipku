import sqlite3
from types import SimpleNamespace

import youtube


def test_video_metadata_uses_caption_and_private_publish_time():
    payload = youtube._video_metadata({
        "hook_title": "  A useful hook  ",
        "social_caption": "Description",
        "social_hashtags": "#shorts #Klipku",
        "rank": 2,
    }, "2026-12-01T10:00:00Z")

    assert payload["snippet"]["title"] == "A useful hook"
    assert payload["snippet"]["description"] == "Description\n\n#shorts #Klipku"
    assert payload["snippet"]["tags"] == ["shorts", "Klipku"]
    assert payload["status"] == {
        "privacyStatus": "private",
        "publishAt": "2026-12-01T10:00:00Z",
    }


def test_upload_file_resumes_in_chunks_and_returns_video_id(monkeypatch, tmp_path):
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"abcdefg")
    requests = []
    responses = [
        SimpleNamespace(status_code=200, is_error=False,
                        headers={"Location": "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=test"}),
        SimpleNamespace(status_code=308, headers={"Range": "bytes=0-2"}),
        SimpleNamespace(status_code=308, headers={"Range": "bytes=0-5"}),
        SimpleNamespace(status_code=201, json=lambda: {"id": "video-123"}),
    ]

    def fake_request(_client, method, url, account_id, token_box, **kwargs):
        requests.append((method, url, account_id, kwargs))
        return responses.pop(0)

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(youtube, "CHUNK_SIZE", 3)
    monkeypatch.setattr(youtube.httpx, "Client", lambda **_kwargs: FakeClient())
    monkeypatch.setattr(youtube, "_authorized_request", fake_request)
    monkeypatch.setattr(youtube.db, "update", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(youtube, "_ensure_publish_lead", lambda post: post)

    result = youtube._upload_file(
        {"id": "post-1", "scheduled_at": "2026-12-01T10:00:00Z"},
        {"output_path": str(source), "hook_title": "Hook", "rank": 1},
        "account-1",
        ["access-token"],
    )

    assert result["id"] == "video-123"
    assert requests[0][3]["params"]["uploadType"] == "resumable"
    assert [item[3]["headers"]["Content-Range"] for item in requests[1:]] == [
        "bytes 0-2/7", "bytes 3-5/7", "bytes 6-6/7",
    ]


def test_completed_upload_session_is_recovered_before_moving_expired_schedule(monkeypatch, tmp_path):
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"finished")

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(youtube.httpx, "Client", lambda **_kwargs: FakeClient())
    monkeypatch.setattr(
        youtube, "_resume_offset",
        lambda *_args: (8, {"id": "already-uploaded"}),
    )
    def unexpected_reschedule(*_args):
        raise AssertionError("must recover completed session first")

    monkeypatch.setattr(youtube, "_ensure_publish_lead", unexpected_reschedule)

    result = youtube._upload_file(
        {
            "id": "post-1",
            "scheduled_at": "2020-01-01T10:00:00Z",
            "youtube_session_url": "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=test",
        },
        {"output_path": str(source)},
        "account-1",
        ["access-token"],
    )

    assert result == {"id": "already-uploaded"}


def test_upload_session_url_rejects_non_google_hosts():
    assert youtube._upload_session_url(
        "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=abc",
    )
    assert not youtube._upload_session_url(
        "https://attacker.example/upload/youtube/v3/videos?upload_id=abc",
    )


def test_worker_marks_missing_channel_even_without_caption(monkeypatch):
    rows = [
        {"id": "post-no-caption", "social_generated_at": None, "youtube_account_id": None},
        {"id": "post-with-caption", "social_generated_at": "2026-12-01T09:00:00Z",
         "youtube_account_id": None},
    ]
    updates = []

    def fake_all(sql, _args=()):
        if "youtube_status IN ('pending','uploading')" in sql:
            return rows
        return []

    monkeypatch.setattr(youtube.db, "all_", fake_all)
    monkeypatch.setattr(youtube.db, "update", lambda *args: updates.append(args))

    youtube.process_once()

    assert [(args[1], args[2]["youtube_status"]) for args in updates] == [
        ("post-no-caption", "needs_account"),
        ("post-with-caption", "needs_account"),
    ]


def test_worker_uploads_post_without_caption(monkeypatch):
    rows = [{
        "id": "post-no-caption",
        "social_generated_at": None,
        "youtube_account_id": "account-1",
    }]
    uploaded = []

    def fake_all(sql, _args=()):
        if "youtube_status IN ('pending','uploading')" in sql:
            return rows
        return []

    monkeypatch.setattr(youtube.db, "all_", fake_all)
    monkeypatch.setattr(youtube.keys, "get", lambda _name: "refresh-token")
    monkeypatch.setattr(youtube, "_claim_upload", lambda _post_id: True)
    monkeypatch.setattr(youtube, "_publish_post", lambda post: uploaded.append(post["id"]))

    youtube.process_once()

    assert uploaded == ["post-no-caption"]


def test_oauth_client_secret_is_never_returned(monkeypatch):
    stored = {}
    monkeypatch.setattr(youtube.keys, "get", lambda name: stored.get(name))
    monkeypatch.setattr(
        youtube.keys, "set_",
        lambda name, value: stored.pop(name, None) if not value else stored.__setitem__(name, value),
    )

    result = youtube.save_oauth_client("client-id", "client-secret")

    assert result == {
        "configured": True,
        "client_id": "client-id",
        "client_secret_configured": True,
    }
    assert "client-secret" not in result.values()


def test_upload_claim_waits_until_clip_render_is_complete(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE sessions (id TEXT PRIMARY KEY, stage TEXT);
        CREATE TABLE clips (id TEXT PRIMARY KEY, session_id TEXT, status TEXT);
        CREATE TABLE scheduled_posts (
            id TEXT PRIMARY KEY, clip_id TEXT, platform TEXT, status TEXT,
            youtube_status TEXT, youtube_error TEXT, updated_at TEXT
        );
        INSERT INTO sessions VALUES ('session-1', 'queued');
        INSERT INTO clips VALUES ('clip-1', 'session-1', 'done');
        INSERT INTO scheduled_posts VALUES (
            'post-1', 'clip-1', 'youtube', 'scheduled', 'pending', NULL, ''
        );
    """)
    monkeypatch.setattr(youtube.db, "conn", lambda: conn)

    assert not youtube._claim_upload("post-1")

    conn.execute("UPDATE sessions SET stage='done' WHERE id='session-1'")
    conn.execute("UPDATE clips SET status='rendering' WHERE id='clip-1'")
    conn.commit()
    assert not youtube._claim_upload("post-1")

    conn.execute("UPDATE clips SET status='done' WHERE id='clip-1'")
    conn.commit()
    assert youtube._claim_upload("post-1")
