#!/usr/bin/env bash
set -euo pipefail

OSX_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${OSX_DIR}/.." && pwd)"
PY_BIN="${ROOT_DIR}/.venv/bin/python3"
[ -x "${PY_BIN}" ] || PY_BIN="python3"

exec "${PY_BIN}" "${OSX_DIR}/build_macos_zip.py" "$@"
