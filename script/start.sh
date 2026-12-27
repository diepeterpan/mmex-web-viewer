#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [[ ! -x ".venv/bin/uvicorn" ]]; then
  echo "Error: .venv/bin/uvicorn not found. Run 'python3 -m venv .venv && .venv/bin/pip install -r requirements.txt' first." >&2
  exit 1
fi

export MMB_PATH="${1:-${MMB_PATH:-./database.mmb}}"
HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8000}"

if [[ ! -f "$MMB_PATH" ]]; then
  echo "Warning: MMB_PATH '$MMB_PATH' does not exist yet. Login will fail until a valid .mmb path is provided." >&2
fi

echo "Starting MMEX Web Reports on http://${HOST}:${PORT} (MMB_PATH=${MMB_PATH})"
exec .venv/bin/uvicorn app.main:app --host "$HOST" --port "$PORT"
