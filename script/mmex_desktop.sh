#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE_NAME="mmex-desktop"
MMEX_TAG="${MMEX_VERSION:-1.9.5}"
DB_PATH="${ROOT_DIR}/database.mmb"
INI_PATH="${ROOT_DIR}/mmexini.db3"
DB_PASS="demo1234"
OUT_DIR="${ROOT_DIR}/docs/desktop_compare"
VNC_PORT="6080"
CONTAINER_NAME="mmex-desktop-vnc"

usage() {
  cat <<EOF
Usage: ./script/mmex_desktop.sh <command> [options]

Commands:
  build     Build the isolated Ubuntu 24.04 + Xvfb + MMEX Desktop Docker image
  capture   Launch MMEX Desktop headlessly against a temp copy of the DB and save PNGs
  compare   Capture BOTH MMEX Desktop (desktop/) and Web UI (web/) + side-by-side index.html
  vnc       Start MMEX Desktop with interactive noVNC (http://localhost:6080/vnc.html)
  clean     Stop VNC container, remove temp captures (pass --all to also remove Docker image)
  help      Show this help message

Options:
  --tag <ver>        MMEX release version without 'v' (default: 1.9.5)
  --db <path>        Path to .mmb/.emb file (default: ./database.mmb)
  --ini <path>       Path to mmexini.db3 (default: ./mmexini.db3 if present)
  --password <pw>    Database password for headless capture (default: demo1234)
  --out <dir>        Screenshot output directory (default: ./docs/desktop_compare)
  --port <port>      noVNC host port for 'vnc' mode (default: 6080)
EOF
}

CMD="${1:-help}"
if [ $# -gt 0 ]; then shift; fi

ALL_CLEAN=0
while [ $# -gt 0 ]; do
  case "$1" in
    --tag) MMEX_TAG="$2"; shift 2 ;;
    --db) DB_PATH="$2"; shift 2 ;;
    --ini) INI_PATH="$2"; shift 2 ;;
    --password) DB_PASS="$2"; shift 2 ;;
    --out) OUT_DIR="$2"; shift 2 ;;
    --port) VNC_PORT="$2"; shift 2 ;;
    --all) ALL_CLEAN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
  esac
done

case "${CMD}" in
  build)
    docker build \
      --build-arg "MMEX_VERSION=${MMEX_TAG}" \
      -f "${ROOT_DIR}/docker/Dockerfile.mmex-desktop" \
      -t "${IMAGE_NAME}:${MMEX_TAG}" \
      "${ROOT_DIR}"
    ;;

  capture)
    if [ ! -f "${DB_PATH}" ]; then
      echo "Error: database not found at ${DB_PATH}" >&2
      exit 1
    fi
    DB_ABS="$(cd "$(dirname "${DB_PATH}")" && pwd)/$(basename "${DB_PATH}")"
    DB_BASE="$(basename "${DB_ABS}")"
    mkdir -p "${OUT_DIR}"
    OUT_ABS="$(cd "${OUT_DIR}" && pwd)"

    VOL_ARGS=(-v "${DB_ABS}:/input/${DB_BASE}:ro" -v "${OUT_ABS}:/output")
    if [ -f "${INI_PATH}" ]; then
      INI_ABS="$(cd "$(dirname "${INI_PATH}")" && pwd)/$(basename "${INI_PATH}")"
      VOL_ARGS+=(-v "${INI_ABS}:/input/mmexini.db3:ro")
    fi

    docker run --rm \
      -e "MMEX_DB_NAME=${DB_BASE}" \
      -e "MMEX_DB_PASSWORD=${DB_PASS}" \
      "${VOL_ARGS[@]}" \
      "${IMAGE_NAME}:${MMEX_TAG}" capture
    echo "Desktop comparison screenshots saved to ${OUT_ABS}"
    ;;

  compare)
    if [ ! -f "${DB_PATH}" ]; then
      echo "Error: database not found at ${DB_PATH}" >&2
      exit 1
    fi
    DB_ABS="$(cd "$(dirname "${DB_PATH}")" && pwd)/$(basename "${DB_PATH}")"
    DB_BASE="$(basename "${DB_ABS}")"
    mkdir -p "${OUT_DIR}"
    OUT_ABS="$(cd "${OUT_DIR}" && pwd)"

    VOL_ARGS=(-v "${DB_ABS}:/input/${DB_BASE}:ro" -v "${OUT_ABS}:/output")
    INI_ARGS=()
    if [ -f "${INI_PATH}" ]; then
      INI_ABS="$(cd "$(dirname "${INI_PATH}")" && pwd)/$(basename "${INI_PATH}")"
      VOL_ARGS+=(-v "${INI_ABS}:/input/mmexini.db3:ro")
      INI_ARGS=(--ini "${INI_ABS}")
    fi

    PY_BIN="${ROOT_DIR}/.venv/bin/python3"
    [ -x "${PY_BIN}" ] || PY_BIN="python3"

    echo "==> Generating DB-driven capture plan (${OUT_ABS}/desktop_plan.tsv)..."
    "${PY_BIN}" "${ROOT_DIR}/script/capture_compare.py" \
      --db "${DB_ABS}" \
      --password "${DB_PASS}" \
      "${INI_ARGS[@]}" \
      --out "${OUT_ABS}" \
      --plan-only

    echo "==> Capturing MMEX Desktop screens into ${OUT_ABS} (*-desktop.png)..."
    docker run --rm \
      -e "MMEX_DB_NAME=${DB_BASE}" \
      -e "MMEX_DB_PASSWORD=${DB_PASS}" \
      -e "HOST_UID=$(id -u)" \
      -e "HOST_GID=$(id -g)" \
      -e "MMEX_COMPARE_DESKTOP_SCRIPT=/usr/local/bin/mmex_compare_desktop.sh" \
      "${VOL_ARGS[@]}" \
      "${IMAGE_NAME}:${MMEX_TAG}" compare

    echo "==> Capturing Web UI screens & building side-by-side index.html..."
    "${PY_BIN}" "${ROOT_DIR}/script/capture_compare.py" \
      --db "${DB_ABS}" \
      --password "${DB_PASS}" \
      "${INI_ARGS[@]}" \
      --out "${OUT_ABS}"
    echo "Open ${OUT_ABS}/index.html in a browser to compare Desktop vs. Web UI."
    ;;

  vnc)
    if [ ! -f "${DB_PATH}" ]; then
      echo "Error: database not found at ${DB_PATH}" >&2
      exit 1
    fi
    DB_ABS="$(cd "$(dirname "${DB_PATH}")" && pwd)/$(basename "${DB_PATH}")"
    DB_BASE="$(basename "${DB_ABS}")"

    VOL_ARGS=(-v "${DB_ABS}:/input/${DB_BASE}:ro")
    if [ -f "${INI_PATH}" ]; then
      INI_ABS="$(cd "$(dirname "${INI_PATH}")" && pwd)/$(basename "${INI_PATH}")"
      VOL_ARGS+=(-v "${INI_ABS}:/input/mmexini.db3:ro")
    fi

    docker rm -f "${CONTAINER_NAME}" >/dev/null 2>&1 || true
    echo "Open http://localhost:${VNC_PORT}/vnc.html in your browser (Ctrl+C or './script/mmex_desktop.sh clean' to stop)."
    docker run --rm --name "${CONTAINER_NAME}" \
      -p "${VNC_PORT}:6080" \
      -e "MMEX_DB_NAME=${DB_BASE}" \
      "${VOL_ARGS[@]}" \
      "${IMAGE_NAME}:${MMEX_TAG}" vnc
    ;;

  clean)
    docker rm -f "${CONTAINER_NAME}" >/dev/null 2>&1 || true
    rm -rf "${ROOT_DIR}/docs/desktop_compare"
    if [ "${ALL_CLEAN}" -eq 1 ]; then
      docker rmi -f "${IMAGE_NAME}:${MMEX_TAG}" >/dev/null 2>&1 || true
    fi
    echo "Cleaned MMEX Desktop container and temporary captures."
    ;;

  help|-h|--help)
    usage
    ;;

  *)
    echo "Unknown command: ${CMD}" >&2
    usage
    exit 1
    ;;
esac
