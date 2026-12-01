"""TikTok OAuth and scheduled video uploads to the creator's TikTok inbox."""
import hashlib
import html
import json
import logging
import math
import os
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

log = logging.getLogger(__name__)

AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
API_ROOT = "https://open.tiktokapis.com/v2"
SCOPES = "user.info.basic,video.upload"
CHUNK_SIZE = 8 * 1024 * 1024
_flows = {}
_flow_lock = threading.Lock()
_worker_lock = threading.Lock()
_worker_started = False


class OAuthError(RuntimeError):
    pass


class NeedsAuthorization(OAuthError):
    pass


class TemporaryTikTokError(RuntimeError):
    pass


class PermanentTikTokError(RuntimeError):
    pass


def _client_credentials():
    client_key = keys.get("tiktok_client_key")
    client_secret = keys.get("tiktok_client_secret")
    if not client_key or not client_secret:
        raise OAuthError("Tambahkan TikTok Client Key dan Client Secret di Pengaturan.")
    return client_key, client_secret


def oauth_client_status():
    client_key = keys.get("tiktok_client_key")
    client_secret = keys.get("tiktok_client_secret")
    return {
        "configured": bool(client_key and client_secret),
        "client_key": client_key or "",
        "client_secret_configured": bool(client_secret),
    }


def save_oauth_client(client_key, client_secret):
    client_key = (client_key or "").strip()
    client_secret = (client_secret or "").strip()
    old_key = keys.get("tiktok_client_key")
    old_secret = keys.get("tiktok_client_secret")
    if not client_key and not client_secret:
        try:
            keys.set_("tiktok_client_key", "")
            keys.set_("tiktok_client_secret", "")
        except Exception:
            keys.set_("tiktok_client_key", old_key or "")
            keys.set_("tiktok_client_secret", old_secret or "")
            raise
        return oauth_client_status()
    if client_key and not client_secret and client_key == old_key and old_secret:
        client_secret = old_secret
    if not client_key or not client_secret:
        raise ValueError("Client Key dan Client Secret harus diisi bersama.")
    try:
        keys.set_("tiktok_client_key", client_key)
        keys.set_("tiktok_client_secret", client_secret)
    except Exception:
        keys.set_("tiktok_client_key", old_key or "")
        keys.set_("tiktok_client_secret", old_secret or "")
        raise
    return oauth_client_status()


def _flow_result(flow_id, status, **fields):
    with _flow_lock:
        flow = _flows.get(flow_id)
        if flow:
            flow.update(status=status, **fields)


def flow_status(flow_id):
    with _flow_lock:
        flow = _flows.get(flow_id)
        if not flow:
            raise ValueError("Sesi otorisasi TikTok tidak ditemukan atau sudah kedaluwarsa.")
        if time.time() - flow["created_at"] > 600:
            _flows.pop(flow_id, None)
            raise ValueError("Sesi otorisasi TikTok sudah kedaluwarsa.")
        return {
            key: flow[key]
            for key in ("status", "error", "display_name", "open_id")
            if key in flow
        }


def start_connect(niche_id):
    if config.WEB:
        raise OAuthError("Koneksi TikTok hanya didukung oleh aplikasi desktop lokal.")
    client_key, _client_secret = _client_credentials()
    niche = db.one("SELECT id, platforms FROM niches WHERE id=?", (niche_id,))
    if not niche:
        raise ValueError("Niche tidak ditemukan.")
    if "tiktok" not in json.loads(niche["platforms"] or "[]"):
        raise ValueError("Aktifkan TikTok pada niche sebelum menghubungkan akun.")

    flow_id = str(uuid.uuid4())
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = hashlib.sha256(verifier.encode()).hexdigest()

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlsplit(self.path)
            params = parse_qs(parsed.query)
            returned_state = (params.get("state") or [""])[0]
            if parsed.path != "/callback/" or not secrets.compare_digest(returned_state, state):
                self._respond(400, "Permintaan OAuth tidak valid. Tutup jendela ini dan coba lagi.")
                return
            error = (params.get("error") or [""])[0]
            if error:
                _flow_result(flow_id, "failed", error="Otorisasi TikTok dibatalkan atau ditolak.")
                self._respond(400, "Otorisasi TikTok dibatalkan. Kembali ke Klipku.")
                return
            code = (params.get("code") or [""])[0]
            try:
                if not code:
                    raise OAuthError("TikTok tidak mengembalikan authorization code.")
                _exchange_code(code, redirect_uri, verifier, flow)
                self._respond(200, "Akun TikTok tersambung. Kembali ke Klipku.")
            except Exception as exc:
                _flow_result(flow_id, "failed", error=str(exc))
                self._respond(400, f"Gagal menghubungkan TikTok: {html.escape(str(exc))}")

        def _respond(self, status_code, message):
            body = (
                "<!doctype html><meta charset=utf-8><title>Klipku TikTok</title>"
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
    redirect_uri = f"http://127.0.0.1:{server.server_address[1]}/callback/"
    flow = {
        "id": flow_id,
        "niche_id": niche_id,
        "state": state,
        "status": "waiting",
        "created_at": time.time(),
    }
    query = urlencode({
        "client_key": client_key,
        "response_type": "code",
        "scope": SCOPES,
        "redirect_uri": redirect_uri,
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
                    _flows[flow_id].update(status="failed", error="Waktu otorisasi TikTok habis.")
        finally:
            server.server_close()

    threading.Thread(target=wait_for_callback, name="tiktok-oauth", daemon=True).start()
    return {"flow_id": flow_id, "auth_url": f"{AUTH_URL}?{query}"}


def _token_response(response, operation):
    try:
        payload = response.json()
    except ValueError as exc:
        raise OAuthError(f"Respons OAuth TikTok tidak valid saat {operation}.") from exc
    if response.is_error or payload.get("error"):
        code = payload.get("error") or f"HTTP {response.status_code}"
        detail = payload.get("error_description") or payload.get("message") or code
        if code in ("invalid_grant", "access_token_invalid", "invalid_token"):
            raise NeedsAuthorization("Akses TikTok kedaluwarsa. Hubungkan ulang akun pada niche.")
        if response.status_code >= 500 or response.status_code == 429:
            raise httpx.HTTPStatusError(
                f"Layanan OAuth TikTok sementara tidak tersedia ({response.status_code}).",
                request=response.request, response=response,
            )
        raise OAuthError(f"OAuth TikTok gagal saat {operation}: {str(detail)[:300]}")
    return payload


def _store_tokens(account_id, token, transaction=None):
    access_token = token.get("access_token")
    refresh_token = token.get("refresh_token")
    if not access_token or not refresh_token:
        raise OAuthError("TikTok tidak mengembalikan access token dan refresh token.")
    old_access = keys.get(f"tiktok_access_{account_id}")
    old_refresh = keys.get(f"tiktok_refresh_{account_id}")
    try:
        keys.set_(f"tiktok_access_{account_id}", access_token)
        keys.set_(f"tiktok_refresh_{account_id}", refresh_token)
        expires_in = max(60, int(token.get("expires_in") or 7200))
        db.update("tiktok_accounts", account_id, {
            "access_expires_at": (
                datetime.now(timezone.utc) + timedelta(seconds=expires_in)
            ).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "updated_at": db.now(),
        }, transaction=transaction)
    except Exception:
        keys.set_(f"tiktok_access_{account_id}", old_access or "")
        keys.set_(f"tiktok_refresh_{account_id}", old_refresh or "")
        raise
    return access_token


def _profile(access_token):
    response = httpx.get(
        f"{API_ROOT}/user/info/",
        params={"fields": "open_id,display_name"},
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30,
    )
    if response.is_error:
        raise OAuthError("Tidak bisa membaca profil TikTok akun ini.")
    try:
        payload = response.json()
        error = payload.get("error") or {}
        if error.get("code") not in (None, "ok"):
            raise OAuthError(f"TikTok menolak akses profil: {(error.get('message') or error['code'])[:300]}")
        return payload.get("data", {}).get("user") or {}
    except (ValueError, AttributeError) as exc:
        raise OAuthError("Respons profil TikTok tidak valid.") from exc


def _exchange_code(code, redirect_uri, verifier, flow):
    client_key, client_secret = _client_credentials()
    response = httpx.post(
        TOKEN_URL,
        data={
            "client_key": client_key,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
        timeout=30,
    )
    token = _token_response(response, "menukar authorization code")
    scopes = {scope.strip() for scope in (token.get("scope") or "").replace(" ", ",").split(",") if scope.strip()}
    if "video.upload" not in scopes:
        raise OAuthError("TikTok tidak memberikan izin video.upload. Periksa scope dan persetujuan aplikasi.")
    if "user.info.basic" not in scopes:
        raise OAuthError("TikTok tidak memberikan izin user.info.basic untuk mengenali akun.")
    access_token = token.get("access_token")
    if not access_token:
        raise OAuthError("TikTok tidak mengembalikan access token.")
    profile = _profile(access_token)
    open_id = token.get("open_id") or profile.get("open_id")
    if not open_id or profile.get("open_id") not in (None, open_id):
        raise OAuthError("TikTok tidak mengembalikan ID akun yang valid.")
    display_name = profile.get("display_name") or open_id
    existing = db.one("SELECT id FROM tiktok_accounts WHERE open_id=?", (open_id,))
    account_id = existing["id"] if existing else db.new_id()
    old_access = keys.get(f"tiktok_access_{account_id}")
    old_refresh = keys.get(f"tiktok_refresh_{account_id}")
    conn = db.conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        current_niche = conn.execute(
            "SELECT tiktok_account_id FROM niches WHERE id=?",
            (flow["niche_id"],),
        ).fetchone()
        if not current_niche:
            raise OAuthError("Niche tidak ditemukan.")
        previous_account_id = current_niche["tiktok_account_id"]
        if previous_account_id != account_id:
            pending_remote = conn.execute(
                "SELECT id FROM scheduled_posts WHERE niche_id=? AND platform='tiktok' "
                "AND status='scheduled' AND (tiktok_status IN ('uploading','processing','inbox') "
                "OR tiktok_upload_url IS NOT NULL "
                "OR (tiktok_publish_id IS NOT NULL AND tiktok_status NOT IN ('published','failed'))) LIMIT 1",
                (flow["niche_id"],),
            ).fetchone()
            if pending_remote:
                raise OAuthError(
                    "Niche memiliki video TikTok yang sedang diproses atau menunggu diselesaikan. "
                    "Selesaikan atau tandai dulu sebelum mengganti akun."
                )
        if existing:
            conn.execute(
                "UPDATE tiktok_accounts SET display_name=?, updated_at=? WHERE id=?",
                (display_name, db.now(), account_id),
            )
        else:
            conn.execute(
                "INSERT INTO tiktok_accounts(id, open_id, display_name, created_at, updated_at) "
                "VALUES(?,?,?,?,?)",
                (account_id, open_id, display_name, db.now(), db.now()),
            )
        _store_tokens(account_id, token, transaction=conn)
        updated = conn.execute(
            "UPDATE niches SET tiktok_account_id=?, updated_at=? WHERE id=?",
            (account_id, db.now(), flow["niche_id"]),
        )
        if updated.rowcount == 0:
            raise OAuthError("Niche tidak ditemukan.")
        conn.execute(
            "UPDATE scheduled_posts SET tiktok_status=CASE "
            "WHEN tiktok_upload_url IS NOT NULL THEN 'uploading' "
            "WHEN tiktok_publish_id IS NOT NULL THEN 'processing' ELSE 'pending' END, "
            "tiktok_next_attempt_at=NULL, tiktok_error=NULL, updated_at=? "
            "WHERE niche_id=? AND platform='tiktok' AND status='scheduled' "
            "AND tiktok_status IN ('needs_account','needs_auth')",
            (db.now(), flow["niche_id"]),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        keys.set_(f"tiktok_access_{account_id}", old_access or "")
        keys.set_(f"tiktok_refresh_{account_id}", old_refresh or "")
        raise

    if previous_account_id != account_id:
        cleanup_account_if_unused(previous_account_id)
    _flow_result(
        flow["id"], "connected",
        display_name=display_name,
        open_id=open_id,
    )


def _access_token(account_id):
    account = db.one(
        "SELECT access_expires_at FROM tiktok_accounts WHERE id=?",
        (account_id,),
    )
    if not account:
        raise NeedsAuthorization("Akun TikTok pada niche tidak ditemukan. Hubungkan ulang akun.")
    token = keys.get(f"tiktok_access_{account_id}")
    expires_at = account.get("access_expires_at")
    if token and expires_at:
        try:
            expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            if expiry > datetime.now(timezone.utc) + timedelta(seconds=60):
                return token
        except ValueError:
            pass
    return _refresh_access_token(account_id)


def _refresh_access_token(account_id):
    client_key, client_secret = _client_credentials()
    refresh_token = keys.get(f"tiktok_refresh_{account_id}")
    if not refresh_token:
        raise NeedsAuthorization("Akses TikTok kedaluwarsa. Hubungkan ulang akun pada niche.")
    response = httpx.post(
        TOKEN_URL,
        data={
            "client_key": client_key,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
        timeout=30,
    )
    token = _token_response(response, "memperbarui akses")
    token.setdefault("refresh_token", refresh_token)
    return _store_tokens(account_id, token)


def _api_data(response, operation):
    if response.status_code == 401:
        raise NeedsAuthorization("Akses TikTok ditolak. Hubungkan ulang akun pada niche.")
    if response.status_code == 429 or response.status_code >= 500:
        raise httpx.HTTPStatusError(
            f"TikTok sementara tidak tersedia (HTTP {response.status_code}).",
            request=response.request, response=response,
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise PermanentTikTokError(f"Respons TikTok tidak valid saat {operation}.") from exc
    error = payload.get("error") or {}
    code = error.get("code")
    if response.is_error or (code and code != "ok"):
        message = (error.get("message") or code or f"HTTP {response.status_code}")[:300]
        if code in ("access_token_invalid", "scope_not_authorized"):
            raise NeedsAuthorization(
                "Izin TikTok tidak tersedia. Hubungkan ulang akun dan pastikan scope video.upload disetujui."
            )
        if code == "rate_limit_exceeded":
            raise httpx.HTTPStatusError(
                "TikTok membatasi permintaan sementara.",
                request=response.request, response=response,
            )
        raise PermanentTikTokError(f"TikTok menolak {operation}: {message}")
    return payload.get("data") or {}


def _authorized_request(client, method, url, account_id, token_box, **kwargs):
    headers = dict(kwargs.pop("headers", {}))
    headers["Authorization"] = f"Bearer {token_box[0]}"
    response = client.request(method, url, headers=headers, **kwargs)
    if response.status_code == 401:
        token_box[0] = _refresh_access_token(account_id)
        headers["Authorization"] = f"Bearer {token_box[0]}"
        response = client.request(method, url, headers=headers, **kwargs)
    return response


def _upload_url_valid(value):
    if not value:
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    host = parsed.hostname or ""
    return (
        parsed.scheme == "https"
        and parsed.username is None
        and parsed.password is None
        and port is None
        and host.endswith(".tiktokapis.com")
        and parsed.path in ("/video/", "/upload/")
    )


def _fetch_status(client, post, account_id, token_box):
    response = _authorized_request(
        client, "POST", f"{API_ROOT}/post/publish/status/fetch/",
        account_id, token_box,
        json={"publish_id": post["tiktok_publish_id"]},
        headers={"Content-Type": "application/json; charset=UTF-8"},
    )
    return _api_data(response, "pemeriksaan status upload")


def _init_upload(client, post, account_id, token_box, total, chunk_size, chunk_count):
    response = _authorized_request(
        client, "POST", f"{API_ROOT}/post/publish/inbox/video/init/",
        account_id, token_box,
        json={"source_info": {
            "source": "FILE_UPLOAD",
            "video_size": total,
            "chunk_size": chunk_size,
            "total_chunk_count": chunk_count,
        }},
        headers={"Content-Type": "application/json; charset=UTF-8"},
    )
    data = _api_data(response, "memulai upload video")
    publish_id = data.get("publish_id")
    upload_url = data.get("upload_url")
    if not publish_id or len(publish_id) > 64 or not _upload_url_valid(upload_url):
        raise PermanentTikTokError("TikTok tidak mengembalikan sesi upload yang valid.")
    db.update("scheduled_posts", post["id"], {
        "tiktok_status": "uploading",
        "tiktok_publish_id": publish_id,
        "tiktok_upload_url": upload_url,
        "tiktok_uploaded_bytes": 0,
        "tiktok_error": None,
    })
    return publish_id, upload_url


def _send_video(post, path, account_id, token_box, total, chunk_size, offset):
    upload_url = post.get("tiktok_upload_url")
    if not _upload_url_valid(upload_url):
        raise PermanentTikTokError("URL upload TikTok tidak valid atau sudah kedaluwarsa.")
    if offset < 0 or offset > total or (offset < total and offset % chunk_size):
        raise PermanentTikTokError("Posisi upload TikTok tidak valid; coba ulang upload.")
    mime = "video/mp4"
    timeout = httpx.Timeout(300, connect=30)
    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        with open(path, "rb") as media:
            while offset < total:
                media.seek(offset)
                chunk = media.read(min(chunk_size, total - offset))
                if not chunk:
                    raise PermanentTikTokError("File render berubah saat upload.")
                end = offset + len(chunk) - 1
                response = client.put(
                    upload_url,
                    content=chunk,
                    headers={
                        "Content-Type": mime,
                        "Content-Length": str(len(chunk)),
                        "Content-Range": f"bytes {offset}-{end}/{total}",
                    },
                )
                if response.status_code == 403:
                    raise PermanentTikTokError("Sesi upload TikTok kedaluwarsa. Coba ulang untuk membuat sesi baru.")
                if response.status_code == 429 or response.status_code >= 500:
                    raise httpx.HTTPStatusError(
                        f"TikTok sementara tidak tersedia saat upload (HTTP {response.status_code}).",
                        request=response.request, response=response,
                    )
                if response.status_code not in (201, 206):
                    raise PermanentTikTokError(
                        f"TikTok menolak data video (HTTP {response.status_code})."
                    )
                offset += len(chunk)
                db.update("scheduled_posts", post["id"], {
                    "tiktok_uploaded_bytes": offset,
                    "tiktok_error": None,
                })
                if response.status_code == 201:
                    if offset != total:
                        raise PermanentTikTokError("TikTok menyatakan upload selesai sebelum semua byte terkirim.")
                    break
    db.update("scheduled_posts", post["id"], {
        "tiktok_status": "processing",
        "tiktok_upload_url": None,
        "tiktok_uploaded_bytes": total,
        "tiktok_uploaded_at": db.now(),
        "tiktok_next_attempt_at": (
            datetime.now(timezone.utc) + timedelta(seconds=30)
        ).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "tiktok_error": None,
    })


def _mark_published(post, published_at=None):
    conn = db.conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE scheduled_posts SET status='published', published_at=?, tiktok_status='published', "
            "tiktok_upload_url=NULL, tiktok_next_attempt_at=NULL, tiktok_error=NULL, updated_at=? WHERE id=?",
            (published_at or db.now(), db.now(), post["id"]),
        )
        row = conn.execute(
            "SELECT posted_platforms FROM clips WHERE id=?",
            (post["clip_id"],),
        ).fetchone()
        if row:
            platforms = json.loads(row["posted_platforms"] or "[]")
            if "tiktok" not in platforms:
                platforms.append("tiktok")
            conn.execute(
                "UPDATE clips SET publish_status='posted', posted_platforms=?, updated_at=? WHERE id=?",
                (json.dumps(platforms), db.now(), post["clip_id"]),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _process_post(post, access_token):
    account_id = post["tiktok_account_id"]
    token_box = [access_token]
    with httpx.Client(timeout=httpx.Timeout(60, connect=20)) as client:
        publish_id = post.get("tiktok_publish_id")
        upload_url = post.get("tiktok_upload_url")
        offset = int(post.get("tiktok_uploaded_bytes") or 0)

        if publish_id:
            status = _fetch_status(client, post, account_id, token_box)
            state = status.get("status")
            if state == "SEND_TO_USER_INBOX":
                db.update("scheduled_posts", post["id"], {
                    "tiktok_status": "inbox",
                    "tiktok_upload_url": None,
                    "tiktok_next_attempt_at": None,
                    "tiktok_error": None,
                })
                return
            if state == "PUBLISH_COMPLETE":
                _mark_published(post)
                return
            if state == "FAILED":
                reason = status.get("fail_reason") or "TikTok gagal memproses video."
                raise PermanentTikTokError(str(reason)[:400])
            if state not in ("PROCESSING_UPLOAD", "PROCESSING_DOWNLOAD"):
                raise PermanentTikTokError("Status upload TikTok tidak dikenali.")
            if upload_url:
                if state != "PROCESSING_UPLOAD":
                    raise PermanentTikTokError("TikTok tidak lagi menerima data untuk sesi upload ini.")
                remote_offset = status.get("uploaded_bytes")
                if remote_offset is not None:
                    offset = int(remote_offset)
            else:
                db.update("scheduled_posts", post["id"], {
                    "tiktok_status": "processing",
                    "tiktok_next_attempt_at": (
                        datetime.now(timezone.utc) + timedelta(seconds=60)
                    ).isoformat(timespec="seconds").replace("+00:00", "Z"),
                    "tiktok_error": None,
                })
                return

        clip = db.one("SELECT output_path FROM clips WHERE id=?", (post["clip_id"],))
        path = clip.get("output_path") if clip else None
        if not path or not os.path.isfile(path):
            raise PermanentTikTokError("File render tidak ditemukan; render ulang klip sebelum mencoba upload.")
        total = os.path.getsize(path)
        if total <= 0:
            raise PermanentTikTokError("File render kosong.")
        if not publish_id:
            chunk_size = min(CHUNK_SIZE, total)
            chunk_count = math.ceil(total / chunk_size)
            if chunk_count > 1000:
                raise PermanentTikTokError("Ukuran video melebihi batas jumlah chunk TikTok.")
            publish_id, upload_url = _init_upload(
                client, post, account_id, token_box, total, chunk_size, chunk_count,
            )
            post = {**post, "tiktok_publish_id": publish_id, "tiktok_upload_url": upload_url}
            offset = 0
        else:
            chunk_size = min(CHUNK_SIZE, total)
        if offset >= total:
            db.update("scheduled_posts", post["id"], {
                "tiktok_status": "processing",
                "tiktok_upload_url": None,
                "tiktok_uploaded_bytes": total,
                "tiktok_next_attempt_at": (
                    datetime.now(timezone.utc) + timedelta(seconds=30)
                ).isoformat(timespec="seconds").replace("+00:00", "Z"),
            })
            return
        _send_video(post, path, account_id, token_box, total, chunk_size, offset)


def _claim_upload(post_id):
    conn = db.conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        updated = conn.execute(
            "UPDATE scheduled_posts SET tiktok_status='uploading', tiktok_error=NULL, updated_at=? "
            "WHERE id=? AND platform='tiktok' AND status='scheduled' "
            "AND tiktok_status IN ('pending','uploading','processing') AND EXISTS ("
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


def _record_failure(post, message, status="failed", retry=False):
    fields = {"tiktok_status": status, "tiktok_error": message[:500]}
    if retry:
        attempts = int(post.get("tiktok_attempts") or 0) + 1
        fields.update({
            "tiktok_attempts": attempts,
            "tiktok_next_attempt_at": (
                datetime.now(timezone.utc) + timedelta(seconds=min(3600, 30 * (2 ** min(attempts, 7))))
            ).isoformat(timespec="seconds").replace("+00:00", "Z"),
        })
    db.update("scheduled_posts", post["id"], fields)


def process_once():
    now = db.now()
    posts = db.all_(
        "SELECT p.*, n.tiktok_account_id, c.social_generated_at, c.status AS clip_status, "
        "s.stage AS session_stage FROM scheduled_posts p "
        "JOIN niches n ON n.id=p.niche_id JOIN clips c ON c.id=p.clip_id "
        "JOIN sessions s ON s.id=c.session_id "
        "WHERE p.platform='tiktok' AND p.status='scheduled' "
        "AND c.status='done' AND s.stage NOT IN ('queued','render') "
        "AND p.tiktok_status IN ('pending','uploading','processing') AND p.scheduled_at<=? "
        "AND (p.tiktok_next_attempt_at IS NULL OR p.tiktok_next_attempt_at<=?) "
        "ORDER BY p.scheduled_at LIMIT 3",
        (now, now),
    )
    for post in posts:
        if not post["social_generated_at"]:
            continue
        account_id = post.get("tiktok_account_id")
        if not account_id:
            db.update("scheduled_posts", post["id"], {
                "tiktok_status": "needs_account",
                "tiktok_error": "Hubungkan akun TikTok pada niche ini.",
            })
            continue
        if not keys.get(f"tiktok_refresh_{account_id}"):
            _record_failure(post, "Akses TikTok tidak tersedia. Hubungkan ulang akun.", "needs_auth")
            continue
        try:
            if not _claim_upload(post["id"]):
                continue
            _process_post(post, _access_token(account_id))
        except NeedsAuthorization as exc:
            _record_failure(post, str(exc), "needs_auth")
        except OAuthError as exc:
            _record_failure(post, str(exc), "needs_auth")
        except httpx.RequestError as exc:
            _record_failure(
                post, f"Koneksi TikTok terputus: {exc.__class__.__name__}.",
                "uploading" if post.get("tiktok_upload_url") else "processing",
                retry=True,
            )
        except httpx.HTTPStatusError as exc:
            _record_failure(
                post, str(exc),
                "uploading" if post.get("tiktok_upload_url") else "processing",
                retry=True,
            )
        except PermanentTikTokError as exc:
            _record_failure(post, str(exc))
        except Exception:
            log.exception("Unexpected TikTok inbox upload failure for scheduled post %s", post["id"])
            _record_failure(post, "Terjadi kesalahan internal saat upload. Coba ulang dari Kanban.")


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
                log.exception("TikTok scheduler iteration failed")
            time.sleep(15)

    threading.Thread(target=run, name="klipku-tiktok-worker", daemon=True).start()


def retry_post(post_id):
    post = db.one(
        "SELECT p.id, p.tiktok_status, n.tiktok_account_id FROM scheduled_posts p "
        "JOIN niches n ON n.id=p.niche_id "
        "WHERE p.id=? AND p.platform='tiktok'",
        (post_id,),
    )
    if not post:
        raise ValueError("Jadwal TikTok tidak ditemukan.")
    if post["tiktok_status"] in ("inbox", "published"):
        raise ValueError("Video sudah terkirim ke Inbox TikTok; selesaikan dari aplikasi TikTok.")
    account_id = post.get("tiktok_account_id")
    if not account_id or not keys.get(f"tiktok_refresh_{account_id}"):
        raise ValueError("Hubungkan akun TikTok pada niche sebelum mencoba ulang.")
    db.update("scheduled_posts", post_id, {
        "tiktok_status": "pending",
        "tiktok_publish_id": None,
        "tiktok_upload_url": None,
        "tiktok_uploaded_bytes": 0,
        "tiktok_attempts": 0,
        "tiktok_next_attempt_at": None,
        "tiktok_error": None,
    })
    return {"ok": True}


def disconnect_niche(niche_id):
    niche = db.one("SELECT id, tiktok_account_id FROM niches WHERE id=?", (niche_id,))
    if not niche:
        raise ValueError("Niche tidak ditemukan.")
    if not niche["tiktok_account_id"]:
        return {"ok": True}
    conn = db.conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        current = conn.execute(
            "SELECT tiktok_account_id FROM niches WHERE id=?",
            (niche_id,),
        ).fetchone()
        if not current:
            raise ValueError("Niche tidak ditemukan.")
        pending_remote = conn.execute(
            "SELECT id FROM scheduled_posts WHERE niche_id=? AND platform='tiktok' "
            "AND status='scheduled' AND (tiktok_status IN ('uploading','processing','inbox') "
            "OR tiktok_upload_url IS NOT NULL "
            "OR (tiktok_publish_id IS NOT NULL AND tiktok_status NOT IN ('published','failed'))) LIMIT 1",
            (niche_id,),
        ).fetchone()
        if pending_remote:
            raise ValueError(
                "Akun tidak dapat dilepas selama ada video yang sedang diupload atau menunggu diselesaikan di TikTok."
            )
        account_id = current["tiktok_account_id"]
        conn.execute(
            "UPDATE niches SET tiktok_account_id=NULL, updated_at=? WHERE id=?",
            (db.now(), niche_id),
        )
        conn.execute(
            "UPDATE scheduled_posts SET tiktok_status='needs_account', tiktok_error=?, "
            "tiktok_upload_url=NULL, tiktok_uploaded_bytes=0, tiktok_next_attempt_at=NULL, updated_at=? "
            "WHERE niche_id=? AND platform='tiktok' AND status='scheduled' "
            "AND tiktok_publish_id IS NULL",
            ("Hubungkan akun TikTok pada niche ini.", db.now(), niche_id),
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
    if db.one("SELECT id FROM niches WHERE tiktok_account_id=? LIMIT 1", (account_id,)):
        return
    keys.set_(f"tiktok_access_{account_id}", "")
    keys.set_(f"tiktok_refresh_{account_id}", "")
    db.exec_("DELETE FROM tiktok_accounts WHERE id=?", (account_id,))
