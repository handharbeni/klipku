"""Entrypoint web lokal untuk container, dengan UI dan API pada origin yang sama."""

import os
from pathlib import Path
import secrets
import shutil
from tempfile import mkdtemp
from urllib.parse import unquote

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.concurrency import run_in_threadpool

os.environ["KLIPKU_WEB"] = "1"
os.environ["KLIPKU_TOKEN"] = secrets.token_urlsafe(32)

import config  # noqa: E402
import server  # noqa: E402

app = FastAPI(lifespan=server.app.router.lifespan_context, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
UPLOADS = config.DATA / "uploads"


@app.middleware("http")
async def prevent_token_referrer(request: Request, call_next):
    response = await call_next(request)
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.get("/web-info")
def web_info(request: Request):
    fetch_site = (request.headers.get("sec-fetch-site") or "").lower()
    if fetch_site and fetch_site not in ("same-origin", "none"):
        raise HTTPException(403, "akses ditolak")
    return JSONResponse(
        {"url": "/api", "token": config.TOKEN},
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/web-upload/{kind}")
async def upload(
    kind: str,
    request: Request,
    filename: str,
    x_klipku_token: str = Header(default=""),
    x_klipku_session: str = Header(default=""),
):
    if not secrets.compare_digest(x_klipku_token.encode(), config.TOKEN.encode()):
        raise HTTPException(401, "token salah")
    filename = Path(filename.replace("\\", "/")).name
    formats = {
        "video": {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"},
        "logo": {".png", ".jpg", ".jpeg", ".webp"},
    }
    if Path(filename).suffix.lower() not in formats.get(kind, set()):
        raise HTTPException(400, "Format file belum didukung")
    if kind == "video":
        try:
            options = server.SessionIn.model_validate_json(unquote(x_klipku_session))
        except ValidationError as exc:
            raise HTTPException(400, "Pengaturan klip tidak valid") from exc

    UPLOADS.mkdir(exist_ok=True)
    directory = Path(mkdtemp(prefix="upload-", dir=UPLOADS))
    source = directory / filename[-160:]
    keep = False
    try:
        size = 0
        limit = 4 * 1024**3 if kind == "video" else 20 * 1024**2
        with source.open("wb") as target:
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413, "File melebihi batas unggahan")
                target.write(chunk)
        if not size:
            raise HTTPException(400, "File kosong")
        if kind == "logo":
            return await run_in_threadpool(server.put_watermark_image, server.PathIn(path=str(source)))
        options.file_path = str(source)
        options.url = None
        result = await run_in_threadpool(server.create_session, options)
        keep = True
        return result
    finally:
        if not keep:
            shutil.rmtree(directory)


app.mount("/api", server.app)
app.mount("/", StaticFiles(directory=Path(__file__).resolve().parent.parent / "ui", html=True))
