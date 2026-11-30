"""Cek & unduh pembaruan aplikasi Klipku langsung dari GitHub Releases.

Mendukung dua mode otomatis:
1. Update Cepat (mode='patch'): mengunduh Klipku-Patch-<versi>.zip (~150 KB berisi backend + UI),
   memverifikasi SHA256, mengekstrak ke DATA/patch/<versi>, lalu cukup restart aplikasi (tanpa installer).
2. Installer Penuh (mode='installer'): fallback otomatis bila mesin inti (Electron/Python/FFmpeg)
   perlu diperbarui atau rilis tidak menyediakan paket patch.
"""
import hashlib
import json
import os
import platform
import re
import shutil
import sys
import threading
import zipfile
from pathlib import Path

import httpx

from config import DATA, GITHUB_REPO, SHELL_VERSION

UPDATES_DIR = DATA / "updates"
PATCH_DIR = DATA / "patch"
ALLOWED_HOSTS = (
    "https://github.com/",
    "https://objects.githubusercontent.com/",
    "https://release-assets.githubusercontent.com/",
)

_lock = threading.Lock()
_state = {
    "state": "idle",  # idle | downloading | verifying | ready | error
    "mode": None,     # patch | installer
    "version": None,
    "pct": 0.0,
    "bytes": 0,
    "total": 0,
    "installer_path": None,
    "error": None,
}
_cancel = threading.Event()


def ver_tuple(v: str | None) -> tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", (v or "").lstrip("vV"))]
    return tuple(nums[:4]) if nums else (0,)


def _platform_exts() -> tuple[str, ...]:
    """Extensi installer yang relevan untuk sistem operasi saat ini."""
    if sys.platform == "win32":
        return (".exe",)
    if sys.platform == "darwin":
        return (".dmg", ".zip")
    return ()


def _arch_markers() -> tuple[str, ...]:
    """Penanda arsitektur pada nama aset macOS (bila rilis menyediakan keduanya)."""
    if sys.platform != "darwin":
        return ()
    return ("arm64",) if platform.machine().lower() in ("arm64", "aarch64") else ("x64",)


def _pick_installer(named: list[tuple[dict, str]]) -> dict | None:
    exts = _platform_exts()
    markers = _arch_markers()
    non_patch = [(a, n) for a, n in named if not n.startswith("klipku-patch")]
    for ext in exts:
        found = next((a for a, n in non_patch if n.endswith(ext) and all(m in n for m in markers)), None)
        if found:
            return found
    for ext in exts:
        found = next((a for a, n in non_patch if n.endswith(ext)), None)
        if found:
            return found
    return None


def _pick_patch(named: list[tuple[dict, str]]) -> dict | None:
    return next((a for a, n in named if n.startswith("klipku-patch") and n.endswith(".zip")), None)


def _safe_url(asset: dict | None) -> str | None:
    u = asset.get("browser_download_url") if asset else None
    return u if (u and u.startswith(ALLOWED_HOSTS)) else None


def check(current_version: str) -> dict:
    """Cek versi terbaru & aset patch/installer + SHA256SUMS dari GitHub Releases."""
    releases_url = f"https://github.com/{GITHUB_REPO}/releases"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": f"Klipku/{current_version}"}
    r = httpx.get(
        f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
        headers=headers, timeout=15, follow_redirects=True,
    )
    if r.status_code == 404:
        rt = httpx.get(
            f"https://api.github.com/repos/{GITHUB_REPO}/tags?per_page=1",
            headers=headers, timeout=15, follow_redirects=True,
        )
        tags = rt.json() if rt.status_code == 200 else []
        if not tags:
            return {
                "current": current_version, "latest": None, "has_update": False,
                "url": releases_url, "can_download": False, "update_mode": None,
                "notes": "",
                "message": "Belum ada rilis publik di GitHub.",
            }
        tag = (tags[0].get("name") or "").lstrip("vV")
        has_update = ver_tuple(tag) > ver_tuple(current_version)
        return {
            "current": current_version, "latest": tag, "has_update": has_update,
            "url": f"https://github.com/{GITHUB_REPO}/releases/tag/{tags[0].get('name')}",
            "can_download": False, "update_mode": None,
            "notes": "",
            "message": "Rilis sedang dibangun di GitHub Actions." if has_update else None,
        }
    if r.status_code == 403:
        raise RuntimeError("Batas cek GitHub tercapai, coba lagi beberapa menit lagi.")
    r.raise_for_status()
    rel = r.json()
    latest = (rel.get("tag_name") or rel.get("name") or "").lstrip("vV")
    has_update = bool(latest) and ver_tuple(latest) > ver_tuple(current_version)

    assets = rel.get("assets") or []
    named = [(a, str(a.get("name", "")).lower()) for a in assets]

    inst = _pick_installer(named)
    patch = _pick_patch(named)
    inst_url = _safe_url(inst)
    patch_url = _safe_url(patch)

    sums = next((a for a in assets if str(a.get("name", "")).upper() == "SHA256SUMS.TXT"), None)
    sums_urls = [
        a.get("browser_download_url") for a, n in named
        if n.startswith("sha256sums") and n.endswith(".txt")
    ]
    sums_urls = [u for u in sums_urls if u and u.startswith(ALLOWED_HOSTS)]
    checksum_url = _safe_url(sums)

    # Pakai mode patch cepat jika shell Electron sudah mendukung (v1.5.0+) dan aset patch tersedia.
    can_patch = bool(SHELL_VERSION and ver_tuple(SHELL_VERSION) >= (1, 5, 0) and patch_url)
    if can_patch:
        mode = "patch"
        chosen, chosen_url = patch, patch_url
    elif inst_url:
        mode = "installer"
        chosen, chosen_url = inst, inst_url
    else:
        mode = None
        chosen, chosen_url = None, None

    return {
        "current": current_version,
        "shell_version": SHELL_VERSION or current_version,
        "latest": latest or current_version,
        "has_update": has_update,
        "url": rel.get("html_url") or releases_url,
        "name": rel.get("name") or (f"v{latest}" if latest else ""),
        "published_at": rel.get("published_at"),
        "notes": (rel.get("body") or "").strip()[:6000],
        "can_download": bool(has_update and chosen_url),
        "update_mode": mode,
        "asset_name": chosen.get("name") if chosen else None,
        "asset_url": chosen_url,
        "asset_size": int(chosen.get("size") or 0) if chosen else 0,
        "installer_asset_name": inst.get("name") if inst else None,
        "installer_asset_url": inst_url,
        "installer_asset_size": int(inst.get("size") or 0) if inst else 0,
        "checksum_url": checksum_url,
        "checksum_urls": sums_urls,
    }


def status() -> dict:
    with _lock:
        return dict(_state)


def cancel():
    _cancel.set()


def start_download(current_version: str) -> dict:
    info = check(current_version)
    if not info.get("has_update"):
        raise RuntimeError(f"Klipku sudah versi terbaru (v{current_version}).")
    if not info.get("asset_url") or not info.get("asset_name"):
        raise RuntimeError("Paket pembaruan belum tersedia di rilis ini. Coba beberapa menit lagi.")

    with _lock:
        if _state["state"] in ("downloading", "verifying"):
            return dict(_state)
        _cancel.clear()
        _state.update({
            "state": "downloading",
            "mode": info.get("update_mode") or "installer",
            "version": info["latest"],
            "pct": 0.0,
            "bytes": 0,
            "total": info.get("asset_size") or 0,
            "installer_path": None,
            "error": None,
        })
    threading.Thread(target=_download_worker, args=(info, current_version), daemon=True).start()
    return status()


def _parse_checksum(text: str, filename: str) -> str | None:
    target = filename.lower()
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            name = parts[-1].lstrip("*").split("/")[-1].split("\\")[-1].lower()
            if name == target:
                return parts[0].lower()
    return None


def _verify_sha(sha_hex: str, filename: str, info: dict, headers: dict):
    sum_urls = list(info.get("checksum_urls") or [])
    if info.get("checksum_url") and info["checksum_url"] not in sum_urls:
        sum_urls.insert(0, info["checksum_url"])
    expected = None
    for url in sum_urls:
        try:
            cs = httpx.get(url, headers=headers, follow_redirects=True, timeout=20)
            cs.raise_for_status()
            expected = _parse_checksum(cs.text, filename)
        except Exception:  # noqa: BLE001 - coba file checksum berikutnya
            continue
        if expected:
            break
    if not expected:
        raise RuntimeError(f"Checksum untuk {filename} tidak ditemukan atau gagal diunduh.")
    if sha_hex.lower() != expected:
        raise RuntimeError("Checksum SHA256 file pembaruan tidak cocok, unduhan dibatalkan.")


def _stream_to_file(url: str, tmp: Path, expected_size: int, headers: dict) -> str:
    sha = hashlib.sha256()
    got = 0
    with httpx.stream("GET", url, headers=headers, follow_redirects=True,
                      timeout=httpx.Timeout(60, connect=20)) as r:
        r.raise_for_status()
        total = int(r.headers.get("content-length") or expected_size or 0)
        with _lock:
            _state["total"] = total
            _state["bytes"] = 0
            _state["pct"] = 0.0
        with open(tmp, "wb") as f:
            for chunk in r.iter_bytes(512 * 1024):
                if _cancel.is_set():
                    raise InterruptedError("Unduhan dibatalkan.")
                f.write(chunk)
                sha.update(chunk)
                got += len(chunk)
                with _lock:
                    _state["bytes"] = got
                    if total:
                        _state["pct"] = round(min(99.5, got * 100 / total), 1)
    return sha.hexdigest().lower()


def _safe_extract_patch(zip_path: Path, dest_dir: Path) -> dict:
    """Ekstrak zip patch secara aman (anti zip-slip) dan validasi manifest + file inti."""
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        if "manifest.json" not in names:
            raise RuntimeError("Paket patch tidak memiliki manifest.json.")
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        if "backend/server.py" not in names or "ui/index.html" not in names:
            raise RuntimeError("Paket patch tidak lengkap (backend/server.py atau ui/index.html hilang).")
        for zi in zf.infolist():
            name = zi.filename
            if name.startswith("/") or "\\" in name or ".." in Path(name).parts:
                raise RuntimeError(f"Path tidak aman di dalam patch: {name}")
            # tolak symlink di dalam zip (unix mode 0o120000)
            if ((zi.external_attr >> 16) & 0o170000) == 0o120000:
                raise RuntimeError(f"Symlink tidak diizinkan di dalam patch: {name}")
            target = (dest_dir / name).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise RuntimeError(f"Path keluar dari folder patch: {name}")
        zf.extractall(dest_dir)
    return manifest


def _apply_patch(zip_path: Path, fallback_ver: str) -> tuple[bool, str]:
    """Pasang patch ke DATA/patch/<ver>. Kembalikan (applied, version_or_reason).

    Jika min_shell_version > SHELL_VERSION, kembalikan (False, min_shell) agar fallback ke installer penuh.
    """
    PATCH_DIR.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        if "manifest.json" not in zf.namelist():
            raise RuntimeError("Paket patch tidak memiliki manifest.json.")
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))

    min_shell = str(manifest.get("min_shell_version") or "1.5.0").strip()
    if SHELL_VERSION and ver_tuple(SHELL_VERSION) < ver_tuple(min_shell):
        return False, min_shell

    ver = re.sub(r"[^A-Za-z0-9._-]", "_", str(manifest.get("version") or fallback_ver).lstrip("vV"))
    if not ver:
        raise RuntimeError("Versi patch tidak valid.")
    stage = PATCH_DIR / f"{ver}.tmp"
    final_dir = PATCH_DIR / ver
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True, exist_ok=True)
    try:
        _safe_extract_patch(zip_path, stage)
        shutil.rmtree(final_dir, ignore_errors=True)
        os.replace(stage, final_dir)
        cur_meta = {
            "version": ver,
            "min_shell_version": min_shell,
            "dir": ver,
        }
        cur_tmp = PATCH_DIR / "current.json.tmp"
        cur_tmp.write_text(json.dumps(cur_meta, indent=2), encoding="utf-8")
        os.replace(cur_tmp, PATCH_DIR / "current.json")
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise

    # Bersihkan folder patch lama selain versi aktif & baru
    for item in PATCH_DIR.iterdir():
        if item.is_dir() and item.name != ver:
            shutil.rmtree(item, ignore_errors=True)
    return True, ver


def _download_installer(asset_name: str, asset_url: str, asset_size: int, info: dict, headers: dict) -> Path:
    UPDATES_DIR.mkdir(parents=True, exist_ok=True)
    exts = _platform_exts()
    safe_file = re.sub(r"[^A-Za-z0-9._-]", "_", asset_name)
    if exts and not safe_file.lower().endswith(tuple(exts)):
        safe_file += exts[0]
    dest = UPDATES_DIR / safe_file
    tmp = dest.with_name(dest.name + ".part")
    for old in UPDATES_DIR.iterdir():
        if old.is_file() and old.suffix.lower() in (".exe", ".dmg", ".zip") and old != dest:
            old.unlink(missing_ok=True)
    tmp.unlink(missing_ok=True)
    try:
        sha_hex = _stream_to_file(asset_url, tmp, asset_size, headers)
        with _lock:
            _state["state"] = "verifying"
            _state["pct"] = 99.5
        _verify_sha(sha_hex, asset_name, info, headers)
        os.replace(tmp, dest)
        return dest
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _download_worker(info: dict, current_version: str):
    headers = {"User-Agent": f"Klipku/{current_version}"}
    mode = info.get("update_mode") or "installer"
    patch_tmp = PATCH_DIR / "download.zip.part"
    try:
        if mode == "patch":
            PATCH_DIR.mkdir(parents=True, exist_ok=True)
            patch_tmp.unlink(missing_ok=True)
            sha_hex = _stream_to_file(info["asset_url"], patch_tmp, info.get("asset_size") or 0, headers)
            with _lock:
                _state["state"] = "verifying"
                _state["pct"] = 99.5
            _verify_sha(sha_hex, info["asset_name"], info, headers)
            applied, result = _apply_patch(patch_tmp, info["latest"])
            patch_tmp.unlink(missing_ok=True)
            if applied:
                with _lock:
                    _state["state"] = "ready"
                    _state["mode"] = "patch"
                    _state["version"] = result
                    _state["pct"] = 100.0
                    _state["installer_path"] = None
                return
            # Mesin inti butuh upgrade penuh -> otomatis fallback unduh installer penuh
            if not info.get("installer_asset_url") or not info.get("installer_asset_name"):
                raise RuntimeError(
                    f"Pembaruan ini membutuhkan installer penuh (min. v{result}), tetapi installer belum tersedia."
                )
            with _lock:
                _state["state"] = "downloading"
                _state["mode"] = "installer"
                _state["total"] = info.get("installer_asset_size") or 0
            dest = _download_installer(
                info["installer_asset_name"], info["installer_asset_url"],
                info.get("installer_asset_size") or 0, info, headers,
            )
            with _lock:
                _state["state"] = "ready"
                _state["mode"] = "installer"
                _state["pct"] = 100.0
                _state["installer_path"] = str(dest)
            return

        dest = _download_installer(
            info["asset_name"], info["asset_url"], info.get("asset_size") or 0, info, headers,
        )
        with _lock:
            _state["state"] = "ready"
            _state["mode"] = "installer"
            _state["pct"] = 100.0
            _state["installer_path"] = str(dest)
    except InterruptedError:
        patch_tmp.unlink(missing_ok=True)
        with _lock:
            _state.update({
                "state": "idle", "mode": None, "pct": 0.0, "bytes": 0,
                "installer_path": None, "error": None,
            })
    except Exception as e:  # noqa: BLE001
        patch_tmp.unlink(missing_ok=True)
        with _lock:
            _state["state"] = "error"
            _state["error"] = f"Unduh update gagal: {e}"[:300]
