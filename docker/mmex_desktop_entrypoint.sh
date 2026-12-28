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

# Copy DB and optional mmexini.db3 to isolated temp workspace (never mutate /input).
# MMEX Desktop treats .mmb as unencrypted and .emb as encrypted; auto-rename encrypted .mmb -> .emb in /tmp.
TARGET_DB="${WORK_DIR}/${DB_NAME}"
if head -c 15 "/input/${DB_NAME}" | grep -q "SQLite format 3"; then
  cp "/input/${DB_NAME}" "${TARGET_DB}"
else
  TARGET_DB="${WORK_DIR}/${DB_NAME%.mmb}.emb"
  cp "/input/${DB_NAME}" "${TARGET_DB}"
fi

if [ -f "/input/mmexini.db3" ]; then
  cp "/input/mmexini.db3" "${CONF_DIR}/mmexini.db3"
  python3 -c '
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("CREATE TABLE IF NOT EXISTS SETTING_V1 (SETTINGID INTEGER PRIMARY KEY, SETTINGNAME TEXT UNIQUE, SETTINGVALUE TEXT)")
for k, v in [("LASTFILENAME", sys.argv[2]), ("SHOW_BEGIN_APP_WIZARD", "FALSE"), ("OPEN_LAST_DATABASE", "TRUE"), ("ENABLE_CHECK_UPDATE", "FALSE")]:
    c.execute("INSERT OR REPLACE INTO SETTING_V1 (SETTINGID, SETTINGNAME, SETTINGVALUE) VALUES ((SELECT COALESCE(MAX(SETTINGID),0)+1 FROM SETTING_V1), ?, ?)", (k, v))
c.execute("INSERT OR IGNORE INTO SETTING_V1 (SETTINGID, SETTINGNAME, SETTINGVALUE) VALUES ((SELECT COALESCE(MAX(SETTINGID),0)+1 FROM SETTING_V1), \x27HIDE_SHARE_ACCOUNTS\x27, \x27FALSE\x27)")
c.commit()
c.close()
' "${CONF_DIR}/mmexini.db3" "${TARGET_DB}"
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

# Start D-Bus + AT-SPI accessibility bridge so Python pyatspi can inspect & verify GTK widgets
eval "$(dbus-launch --sh-syntax)"
export NO_AT_BRIDGE=0
export GTK_MODULES=gail:atk-bridge
/usr/libexec/at-spi-bus-launcher --launch-immediately >/tmp/atspi.log 2>&1 &
sleep 0.4

fluxbox >/tmp/fluxbox.log 2>&1 &
sleep 0.6

if [ "${MODE}" = "vnc" ]; then
  x11vnc -display :99 -forever -shared -nopw -rfbport 5900 >/tmp/x11vnc.log 2>&1 &
  websockify --web /usr/share/novnc 6080 localhost:5900 >/tmp/novnc.log 2>&1 &
  echo "noVNC ready on port 6080 (VNC on 5900). Launching MMEX Desktop..."
  exec mmex "${TARGET_DB}"
fi

# Headless capture / compare mode
mmex "${TARGET_DB}" >/tmp/mmex.log 2>&1 &
MMEX_PID=$!

# Step 1: Wait for and dismiss first-run "License agreement" dialog if it appears
for _ in $(seq 1 25); do
  LIC_WIN="$(xdotool search --onlyvisible --name "License agreement" 2>/dev/null | head -n 1 || true)"
  if [ -n "${LIC_WIN}" ]; then
    xdotool windowactivate --sync "${LIC_WIN}" 2>/dev/null || true
    sleep 0.3
    xdotool key Return
    sleep 2.0
    break
  fi
  if [ -n "$(xdotool search --onlyvisible --name "MMEX: Encrypted Database" 2>/dev/null | head -n 1 || true)" ]; then
    break
  fi
  sleep 0.3
done

# Step 2: Wait for "MMEX: Encrypted Database" prompt, type password, and submit
PASS_WIN=""
for _ in $(seq 1 25); do
  PASS_WIN="$(xdotool search --onlyvisible --name "MMEX: Encrypted Database" 2>/dev/null | head -n 1 || true)"
  if [ -n "${PASS_WIN}" ]; then
    break
  fi
  sleep 0.3
done

if [ -n "${PASS_WIN}" ]; then
  xdotool windowactivate --sync "${PASS_WIN}" 2>/dev/null || true
  sleep 0.3
  xdotool type --delay 30 "${DB_PASS}"
  sleep 0.2
  xdotool key Return
  sleep 4.0
fi

# Step 3: Dismiss any startup modal (Tip of the Day / Update / etc.)
for dlg in "Tip" "Update" "News"; do
  DLG_WIN="$(xdotool search --onlyvisible --name "${dlg}" 2>/dev/null | head -n 1 || true)"
  if [ -n "${DLG_WIN}" ]; then
    xdotool windowactivate --sync "${DLG_WIN}" 2>/dev/null || true
    sleep 0.2
    xdotool key Escape
    sleep 0.5
  fi
done

MAIN_WIN="$(xdotool search --onlyvisible --name "Money Manager Ex" 2>/dev/null | head -n 1 || true)"
if [ -z "${MAIN_WIN}" ]; then
  echo "Warning: Money Manager Ex main window not detected; capturing current screen." >&2
  scrot -o "/output/01-desktop-main.png"
  exit 1
fi

xdotool windowactivate --sync "${MAIN_WIN}" 2>/dev/null || true
sleep 0.5

if [ "${MODE}" = "compare" ] && [ -f "/usr/local/bin/mmex_compare_desktop.py" ]; then
  python3 /usr/local/bin/mmex_compare_desktop.py "${MAIN_WIN}"
else
  scrot -o "/output/01-desktop-main.png"
  echo "Captured /output/01-desktop-main.png"
fi

kill "${MMEX_PID}" 2>/dev/null || true
wait "${MMEX_PID}" 2>/dev/null || true
