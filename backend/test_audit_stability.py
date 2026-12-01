"""Tests for audit stability fixes: fail-closed updater, concurrent rerender guard,
and aggregate failure reporting.

Run: cd backend && python -m pytest test_audit_stability.py -v
"""
import hashlib
import threading
import types
from unittest.mock import MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# 1. app_update: fail closed when checksum missing / unverified
# ---------------------------------------------------------------------------

class TestUpdaterFailClosed:
    """The updater must refuse to install when checksum cannot be verified."""

    def test_parse_checksum_match(self):
        """_parse_checksum returns correct hash when filename matches."""
        from app_update import _parse_checksum
        text = "aabbccdd" * 8 + "  installer.exe\n" + "11223344" * 8 + "  other.dmg\n"
        assert _parse_checksum(text, "installer.exe") == "aabbccdd" * 8
        assert _parse_checksum(text, "other.dmg") == "11223344" * 8

    def test_parse_checksum_no_match(self):
        """_parse_checksum returns None when filename is absent from checksum file."""
        from app_update import _parse_checksum
        text = "aabbccdd" * 8 + "  installer.exe\n"
        assert _parse_checksum(text, "missing.exe") is None

    def test_download_fails_no_checksum_urls(self, tmp_path):
        """Download must fail when no checksum URLs exist at all."""
        from app_update import _download_worker, _state, _lock

        fake_content = b"hello-installer"
        sha_hex = hashlib.sha256(fake_content).hexdigest()

        info = {
            "asset_url": "https://github.com/fake/releases/download/v1/app.exe",
            "asset_name": "app.exe",
            "asset_size": len(fake_content),
            "checksum_url": None,
            "checksum_urls": [],
        }

        # Mock httpx.stream to deliver fake installer bytes
        class FakeResponse:
            status_code = 200
            headers = {"content-length": str(len(fake_content))}
            def iter_bytes(self, chunk_size):
                yield fake_content
            def raise_for_status(self):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass

        import app_update
        app_update.UPDATES_DIR = tmp_path
        app_update._cancel.clear()

        with patch.object(app_update.httpx, "stream", return_value=FakeResponse()):
            _download_worker(info, "1.0.0")

        with _lock:
            assert _state["state"] == "error"
            assert "checksum" in _state["error"].lower() or "keamanan" in _state["error"].lower()

    def test_download_fails_checksum_not_found_in_file(self, tmp_path):
        """Download must fail when checksum file exists but doesn't contain our asset."""
        import app_update
        from app_update import _download_worker, _state, _lock

        fake_content = b"hello-installer-v2"

        info = {
            "asset_url": "https://github.com/fake/releases/download/v1/app.exe",
            "asset_name": "app.exe",
            "asset_size": len(fake_content),
            "checksum_url": "https://github.com/fake/releases/download/v1/SHA256SUMS.txt",
            "checksum_urls": ["https://github.com/fake/releases/download/v1/SHA256SUMS.txt"],
        }

        class FakeStreamResponse:
            status_code = 200
            headers = {"content-length": str(len(fake_content))}
            def iter_bytes(self, chunk_size):
                yield fake_content
            def raise_for_status(self):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass

        # Checksum file lists a different file, not app.exe
        checksum_text = "ff" * 32 + "  other_app.dmg\n"
        fake_checksum_resp = MagicMock()
        fake_checksum_resp.status_code = 200
        fake_checksum_resp.text = checksum_text
        fake_checksum_resp.raise_for_status = MagicMock()

        app_update.UPDATES_DIR = tmp_path
        app_update._cancel.clear()

        with patch.object(app_update.httpx, "stream", return_value=FakeStreamResponse()), \
             patch.object(app_update.httpx, "get", return_value=fake_checksum_resp):
            _download_worker(info, "1.0.0")

        with _lock:
            assert _state["state"] == "error"
            assert "checksum" in _state["error"].lower() or "keamanan" in _state["error"].lower()

    def test_download_fails_checksum_mismatch(self, tmp_path):
        """Download must fail when checksum doesn't match (unchanged behaviour)."""
        import app_update
        from app_update import _download_worker, _state, _lock

        fake_content = b"real-installer-bytes"

        info = {
            "asset_url": "https://github.com/fake/releases/download/v1/app.exe",
            "asset_name": "app.exe",
            "asset_size": len(fake_content),
            "checksum_url": "https://github.com/fake/releases/download/v1/SHA256SUMS.txt",
            "checksum_urls": ["https://github.com/fake/releases/download/v1/SHA256SUMS.txt"],
        }

        class FakeStreamResponse:
            status_code = 200
            headers = {"content-length": str(len(fake_content))}
            def iter_bytes(self, chunk_size):
                yield fake_content
            def raise_for_status(self):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass

        # Checksum file has wrong hash for app.exe
        wrong_hash = "00" * 32
        checksum_text = f"{wrong_hash}  app.exe\n"
        fake_checksum_resp = MagicMock()
        fake_checksum_resp.status_code = 200
        fake_checksum_resp.text = checksum_text
        fake_checksum_resp.raise_for_status = MagicMock()

        app_update.UPDATES_DIR = tmp_path
        app_update._cancel.clear()

        with patch.object(app_update.httpx, "stream", return_value=FakeStreamResponse()), \
             patch.object(app_update.httpx, "get", return_value=fake_checksum_resp):
            _download_worker(info, "1.0.0")

        with _lock:
            assert _state["state"] == "error"
            assert "checksum" in _state["error"].lower() or "tidak cocok" in _state["error"].lower()

    def test_download_succeeds_with_valid_checksum(self, tmp_path):
        """Download must succeed when checksum matches."""
        import app_update
        from app_update import _download_worker, _state, _lock

        fake_content = b"valid-installer-data-here"
        correct_hash = hashlib.sha256(fake_content).hexdigest()

        info = {
            "asset_url": "https://github.com/fake/releases/download/v1/app.exe",
            "asset_name": "app.exe",
            "asset_size": len(fake_content),
            "checksum_url": "https://github.com/fake/releases/download/v1/SHA256SUMS.txt",
            "checksum_urls": ["https://github.com/fake/releases/download/v1/SHA256SUMS.txt"],
        }

        class FakeStreamResponse:
            status_code = 200
            headers = {"content-length": str(len(fake_content))}
            def iter_bytes(self, chunk_size):
                yield fake_content
            def raise_for_status(self):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass

        checksum_text = f"{correct_hash}  app.exe\n"
        fake_checksum_resp = MagicMock()
        fake_checksum_resp.status_code = 200
        fake_checksum_resp.text = checksum_text
        fake_checksum_resp.raise_for_status = MagicMock()

        app_update.UPDATES_DIR = tmp_path
        app_update._cancel.clear()

        with patch.object(app_update.httpx, "stream", return_value=FakeStreamResponse()), \
             patch.object(app_update.httpx, "get", return_value=fake_checksum_resp):
            _download_worker(info, "1.0.0")

        with _lock:
            assert _state["state"] == "ready"
            assert _state["installer_path"] is not None


# ---------------------------------------------------------------------------
# 2. pipeline: concurrent rerender guard
# ---------------------------------------------------------------------------

class TestConcurrentRerenderGuard:
    """render_again must refuse to replace a Job for a session that is still active."""

    def setup_method(self):
        """Set up minimal mocks for pipeline module globals."""
        import pipeline
        self._orig_jobs = pipeline._jobs.copy()
        self._orig_q = pipeline._q

    def teardown_method(self):
        import pipeline
        pipeline._jobs.clear()
        pipeline._jobs.update(self._orig_jobs)

    def test_rerender_blocked_while_active(self):
        """render_again raises when session has an active (non-cancelled) Job
        and the DB stage indicates it's still processing."""
        import pipeline
        from proc import Job

        sid = "test-session-active"
        active_job = Job()  # not cancelled
        pipeline._jobs[sid] = active_job

        # Mock db.one to report the session is in 'render' stage
        with patch.object(pipeline.db, "one", return_value={"stage": "render"}):
            with pytest.raises(RuntimeError, match="masih dalam proses"):
                pipeline.render_again(sid)

        # The original job must NOT have been replaced
        assert pipeline._jobs[sid] is active_job

    def test_cancelled_job_cannot_be_replaced_until_worker_finishes(self):
        import pipeline
        from proc import Job

        sid = "test-session-cancelled"
        job = Job()
        job.cancel()
        pipeline._jobs[sid] = job
        with pytest.raises(pipeline.SessionBusy):
            pipeline.render_again(sid)
        assert pipeline._jobs[sid] is job

    def test_rerender_registers_job_before_it_starts(self):
        import pipeline

        sid = "test-session-new"
        with patch.object(pipeline.db, "update"), patch.object(pipeline._q, "put") as put:
            pipeline.render_again(sid)
            with pytest.raises(pipeline.SessionBusy):
                pipeline.render_again(sid)
        assert sid in pipeline._jobs
        assert put.call_count == 1


# ---------------------------------------------------------------------------
# 3. pipeline: aggregate failure reporting
# ---------------------------------------------------------------------------

class TestAggregateFailureReporting:
    """When all clips fail, the session stage must be 'error', not 'done'."""

    def _make_clip(self, cid, rank=1, status="pending"):
        return {
            "id": cid, "session_id": "s1", "rank": rank,
            "start_s": 0, "end_s": 10, "hook_title": "test",
            "format": "landscape", "subtitle_on": 1,
            "gaming_split": 0.4, "resolution": "720p",
            "face_tracking": 0, "gaming_crop": "{}",
            "caption_style_id": "builtin-tegas-kuning",
            "title_overlay": 0, "hook_clip_on": 0,
            "peak_s": None, "segments": "[]",
            "output_path": None, "status": status,
            "error": None,
        }

    @staticmethod
    def _render_patches(pipeline, fake_db_one, clips, fake_update, render_side_effect):
        """Common set of patches for _run_render tests."""
        import pathlib
        from unittest.mock import PropertyMock

        fake_out_path = MagicMock()
        fake_out_path.name = "clip.mp4"

        fake_result_dir = MagicMock()
        fake_result_dir.__truediv__ = MagicMock(return_value=fake_out_path)
        fake_result_dir.mkdir = MagicMock()

        fake_work = MagicMock()
        fake_work.mkdir = MagicMock()

        return [
            patch.object(pipeline.db, "one", side_effect=fake_db_one),
            patch.object(pipeline.db, "all_", return_value=clips),
            patch.object(pipeline.db, "update", side_effect=fake_update),
            patch.object(pipeline, "emit"),
            patch.object(pipeline, "log_line"),
            patch.object(pipeline, "progress"),
            patch.object(pipeline, "render_clip", side_effect=render_side_effect),
            patch.object(pipeline, "result_dir", return_value=fake_result_dir),
            patch.object(pipeline, "work_dir", return_value=fake_work),
            patch.object(pipeline, "watermark_settings", return_value={}),
            patch("scheduling.schedule_session", return_value={"scheduled": 0, "skipped": []}),
            patch.object(pipeline, "clip_segments", return_value=[(0, 10)]),
            patch.object(pathlib.Path, "exists", return_value=True),
        ]

    def test_all_clips_fail_sets_session_error(self):
        """When every clip fails to render, session stage must be 'error'."""
        import pipeline

        sid = "s-all-fail"
        from proc import Job
        job = Job()

        clips = [self._make_clip(f"c{i}", rank=i) for i in range(1, 4)]
        session = {
            "id": sid, "source_path": "/fake/video.mp4",
            "output_dir": "/tmp/test-out", "width": 1920,
            "height": 1080, "duration_s": 60, "title": "t",
            "created_at": "2024-01-01T00:00:00Z",
        }

        updates_captured = {}

        def fake_update(table, id_, fields, key="id"):
            if table == "clips":
                next(clip for clip in clips if clip["id"] == id_).update(fields)
            if table == "sessions" and "stage" in fields:
                updates_captured["stage"] = fields["stage"]
                updates_captured["error"] = fields.get("error")

        def fake_db_one(sql, args=()):
            if "COUNT(*)" in sql:
                return {"total": len(clips), "failed": sum(clip["status"] == "failed" for clip in clips)}
            if "transcripts" in sql:
                return {"words": "[]"}
            if "sessions" in sql:
                return session
            return None

        patches = self._render_patches(
            pipeline, fake_db_one, clips, fake_update,
            render_side_effect=RuntimeError("codec error"),
        )
        from contextlib import ExitStack
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            pipeline._run_render(sid, None, job, info={"width": 1920, "height": 1080})

        assert updates_captured["stage"] == "error"
        assert "semua" in updates_captured["error"].lower() or "3" in updates_captured["error"]

    def test_partial_failure_sets_done_with_error(self):
        """When some clips fail, session stage is 'done' with failure count."""
        import pipeline

        sid = "s-partial-fail"
        from proc import Job
        job = Job()

        clips = [self._make_clip(f"c{i}", rank=i) for i in range(1, 4)]
        session = {
            "id": sid, "source_path": "/fake/video.mp4",
            "output_dir": "/tmp/test-out", "width": 1920,
            "height": 1080, "duration_s": 60, "title": "t",
            "created_at": "2024-01-01T00:00:00Z",
        }

        call_count = [0]
        updates_captured = {}

        def fake_render_clip(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 2:
                raise RuntimeError("codec error")
            return MagicMock()

        def fake_update(table, id_, fields, key="id"):
            if table == "clips":
                next(clip for clip in clips if clip["id"] == id_).update(fields)
            if table == "sessions" and "stage" in fields:
                updates_captured["stage"] = fields["stage"]
                updates_captured["error"] = fields.get("error")

        def fake_db_one(sql, args=()):
            if "COUNT(*)" in sql:
                return {"total": len(clips), "failed": sum(clip["status"] == "failed" for clip in clips)}
            if "transcripts" in sql:
                return {"words": "[]"}
            if "sessions" in sql:
                return session
            return None

        patches = self._render_patches(
            pipeline, fake_db_one, clips, fake_update,
            render_side_effect=fake_render_clip,
        )
        from contextlib import ExitStack
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            pipeline._run_render(sid, None, job, info={"width": 1920, "height": 1080})

        assert updates_captured["stage"] == "done"
        assert updates_captured["error"] is not None
        assert "1" in updates_captured["error"]  # 1 clip failed

    def test_all_success_sets_done_no_error(self):
        """When all clips succeed, session stage is 'done' with no error."""
        import pipeline

        sid = "s-all-ok"
        from proc import Job
        job = Job()

        clips = [self._make_clip(f"c{i}", rank=i) for i in range(1, 3)]
        session = {
            "id": sid, "source_path": "/fake/video.mp4",
            "output_dir": "/tmp/test-out", "width": 1920,
            "height": 1080, "duration_s": 60, "title": "t",
            "created_at": "2024-01-01T00:00:00Z",
        }

        updates_captured = {}

        def fake_update(table, id_, fields, key="id"):
            if table == "clips":
                next(clip for clip in clips if clip["id"] == id_).update(fields)
            if table == "sessions" and "stage" in fields:
                updates_captured["stage"] = fields["stage"]
                updates_captured["error"] = fields.get("error")

        def fake_db_one(sql, args=()):
            if "COUNT(*)" in sql:
                return {"total": len(clips), "failed": sum(clip["status"] == "failed" for clip in clips)}
            if "transcripts" in sql:
                return {"words": "[]"}
            if "sessions" in sql:
                return session
            return None

        patches = self._render_patches(
            pipeline, fake_db_one, clips, fake_update,
            render_side_effect=lambda *a, **kw: MagicMock(),
        )
        from contextlib import ExitStack
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            pipeline._run_render(sid, None, job, info={"width": 1920, "height": 1080})

        assert updates_captured["stage"] == "done"
        assert updates_captured["error"] is None
