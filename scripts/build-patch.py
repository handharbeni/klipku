"""Bangun arsip update cepat (hot-patch) Klipku-Patch-<versi>.zip + SHA256SUMS-patch.txt.

Berisi manifest.json, backend/*.py, backend/*.sql, dan ui/** (~150 KB) sehingga pengguna
v1.5.0+ dapat memperbarui aplikasi dalam 1-2 detik tanpa mengunduh/menjalankan installer penuh.
"""
import hashlib
import json
import sys
import zipfile
from pathlib import Path

# Naikkan nilai ini HANYA bila rilis butuh update mesin inti (Electron, electron/main.js,
# versi Python, FFmpeg/Deno/YuNet, atau paket baru di backend/requirements.txt).
MIN_SHELL_VERSION = "1.5.0"

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"


def build_patch(version: str | None = None) -> tuple[Path, Path]:
    pkg = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    ver = (version or pkg["version"]).lstrip("vV")
    DIST.mkdir(parents=True, exist_ok=True)
    zip_path = DIST / f"Klipku-Patch-{ver}.zip"
    sum_path = DIST / "SHA256SUMS-patch.txt"

    manifest = {
        "version": ver,
        "min_shell_version": MIN_SHELL_VERSION,
    }

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, indent=2) + "\n")
        for p in sorted((ROOT / "backend").iterdir()):
            if p.is_file() and p.suffix in (".py", ".sql"):
                zf.write(p, f"backend/{p.name}")
        ui_root = ROOT / "ui"
        for p in sorted(ui_root.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(ui_root).as_posix()
            if any(part.startswith(".") or part == "__pycache__" for part in p.relative_to(ui_root).parts):
                continue
            zf.write(p, f"ui/{rel}")

    sha = hashlib.sha256(zip_path.read_bytes()).hexdigest().lower()
    sum_path.write_text(f"{sha}  {zip_path.name}\n", encoding="utf-8")
    print(f"Patch siap: {zip_path.name} ({zip_path.stat().st_size} bytes) sha256={sha}")
    return zip_path, sum_path


if __name__ == "__main__":
    build_patch(sys.argv[1] if len(sys.argv) > 1 else None)
