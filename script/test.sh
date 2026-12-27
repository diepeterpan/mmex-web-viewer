#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [[ ! -x ".venv/bin/python" ]] || [[ ! -x ".venv/bin/pytest" ]]; then
  echo "Error: .venv/bin/python or .venv/bin/pytest not found." >&2
  echo "Run 'python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt' first." >&2
  exit 1
fi

echo "==> Running Python syntax check (compileall)..."
.venv/bin/python -m compileall -q app script tests

echo "==> Running shell syntax check (bash -n)..."
bash -n script/*.sh

echo "==> Running pytest (per-test output)..."
exec .venv/bin/pytest -v -rA -s --tb=short "$@"
