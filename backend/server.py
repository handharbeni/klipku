"""Klipku backend - API lokal untuk UI Electron.

Hanya listen di 127.0.0.1. Setiap request wajib bawa token (header X-Klipku-Token,
atau query ?t= untuk <video>/<img> yang tidak bisa kirim header).
"""
import argparse
import asyncio
import json
import math
import platform
import secrets
import sqlite3
import sys
import threading
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal

# Pastikan folder backend yang dijalankan (termasuk folder hot-patch) selalu jadi prioritas pertama di sys.path
# mengalahkan entri ..\backend di python311._pth Windows embeddable.
_BACKEND_DIR = str(Path(__file__).resolve().parent)
if sys.path[:1] != [_BACKEND_DIR]:
    sys.path.insert(0, _BACKEND_DIR)

from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

import config  # noqa: E402
import ytdlp_update  # noqa: E402

ytdlp_update.activate()  # harus sebelum yt_dlp di-import di mana pun

import db  # noqa: E402
import keys  # noqa: E402
import pipeline  # noqa: E402
import styles  # noqa: E402
import tiktok  # noqa: E402
import youtube  # noqa: E402
from variants import Format, Resolution, router as export_router  # noqa: E402
from config import COOKIES_FILE, DENO, FFMPEG, GITHUB_REPO, PROVIDERS, SHELL_VERSION, TOKEN, YUNET  # noqa: E402
from server_util import first_line, run  # noqa: E402

VERSION = "2.2.0"
app = FastAPI(title="Klipku backend", version=VERSION)
app.include_router(export_router)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["null", "file://"],
    allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
    allow_headers=["X-Klipku-Token", "Content-Type"],
    expose_headers=["X-Klipku-Provisional"],
)


def _assert_web_upload_path(path: Path) -> None:
    """Di mode Web (Docker), batasi akses file lokal hanya ke folder uploads internal."""
    if not config.WEB:
        return
    uploads_root = (config.DATA / "uploads").resolve()
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise HTTPException(400, "File tidak ditemukan") from exc
    if uploads_root not in resolved.parents:
        raise HTTPException(403, "Akses path lokal dibatasi pada mode web")


@app.middleware("http")
async def check_token(request: Request, call_next):
    if request.method != "OPTIONS" and TOKEN:
        got = request.headers.get("X-Klipku-Token") or request.query_params.get("t") or ""
        if not secrets.compare_digest(got.encode("utf-8"), TOKEN.encode("utf-8")):
            return JSONResponse({"detail": "token salah"}, status_code=401)
    try:
        return await call_next(request)
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        return JSONResponse({"detail": f"Kesalahan server ({exc.__class__.__name__}): {exc}"}, status_code=500)


@app.on_event("startup")
def startup():
    db.init()
    styles.seed()
    pipeline.start_worker()
    youtube.start_worker()
    tiktok.start_worker()


# ---------- sistem ----------

@app.get("/health")
def health():
    ok_ff, ff = run([FFMPEG, "-hide_banner", "-version"])
    ok_dn, dn = run([DENO, "--version"])
    try:
        import yt_dlp.version as ytv
        ytdlp = ytv.__version__
    except Exception as e:  # noqa: BLE001
        ytdlp = f"error: {e}"
    try:
        import cv2
        opencv = cv2.__version__
    except Exception as e:  # noqa: BLE001
        opencv = f"error: {e}"
    return {
        "app": VERSION,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "engine_dir": str(config.ENGINE),
        "output_dir": str(pipeline.output_root()),
        "ffmpeg": first_line(ff) if ok_ff else f"error: {first_line(ff)}",
        "deno": first_line(dn) if ok_dn else f"error: {first_line(dn)}",
        "yt_dlp": ytdlp,
        "opencv": opencv,
        "yunet_model": YUNET.exists(),
    }


@app.post("/selftest")
def selftest_route():
    import selftest
    return selftest.selftest()


# ---------- settings ----------

GamingSplit = Annotated[float, Field(ge=0.25, le=0.60, allow_inf_nan=False)]


class WatermarkIn(BaseModel):
    mode: str = "off"
    text: str = ""
    position: str = "tr"
    opacity: float = 0.85
    size: float = 0.18


class SettingsIn(BaseModel):
    transcribe_mode: str | None = None
    whisper_model: str | None = None
    watermark: WatermarkIn | None = None
    cookies_mode: str | None = None
    cookies_browser: str | None = None
    theme: str | None = None
    caption_style_id: str | None = None
    provider: str | None = None
    model: str | None = None
    output_dir: str | None = None
    clip_count: int | None = None
    clip_duration: str | None = None
    resolution: Resolution | None = None
    welcome_seen: bool | None = None


@app.get("/settings")
def get_settings():
    import fetch
    import whisper_local
    st = db.get_settings()
    st["output_dir_effective"] = str(pipeline.output_root())
    st["watermark_image"] = pipeline.WATERMARK_IMG.exists()
    st["cookies_file"] = fetch.cookies_file_info(COOKIES_FILE)
    st["whisper"] = whisper_local.status()
    return {"settings": st, "keys": keys.status(PROVIDERS), "providers": PROVIDERS}


@app.put("/settings")
def put_settings(body: SettingsIn):
    import fetch
    data = body.model_dump(exclude_unset=True)
    if "resolution" in data and data["resolution"] is None:
        raise HTTPException(400, "Pilih resolusi video")
    if "provider" in data and data["provider"] not in PROVIDERS:
        raise HTTPException(400, "provider tidak dikenal")
    if "transcribe_mode" in data and data["transcribe_mode"] not in ("online", "offline"):
        raise HTTPException(400, "mode transkrip tidak dikenal")
    if "cookies_mode" in data and data["cookies_mode"] not in fetch.COOKIES_MODES:
        raise HTTPException(400, "mode cookies tidak dikenal")
    if config.WEB and data.get("cookies_mode") == "browser":
        raise HTTPException(403, "Mode cookies browser tidak tersedia di mode web")
    if "cookies_browser" in data and data["cookies_browser"] not in fetch.COOKIES_BROWSERS:
        raise HTTPException(400, "browser cookies tidak dikenal")
    if "theme" in data and data["theme"] not in ("dark", "glass", "light"):
        raise HTTPException(400, "tema tidak dikenal")
    if "whisper_model" in data:
        import whisper_local
        if data["whisper_model"] not in whisper_local.MODELS:
            raise HTTPException(400, "model tidak dikenal")
    if body.watermark is not None:
        data["watermark"] = w = body.watermark.model_dump()  # isi default untuk field yang tidak dikirim
        if w["mode"] not in ("off", "text", "image") or w["position"] not in ("tl", "tr", "bl", "br"):
            raise HTTPException(400, "pengaturan watermark tidak valid")
        w["opacity"] = max(0.05, min(1.0, float(w["opacity"])))
        w["size"] = max(0.05, min(0.5, float(w["size"])))
        w["text"] = (w["text"] or "")[:60]
    if data.get("output_dir"):
        if config.WEB:
            raise HTTPException(403, "Folder output tidak dapat diubah di mode web")
        p = Path(data["output_dir"])
        try:
            p.mkdir(parents=True, exist_ok=True)
            (p / ".klipku-write-test").write_text("ok")
            (p / ".klipku-write-test").unlink()
        except OSError as e:
            raise HTTPException(400, f"Folder output tidak bisa ditulis: {e}") from None
    for k, v in data.items():
        db.set_setting(k, v)
    return get_settings()


class KeyIn(BaseModel):
    key: str


@app.put("/settings/keys/{provider}")
def put_key(provider: str, body: KeyIn):
    if provider not in PROVIDERS:
        raise HTTPException(404, "provider tidak dikenal")
    keys.set_(provider, body.key)
    return {"ok": True, "keys": keys.status(PROVIDERS)}


class CookiesIn(BaseModel):
    content: str


@app.put("/settings/cookies")
def put_cookies(body: CookiesIn):
    """Simpan file Netscape cookies.txt ke folder data lokal (tidak pernah diekspos ulang)."""
    import os
    import fetch

    raw = body.content or ""
    if len(raw.encode("utf-8", errors="ignore")) > 5 * 1024 * 1024:
        raise HTTPException(400, "File cookies.txt terlalu besar (maks 5 MB).")
    ok, total, yt, msg = fetch.validate_cookies_text(raw)
    if not ok:
        raise HTTPException(400, msg)
    COOKIES_FILE.parent.mkdir(parents=True, exist_ok=True)
    COOKIES_FILE.write_text(raw, encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(COOKIES_FILE, 0o600)
        except OSError:
            pass
    db.set_setting("cookies_mode", "file")
    return {"ok": True, "message": msg, "yt_entries": yt, "entries": total, "cookies_file": fetch.cookies_file_info(COOKIES_FILE)}


@app.delete("/settings/cookies")
def delete_cookies():
    import fetch
    COOKIES_FILE.unlink(missing_ok=True)
    if db.get_settings().get("cookies_mode") == "file":
        db.set_setting("cookies_mode", "off")
    return {"ok": True, "cookies_file": fetch.cookies_file_info(COOKIES_FILE)}


@app.post("/settings/test-cookies")
def test_cookies():
    import fetch
    st = db.get_settings()
    return fetch.test_cookies_config(st.get("cookies_mode") or "off", st.get("cookies_browser") or "firefox", COOKIES_FILE)


class PathIn(BaseModel):
    path: str


@app.put("/settings/watermark-image")
def put_watermark_image(body: PathIn):
    """Salin gambar logo ke folder data sebagai PNG (ffmpeg mengonversi JPG/WEBP/PNG)."""
    src = Path(body.path)
    _assert_web_upload_path(src)
    if not src.is_file():
        raise HTTPException(400, "File gambar tidak ditemukan")
    with TemporaryDirectory(dir=pipeline.WATERMARK_IMG.parent) as directory:
        logo = Path(directory) / "watermark.png"
        ok, out = run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", src, "-frames:v", "1",
                       "-vf", "scale='min(1200,iw)':-2", logo])
        if not ok:
            raise HTTPException(400, f"Gambar tidak bisa dibaca: {out[-200:]}")
        logo.replace(pipeline.WATERMARK_IMG)
    return {"ok": True}


@app.get("/settings/watermark-image")
def get_watermark_image():
    if not pipeline.WATERMARK_IMG.exists():
        raise HTTPException(404, "belum ada logo")
    return FileResponse(pipeline.WATERMARK_IMG, media_type="image/png")


@app.post("/models/whisper/{name}/download")
def whisper_download(name: str):
    import whisper_local
    try:
        whisper_local.start_download(name)
    except ValueError as e:
        raise HTTPException(404, str(e)) from None
    return whisper_local.status()


@app.delete("/models/whisper/{name}")
def whisper_delete(name: str):
    import whisper_local
    try:
        whisper_local.delete(name)
    except ValueError as e:
        raise HTTPException(404, str(e)) from None
    return whisper_local.status()


@app.get("/models/whisper")
def whisper_status():
    import whisper_local
    return whisper_local.status()


@app.get("/engine/ytdlp")
def ytdlp_status():
    try:
        latest, _ = ytdlp_update.check_latest()
    except Exception:  # noqa: BLE001
        latest = None
    return {"active": ytdlp_update.active_version(), "latest": latest}


@app.post("/engine/update-ytdlp")
def ytdlp_do_update():
    try:
        return ytdlp_update.update()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"Update yt-dlp gagal: {e}") from None


@app.get("/engine/app-update")
def check_app_update():
    """Cek versi terbaru Klipku & aset installer dari GitHub Releases."""
    import app_update
    import httpx
    try:
        info = app_update.check(VERSION)
        info["download"] = app_update.status()
        return info
    except RuntimeError as e:
        raise HTTPException(503, str(e)) from None
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Tidak bisa terhubung ke GitHub: {e}") from None


@app.post("/engine/app-update/download")
def start_app_update_download():
    import app_update
    import httpx
    try:
        return app_update.start_download(VERSION)
    except RuntimeError as e:
        raise HTTPException(400, str(e)) from None
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Tidak bisa terhubung ke GitHub: {e}") from None


@app.get("/engine/app-update/status")
def app_update_status():
    import app_update
    return app_update.status()


@app.post("/engine/app-update/cancel")
def cancel_app_update():
    import app_update
    app_update.cancel()
    return app_update.status()


def _filter_provider_models(provider: str, data: list) -> list[str]:
    import re
    defaults = list(PROVIDERS[provider]["models"])
    raw_ids = []
    for item in data or []:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if not mid:
            continue
        if provider == "gemini" and mid.startswith("models/"):
            mid = mid[7:]
        raw_ids.append(mid)

    seen = set()
    uniq = []
    for m in raw_ids:
        if m not in seen:
            seen.add(m)
            uniq.append(m)

    if provider == "gemini":
        skip = ("embedding", "imagen", "veo", "aqa", "tts", "whisper", "audio", "lyria",
                "robotics", "computer-use", "live", "tuning", "image-generation", "deep-research")
        filtered = [
            m for m in uniq
            if m.lower().startswith(("gemini-", "gemma-")) and not any(s in m.lower() for s in skip)
        ]

        def _gem_key(m: str):
            ml = m.lower()
            is_gem = 0 if ml.startswith("gemini-") else 1
            nums = [int(x) for x in re.findall(r"\d+", ml)[:2]]
            ver = tuple(-n for n in (nums + [0, 0])[:2])
            is_preview = 1 if any(t in ml for t in ("preview", "exp", "001", "002")) else 0
            tier = 0 if "flash" in ml and "lite" not in ml else 1 if "flash-lite" in ml else 2 if "pro" in ml else 3
            return (is_gem, ver, is_preview, tier, ml)

        filtered.sort(key=_gem_key)
        return filtered or defaults

    if provider == "groq":
        skip = ("whisper", "playai-tts", "orpheus", "prompt-guard", "llama-guard", "safeguard")
        filtered = [m for m in uniq if not any(s in m.lower() for s in skip)]
        prioritized = [m for m in defaults if m in filtered]
        rest = sorted(m for m in filtered if m not in prioritized)
        return (prioritized + rest) or defaults

    if provider == "openrouter":
        free_models = sorted(m for m in uniq if m.endswith(":free"))
        others = [m for m in uniq if not m.endswith(":free")]
        out = []
        for m in defaults + free_models[:40] + others[:40]:
            if m not in out:
                out.append(m)
        return out or defaults

    return uniq or defaults


@app.get("/settings/models/{provider}")
def list_provider_models(provider: str):
    """Ambil daftar model chat yang tersedia langsung dari API key pengguna."""
    import httpx
    if provider not in PROVIDERS:
        raise HTTPException(404, "provider tidak dikenal")
    defaults = list(PROVIDERS[provider]["models"])
    k = keys.get(provider)
    if not k:
        return {"ok": False, "models": defaults, "source": "default", "message": "Key belum diisi"}
    try:
        r = httpx.get(
            PROVIDERS[provider]["base"] + "/models",
            headers=config.api_headers(provider, k),
            timeout=20,
        )
    except httpx.HTTPError as e:
        return {"ok": False, "models": defaults, "source": "default", "message": f"Tidak bisa terhubung: {e}"}
    if r.status_code != 200:
        msg = config.explain_auth_error(PROVIDERS[provider]["label"], r.status_code, r.text)
        return {"ok": False, "models": defaults, "source": "default", "message": msg}
    try:
        payload = r.json()
        items = payload.get("data") if isinstance(payload, dict) else []
    except Exception:  # noqa: BLE001
        items = []
    models = _filter_provider_models(provider, items)
    return {"ok": True, "models": models, "source": "api", "count": len(models)}


@app.post("/settings/test-key/{provider}")
def test_key(provider: str):
    import httpx
    if provider not in PROVIDERS:
        raise HTTPException(404, "provider tidak dikenal")
    k = keys.get(provider)
    if not k:
        return {"ok": False, "message": "Key belum diisi"}
    try:
        r = httpx.get(
            PROVIDERS[provider]["base"] + "/models",
            headers=config.api_headers(provider, k),
            timeout=20,
        )
    except httpx.HTTPError as e:
        return {"ok": False, "message": f"Tidak bisa terhubung: {e}"}
    if r.status_code == 200:
        return {"ok": True, "message": "Key valid"}
    return {"ok": False, "message": config.explain_auth_error(PROVIDERS[provider]["label"], r.status_code, r.text)}


# ---------- sesi & klip ----------

class SourceIn(BaseModel):
    url: str | None = None
    file_path: str | None = None


class NicheSlotIn(BaseModel):
    day: int = Field(ge=0, le=6)
    time: str


class NicheIn(BaseModel):
    name: str
    platforms: list[str] = Field(default_factory=list)
    schedules: dict[str, list[NicheSlotIn]] = Field(default_factory=dict)


NICHE_PLATFORMS = {"youtube", "tiktok", "instagram", "facebook", "other"}


def _clean_niche(body: NicheIn):
    name = body.name.strip()
    if not name or len(name) > 60:
        raise HTTPException(400, "Nama niche wajib diisi (maksimal 60 karakter)")
    platforms = list(dict.fromkeys(body.platforms))
    if any(platform not in NICHE_PLATFORMS for platform in platforms):
        raise HTTPException(400, "Platform niche tidak dikenal")
    schedules = {}
    for platform, slots in body.schedules.items():
        if platform not in platforms:
            raise HTTPException(400, "Jadwal hanya boleh dibuat untuk platform yang aktif")
        clean_slots = set()
        for slot in slots:
            try:
                parsed_time = datetime.strptime(slot.time, "%H:%M")
            except ValueError:
                raise HTTPException(400, f"Waktu jadwal {platform} harus menggunakan format HH:MM") from None
            if parsed_time.strftime("%H:%M") != slot.time:
                raise HTTPException(400, f"Waktu jadwal {platform} harus menggunakan format HH:MM")
            clean_slots.add((slot.day, slot.time))
        schedules[platform] = [{"day": day, "time": at} for day, at in sorted(clean_slots)]
    return name, platforms, schedules


def _niche_response(row):
    account = (
        db.one(
            "SELECT id, channel_id, channel_title FROM youtube_accounts WHERE id=?",
            (row["youtube_account_id"],),
        )
        if row.get("youtube_account_id") else None
    )
    tiktok_account = (
        db.one(
            "SELECT id, open_id, display_name FROM tiktok_accounts WHERE id=?",
            (row["tiktok_account_id"],),
        )
        if row.get("tiktok_account_id") else None
    )
    return {
        **row,
        "platforms": json.loads(row["platforms"] or "[]"),
        "schedules": json.loads(row["schedules"] or "{}"),
        "youtube_account": account,
        "tiktok_account": tiktok_account,
        "is_default": row["id"] == db.DEFAULT_NICHE_ID,
    }


@app.get("/niches")
def list_niches():
    return {"niches": [_niche_response(row) for row in db.all_("SELECT * FROM niches ORDER BY name COLLATE NOCASE")]}


class YouTubeOAuthClientIn(BaseModel):
    client_id: str = ""
    client_secret: str = ""


@app.get("/youtube/oauth-client")
def get_youtube_oauth_client():
    return youtube.oauth_client_status()


@app.put("/youtube/oauth-client")
def put_youtube_oauth_client(body: YouTubeOAuthClientIn):
    if config.WEB:
        raise HTTPException(403, "Autopost YouTube hanya tersedia di aplikasi desktop lokal.")
    try:
        return youtube.save_oauth_client(body.client_id, body.client_secret)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/niches/{niche_id}/youtube/connect")
def start_youtube_connect(niche_id: str):
    try:
        return youtube.start_connect(niche_id)
    except youtube.OAuthError as exc:
        raise HTTPException(403 if config.WEB else 400, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/youtube/oauth/flows/{flow_id}")
def get_youtube_oauth_flow(flow_id: str):
    try:
        return youtube.flow_status(flow_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.delete("/niches/{niche_id}/youtube")
def disconnect_youtube_niche(niche_id: str):
    try:
        return youtube.disconnect_niche(niche_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/scheduled-posts/{post_id}/youtube/retry")
def retry_youtube_post(post_id: str):
    try:
        return youtube.retry_post(post_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


class TikTokOAuthClientIn(BaseModel):
    client_key: str = ""
    client_secret: str = ""


@app.get("/tiktok/oauth-client")
def get_tiktok_oauth_client():
    return tiktok.oauth_client_status()


@app.put("/tiktok/oauth-client")
def put_tiktok_oauth_client(body: TikTokOAuthClientIn):
    if config.WEB:
        raise HTTPException(403, "Upload TikTok hanya tersedia di aplikasi desktop lokal.")
    try:
        return tiktok.save_oauth_client(body.client_key, body.client_secret)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/niches/{niche_id}/tiktok/connect")
def start_tiktok_connect(niche_id: str):
    try:
        return tiktok.start_connect(niche_id)
    except tiktok.OAuthError as exc:
        raise HTTPException(403 if config.WEB else 400, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/tiktok/oauth/flows/{flow_id}")
def get_tiktok_oauth_flow(flow_id: str):
    try:
        return tiktok.flow_status(flow_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.delete("/niches/{niche_id}/tiktok")
def disconnect_tiktok_niche(niche_id: str):
    try:
        return tiktok.disconnect_niche(niche_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/scheduled-posts/{post_id}/tiktok/retry")
def retry_tiktok_post(post_id: str):
    try:
        return tiktok.retry_post(post_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/niches")
def create_niche(body: NicheIn):
    name, platforms, schedules = _clean_niche(body)
    if db.one("SELECT id FROM niches WHERE name=? COLLATE NOCASE", (name,)):
        raise HTTPException(409, "Nama niche sudah digunakan")
    niche_id = db.new_id()
    ts = db.now()
    try:
        db.exec_(
            "INSERT INTO niches(id, name, platforms, schedules, created_at, updated_at) VALUES(?,?,?,?,?,?)",
            (niche_id, name, json.dumps(platforms), json.dumps(schedules), ts, ts),
        )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, f"Niche tidak dapat dibuat: {exc}") from exc
    return _niche_response(db.one("SELECT * FROM niches WHERE id=?", (niche_id,)))


@app.put("/niches/{niche_id}")
def update_niche(niche_id: str, body: NicheIn):
    if not db.one("SELECT id FROM niches WHERE id=?", (niche_id,)):
        raise HTTPException(404, "Niche tidak ditemukan")
    name, platforms, schedules = _clean_niche(body)
    if db.one("SELECT id FROM niches WHERE name=? COLLATE NOCASE AND id!=?", (name, niche_id)):
        raise HTTPException(409, "Nama niche sudah digunakan")
    try:
        db.update("niches", niche_id, {
            "name": name,
            "platforms": json.dumps(platforms),
            "schedules": json.dumps(schedules),
        })
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, f"Niche tidak dapat disimpan: {exc}") from exc
    return _niche_response(db.one("SELECT * FROM niches WHERE id=?", (niche_id,)))


@app.delete("/niches/{niche_id}")
def delete_niche(niche_id: str):
    if niche_id == db.DEFAULT_NICHE_ID:
        raise HTTPException(400, "Niche bawaan Umum tidak dapat dihapus")
    niche = db.one(
        "SELECT id, youtube_account_id, tiktok_account_id FROM niches WHERE id=?",
        (niche_id,),
    )
    if not niche:
        raise HTTPException(404, "Niche tidak ditemukan")
    if db.one("SELECT id FROM sessions WHERE niche_id=? LIMIT 1", (niche_id,)):
        raise HTTPException(409, "Niche masih dipakai oleh video dan tidak dapat dihapus")
    db.exec_("DELETE FROM niches WHERE id=?", (niche_id,))
    youtube.cleanup_account_if_unused(niche["youtube_account_id"])
    tiktok.cleanup_account_if_unused(niche["tiktok_account_id"])
    return {"ok": True}


class SessionIn(BaseModel):
    niche_id: str
    url: str | None = None
    urls: list[str] | None = None
    file_path: str | None = None
    sources: list[SourceIn] | None = None
    provider: str | None = None
    model: str | None = None
    clip_count: int | Literal["-"] | None = None
    clip_duration: str | None = None
    format: Format | None = None
    face_tracking: bool = True
    object_tracking: bool = False
    resolution: Resolution | None = None
    subtitle_on: bool = True
    subtitle_lang: str | None = None
    gaming_split: GamingSplit | None = None
    language: str | None = None
    caption_style_id: str | None = None
    title_overlay: bool = False
    hook_clip_on: bool = False
    prompt: str | None = None
    include_brief: str | None = None
    exclude_brief: str | None = None
    promo_text: str | None = None
    compile_mode: bool = False
    podcast_mode: bool = False
    podcast_focus: Literal["host", "everyone"] = "host"


class DuplicateCheckIn(BaseModel):
    sources: list[SourceIn] = Field(default_factory=list)


FORMATS = {"face916", "blurbg916", "square", "landscape", "gaming916"}
CLIP_DURATIONS = {"30", "60", "90", "30-60", "60-90"}
SUBTITLE_LANGS = {"", "id", "en", "ms", "ja", "ko"}


def _parse_session_urls(url: str | None, urls: list[str] | None) -> list[str]:
    raw: list[str] = []
    if urls:
        for u in urls:
            for line in str(u or "").splitlines():
                s = line.strip()
                if s:
                    raw.append(s)
    elif url:
        for line in str(url).splitlines():
            s = line.strip()
            if s:
                raw.append(s)
    seen: set[str] = set()
    out: list[str] = []
    for s in raw:
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _source_identity(source: dict):
    if source.get("url"):
        return "url", source["url"].strip()
    if source.get("file_path"):
        try:
            path = str(Path(source["file_path"]).expanduser().resolve())
        except (OSError, RuntimeError):
            path = source["file_path"].strip()
        return "file_path", path
    return None


@app.post("/sessions/check-duplicates")
def check_duplicate_sources(body: DuplicateCheckIn):
    sources = []
    for source in body.sources:
        if bool(source.url) == bool(source.file_path):
            raise HTTPException(400, "Setiap sumber harus berisi satu link atau satu file lokal")
        sources.append({"url": source.url.strip() if source.url else None, "file_path": source.file_path})
    if not sources:
        return {"duplicates": []}

    identities = {_source_identity(source): source for source in sources}
    matches = {}
    rows = db.all_(
        "SELECT s.id, s.title, s.source_url, s.source_path, s.opts, s.created_at "
        "FROM sessions s WHERE EXISTS (SELECT 1 FROM clips c WHERE c.session_id=s.id) "
        "ORDER BY s.created_at DESC"
    )
    for row in rows:
        previous_sources = [{"url": row["source_url"], "file_path": row["source_path"]}]
        try:
            options = json.loads(row.get("opts") or "{}")
        except (TypeError, ValueError):
            options = {}
        previous_sources.extend(options.get("sources") or [])
        previous_sources.extend({"url": url} for url in options.get("urls") or [])
        for previous in previous_sources:
            identity = _source_identity(previous)
            source = identities.get(identity)
            if identity and source and identity not in matches:
                matches[identity] = {
                    "source": source["url"] or source["file_path"],
                    "session_id": row["id"],
                    "title": row["title"],
                    "created_at": row["created_at"],
                }
    return {"duplicates": list(matches.values())}


@app.post("/sessions")
def create_session(body: SessionIn):
    niche = db.one("SELECT id, platforms, schedules FROM niches WHERE id=?", (body.niche_id,))
    if not niche:
        raise HTTPException(400, "Pilih niche yang valid sebelum membuat video")
    platforms = json.loads(niche["platforms"] or "[]")
    schedules = json.loads(niche["schedules"] or "{}")
    if not platforms or any(not schedules.get(platform) for platform in platforms):
        raise HTTPException(400, "Atur minimal satu platform dan slot jadwalnya di menu Niche sebelum membuat video")
    if body.sources:
        sources = body.sources
    else:
        clean_urls = _parse_session_urls(body.url, body.urls)
        if bool(clean_urls) == bool(body.file_path):
            raise HTTPException(400, "Isi salah satu: link video atau file lokal")
        sources = (
            [SourceIn(url=url) for url in clean_urls]
            if clean_urls else [SourceIn(file_path=body.file_path)]
        )
    if not sources or len(sources) > 10:
        raise HTTPException(400, "Jumlah sumber video harus 1 sampai 10")
    if body.podcast_mode and len(sources) != 1:
        raise HTTPException(400, "Mode podcast hanya mendukung satu sumber video per sesi")
    for source in sources:
        if bool(source.url) == bool(source.file_path):
            raise HTTPException(400, "Setiap sumber harus berisi satu link atau satu file lokal")
        if source.url and not source.url.strip().lower().startswith(("http://", "https://")):
            raise HTTPException(400, "Link harus diawali http:// atau https://")
        if source.file_path:
            _assert_web_upload_path(Path(source.file_path))
            try:
                exists = Path(source.file_path).is_file()
            except OSError as e:
                raise HTTPException(400, f"File tidak bisa diakses: {e}") from None
            if not exists:
                raise HTTPException(400, f"File tidak ditemukan: {source.file_path}")
    if body.prompt and len(body.prompt) > 10000:
        raise HTTPException(400, "Brief momen maksimal 10.000 karakter")
    if body.include_brief and len(body.include_brief) > 10000:
        raise HTTPException(400, "Brief yang dicari maksimal 10.000 karakter")
    if body.exclude_brief and len(body.exclude_brief) > 10000:
        raise HTTPException(400, "Brief yang dihindari maksimal 10.000 karakter")
    if body.promo_text and len(body.promo_text) > 1000:
        raise HTTPException(400, "Label/caption produk maksimal 1.000 karakter")
    if body.format and body.format not in FORMATS:
        raise HTTPException(400, "format tidak dikenal")
    if body.object_tracking and (body.format or "face916") not in {"face916", "square"}:
        raise HTTPException(400, "Smart product/object tracking tersedia untuk format Face 9:16 dan Square")
    if body.clip_duration and body.clip_duration not in CLIP_DURATIONS:
        raise HTTPException(400, "durasi klip tidak dikenal")
    if body.subtitle_lang is not None and body.subtitle_lang.strip().lower() not in SUBTITLE_LANGS:
        raise HTTPException(400, "bahasa terjemahan subtitle tidak dikenal")
    if body.clip_count is not None and body.clip_count != "-" and not 0 <= body.clip_count <= 10:
        raise HTTPException(400, "Jumlah klip 0 sampai 10 atau -")
    try:
        params = body.model_dump()
        params["niche_id"] = body.niche_id
        params["sources"] = [
            {"url": s.url.strip() if s.url else None, "file_path": s.file_path}
            for s in sources
        ]
        params["urls"] = [s.url.strip() for s in sources if s.url]
        return pipeline.create_session(params)
    except (ValueError, OSError) as e:
        raise HTTPException(400, str(e)) from None


@app.get("/sessions")
def list_sessions(limit: int = 50, offset: int = 0):
    rows = db.all_(
        "SELECT s.*, (SELECT COUNT(*) FROM clips c WHERE c.session_id=s.id AND c.status='done') AS done_count, "
        "(SELECT c.id FROM clips c WHERE c.session_id=s.id AND c.thumb_path IS NOT NULL ORDER BY c.rank LIMIT 1) AS cover_clip "
        "FROM sessions s ORDER BY s.created_at DESC LIMIT ? OFFSET ?", (limit, offset))
    return {"sessions": rows}


@app.get("/kanban")
def kanban(limit: int = 300):
    limit = max(1, min(500, limit))
    rows = db.all_(
        "SELECT c.*, s.title AS session_title, s.source_url, s.stage AS session_stage, "
        "n.name AS niche_name, n.youtube_account_id, n.tiktok_account_id "
        "FROM clips c JOIN sessions s ON s.id=c.session_id "
        "JOIN niches n ON n.id=c.niche_id "
        "ORDER BY c.updated_at DESC LIMIT ?", (limit,),
    )
    if rows:
        ids = [row["id"] for row in rows]
        placeholders = ",".join("?" for _ in ids)
        posts = db.all_(
            f"SELECT clip_id, id, platform, scheduled_at, status, published_at, youtube_status, "
            f"youtube_video_id, youtube_error, tiktok_status, tiktok_publish_id, "
            f"tiktok_uploaded_bytes, tiktok_error FROM scheduled_posts "
            f"WHERE clip_id IN ({placeholders}) ORDER BY scheduled_at", ids,
        )
        by_clip = {clip_id: [] for clip_id in ids}
        for post in posts:
            by_clip[post["clip_id"]].append(post)
        for row in rows:
            row["scheduled_posts"] = by_clip[row["id"]]
    return {"clips": rows}


@app.get("/sessions/{sid}")
def get_session(sid: str):
    s = db.one("SELECT * FROM sessions WHERE id=?", (sid,))
    if not s:
        raise HTTPException(404, "sesi tidak ada")
    s["clips"] = db.all_("SELECT * FROM clips WHERE session_id=? ORDER BY score_total DESC, rank", (sid,))
    for c in s["clips"]:
        t = db.one("SELECT path FROM crop_tracks WHERE clip_id=?", (c["id"],))
        c["tracking"] = None
        if t:
            a = json.loads(t["path"])
            mode = a.get("tracking_mode", "face")
            expected_mode = "object" if c.get("object_tracking") else "face"
            if mode == expected_mode:
                c["tracking"] = {
                    "shots": len(a["shots"]),
                    "dual_shots": sum(1 for sh in a["shots"] if len(sh["tracks"]) >= 2),
                    "face_shots": sum(1 for sh in a["shots"] if sh["tracks"]),
                    "object_shots": sum(1 for sh in a["shots"] if sh["tracks"]),
                    "tracking_mode": mode,
                    "facecam": bool(a.get("facecam")),
                }
    s["result_dir"] = str(pipeline.result_dir(s))
    return s


@app.get("/sessions/{sid}/events")
async def session_events(sid: str, since: int = 0):
    async def gen():
        seq = since
        while True:
            evs = await asyncio.to_thread(pipeline.events_since, sid, seq, 15.0)
            if not evs:
                yield ": ping\n\n"
                continue
            for e in evs:
                seq = e["seq"] + 1
                yield f"data: {json.dumps(e)}\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.post("/sessions/{sid}/cancel")
def cancel_session(sid: str):
    pipeline.cancel(sid)
    return {"ok": True}


@app.post("/sessions/{sid}/retry")
def retry_session(sid: str):
    s = db.one("SELECT stage FROM sessions WHERE id=?", (sid,))
    if not s:
        raise HTTPException(404, "sesi tidak ada")
    if s["stage"] not in ("error", "cancelled"):
        raise HTTPException(400, "Sesi ini tidak sedang gagal atau dibatalkan")
    try:
        pipeline.retry(sid)
    except pipeline.SessionBusy as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True}


@app.get("/active")
def active_session():
    """Sesi yang sedang berjalan (untuk indikator di sidebar)."""
    s = db.one("SELECT id, title, source_url, stage FROM sessions WHERE stage IN "
               "('queued','fetch','transcribe','detect','render') ORDER BY updated_at DESC LIMIT 1")
    if not s:
        return {"session": None}
    last = next((e for e in reversed(pipeline._events.get(s["id"], [])) if e["kind"] == "progress"), None)
    s["pct"] = last["pct"] if last and last["stage"] == s["stage"] else 0
    s["detail"] = last.get("detail") if last and last["stage"] == s["stage"] else None
    return {"session": s}


@app.post("/sessions/{sid}/render-all")
def render_all(sid: str):
    if not db.one("SELECT id FROM sessions WHERE id=?", (sid,)):
        raise HTTPException(404, "sesi tidak ada")
    uploaded = db.one(
        "SELECT p.id FROM scheduled_posts p JOIN clips c ON c.id=p.clip_id "
        "WHERE c.session_id=? AND ("
        "(p.platform='youtube' AND (p.youtube_status='uploading' OR p.youtube_session_url IS NOT NULL "
        "OR p.youtube_video_id IS NOT NULL)) OR "
        "(p.platform='tiktok' AND (p.tiktok_status IN ('uploading','processing','inbox') "
        "OR p.tiktok_upload_url IS NOT NULL OR "
        "(p.tiktok_publish_id IS NOT NULL AND p.tiktok_status NOT IN ('published','failed'))))) LIMIT 1",
        (sid,),
    )
    if uploaded:
        raise HTTPException(409, "Render ulang tidak mengubah video yang sudah diunggah ke YouTube atau TikTok.")
    try:
        pipeline.render_again(sid)
    except pipeline.SessionBusy as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True}


@app.delete("/sessions/{sid}")
def delete_session(sid: str):
    if config.WEB:
        row = db.one("SELECT source_path FROM sessions WHERE id=?", (sid,))
    conn = db.conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        active_youtube = conn.execute(
            "SELECT p.id FROM scheduled_posts p JOIN clips c ON c.id=p.clip_id "
            "WHERE c.session_id=? AND p.status='scheduled' AND ("
            "(p.platform='youtube' AND (p.youtube_status='uploading' OR p.youtube_session_url IS NOT NULL OR "
            "(p.youtube_video_id IS NOT NULL AND p.youtube_status!='published'))) OR "
            "(p.platform='tiktok' AND (p.tiktok_status IN ('uploading','processing','inbox') "
            "OR p.tiktok_upload_url IS NOT NULL OR "
            "(p.tiktok_publish_id IS NOT NULL AND p.tiktok_status NOT IN ('published','failed'))))) LIMIT 1",
            (sid,),
        ).fetchone()
        if active_youtube:
            raise HTTPException(
                409,
                "Sesi memiliki video YouTube yang menunggu tayang atau video TikTok yang menunggu diselesaikan. "
                "Selesaikan atau batalkan proses platform sebelum menghapus sesi.",
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    pipeline.cancel(sid)
    conn.execute("BEGIN IMMEDIATE")
    try:
        active_youtube = conn.execute(
            "SELECT p.id FROM scheduled_posts p JOIN clips c ON c.id=p.clip_id "
            "WHERE c.session_id=? AND p.status='scheduled' AND ("
            "(p.platform='youtube' AND (p.youtube_status='uploading' OR p.youtube_session_url IS NOT NULL OR "
            "(p.youtube_video_id IS NOT NULL AND p.youtube_status!='published'))) OR "
            "(p.platform='tiktok' AND (p.tiktok_status IN ('uploading','processing','inbox') "
            "OR p.tiktok_upload_url IS NOT NULL OR "
            "(p.tiktok_publish_id IS NOT NULL AND p.tiktok_status NOT IN ('published','failed'))))) LIMIT 1",
            (sid,),
        ).fetchone()
        if active_youtube:
            raise HTTPException(409, "Upload platform dimulai saat penghapusan. Coba lagi setelah selesai.")
        conn.execute("DELETE FROM sessions WHERE id=?", (sid,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    pipeline.cleanup_work(sid)
    if config.WEB and row and row["source_path"]:
        import shutil

        directory = Path(row["source_path"]).resolve().parent
        if directory.parent == (config.DATA / "uploads").resolve() and directory.name.startswith("upload-"):
            shutil.rmtree(directory, ignore_errors=True)
    return {"ok": True}


def _clean_rect(v):
    if not isinstance(v, (list, tuple)) or len(v) != 4:
        return None
    try:
        x, y, w, h = (float(n) for n in v)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(n) for n in (x, y, w, h)):
        raise HTTPException(400, "Koordinat crop harus berupa angka terbatas")
    w = max(0.05, min(1.0, w))
    h = max(0.05, min(1.0, h))
    x = max(0.0, min(1.0 - w, x))
    y = max(0.0, min(1.0 - h, y))
    return [round(x, 4), round(y, 4), round(w, 4), round(h, 4)]


def _clean_gaming_crop(raw) -> str:
    if not isinstance(raw, dict):
        return "{}"
    mode = raw.get("mode")
    if mode not in ("auto", "manual"):
        mode = "auto"
    out = {"mode": mode}
    for key in ("swap", "gameplay_fit"):
        if raw.get(key) is True:
            out[key] = True
    if raw.get("no_facecam") == "fit":
        out["no_facecam"] = "fit"
    for k in ("facecam", "gameplay"):
        rect = _clean_rect(raw.get(k))
        if rect:
            out[k] = rect
    return json.dumps(out)


def _clean_segments(raw, max_dur: float | None = None) -> list[dict]:
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw[:30]:
        if not isinstance(item, dict):
            continue
        try:
            s, e = float(item["s"]), float(item["e"])
        except (KeyError, TypeError, ValueError):
            continue
        if not math.isfinite(s) or not math.isfinite(e):
            continue
        s, e = max(0.0, s), max(0.0, e)
        if max_dur and max_dur > 0:
            s = min(s, max_dur)
            e = min(e, max_dur)
        if e - s < 0.5:
            continue
        note = str(item.get("note") or "")[:80].strip()
        out.append({"s": round(s, 3), "e": round(e, 3), "note": note})
    return out


class ShotCropIn(BaseModel):
    s: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    e: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    x: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
    y: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
    zoom: Annotated[float, Field(ge=1, le=3, allow_inf_nan=False)]


class FramingIn(BaseModel):
    shots: list[ShotCropIn] = Field(default_factory=list, max_length=150)
    mode: Literal["auto", "fit", "fill"] = "auto"
    x: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)] = 0.5
    y: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)] = 0.5
    zoom: Annotated[float, Field(ge=1, le=3, allow_inf_nan=False)] = 1
    background: Literal["black", "solid", "blur"] | None = None
    color: Annotated[str, Field(pattern=r"^#[0-9A-Fa-f]{6}$")] = "#000000"
    blur: Annotated[int, Field(ge=2, le=48)] = 24
    dim: Annotated[float, Field(ge=0, le=0.5, allow_inf_nan=False)] = 0.08


class ClipPatch(BaseModel):
    caption_style_id: str | None = None
    caption_overrides: dict[str, str] | None = None
    title_overlay: bool | None = None
    hook_clip_on: bool | None = None
    peak_s: float | None = None
    segments: list[dict] | None = None
    hook_title: str | None = None
    face_tracking: bool | None = None
    object_tracking: bool | None = None
    format: Format | None = None
    subtitle_on: bool | None = None
    resolution: Resolution | None = None
    gaming_split: GamingSplit | None = None
    gaming_crop: dict | None = None
    format_options: dict[Format, FramingIn] | None = None
    start_s: float | None = None
    end_s: float | None = None


class PublishingPatch(BaseModel):
    status: Literal["rendered", "ready", "posted"]
    platforms: list[str] = Field(default_factory=list)


SOCIAL_PLATFORMS = {"youtube", "tiktok", "instagram", "facebook", "other"}


@app.patch("/clips/{cid}/publishing")
def update_publishing(cid: str, body: PublishingPatch):
    clip = db.one("SELECT id, status, posted_platforms FROM clips WHERE id=?", (cid,))
    if not clip:
        raise HTTPException(404, "klip tidak ada")
    if body.status in ("ready", "posted") and clip["status"] != "done":
        raise HTTPException(400, "Klip harus berhasil dirender sebelum siap diposting")
    platforms = list(dict.fromkeys(body.platforms))
    if any(platform not in SOCIAL_PLATFORMS for platform in platforms):
        raise HTTPException(400, "Platform publikasi tidak dikenal")
    if body.status == "posted" and not platforms:
        raise HTTPException(400, "Pilih minimal satu platform yang sudah diposting")
    if body.status != "posted":
        platforms = []
    youtube_post = db.one(
        "SELECT youtube_status, youtube_video_id FROM scheduled_posts "
        "WHERE clip_id=? AND platform='youtube'",
        (cid,),
    )
    tiktok_post = db.one(
        "SELECT tiktok_status, tiktok_publish_id FROM scheduled_posts "
        "WHERE clip_id=? AND platform='tiktok'",
        (cid,),
    )
    already_posted = json.loads(clip["posted_platforms"] or "[]")
    if youtube_post and youtube_post["youtube_video_id"]:
        if youtube_post["youtube_status"] == "published" and "youtube" not in platforms:
            raise HTTPException(409, "Video YouTube ini sudah dipublikasikan dan statusnya tidak bisa dibatalkan.")
        if youtube_post["youtube_status"] == "uploaded" and "youtube" in platforms:
            raise HTTPException(409, "YouTube sedang menjadwalkan publikasi otomatis untuk video ini.")
    if (
        youtube_post
        and youtube_post["youtube_status"] in ("pending", "uploading")
        and "youtube" in platforms
        and "youtube" not in already_posted
    ):
        raise HTTPException(409, "Video YouTube ini sudah masuk antrean autopost; jangan tandai manual.")
    if tiktok_post and tiktok_post["tiktok_status"] == "published" \
            and tiktok_post["tiktok_publish_id"] and "tiktok" not in platforms:
        raise HTTPException(409, "Posting TikTok ini sudah diselesaikan dan statusnya tidak bisa dibatalkan.")
    if (
        tiktok_post
        and tiktok_post["tiktok_status"] in ("uploading", "processing")
        and "tiktok" in platforms
        and "tiktok" not in already_posted
    ):
        raise HTTPException(409, "Video TikTok sedang diunggah; tunggu hingga masuk ke Inbox TikTok.")
    db.update("clips", cid, {
        "publish_status": body.status,
        "posted_platforms": json.dumps(platforms),
    })
    for post in db.all_("SELECT * FROM scheduled_posts WHERE clip_id=?", (cid,)):
        if post["platform"] in platforms:
            fields = {
                "status": "published",
                "published_at": post["published_at"] or db.now(),
            }
            if post["platform"] == "youtube" and not post["youtube_video_id"]:
                fields.update({
                    "youtube_status": "published",
                    "youtube_session_url": None,
                    "youtube_uploaded_bytes": 0,
                })
            if post["platform"] == "tiktok":
                fields.update({
                    "tiktok_status": "published",
                    "tiktok_upload_url": None,
                    "tiktok_next_attempt_at": None,
                    "tiktok_error": None,
                })
            db.update("scheduled_posts", post["id"], fields)
        elif post["status"] == "published":
            if post["platform"] == "youtube" and post["youtube_video_id"]:
                continue
            fields = {"status": "scheduled", "published_at": None}
            if post["platform"] == "youtube":
                fields.update({
                    "youtube_status": "pending",
                    "youtube_session_url": None,
                    "youtube_uploaded_bytes": 0,
                    "youtube_error": None,
                    "youtube_next_attempt_at": None,
                })
            if post["platform"] == "tiktok":
                if post["tiktok_publish_id"]:
                    continue
                fields.update({
                    "tiktok_status": "pending",
                    "tiktok_upload_url": None,
                    "tiktok_uploaded_bytes": 0,
                    "tiktok_error": None,
                    "tiktok_next_attempt_at": None,
                })
            db.update("scheduled_posts", post["id"], fields)
    return db.one("SELECT publish_status, posted_platforms FROM clips WHERE id=?", (cid,))


class ClipNichePatch(BaseModel):
    niche_id: str


@app.patch("/clips/{cid}/niche")
def update_clip_niche(cid: str, body: ClipNichePatch):
    clip = db.one("SELECT id, niche_id, status, posted_platforms FROM clips WHERE id=?", (cid,))
    if not clip:
        raise HTTPException(404, "klip tidak ada")
    if clip["status"] in ("tracking", "rendering"):
        raise HTTPException(409, "Tunggu hingga render klip selesai sebelum mengganti niche")
    if not db.one("SELECT id FROM niches WHERE id=?", (body.niche_id,)):
        raise HTTPException(400, "Pilih niche yang valid")
    if clip["niche_id"] == body.niche_id:
        return {"niche_id": body.niche_id, "scheduled_posts": db.all_(
            "SELECT platform, scheduled_at, status FROM scheduled_posts WHERE clip_id=? ORDER BY scheduled_at",
            (cid,),
        )}
    conn = db.conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        current = conn.execute(
            "SELECT niche_id, status, posted_platforms FROM clips WHERE id=?",
            (cid,),
        ).fetchone()
        if not current:
            raise HTTPException(404, "klip tidak ada")
        if current["niche_id"] == body.niche_id:
            conn.commit()
            return {"niche_id": body.niche_id, "scheduled_posts": db.all_(
                "SELECT platform, scheduled_at, status FROM scheduled_posts WHERE clip_id=? ORDER BY scheduled_at",
                (cid,),
            )}
        posted = conn.execute(
            "SELECT id FROM scheduled_posts WHERE clip_id=? AND status='published' LIMIT 1",
            (cid,),
        ).fetchone()
        active_youtube = conn.execute(
            "SELECT id FROM scheduled_posts WHERE clip_id=? AND platform='youtube' "
            "AND status='scheduled' AND (youtube_status='uploading' OR youtube_session_url IS NOT NULL OR "
            "(youtube_video_id IS NOT NULL AND youtube_status!='published')) "
            "UNION ALL SELECT id FROM scheduled_posts WHERE clip_id=? AND platform='tiktok' "
            "AND status='scheduled' AND (tiktok_status IN ('uploading','processing','inbox') "
            "OR tiktok_upload_url IS NOT NULL "
            "OR (tiktok_publish_id IS NOT NULL AND tiktok_status NOT IN ('published','failed'))) LIMIT 1",
            (cid, cid),
        ).fetchone()
        if posted or active_youtube or json.loads(current["posted_platforms"] or "[]"):
            raise HTTPException(
                409,
                "Niche tidak dapat diganti setelah video diposting atau upload YouTube dimulai.",
            )
        conn.execute("DELETE FROM scheduled_posts WHERE clip_id=? AND status='scheduled'", (cid,))
        db.update("clips", cid, {"niche_id": body.niche_id}, transaction=conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    if clip["status"] == "done":
        import scheduling
        result = scheduling.schedule_clip(cid)
        return {"niche_id": body.niche_id, "scheduled_posts": result["posts"], "skipped": result["skipped"]}
    return {"niche_id": body.niche_id, "scheduled_posts": []}


@app.post("/clips/{cid}/schedule")
def schedule_clip_posts(cid: str):
    clip = db.one("SELECT id, status FROM clips WHERE id=?", (cid,))
    if not clip:
        raise HTTPException(404, "klip tidak ada")
    if clip["status"] != "done":
        raise HTTPException(400, "Klip harus berhasil dirender sebelum dijadwalkan")
    try:
        import scheduling
        return scheduling.schedule_clip(cid)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/clips/{cid}/social-copy")
def generate_clip_social_copy(cid: str):
    clip = db.one("SELECT * FROM clips WHERE id=?", (cid,))
    if not clip:
        raise HTTPException(404, "klip tidak ada")
    if clip["status"] != "done":
        raise HTTPException(400, "Caption AI tersedia setelah klip berhasil dirender")
    session = db.one("SELECT provider, model FROM sessions WHERE id=?", (clip["session_id"],))
    transcript = db.one("SELECT words FROM transcripts WHERE session_id=?", (clip["session_id"],))
    if not transcript:
        raise HTTPException(400, "Transkrip sesi ini tidak ada")
    try:
        import social_copy
        generated = social_copy.generate(
            [clip], json.loads(transcript["words"]), session["provider"], session["model"],
            keys.get(session["provider"]),
        )[cid]
    except Exception as exc:
        raise HTTPException(502, f"Gagal membuat caption AI: {exc}") from exc
    db.update("clips", cid, {
        "social_caption": generated["caption"],
        "social_hashtags": generated["hashtags"],
        "social_generated_at": db.now(),
    })
    return db.one("SELECT social_caption, social_hashtags, social_generated_at FROM clips WHERE id=?", (cid,))


@app.patch("/clips/{cid}")
def patch_clip(cid: str, body: ClipPatch):
    c = db.one("SELECT * FROM clips WHERE id=?", (cid,))
    if not c:
        raise HTTPException(404, "klip tidak ada")
    sess = db.one("SELECT duration_s FROM sessions WHERE id=?", (c["session_id"],))
    max_dur = float(sess["duration_s"]) if sess and sess.get("duration_s") else None
    data = body.model_dump(exclude_unset=True)
    for key in ("start_s", "end_s"):
        if key in data and (data[key] is None or not math.isfinite(data[key])):
            raise HTTPException(400, "Waktu mulai dan akhir klip harus valid")
    if data.get("peak_s") is not None and not math.isfinite(data["peak_s"]):
        raise HTTPException(400, "Posisi hook harus valid")
    if any(k in data and data[k] is None for k in ("resolution", "gaming_split")):
        raise HTTPException(400, "Resolusi dan tinggi facecam wajib diisi")
    if "format" in data and data["format"] not in FORMATS:
        raise HTTPException(400, "format tidak dikenal")
    if "subtitle_on" in data:
        data["subtitle_on"] = 1 if data["subtitle_on"] else 0
    if "face_tracking" in data:
        data["face_tracking"] = 1 if data["face_tracking"] else 0
        if data["face_tracking"]:
            data["object_tracking"] = 0
    if "object_tracking" in data:
        if data["object_tracking"] and data.get("format", c["format"]) not in {"face916", "square"}:
            raise HTTPException(400, "Smart product/object tracking tersedia untuk format Face 9:16 dan Square")
        data["object_tracking"] = 1 if data["object_tracking"] else 0
        if data["object_tracking"]:
            data["face_tracking"] = 0
    if "title_overlay" in data:
        data["title_overlay"] = 1 if data["title_overlay"] else 0
    if "hook_clip_on" in data:
        data["hook_clip_on"] = 1 if data["hook_clip_on"] else 0
    if "peak_s" in data and data["peak_s"] is not None:
        pk = max(0.0, round(float(data["peak_s"]), 3))
        if max_dur and max_dur > 0:
            pk = min(pk, max_dur)
        data["peak_s"] = pk
    if "format_options" in data:
        data["format_options"] = json.dumps(data["format_options"] or {})
    if "gaming_crop" in data:
        data["gaming_crop"] = _clean_gaming_crop(data["gaming_crop"])
    if "caption_overrides" in data:
        clean = {str(int(k)): str(v)[:60] for k, v in (data["caption_overrides"] or {}).items() if k.isascii() and k.isdecimal() and len(k) < 12}
        data["caption_overrides"] = json.dumps(clean, ensure_ascii=False)
    if data.get("caption_style_id") and not db.one("SELECT id FROM caption_styles WHERE id=?",
                                                    (data["caption_style_id"],)):
        raise HTTPException(400, "preset caption tidak ada")
    if "hook_title" in data:
        data["hook_title"] = (data["hook_title"] or "").strip()[:100] or c["hook_title"]
    has_segs = False
    if "segments" in data:
        segs = _clean_segments(data["segments"] or [], max_dur=max_dur)
        if data["segments"] and not segs:
            raise HTTPException(400, "Minimal 1 potongan segmen valid (>= 0.5 detik)")
        data["segments"] = json.dumps(segs, ensure_ascii=False)
        if segs:
            has_segs = True
            if sum(x["e"] - x["s"] for x in segs) < 1.5:
                raise HTTPException(400, "Total durasi potongan minimal 1.5 detik")
            data["start_s"] = min(x["s"] for x in segs)
            data["end_s"] = max(max(x["e"] for x in segs), data["start_s"] + 0.5)
    if not has_segs and ("start_s" in data or "end_s" in data):
        s_ = round(max(0.0, float(data.get("start_s", c["start_s"]))), 3)
        e_ = round(max(0.0, float(data.get("end_s", c["end_s"]))), 3)
        if max_dur and max_dur > 0:
            s_ = min(s_, max(0.0, max_dur - 3.0))
            e_ = min(e_, max_dur)
        if e_ - s_ < 3.0:
            raise HTTPException(400, "Durasi klip minimal 3 detik")
        data["start_s"] = s_
        data["end_s"] = e_
    with db.conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = db.one("SELECT * FROM clips WHERE id=?", (cid,))
        if not current:
            raise HTTPException(404, "klip tidak ada")
        if pipeline.clip_segments(current, max_dur) != pipeline.clip_segments({**current, **data}, max_dur):
            conn.execute("DELETE FROM crop_tracks WHERE clip_id=?", (cid,))
        db.update("clips", cid, data, transaction=conn)
        return db.one("SELECT * FROM clips WHERE id=?", (cid,))


class LayoutIn(BaseModel):
    format: Format
    face_tracking: bool
    object_tracking: bool = False
    gaming_split: GamingSplit = 0.40
    gaming_crop: dict = Field(default_factory=dict)
    format_options: dict[Format, FramingIn] = Field(default_factory=dict)
    start_s: float
    end_s: float
    segments: list[dict] = Field(default_factory=list)
    hook_clip_on: bool = False
    peak_s: float | None = None


@app.post("/clips/{cid}/layout")
def clip_layout(cid: str, body: LayoutIn):
    from render import clip_segments, format_layout, out_size

    row = db.one("SELECT c.*, s.width, s.height, s.duration_s, t.path AS analysis "
                 "FROM clips c JOIN sessions s ON s.id=c.session_id LEFT JOIN crop_tracks t ON t.clip_id=c.id "
                 "WHERE c.id=?", (cid,))
    if not row:
        raise HTTPException(404, "klip tidak ada")
    if body.object_tracking and body.format not in {"face916", "square"}:
        raise HTTPException(400, "Smart product/object tracking tersedia untuk format Face 9:16 dan Square")
    sw, sh = row["width"], row["height"]
    if not sw or not sh:
        raise HTTPException(409, "Ukuran video sumber belum tersedia")
    draft = {**row, **body.model_dump(), "segments": json.dumps(_clean_segments(body.segments, row["duration_s"]))}
    object_tracking = body.object_tracking and body.format in {"face916", "square"}
    tracked = ((body.face_tracking or object_tracking) and body.format in pipeline.TRACKED
               and not (body.format == "gaming916" and body.gaming_crop.get("mode") == "manual"))
    analysis = None
    if tracked and row["analysis"] and clip_segments(draft, row["duration_s"]) == clip_segments(row, row["duration_s"]):
        analysis = pipeline.read_tracking_cache(row["analysis"], body.format, clip_segments(draft, row["duration_s"]),
                                                "object" if object_tracking else "face")
    W, H = out_size(body.format, row["resolution"])
    return {"width": W, "height": H, "source_width": sw, "source_height": sh,
            "provisional": tracked and analysis is None,
            "shots": format_layout(body.format, sw, sh, W, H, body.gaming_split, analysis, json.loads(_clean_gaming_crop(body.gaming_crop)),
                                   framing=body.model_dump()["format_options"].get(body.format))}


class PreviewIn(ClipPatch):
    timestamp: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 0


_preview_slot = threading.BoundedSemaphore(1)
PREVIEW_ANALYSIS_MAX_S = 120.0
PREVIEW_ANALYSIS_MAX_SEGMENTS = 12
PREVIEW_ANALYSIS_TIMEOUT_S = 12.0


def _preview_analysis(src: Path, info: dict, segs: list[tuple[float, float]], tracking_mode="face") -> dict | None:
    """Run bounded on-demand tracking analysis for an eligible draft timeline without touching DB."""
    from proc import Cancelled, Job

    total_s = sum(max(0.0, se - ss) for ss, se in segs)
    if not segs or len(segs) > PREVIEW_ANALYSIS_MAX_SEGMENTS or total_s > PREVIEW_ANALYSIS_MAX_S:
        return None
    job = Job()
    timer = threading.Timer(PREVIEW_ANALYSIS_TIMEOUT_S, job.cancel)
    timer.daemon = True
    timer.start()
    try:
        return pipeline.analyze_segments(src, info["width"], info["height"], info.get("fps") or 30.0, segs, job,
                                        tracking_mode=tracking_mode)
    except (Cancelled, OSError, RuntimeError, ImportError, ValueError):
        return None
    except Exception:  # noqa: BLE001  OpenCV tracking failure falls back to provisional framing
        return None
    finally:
        timer.cancel()


@app.post("/clips/{cid}/preview")
def clip_preview(cid: str, body: PreviewIn):
    from proc import Job, probe
    from render import clip_segments, render_preview

    row = db.one("SELECT c.*, s.source_path, s.width, s.height, s.duration_s, t.path AS analysis, tr.words "
                 "FROM clips c JOIN sessions s ON s.id=c.session_id LEFT JOIN crop_tracks t ON t.clip_id=c.id "
                 "LEFT JOIN transcripts tr ON tr.session_id=c.session_id WHERE c.id=?", (cid,))
    if not row:
        raise HTTPException(404, "klip tidak ada")
    if body.object_tracking and body.format not in {"face916", "square"}:
        raise HTTPException(400, "Smart product/object tracking tersedia untuk format Face 9:16 dan Square")
    src = Path(row["source_path"] or "")
    if not src.is_file():
        raise HTTPException(404, "Video sumber sudah tidak tersedia")
    draft = {**row, **body.model_dump(exclude_none=True, exclude={"timestamp"})}
    for key in ("start_s", "end_s", "peak_s"):
        if draft.get(key) is not None and not math.isfinite(draft[key]):
            raise HTTPException(400, "Waktu klip tidak valid")
    duration = row["duration_s"]
    if body.segments is not None:
        draft["segments"] = json.dumps(_clean_segments(body.segments, duration))
    if body.caption_overrides is not None:
        draft["caption_overrides"] = json.dumps(body.caption_overrides)
    if body.format_options is not None:
        draft["format_options"] = json.dumps(draft["format_options"])
    if body.gaming_crop is not None:
        draft["gaming_crop"] = _clean_gaming_crop(body.gaming_crop)
    if duration is not None and not 0 <= draft["start_s"] < draft["end_s"] <= duration:
        raise HTTPException(400, "Rentang klip di luar video sumber")

    if not _preview_slot.acquire(blocking=False):
        raise HTTPException(409, "Preview lain sedang diproses")
    try:
        info = probe(src)
        analysis = None
        gc_mode = json.loads(draft.get("gaming_crop") or "{}").get("mode")
        framing = json.loads(draft.get("format_options") or "{}").get(draft["format"]) or {}
        object_tracking = bool(draft.get("object_tracking")) and draft["format"] in {"face916", "square"}
        tracked = (
            draft["format"] in pipeline.TRACKED
            and (bool(draft["face_tracking"]) or object_tracking)
            and (
                gc_mode != "manual"
                if draft["format"] == "gaming916"
                else framing.get("mode", "auto") == "auto"
            )
        )
        segs = clip_segments(draft, duration)
        if (tracked and row["analysis"] and
                (info["width"], info["height"]) == (row["width"], row["height"]) and
                segs == clip_segments(row, duration)):
            analysis = pipeline.read_tracking_cache(row["analysis"], draft["format"], segs,
                                                    "object" if object_tracking else "face")
        if tracked and analysis is None:
            analysis = _preview_analysis(src, info, segs, "object" if object_tracking else "face")
        with TemporaryDirectory(prefix="klipku-preview-") as tmp:
            image = render_preview(src, info["width"], info["height"], draft, json.loads(row["words"] or "[]"),
                                   body.timestamp, Path(tmp), Job(), styles.get(draft["caption_style_id"]),
                                   analysis, pipeline.watermark_settings(), duration)
    except (OSError, RuntimeError) as exc:
        raise HTTPException(422, f"Preview gagal: {exc}") from exc
    finally:
        _preview_slot.release()
    return Response(image, media_type="image/jpeg", headers={
        "Cache-Control": "no-store",
        "X-Klipku-Provisional": str(tracked and analysis is None).lower(),
    })


class SessionGamingCropIn(BaseModel):
    gaming_crop: dict
    gaming_split: GamingSplit | None = None
    set_format: bool = True


@app.put("/sessions/{sid}/gaming-crop")
def apply_session_gaming_crop(sid: str, body: SessionGamingCropIn):
    if not db.one("SELECT id FROM sessions WHERE id=?", (sid,)):
        raise HTTPException(404, "sesi tidak ada")
    gc_json = _clean_gaming_crop(body.gaming_crop)
    fields = {"gaming_crop": gc_json}
    if body.gaming_split is not None:
        fields["gaming_split"] = max(0.25, min(0.60, float(body.gaming_split)))
    if body.set_format:
        fields["format"] = "gaming916"
    clips = db.all_("SELECT id FROM clips WHERE session_id=?", (sid,))
    for c in clips:
        db.update("clips", c["id"], fields)
    return {"ok": True, "updated": len(clips)}


@app.post("/clips/{cid}/render")
def render_clip(cid: str):
    c = db.one("SELECT session_id FROM clips WHERE id=?", (cid,))
    if not c:
        raise HTTPException(404, "klip tidak ada")
    uploaded = db.one(
        "SELECT id FROM scheduled_posts WHERE clip_id=? AND ("
        "(platform='youtube' AND (youtube_status='uploading' OR youtube_session_url IS NOT NULL "
        "OR youtube_video_id IS NOT NULL)) OR "
        "(platform='tiktok' AND (tiktok_status IN ('uploading','processing','inbox') "
        "OR tiktok_upload_url IS NOT NULL OR "
        "(tiktok_publish_id IS NOT NULL AND tiktok_status NOT IN ('published','failed'))))) LIMIT 1",
        (cid,),
    )
    if uploaded:
        raise HTTPException(409, "Render ulang tidak mengubah video yang sudah diunggah ke YouTube atau TikTok.")
    try:
        pipeline.render_again(c["session_id"], [cid])
    except pipeline.SessionBusy as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True}


@app.get("/clips/{cid}/words")
def clip_words(cid: str, start_s: float | None = None, end_s: float | None = None, segments: str | None = None,
               hook_clip_on: bool | None = None, peak_s: float | None = None):
    """Kata-kata di rentang klip atau daftar segmen kompilasi, waktu relatif ke timeline klip."""
    c = db.one("SELECT * FROM clips WHERE id=?", (cid,))
    if not c:
        raise HTTPException(404, "klip tidak ada")
    s = db.one("SELECT width, height, duration_s, heatmap FROM sessions WHERE id=?", (c["session_id"],))
    max_dur = float(s["duration_s"]) if s and s.get("duration_s") else None
    tr = db.one("SELECT words FROM transcripts WHERE session_id=?", (c["session_id"],))
    ct = db.one("SELECT path FROM crop_tracks WHERE clip_id=?", (cid,))
    fc = json.loads(ct["path"]).get("facecam") if ct else None
    words = json.loads(tr["words"]) if tr else []
    ov = json.loads(c["caption_overrides"] or "{}")

    from render import clip_segments

    draft = dict(c)
    if start_s is not None:
        draft["start_s"] = max(0.0, start_s)
    if end_s is not None:
        draft["end_s"] = min(end_s, max_dur) if max_dur else end_s
    if segments is not None:
        try:
            draft["segments"] = _clean_segments(json.loads(segments), max_dur=max_dur)
        except ValueError as exc:
            raise HTTPException(400, "Segmen tidak valid") from exc
    if hook_clip_on is not None:
        draft["hook_clip_on"] = hook_clip_on
    if peak_s is not None:
        draft["peak_s"] = peak_s

    timeline, out = [], []
    offset = 0.0
    for si, (ss, se) in enumerate(clip_segments(draft, max_dur)):
        timeline.append({"s": ss, "e": se, "offset": round(offset, 3)})
        for i, w in enumerate(words):
            if w["e"] <= ss or w["s"] >= se:
                continue
            ws, we = max(w["s"], ss), min(w["e"], se)
            out.append({
                "i": i, "orig": w["t"], "t": ov.get(str(i), w["t"]),
                "s": round(offset + ws - ss, 3), "e": round(offset + we - ss, 3),
                "src_s": round(ws, 3), "seg": si,
            })
        offset += se - ss
    try:
        heatmap = json.loads(s["heatmap"] or "[]") if s and s.get("heatmap") else []
    except Exception:
        heatmap = []
    return {
        "clip": c, "words": out, "timeline": timeline,
        "style": styles.get(c["caption_style_id"]),
        "source": {
            "width": s["width"] if s else 1920,
            "height": s["height"] if s else 1080,
            "duration_s": s["duration_s"] if s else c["end_s"],
        },
        "facecam": fc,
        "heatmap": heatmap,
    }


class TitleIn(BaseModel):
    hint: str | None = None


@app.post("/clips/{cid}/regenerate-title")
def regenerate_title(cid: str, body: TitleIn):
    from detect import regenerate_titles
    from proc import Job
    c = db.one("SELECT * FROM clips WHERE id=?", (cid,))
    if not c:
        raise HTTPException(404, "klip tidak ada")
    s = db.one("SELECT provider, model FROM sessions WHERE id=?", (c["session_id"],))
    st = db.get_settings()
    provider = st["provider"] or s["provider"]
    model = st["model"] or s["model"]
    text = " ".join(w["t"] for w in clip_words(cid)["words"])
    try:
        titles = regenerate_titles(text, c["hook_title"], provider, model, keys.get(provider), Job(), body.hint)
    except RuntimeError as e:
        raise HTTPException(400, str(e)) from None
    return {"titles": titles}


class TranslateIn(BaseModel):
    target_lang: str
    translate_title: bool = True
    start_s: float | None = None
    end_s: float | None = None
    segments: list[dict] | None = None


@app.post("/clips/{cid}/translate")
def translate_clip(cid: str, body: TranslateIn):
    from proc import Job
    from render import clip_segments
    from translate import TARGET_LANGUAGES, translate_clip_words

    lang = (body.target_lang or "").strip().lower()
    if lang not in TARGET_LANGUAGES:
        raise HTTPException(400, "Bahasa terjemahan tidak dikenal")
    c = db.one("SELECT * FROM clips WHERE id=?", (cid,))
    if not c:
        raise HTTPException(404, "klip tidak ada")
    s = db.one("SELECT provider, model, duration_s FROM sessions WHERE id=?", (c["session_id"],))
    tr = db.one("SELECT words FROM transcripts WHERE session_id=?", (c["session_id"],))
    if not tr:
        raise HTTPException(400, "Transkrip sesi ini tidak ditemukan")
    words = json.loads(tr["words"] or "[]")
    max_dur = float(s["duration_s"]) if s and s.get("duration_s") else None

    if body.segments is not None:
        cleaned = _clean_segments(body.segments, max_dur=max_dur)
        segs = [(x["s"], x["e"]) for x in cleaned]
    elif body.start_s is not None and body.end_s is not None:
        cs = max(0.0, float(body.start_s))
        ce = max(cs + 0.5, float(body.end_s))
        if max_dur and max_dur > 0:
            ce = min(ce, max_dur)
        segs = [(cs, ce)]
    else:
        segs = clip_segments(c, max_dur)

    if not segs:
        raise HTTPException(400, "Rentang klip tidak valid untuk diterjemahkan")

    st = db.get_settings()
    provider = st["provider"] or s["provider"]
    model = st["model"] or s["model"]
    try:
        res = translate_clip_words(
            words, segs, lang, provider, model, keys.get(provider), Job(),
            hook_title=c["hook_title"] if body.translate_title else None,
        )
    except RuntimeError as e:
        raise HTTPException(400, str(e)) from None
    return res


# ---------- preset caption & font ----------

class StyleIn(BaseModel):
    name: str
    font_family: str
    font_size: int
    color: str
    highlight_color: str
    outline_color: str = "#000000"
    outline_px: int = 6
    bold: int = 0
    uppercase: int = 1
    box: int = 0
    words_per_line: int = 3
    position_y: float = 0.70


def _check_style(b: StyleIn):
    import re
    if b.font_family not in styles.FONT_FILES:
        raise HTTPException(400, "font tidak tersedia")
    for col in (b.color, b.highlight_color, b.outline_color):
        if not re.fullmatch(r"#[0-9A-Fa-f]{6}", col):
            raise HTTPException(400, f"warna tidak valid: {col}")
    if not (20 <= b.font_size <= 200 and 0 <= b.outline_px <= 40 and 1 <= b.words_per_line <= 8
            and 0.05 <= b.position_y <= 0.95 and b.name.strip()):
        raise HTTPException(400, "nilai gaya di luar batas")


@app.get("/caption-styles")
def list_styles():
    return {"styles": styles.all_(), "fonts": list(styles.FONT_FILES), "default": db.get_settings()["caption_style_id"]}


@app.post("/caption-styles")
def create_style(b: StyleIn):
    _check_style(b)
    if db.one("SELECT id FROM caption_styles WHERE name=?", (b.name.strip(),)):
        raise HTTPException(400, "Nama preset sudah dipakai")
    sid = db.new_id()
    d = b.model_dump()
    d["name"] = d["name"].strip()
    cols = ["id", *d.keys(), "builtin", "created_at", "updated_at"]
    db.exec_(f"INSERT INTO caption_styles({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
             (sid, *d.values(), 0, db.now(), db.now()))
    return styles.get(sid)


@app.delete("/caption-styles/{sid}")
def delete_style(sid: str):
    s = db.one("SELECT builtin FROM caption_styles WHERE id=?", (sid,))
    if not s:
        raise HTTPException(404, "preset tidak ada")
    if s["builtin"]:
        raise HTTPException(400, "Preset bawaan tidak bisa dihapus")
    db.exec_("DELETE FROM caption_styles WHERE id=?", (sid,))
    return {"ok": True}


@app.get("/fonts/{name}")
def font_file(name: str):
    if name not in styles.FONT_FILES.values():
        raise HTTPException(404, "font tidak ada")
    p = config.font_file_path(name)
    if not p:
        raise HTTPException(404, "file font tidak ditemukan")
    return FileResponse(p, media_type="font/ttf")


@app.get("/sessions/{sid}/source")
def session_source(sid: str):
    s = db.one("SELECT source_path FROM sessions WHERE id=?", (sid,))
    if not s or not s["source_path"] or not Path(s["source_path"]).exists():
        raise HTTPException(404, "video sumber tidak ada")
    return FileResponse(s["source_path"])


def _clip_file(cid, field):
    c = db.one(f"SELECT {field} FROM clips WHERE id=?", (cid,))
    if not c or not c[field] or not Path(c[field]).exists():
        raise HTTPException(404, "file tidak ada")
    return c[field]


@app.get("/clips/{cid}/video")
def clip_video(cid: str):
    return FileResponse(_clip_file(cid, "output_path"), media_type="video/mp4")


@app.get("/clips/{cid}/thumb")
def clip_thumb(cid: str):
    return FileResponse(_clip_file(cid, "thumb_path"), media_type="image/jpeg")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    args = ap.parse_args()
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
