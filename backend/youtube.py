"""OAuth, resumable uploads, and scheduled publishing for YouTube."""
import base64
import hashlib
import html
import json
import logging
import mimetypes
import os
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

import config
import db
import keys
import scheduling

log = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API_ROOT = "https://www.googleapis.com/youtube/v3"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload "
    "https://www.googleapis.com/auth/youtube.readonly"
)
CHUNK_SIZE = 8 * 1024 * 1024
MIN_PUBLISH_LEAD = timedelta(minutes=30)
_flows = {}
_flow_lock = threading.Lock()
_worker_lock = threading.Lock()
_worker_started = False


class OAuthError(RuntimeError):
    pass


class NeedsAuthorization(OAuthError):
    pass


class PermanentUploadError(RuntimeError):
    pass


def _client_credentials():
    client_id = keys.get("youtube_oauth_client_id")
    client_secret = keys.get("youtube_oauth_client_secret")
    if not client_id or not client_secret:
        raise OAuthError("Tambahkan OAuth Client ID dan Client Secret di Pengaturan.")
    return client_id, client_secret


def oauth_client_status():
    client_id = keys.get("youtube_oauth_client_id")
    client_secret = keys.get("youtube_oauth_client_secret")
    return {
        "configured": bool(client_id and client_secret),
        "client_id": client_id or "",
        "client_secret_configured": bool(client_secret),
    }


def save_oauth_client(client_id, client_secret):
    client_id = (client_id or "").strip()
    client_secret = (client_secret or "").strip()
    old_id = keys.get("youtube_oauth_client_id")
    old_secret = keys.get("youtube_oauth_client_secret")
    if not client_id and not client_secret:
        try:
            keys.set_("youtube_oauth_client_id", "")
            keys.set_("youtube_oauth_client_secret", "")
        except Exception:
            keys.set_("youtube_oauth_client_id", old_id or "")
            keys.set_("youtube_oauth_client_secret", old_secret or "")
            raise
        return oauth_client_status()
    if client_id and not client_secret and client_id == old_id and old_secret:
        client_secret = old_secret
    if not client_id or not client_secret:
        raise ValueError("Client ID dan Client Secret harus diisi bersama.")
    try:
        keys.set_("youtube_oauth_client_id", client_id)
        keys.set_("youtube_oauth_client_secret", client_secret)
    except Exception:
        keys.set_("youtube_oauth_client_id", old_id or "")
        keys.set_("youtube_oauth_client_secret", old_secret or "")
        raise
    return oauth_client_status()


def _flow_result(flow_id, status, **fields):
    with _flow_lock:
        flow = _flows.get(flow_id)
        if flow:
            flow.update(status=status, **fields)


def _exchange_code(code, redirect_uri, verifier, flow):
    client_id, client_secret = _client_credentials()
    response = httpx.post(
        TOKEN_URL,
        data={
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        },
        timeout=30,
    )
    if response.is_error:
        detail = response.json().get("error_description", "Google menolak otorisasi")
        raise OAuthError(f"OAuth YouTube gagal: {detail}")
    token = response.json()
    access_token = token.get("access_token")
    if not access_token:
        raise OAuthError("Google tidak mengembalikan access token.")

    channel_response = httpx.get(
        f"{API_ROOT}/channels",
        params={"part": "id,snippet", "mine": "true", "maxResults": 50},
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30,
    )
    if channel_response.is_error:
        raise OAuthError("Tidak bisa membaca channel YouTube dari akun ini.")
    channels = channel_response.json().get("items", [])
    if not channels:
        raise OAuthError("Tidak ada channel YouTube pada akun Google yang dipilih.")
    if len(channels) > 1:
        raise OAuthError(
            "Akun Google ini mengembalikan beberapa channel. Versi ini memerlukan satu channel "
            "per akun Google agar video tidak terkirim ke channel yang salah."
        )
    channel = channels[0]
    channel_id = channel.get("id")
    title = channel.get("snippet", {}).get("title") or "YouTube"
    if not channel_id:
        raise OAuthError("Google tidak mengembalikan ID channel YouTube.")

    existing = db.one("SELECT id FROM youtube_accounts WHERE channel_id=?", (channel_id,))
    account_id = existing["id"] if existing else db.new_id()
    refresh_token = token.get("refresh_token") or keys.get(f"youtube_refresh_{account_id}")
    if not refresh_token:
        raise OAuthError("Google tidak memberikan refresh token. Coba hubungkan ulang dan setujui akses.")

    previous_token = keys.get(f"youtube_refresh_{account_id}")
    conn = db.conn()
    conn.execute("BEGIN IMMEDIATE")
    previous_account_id = None
    try:
        current_niche = conn.execute(
            "SELECT youtube_account_id FROM niches WHERE id=?",
            (flow["niche_id"],),
        ).fetchone()
        if not current_niche:
            raise OAuthError("Niche tidak ditemukan.")
        previous_account_id = current_niche["youtube_account_id"]
        if current_niche["youtube_account_id"] != account_id:
            already_uploaded = conn.execute(
                "SELECT id FROM scheduled_posts WHERE niche_id=? AND platform='youtube' "
                "AND status='scheduled' AND (youtube_status='uploading' OR youtube_session_url IS NOT NULL OR "
                "(youtube_video_id IS NOT NULL AND youtube_status!='published')) LIMIT 1",
                (flow["niche_id"],),
            ).fetchone()
            if already_uploaded:
                raise OAuthError(
                    "Niche memiliki video privat yang menunggu jadwal. "
                    "Tunggu sampai dipublikasikan sebelum mengganti channel."
                )
        keys.set_(f"youtube_refresh_{account_id}", refresh_token)
        ts = db.now()
        if existing:
            conn.execute(
                "UPDATE youtube_accounts SET channel_title=?, updated_at=? WHERE id=?",
                (title, ts, account_id),
            )
        else:
            conn.execute(
                "INSERT INTO youtube_accounts(id, channel_id, channel_title, created_at, updated_at) "
                "VALUES(?,?,?,?,?)",
                (account_id, channel_id, title, ts, ts),
            )
        updated = conn.execute(
            "UPDATE niches SET youtube_account_id=?, updated_at=? WHERE id=?",
            (account_id, ts, flow["niche_id"]),
        )
        if updated.rowcount == 0:
            raise OAuthError("Niche tidak ditemukan.")
        conn.execute(
            "UPDATE scheduled_posts SET youtube_status='pending', youtube_session_url=NULL, "
            "youtube_uploaded_bytes=0, youtube_attempts=0, youtube_next_attempt_at=NULL, "
            "youtube_error=NULL, updated_at=? WHERE niche_id=? AND platform='youtube' "
            "AND status='scheduled' AND youtube_video_id IS NULL "
            "AND youtube_status IN ('uploading','needs_account','needs_auth')",
            (ts, flow["niche_id"]),
        )
        conn.execute(
            "UPDATE scheduled_posts SET youtube_status=CASE "
            "WHEN youtube_video_id IS NULL THEN 'pending' ELSE 'uploaded' END, youtube_error=NULL, "
            "youtube_next_attempt_at=NULL WHERE niche_id=? AND platform='youtube' "
            "AND status='scheduled' AND youtube_status IN ('needs_account','needs_auth')",
            (flow["niche_id"],),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        keys.set_(f"youtube_refresh_{account_id}", previous_token or "")
        raise

    if previous_account_id != account_id:
        cleanup_account_if_unused(previous_account_id)
    _flow_result(
        flow["id"], "connected",
        channel_title=title, channel_id=channel_id,
    )


def start_connect(niche_id):
    if config.WEB:
        raise OAuthError("Koneksi OAuth YouTube hanya didukung oleh aplikasi desktop lokal.")
    _client_credentials()
    niche = db.one("SELECT id, platforms FROM niches WHERE id=?", (niche_id,))
    if not niche:
        raise ValueError("Niche tidak ditemukan.")
    if "youtube" not in json.loads(niche["platforms"] or "[]"):
        raise ValueError("Aktifkan YouTube pada niche sebelum menghubungkan channel.")

    flow_id = str(uuid.uuid4())
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlsplit(self.path)
            params = parse_qs(parsed.query)
            returned_state = (params.get("state") or [""])[0]
            if parsed.path not in ("", "/") or not secrets.compare_digest(returned_state, state):
                self._respond(400, "Permintaan OAuth tidak valid. Tutup jendela ini dan coba lagi.")
                return
            error = (params.get("error") or [""])[0]
            if error:
                _flow_result(flow_id, "failed", error="Otorisasi YouTube dibatalkan atau ditolak.")
                self._respond(400, "Otorisasi YouTube dibatalkan. Kembali ke Klipku.")
                return
            code = (params.get("code") or [""])[0]
            try:
                if not code:
                    raise OAuthError("Google tidak mengembalikan authorization code.")
                _exchange_code(code, redirect_uri, verifier, flow)
                self._respond(200, "Channel tersambung. Kembali ke Klipku.")
            except Exception as exc:
                _flow_result(flow_id, "failed", error=str(exc))
                self._respond(400, f"Gagal menghubungkan channel: {html.escape(str(exc))}")

        def _respond(self, status_code, message):
            body = (
                "<!doctype html><meta charset=utf-8><title>Klipku YouTube</title>"
                "<p>" + message + "</p><p>Kamu bisa menutup halaman ini.</p>"
            ).encode()
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *_args):
            return

    class CallbackServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = False

    server = CallbackServer(("127.0.0.1", 0), CallbackHandler)
    server.timeout = 1
    redirect_uri = f"http://127.0.0.1:{server.server_address[1]}"
    flow = {
        "id": flow_id, "niche_id": niche_id, "state": state,
        "status": "waiting", "created_at": time.time(),
    }
    query = urlencode({
        "client_id": _client_credentials()[0],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPES,
        "access_type": "offline",
        "prompt": "consent select_account",
        "include_granted_scopes": "true",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    with _flow_lock:
        _flows[flow_id] = flow

    def wait_for_callback():
        deadline = time.monotonic() + 300
        try:
            while time.monotonic() < deadline:
                with _flow_lock:
                    if _flows[flow_id]["status"] != "waiting":
                        break
                server.handle_request()
            with _flow_lock:
                if _flows[flow_id]["status"] == "waiting":
                    _flows[flow_id].update(status="failed", error="Waktu otorisasi habis.")
        finally:
            server.server_close()

    threading.Thread(target=wait_for_callback, name="youtube-oauth", daemon=True).start()
    return {"flow_id": flow_id, "auth_url": f"{AUTH_URL}?{query}"}


def flow_status(flow_id):
    with _flow_lock:
        flow = _flows.get(flow_id)
        if not flow:
            raise ValueError("Sesi otorisasi tidak ditemukan atau sudah kedaluwarsa.")
        if time.time() - flow["created_at"] > 600:
            _flows.pop(flow_id, None)
            raise ValueError("Sesi otorisasi sudah kedaluwarsa.")
        return {
            key: flow[key]
            for key in ("status", "error", "channel_title", "channel_id")
            if key in flow
        }


def disconnect_niche(niche_id):
    niche = db.one(
        "SELECT id, youtube_account_id FROM niches WHERE id=?",
        (niche_id,),
    )
    if not niche:
        raise ValueError("Niche tidak ditemukan.")
    if not niche["youtube_account_id"]:
        return {"ok": True}
    conn = db.conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        current = conn.execute(
            "SELECT youtube_account_id FROM niches WHERE id=?",
            (niche_id,),
        ).fetchone()
        if not current:
            raise ValueError("Niche tidak ditemukan.")
        pending_remote = conn.execute(
            "SELECT id FROM scheduled_posts WHERE niche_id=? AND platform='youtube' "
            "AND status='scheduled' AND (youtube_status='uploading' OR youtube_session_url IS NOT NULL OR "
            "(youtube_video_id IS NOT NULL AND youtube_status!='published')) LIMIT 1",
            (niche_id,),
        ).fetchone()
        if pending_remote:
            raise ValueError(
                "Channel tidak dapat dilepas selama ada upload aktif atau video privat yang menunggu jadwal."
            )
        account_id = current["youtube_account_id"]
        conn.execute(
            "UPDATE niches SET youtube_account_id=NULL, updated_at=? WHERE id=?",
            (db.now(), niche_id),
        )
        conn.execute(
            "UPDATE scheduled_posts SET youtube_status='needs_account', youtube_error=?, "
            "youtube_session_url=NULL, youtube_uploaded_bytes=0, youtube_next_attempt_at=NULL, updated_at=? "
            "WHERE niche_id=? AND platform='youtube' AND status='scheduled' "
            "AND youtube_video_id IS NULL",
            ("Hubungkan channel YouTube pada niche ini.", db.now(), niche_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    cleanup_account_if_unused(account_id)
    return {"ok": True}


def cleanup_account_if_unused(account_id):
    if not account_id:
        return
    if db.one("SELECT id FROM niches WHERE youtube_account_id=? LIMIT 1", (account_id,)):
        return
    keys.set_(f"youtube_refresh_{account_id}", "")
    db.exec_("DELETE FROM youtube_accounts WHERE id=?", (account_id,))


def _refresh_access_token(account_id):
    client_id, client_secret = _client_credentials()
    refresh_token = keys.get(f"youtube_refresh_{account_id}")
    if not refresh_token:
        raise NeedsAuthorization("Channel YouTube perlu dihubungkan ulang.")
    response = httpx.post(
        TOKEN_URL,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if response.status_code in (400, 401):
        raise NeedsAuthorization("Akses YouTube kedaluwarsa. Hubungkan ulang channel pada niche.")
    if response.status_code == 403:
        raise NeedsAuthorization("OAuth Client YouTube ditolak. Periksa Client ID dan Secret, lalu hubungkan ulang.")
    if response.is_error:
        if response.status_code >= 500 or response.status_code == 429:
            raise httpx.HTTPStatusError(
                f"Layanan OAuth YouTube sementara tidak tersedia (HTTP {response.status_code}).",
                request=response.request, response=response,
            )
        raise PermanentUploadError(f"Gagal memperbarui akses YouTube (HTTP {response.status_code}).")
    token = response.json().get("access_token")
    if not token:
        raise NeedsAuthorization("Google tidak memberikan access token baru. Hubungkan ulang channel.")
    return token


def _authorized_request(client, method, url, account_id, token_box, **kwargs):
    headers = dict(kwargs.pop("headers", {}))
    headers["Authorization"] = f"Bearer {token_box[0]}"
    response = client.request(method, url, headers=headers, **kwargs)
    if response.status_code == 401:
        token_box[0] = _refresh_access_token(account_id)
        headers["Authorization"] = f"Bearer {token_box[0]}"
        response = client.request(method, url, headers=headers, **kwargs)
    return response


def _raise_api_error(response, operation):
    if response.status_code == 401:
        raise NeedsAuthorization("Akses YouTube ditolak. Hubungkan ulang channel.")
    try:
        payload = response.json()
        error = payload.get("error", {})
        message = error.get("message") or error.get("status") or ""
        reasons = {
            item.get("reason")
            for item in error.get("errors", [])
            if isinstance(item, dict)
        }
    except (ValueError, AttributeError):
        message = ""
        reasons = set()
    safe_message = (message or f"HTTP {response.status_code}")[:300]
    if (
        response.status_code >= 500
        or response.status_code == 429
        or reasons & {"quotaExceeded", "rateLimitExceeded", "userRateLimitExceeded"}
    ):
        raise httpx.HTTPStatusError(
            f"YouTube sementara tidak tersedia ({safe_message}).",
            request=response.request, response=response,
        )
    raise PermanentUploadError(f"YouTube menolak {operation}: {safe_message}")


def _upload_session_url(value):
    if not value:
        return False
    parsed = urlsplit(value)
    return parsed.scheme == "https" and parsed.netloc == "www.googleapis.com" and parsed.path.startswith(
        "/upload/youtube/v3/videos"
    )


def _video_metadata(clip, scheduled_at):
    title = (clip.get("hook_title") or clip.get("session_title") or f"Klip #{clip['rank']}").strip()[:100]
    caption = (clip.get("social_caption") or "").strip()
    hashtags = (clip.get("social_hashtags") or "").strip()
    description = "\n\n".join(part for part in (caption, hashtags) if part)[:5000]
    tags = []
    for tag in re.findall(r"#([\w-]+)", hashtags, flags=re.UNICODE):
        if tag not in tags and len(tag) <= 100:
            tags.append(tag)
    while tags and len(",".join(tags)) > 500:
        tags.pop()
    return {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": "22",
        },
        "status": {
            "privacyStatus": "private",
            "publishAt": scheduled_at,
        },
    }


def _start_resumable_upload(client, post, clip, account_id, token_box, total, mime):
    params = {"part": "snippet,status", "notifySubscribers": "true"}
    headers = {
        "Content-Type": "application/json; charset=UTF-8",
        "X-Upload-Content-Length": str(total),
        "X-Upload-Content-Type": mime,
    }
    response = _authorized_request(
        client, "POST", UPLOAD_URL, account_id, token_box,
        params=params, headers=headers,
        json=_video_metadata(clip, post["scheduled_at"]),
    )
    if response.is_error:
        _raise_api_error(response, "pembuatan upload")
    session_url = response.headers.get("Location")
    if not _upload_session_url(session_url):
        raise PermanentUploadError("YouTube tidak mengembalikan URL sesi upload yang valid.")
    db.update("scheduled_posts", post["id"], {
        "youtube_status": "uploading",
        "youtube_session_url": session_url,
        "youtube_uploaded_bytes": 0,
        "youtube_error": None,
    })
    return session_url


def _resume_offset(client, session_url, account_id, token_box, total):
    response = _authorized_request(
        client, "PUT", session_url, account_id, token_box,
        content=b"",
        headers={"Content-Length": "0", "Content-Range": f"bytes */{total}"},
    )
    if response.status_code in (404, 410):
        return 0, "expired"
    if response.status_code in (200, 201):
        return total, response.json()
    if response.status_code != 308:
        _raise_api_error(response, "pemeriksaan sesi upload")
    match = re.fullmatch(r"bytes=0-(\d+)", response.headers.get("Range", ""))
    return (int(match.group(1)) + 1 if match else 0), None


def _upload_file(post, clip, account_id, token_box):
    path = clip.get("output_path")
    if not path or not os.path.isfile(path):
        raise PermanentUploadError("File render tidak ditemukan; render ulang klip sebelum mencoba upload.")
    total = os.path.getsize(path)
    if total <= 0:
        raise PermanentUploadError("File render kosong.")
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    timeout = httpx.Timeout(300, connect=30)
    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        session_url = post.get("youtube_session_url")
        if session_url and not _upload_session_url(session_url):
            raise PermanentUploadError("URL sesi upload tersimpan tidak valid.")
        if session_url:
            offset, completed = _resume_offset(client, session_url, account_id, token_box, total)
            if completed:
                if completed == "expired":
                    session_url = None
                else:
                    return completed
        previous_scheduled_at = post["scheduled_at"]
        post = _ensure_publish_lead(post)
        if post["scheduled_at"] != previous_scheduled_at:
            session_url = None
        if not session_url:
            session_url = _start_resumable_upload(
                client, post, clip, account_id, token_box, total, mime,
            )
            offset = 0

        with open(path, "rb") as media:
            while offset < total:
                media.seek(offset)
                chunk = media.read(min(CHUNK_SIZE, total - offset))
                if not chunk:
                    raise PermanentUploadError("File render berubah saat upload.")
                end = offset + len(chunk) - 1
                response = _authorized_request(
                    client, "PUT", session_url, account_id, token_box,
                    content=chunk,
                    headers={
                        "Content-Type": mime,
                        "Content-Length": str(len(chunk)),
                        "Content-Range": f"bytes {offset}-{end}/{total}",
                    },
                )
                if response.status_code in (200, 201):
                    return response.json()
                if response.status_code == 308:
                    match = re.fullmatch(r"bytes=0-(\d+)", response.headers.get("Range", ""))
                    next_offset = int(match.group(1)) + 1 if match else offset
                    if next_offset <= offset:
                        raise PermanentUploadError("Upload YouTube belum menerima data; coba ulang.")
                    offset = next_offset
                    db.update("scheduled_posts", post["id"], {
                        "youtube_uploaded_bytes": offset,
                        "youtube_error": None,
                    })
                    continue
                _raise_api_error(response, "upload video")
    raise PermanentUploadError("Upload berakhir tanpa ID video dari YouTube.")


def _ensure_publish_lead(post):
    scheduled = datetime.fromisoformat(post["scheduled_at"].replace("Z", "+00:00"))
    if scheduled > datetime.now(timezone.utc) + MIN_PUBLISH_LEAD:
        return post

    conn = db.conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        niche = conn.execute(
            "SELECT schedules FROM niches WHERE id=?", (post["niche_id"],),
        ).fetchone()
        if not niche:
            raise PermanentUploadError("Niche jadwal YouTube tidak ditemukan.")
        occupied = [
            row[0] for row in conn.execute(
                "SELECT scheduled_at FROM scheduled_posts WHERE platform='youtube' "
                "AND status='scheduled' AND id!=?",
                (post["id"],),
            )
        ]
        now_local = datetime.now().astimezone().replace(tzinfo=None) + MIN_PUBLISH_LEAD
        next_time = scheduling.next_slot(
            json.loads(niche["schedules"] or "{}"), "youtube",
            now_local=now_local, occupied=occupied,
        )
        if not next_time:
            raise PermanentUploadError("Jadwal YouTube terlewat dan tidak ada slot pengganti.")
        conn.execute(
            "UPDATE scheduled_posts SET scheduled_at=?, youtube_session_url=NULL, "
            "youtube_uploaded_bytes=0, youtube_attempts=0, youtube_next_attempt_at=NULL, "
            "youtube_error=NULL, updated_at=? WHERE id=?",
            (next_time, db.now(), post["id"]),
        )
        conn.commit()
        return {**post, "scheduled_at": next_time, "youtube_session_url": None}
    except Exception:
        conn.rollback()
        raise


def _claim_upload(post_id):
    conn = db.conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        updated = conn.execute(
            "UPDATE scheduled_posts SET youtube_status='uploading', youtube_error=NULL, updated_at=? "
            "WHERE id=? AND platform='youtube' AND status='scheduled' "
            "AND youtube_status IN ('pending','uploading') AND EXISTS ("
            "SELECT 1 FROM clips c JOIN sessions s ON s.id=c.session_id "
            "WHERE c.id=scheduled_posts.clip_id AND c.status='done' "
            "AND s.stage NOT IN ('queued','render'))",
            (db.now(), post_id),
        )
        conn.commit()
        return updated.rowcount == 1
    except Exception:
        conn.rollback()
        raise


def _publish_post(post):
    clip = db.one(
        "SELECT c.output_path, c.hook_title, c.rank, c.social_caption, c.social_hashtags, "
        "s.title AS session_title FROM clips c JOIN sessions s ON s.id=c.session_id "
        "WHERE c.id=?",
        (post["clip_id"],),
    )
    if not clip:
        raise PermanentUploadError("Data klip untuk upload tidak ditemukan.")
    access_token = _refresh_access_token(post["youtube_account_id"])
    result = _upload_file(post, clip, post["youtube_account_id"], [access_token])
    video_id = result.get("id")
    if not video_id:
        raise PermanentUploadError("YouTube menyelesaikan upload tanpa mengembalikan ID video.")
    db.update("scheduled_posts", post["id"], {
        "youtube_status": "uploaded",
        "youtube_video_id": video_id,
        "youtube_session_url": None,
        "youtube_uploaded_bytes": os.path.getsize(clip["output_path"]),
        "youtube_uploaded_at": db.now(),
        "youtube_next_attempt_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "youtube_error": None,
    })


def _mark_published(post, published_at=None):
    conn = db.conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE scheduled_posts SET status='published', published_at=?, youtube_status='published', "
            "youtube_error=NULL, youtube_next_attempt_at=NULL, updated_at=? WHERE id=?",
            (published_at or db.now(), db.now(), post["id"]),
        )
        row = conn.execute(
            "SELECT posted_platforms FROM clips WHERE id=?", (post["clip_id"],),
        ).fetchone()
        if row:
            platforms = json.loads(row["posted_platforms"] or "[]")
            if "youtube" not in platforms:
                platforms.append("youtube")
            conn.execute(
                "UPDATE clips SET publish_status='posted', posted_platforms=?, updated_at=? WHERE id=?",
                (json.dumps(platforms), db.now(), post["clip_id"]),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _verify_published(post):
    access_token = _refresh_access_token(post["youtube_account_id"])
    with httpx.Client(timeout=30) as client:
        response = _authorized_request(
            client, "GET", f"{API_ROOT}/videos", post["youtube_account_id"], [access_token],
            params={"part": "status,snippet", "id": post["youtube_video_id"]},
        )
    if response.is_error:
        _raise_api_error(response, "pemeriksaan status video")
    items = response.json().get("items", [])
    if not items:
        raise PermanentUploadError("Video terjadwal tidak ditemukan pada channel YouTube.")
    video = items[0]
    if video.get("status", {}).get("privacyStatus") == "public":
        _mark_published(post, video.get("snippet", {}).get("publishedAt"))
        return
    db.update("scheduled_posts", post["id"], {
        "youtube_next_attempt_at": (
            datetime.now(timezone.utc) + timedelta(minutes=5)
        ).isoformat(timespec="seconds").replace("+00:00", "Z"),
    })


def _record_failure(post, message, status="failed", retry=False):
    fields = {"youtube_status": status, "youtube_error": message[:500]}
    if retry:
        attempts = int(post.get("youtube_attempts") or 0) + 1
        fields.update({
            "youtube_attempts": attempts,
            "youtube_next_attempt_at": (
                datetime.now(timezone.utc) + timedelta(seconds=min(3600, 30 * (2 ** min(attempts, 7))))
            ).isoformat(timespec="seconds").replace("+00:00", "Z"),
        })
    db.update("scheduled_posts", post["id"], fields)


def process_once():
    now = db.now()
    pending = db.all_(
        "SELECT p.*, n.youtube_account_id, c.social_generated_at FROM scheduled_posts p "
        "JOIN niches n ON n.id=p.niche_id JOIN clips c ON c.id=p.clip_id "
        "JOIN sessions s ON s.id=c.session_id "
        "WHERE p.platform='youtube' AND p.status='scheduled' "
        "AND c.status='done' AND s.stage NOT IN ('queued','render') "
        "AND p.youtube_status IN ('pending','uploading') "
        "AND (p.youtube_next_attempt_at IS NULL OR p.youtube_next_attempt_at<=?) "
        "ORDER BY p.scheduled_at LIMIT 3",
        (now,),
    )
    for post in pending:
        if not post["social_generated_at"]:
            continue
        if not post["youtube_account_id"]:
            db.update("scheduled_posts", post["id"], {
                "youtube_status": "needs_account",
                "youtube_error": "Hubungkan channel YouTube pada niche ini.",
            })
            continue
        if not keys.get(f"youtube_refresh_{post['youtube_account_id']}"):
            _record_failure(post, "Akses channel tidak tersedia. Hubungkan ulang channel.", "needs_auth")
            continue
        try:
            if not _claim_upload(post["id"]):
                continue
            _publish_post(post)
        except NeedsAuthorization as exc:
            _record_failure(post, str(exc), "needs_auth")
        except OAuthError as exc:
            _record_failure(post, str(exc), "needs_auth")
        except httpx.RequestError as exc:
            _record_failure(post, f"Koneksi YouTube terputus: {exc.__class__.__name__}.", "uploading", retry=True)
        except httpx.HTTPStatusError as exc:
            _record_failure(post, str(exc), "uploading", retry=True)
        except PermanentUploadError as exc:
            _record_failure(post, str(exc))
        except Exception:
            log.exception("Unexpected YouTube upload failure for scheduled post %s", post["id"])
            _record_failure(post, "Terjadi kesalahan internal saat upload. Coba ulang dari Kanban.")

    due = db.all_(
        "SELECT p.*, n.youtube_account_id FROM scheduled_posts p "
        "JOIN niches n ON n.id=p.niche_id "
        "WHERE p.platform='youtube' AND p.status='scheduled' AND p.youtube_status='uploaded' "
        "AND p.scheduled_at<=? AND (p.youtube_next_attempt_at IS NULL OR p.youtube_next_attempt_at<=?) "
        "ORDER BY p.scheduled_at LIMIT 10",
        (now, now),
    )
    for post in due:
        if not post["youtube_account_id"]:
            _record_failure(post, "Hubungkan ulang channel untuk memverifikasi publikasi.", "needs_auth")
            continue
        try:
            _verify_published(post)
        except NeedsAuthorization as exc:
            _record_failure(post, str(exc), "needs_auth")
        except OAuthError as exc:
            _record_failure(post, str(exc), "needs_auth")
        except httpx.RequestError as exc:
            _record_failure(post, f"Koneksi YouTube terputus: {exc.__class__.__name__}.", "uploaded", retry=True)
        except httpx.HTTPStatusError as exc:
            _record_failure(post, str(exc), "uploaded", retry=True)
        except PermanentUploadError as exc:
            _record_failure(post, str(exc))


def start_worker():
    global _worker_started
    if config.WEB:
        return
    with _worker_lock:
        if _worker_started:
            return
        _worker_started = True

    def run():
        while True:
            try:
                process_once()
            except Exception:
                log.exception("YouTube scheduler iteration failed")
            time.sleep(15)

    threading.Thread(target=run, name="klipku-youtube-worker", daemon=True).start()


def retry_post(post_id):
    post = db.one(
        "SELECT p.id, p.youtube_status, p.youtube_video_id, n.youtube_account_id "
        "FROM scheduled_posts p JOIN niches n ON n.id=p.niche_id "
        "WHERE p.id=? AND p.platform='youtube'",
        (post_id,),
    )
    if not post:
        raise ValueError("Jadwal YouTube tidak ditemukan.")
    if post["youtube_status"] == "uploaded" or post["youtube_video_id"]:
        raise ValueError("Video sudah diunggah; jadwal publikasinya dikelola YouTube.")
    if not post["youtube_account_id"] or not keys.get(f"youtube_refresh_{post['youtube_account_id']}"):
        raise ValueError("Hubungkan channel YouTube pada niche sebelum mencoba ulang.")
    db.update("scheduled_posts", post_id, {
        "youtube_status": "pending",
        "youtube_attempts": 0,
        "youtube_next_attempt_at": None,
        "youtube_error": None,
    })
    return {"ok": True}
