#!/usr/bin/env python3
"""Build a self-contained macOS Apple Silicon (ARM64) portable zip strictly inside OSX/."""

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path
from typing import List, Tuple

OSX_DIR = Path(__file__).resolve().parent
REPO_ROOT = OSX_DIR.parent
CACHE_DIR = OSX_DIR / "cache"
DIST_DIR = OSX_DIR / "dist"

PYTHON_MINOR = "3.12"
MACOS_PLATFORM = "macosx_14_0_arm64"
PBS_RELEASES_API = "https://api.github.com/repos/astral-sh/python-build-standalone/releases/latest"


def _http_get_json(url: str) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "mmex-web-viewer-macos-builder/1.0",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _download_file(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size > 1_000_000:
        print(f"Using cached runtime: {dest.name}")
        return dest
    print(f"Downloading {url} -> {dest}...")
    req = urllib.request.Request(url, headers={"User-Agent": "mmex-web-viewer-macos-builder/1.0"})
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(req, timeout=180) as resp, tmp.open("wb") as out:
        shutil.copyfileobj(resp, out)
    tmp.replace(dest)
    return dest


def _fetch_standalone_python(python_minor: str) -> Path:
    """Download & cache latest python-build-standalone aarch64-apple-darwin tarball."""
    cached = sorted(
        CACHE_DIR.glob(f"cpython-{python_minor}.*-aarch64-apple-darwin-install_only_stripped.tar.gz")
    )
    if cached:
        print(f"Using cached standalone Python: {cached[-1].name}")
        return cached[-1]

    rel = _http_get_json(PBS_RELEASES_API)
    pattern = re.compile(
        rf"^cpython-{re.escape(python_minor)}\.\d+\+\d+-aarch64-apple-darwin-install_only_stripped\.tar\.gz$"
    )
    for asset in rel.get("assets", []):
        name = asset.get("name", "")
        if pattern.match(name):
            return _download_file(asset["browser_download_url"], CACHE_DIR / name)
    raise RuntimeError(f"Could not find python-build-standalone {python_minor} aarch64-apple-darwin asset")


def _derive_macos_requirements(root_req: Path) -> List[str]:
    """Read repo requirements.txt read-only and adapt for macOS ARM64 lean offline bundle."""
    lines: List[str] = []
    for raw in root_req.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if re.match(r"^sqlcipher3-binary\b", line, re.IGNORECASE):
            lines.append("sqlcipher3>=0.7.0")
            continue
        # Strip uvicorn[standard] extras -> lean uvicorn (4 fewer native .so binaries)
        m_uv = re.match(r"^uvicorn\[[^\]]+\](.*)$", line, re.IGNORECASE)
        if m_uv:
            lines.append(f"uvicorn{m_uv.group(1)}")
            continue
        lines.append(line)
    return lines


def _find_pip_cmd() -> List[str]:
    venv_pip = REPO_ROOT / ".venv" / "bin" / "pip"
    if venv_pip.is_file():
        return [str(venv_pip)]
    return [sys.executable, "-m", "pip"]


def _extract_tar_gz(archive: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as tf:
        try:
            tf.extractall(dest_dir, filter="tar")
        except TypeError:
            tf.extractall(dest_dir)


def _write_launchers(stage_root: Path) -> None:
    run_py = stage_root / "run_macos.py"
    run_py.write_text(
        """#!/usr/bin/env python3
\"\"\"Isolated macOS launcher that binds bundled vendor/ and app/ under python3 -I.\"\"\"

import os
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
VENDOR_DIR = APP_DIR / "vendor"
sys.path[:0] = [str(VENDOR_DIR), str(APP_DIR)]

import uvicorn  # noqa: E402

if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run("app.main:app", host=host, port=port)
""",
        encoding="utf-8",
    )
    run_py.chmod(0o755)

    start_sh = stage_root / "start-macos.sh"
    start_sh.write_text(
        """#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${APP_DIR}/runtime/python/bin/python3"
DATA_DIR="${DATA_DIR:-${APP_DIR}/data}"
mkdir -p "${DATA_DIR}"

export DATA_DIR
export MMB_PATH="${1:-${MMB_PATH:-${DATA_DIR}/database.mmb}}"
export HOST="${HOST:-127.0.0.1}"
export PORT="${PORT:-8000}"
export LANG="${LANG:-en_US.UTF-8}"
export LC_ALL="${LC_ALL:-${LANG}}"

echo "================================================================"
echo "  MMEX Web Viewer (macOS ARM64 Portable)"
echo "  URL:  http://${HOST}:${PORT}"
echo "  Data: ${DATA_DIR}"
echo "  Press Ctrl+C in this window to stop the server."
echo "================================================================"

(
  for _ in $(seq 1 60); do
    if curl -sf "http://${HOST}:${PORT}/api/status" >/dev/null 2>&1; then
      open "http://${HOST}:${PORT}" >/dev/null 2>&1 || true
      break
    fi
    sleep 0.25
  done
) &

cd "${APP_DIR}"
exec "${PYTHON_BIN}" -I "${APP_DIR}/run_macos.py"
""",
        encoding="utf-8",
    )
    start_sh.chmod(0o755)

    cmd_file = stage_root / "Start MMEX Web Viewer.command"
    cmd_file.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
APP_DIR="$(cd "$(dirname "$0")" && pwd)"
exec "${APP_DIR}/start-macos.sh" "$@"
""",
        encoding="utf-8",
    )
    cmd_file.chmod(0o755)


def _create_zip_preserving_symlinks(src_parent: Path, folder_name: str, out_zip: Path) -> None:
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    if out_zip.exists():
        out_zip.unlink()

    zip_bin = shutil.which("zip")
    if zip_bin:
        subprocess.run(
            [zip_bin, "-qry", str(out_zip), folder_name],
            cwd=str(src_parent),
            check=True,
        )
        return

    # Pure-Python fallback preserving Unix permissions & symlinks
    root = src_parent / folder_name
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            filenames.sort()
            dp = Path(dirpath)
            for name in list(dirnames) + filenames:
                full = dp / name
                rel = full.relative_to(src_parent).as_posix()
                st = os.lstat(full)
                if stat.S_ISLNK(st.st_mode):
                    zi = zipfile.ZipInfo(rel)
                    zi.create_system = 3  # Unix
                    zi.external_attr = (stat.S_IFLNK | 0o777) << 16
                    zf.writestr(zi, os.readlink(full))
                    if name in dirnames:
                        dirnames.remove(name)
                elif full.is_file():
                    zi = zipfile.ZipInfo.from_file(full, rel)
                    zi.create_system = 3
                    zi.external_attr = (st.st_mode & 0xFFFF) << 16
                    with full.open("rb") as fh:
                        zf.writestr(zi, fh.read(), compress_type=zipfile.ZIP_DEFLATED)


def build_macos_zip(python_minor: str = PYTHON_MINOR, platform_tag: str = MACOS_PLATFORM) -> Tuple[Path, int]:
    version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    bundle_name = f"mmex-web-viewer-{version}-macos-arm64"
    out_zip = DIST_DIR / f"{bundle_name}.zip"

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    DIST_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Derive macOS requirements read-only from ../requirements.txt
    reqs = _derive_macos_requirements(REPO_ROOT / "requirements.txt")
    gen_req_file = CACHE_DIR / "requirements.macos.generated.txt"
    gen_req_file.write_text("\n".join(reqs) + "\n", encoding="utf-8")
    print(f"Derived {len(reqs)} macOS requirements -> {gen_req_file.name}")

    # 2. Fetch standalone CPython ARM64
    py_tarball = _fetch_standalone_python(python_minor)

    # 3. Stage directory inside OSX/cache/stage/
    stage_parent = CACHE_DIR / "stage"
    if stage_parent.exists():
        shutil.rmtree(stage_parent)
    stage_root = stage_parent / bundle_name
    stage_root.mkdir(parents=True, exist_ok=True)

    # Extract standalone Python -> stage_root/runtime/python/
    print("Extracting standalone Python runtime...")
    _extract_tar_gz(py_tarball, stage_root / "runtime")
    py_bin = stage_root / "runtime" / "python" / "bin" / "python3"
    if not (py_bin.exists() or py_bin.is_symlink()):
        raise RuntimeError(f"Expected bundled python3 at {py_bin}")

    # 4. Install macOS ARM64 wheels into stage_root/vendor/
    vendor_dir = stage_root / "vendor"
    abi_tag = "cp" + python_minor.replace(".", "")
    pip_cmd = _find_pip_cmd() + [
        "install",
        "--only-binary=:all:",
        "--platform", platform_tag,
        "--python-version", python_minor,
        "--implementation", "cp",
        "--abi", abi_tag,
        "--target", str(vendor_dir),
        "--no-compile",
        "--no-warn-script-location",
        "-r", str(gen_req_file),
    ]
    print(f"Resolving & unpacking macOS ARM64 wheels ({platform_tag}, {abi_tag})...")
    subprocess.run(pip_cmd, check=True)

    # Clean up unnecessary __pycache__ and bin scripts inside vendor/
    for p in list(vendor_dir.rglob("__pycache__")):
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
    vendor_bin = vendor_dir / "bin"
    if vendor_bin.is_dir():
        shutil.rmtree(vendor_bin, ignore_errors=True)

    # 5. Copy ../app/, ../VERSION, and OSX/README.txt
    shutil.copytree(
        REPO_ROOT / "app",
        stage_root / "app",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store"),
    )
    shutil.copy2(REPO_ROOT / "VERSION", stage_root / "VERSION")
    shutil.copy2(OSX_DIR / "README.txt", stage_root / "README.txt")
    (stage_root / "data").mkdir(parents=True, exist_ok=True)
    (stage_root / "data" / ".keep").write_text("", encoding="utf-8")

    # 6. Write macOS launchers
    _write_launchers(stage_root)

    # 7. Package into OSX/dist/<bundle_name>.zip preserving symlinks & permissions
    print(f"Creating {out_zip.relative_to(REPO_ROOT)}...")
    _create_zip_preserving_symlinks(stage_parent, bundle_name, out_zip)

    # Remove temporary stage folder (keep downloaded tarball cache in OSX/cache/)
    shutil.rmtree(stage_parent, ignore_errors=True)

    size_bytes = out_zip.stat().st_size
    print(f"Built {out_zip} ({size_bytes / (1024 * 1024):.1f} MB)")
    return out_zip, size_bytes


def main() -> int:
    parser = argparse.ArgumentParser(description="Build portable macOS ARM64 zip inside OSX/dist/.")
    parser.add_argument("--python", default=PYTHON_MINOR, help="Python minor version (default: 3.12)")
    parser.add_argument("--platform", default=MACOS_PLATFORM, help="macOS wheel platform tag (default: macosx_14_0_arm64)")
    args = parser.parse_args()
    build_macos_zip(python_minor=args.python, platform_tag=args.platform)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
