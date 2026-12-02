from types import SimpleNamespace

import tiktok


def test_tiktok_oauth_secret_is_not_returned(monkeypatch):
    stored = {}
    monkeypatch.setattr(tiktok.keys, "get", lambda name: stored.get(name))
    monkeypatch.setattr(
        tiktok.keys, "set_",
        lambda name, value: stored.pop(name, None) if not value else stored.__setitem__(name, value),
    )

    result = tiktok.save_oauth_client("client-key", "client-secret")

    assert result == {
        "configured": True,
        "client_key": "client-key",
        "client_secret_configured": True,
    }
    assert "client-secret" not in result.values()


def test_upload_url_requires_https_tiktok_upload_host():
    assert tiktok._upload_url_valid(
        "https://open-upload.tiktokapis.com/video/?upload_id=abc&upload_token=secret",
    )
    assert tiktok._upload_url_valid(
        "https://upload.us.tiktokapis.com/video/?upload_id=abc",
    )
    assert not tiktok._upload_url_valid("http://open-upload.tiktokapis.com/video/?upload_id=abc")
    assert not tiktok._upload_url_valid("https://attacker.example/video/?upload_id=abc")
    assert not tiktok._upload_url_valid("https://open-upload.tiktokapis.com.evil.example/video/")


def test_send_video_chunks_sequentially_and_records_progress(monkeypatch, tmp_path):
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"abcdefg")
    requests = []
    responses = [
        SimpleNamespace(status_code=206),
        SimpleNamespace(status_code=206),
        SimpleNamespace(status_code=201),
    ]
    updates = []

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def put(self, url, **kwargs):
            requests.append((url, kwargs))
            return responses.pop(0)

    monkeypatch.setattr(tiktok.httpx, "Client", FakeClient)
    monkeypatch.setattr(tiktok.db, "update", lambda *args, **kwargs: updates.append((args, kwargs)))

    tiktok._send_video(
        {"id": "post-1", "tiktok_upload_url": "https://open-upload.tiktokapis.com/video/?id=test"},
        str(source),
        "account-1",
        ["access-token"],
        7,
        3,
        0,
    )

    assert [item[1]["headers"]["Content-Range"] for item in requests] == [
        "bytes 0-2/7", "bytes 3-5/7", "bytes 6-6/7",
    ]
    assert [item[0][2]["tiktok_uploaded_bytes"] for item in updates[:3]] == [3, 6, 7]
    assert updates[-1][0][2]["tiktok_status"] == "processing"
    assert updates[-1][0][2]["tiktok_upload_url"] is None


def test_process_post_marks_inbox_delivery_without_reuploading(monkeypatch):
    updates = []

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(tiktok.httpx, "Client", FakeClient)
    monkeypatch.setattr(tiktok, "_fetch_status", lambda *_args: {"status": "SEND_TO_USER_INBOX"})
    monkeypatch.setattr(tiktok.db, "update", lambda *args, **kwargs: updates.append((args, kwargs)))
    def unexpected_upload(*_args):
        raise AssertionError("inbox delivery must not upload again")

    monkeypatch.setattr(tiktok, "_send_video", unexpected_upload)

    tiktok._process_post({
        "id": "post-1",
        "clip_id": "clip-1",
        "tiktok_account_id": "account-1",
        "tiktok_publish_id": "publish-1",
        "tiktok_upload_url": None,
        "tiktok_uploaded_bytes": 100,
    }, "access-token")

    assert updates[0][0][2]["tiktok_status"] == "inbox"
    assert updates[0][0][2]["tiktok_next_attempt_at"] is None


def test_worker_marks_missing_account_even_without_caption(monkeypatch):
    rows = [
        {"id": "post-no-caption", "social_generated_at": None, "tiktok_account_id": None},
        {"id": "post-no-account", "social_generated_at": "2026-12-01T10:00:00Z",
         "tiktok_account_id": None},
    ]
    updates = []

    monkeypatch.setattr(tiktok.db, "all_", lambda *_args: rows)
    monkeypatch.setattr(tiktok.db, "update", lambda *args, **kwargs: updates.append((args, kwargs)))

    tiktok.process_once()

    assert [(args[1], args[2]["tiktok_status"]) for args, _kwargs in updates] == [
        ("post-no-caption", "needs_account"),
        ("post-no-account", "needs_account"),
    ]


def test_worker_uploads_post_without_caption(monkeypatch):
    rows = [{
        "id": "post-no-caption",
        "social_generated_at": None,
        "tiktok_account_id": "account-1",
    }]
    uploaded = []
    monkeypatch.setattr(tiktok.db, "all_", lambda *_args: rows)
    monkeypatch.setattr(tiktok.keys, "get", lambda _name: "refresh-token")
    monkeypatch.setattr(tiktok, "_claim_upload", lambda _post_id: True)
    monkeypatch.setattr(tiktok, "_access_token", lambda _account_id: "access-token")
    monkeypatch.setattr(
        tiktok, "_process_post",
        lambda post, _token: uploaded.append(post["id"]),
    )

    tiktok.process_once()

    assert uploaded == ["post-no-caption"]
