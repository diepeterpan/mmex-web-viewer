#!/usr/bin/env bash
set -euo pipefail

MODE="${1:-capture}"
DB_NAME="${MMEX_DB_NAME:-database.mmb}"
DB_PASS="${MMEX_DB_PASSWORD:-demo1234}"
RES="${SCREEN_RES:-1440x900x24}"

WORK_DIR="/tmp/mmex-work"
CONF_DIR="${HOME}/.mmex"
mkdir -p "${WORK_DIR}" "${CONF_DIR}" /output

if [ ! -f "/input/${DB_NAME}" ]; then
  echo "Error: /input/${DB_NAME} not found" >&2
  exit 1
fi

# Copy DB and optional mmexini.db3 to isolated temp workspace (never mutate /input)
cp "/input/${DB_NAME}" "${WORK_DIR}/${DB_NAME}"
if [ -f "/input/mmexini.db3" ]; then
  cp "/input/mmexini.db3" "${CONF_DIR}/mmexini.db3"
fi

export DISPLAY=:99
Xvfb :99 -screen 0 "${RES}" -nolisten tcp >/tmp/xvfb.log 2>&1 &
XVFB_PID=$!
trap 'kill "${XVFB_PID}" 2>/dev/null || true' EXIT

for _ in $(seq 1 30); do
  if xdpyinfo -display :99 >/dev/null 2>&1; then
    break
  fi
  sleep 0.2
done

fluxbox >/tmp/fluxbox.log 2>&1 &
sleep 0.8

if [ "${MODE}" = "vnc" ]; then
  x11vnc -display :99 -forever -shared -nopw -rfbport 5900 >/tmp/x11vnc.log 2>&1 &
  websockify --web /usr/share/novnc 6080 localhost:5900 >/tmp/novnc.log 2>&1 &
  echo "noVNC ready on port 6080 (VNC on 5900). Launching MMEX Desktop..."
  exec mmex "${WORK_DIR}/${DB_NAME}"
fi

# Headless capture mode
mmex "${WORK_DIR}/${DB_NAME}" >/tmp/mmex.log 2>&1 &
MMEX_PID=$!

# Dismiss first-run License agreement dialog if shown, then handle password prompt
sleep 2.5
for _ in $(seq 1 25); do
  LIC_WIN="$(xdotool search --onlyvisible --name "License agreement" 2>/dev/null | head -n 1 || true)"
  if [ -n "${LIC_WIN}" ]; then
    xdotool windowactivate --sync "${LIC_WIN}" 2>/dev/null || true
    sleep 0.2
    xdotool key Return
    sleep 1.5
  fi
  PASS_WIN="$(xdotool search --onlyvisible --name "Enter.*Password|Password" 2>/dev/null | head -n 1 || true)"
  if [ -n "${PASS_WIN}" ]; then
    xdotool windowactivate --sync "${PASS_WIN}" 2>/dev/null || true
    sleep 0.3
    xdotool type --delay 25 "${DB_PASS}"
    xdotool key Return
    sleep 3.0
    break
  fi
  MAIN_WIN="$(xdotool search --onlyvisible --name "Money Manager Ex" 2>/dev/null | head -n 1 || true)"
  if [ -n "${MAIN_WIN}" ] && [ -z "${LIC_WIN}" ]; then
    sleep 2.0
    break
  fi
  sleep 0.4
done

# Capture main window
scrot -o "/output/01-desktop-main.png"
echo "Captured /output/01-desktop-main.png"

if [ -n "${MMEX_CAPTURE_SCRIPT:-}" ] && [ -f "${MMEX_CAPTURE_SCRIPT}" ]; then
  bash "${MMEX_CAPTURE_SCRIPT}"
fi

kill "${MMEX_PID}" 2>/dev/null || true
wait "${MMEX_PID}" 2>/dev/null || true
