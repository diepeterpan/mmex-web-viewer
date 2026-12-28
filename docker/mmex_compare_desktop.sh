#!/usr/bin/env bash
set -euo pipefail

# Automated MMEX Desktop Navigator & Dialog capture helper (runs inside Xvfb container)
MAIN_WIN="${1:-}"
OUT_DIR="/output/desktop"
PLAN_FILE="/output/desktop_plan.tsv"
rm -rf "${OUT_DIR}"
mkdir -p "${OUT_DIR}"

if [ -n "${MAIN_WIN}" ]; then
  xdotool windowactivate --sync "${MAIN_WIN}" 2>/dev/null || true
  xdotool windowsize "${MAIN_WIN}" 1420 880 2>/dev/null || true
  xdotool windowmove "${MAIN_WIN}" 10 10 2>/dev/null || true
  sleep 0.5
fi

# Click empty white space below "Help" in Navigator wxTreeCtrl so focus returns without changing selection
nav_focus() {
  xdotool mousemove 95 760 click 1
  sleep 0.25
}

capture_png() {
  local fname="$1"
  sleep 0.75
  scrot -o "${OUT_DIR}/${fname}"
}

open_modal_and_capture() {
  local fname="$1"
  [ -z "${fname}" ] && return 0
  xdotool mousemove 600 300 click 1
  sleep 0.25
  xdotool key End Return
  sleep 0.9
  scrot -o "${OUT_DIR}/${fname}"

  # Close modal reliably (Escape, then windowclose if DatePicker/etc. swallowed Escape)
  local cur_win
  cur_win="$(xdotool getactivewindow 2>/dev/null || true)"
  if [ -n "${cur_win}" ] && [ "${cur_win}" != "${MAIN_WIN}" ]; then
    xdotool key Escape
    sleep 0.3
    cur_win="$(xdotool getactivewindow 2>/dev/null || true)"
    if [ -n "${cur_win}" ] && [ "${cur_win}" != "${MAIN_WIN}" ]; then
      xdotool windowclose "${cur_win}" 2>/dev/null || true
      sleep 0.3
    fi
  else
    xdotool key Escape
    sleep 0.3
  fi
  if [ -n "${MAIN_WIN}" ]; then
    xdotool windowactivate --sync "${MAIN_WIN}" 2>/dev/null || true
  fi
  nav_focus
}

capture_png "00-dashboard.png"

nav_focus
xdotool key Home
sleep 0.3

if [ -f "${PLAN_FILE}" ]; then
  while IFS=$'\t' read -r action fname modal_fname; do
    [ -z "${action}" ] && continue
    xdotool key Down
    sleep 0.35
    case "${action}" in
      skip)
        ;;
      expand_skip)
        xdotool key Right
        sleep 0.35
        ;;
      expand_capture)
        capture_png "${fname}"
        if [ -n "${modal_fname}" ]; then
          open_modal_and_capture "${modal_fname}"
        fi
        xdotool key Right
        sleep 0.35
        ;;
      capture)
        capture_png "${fname}"
        ;;
      capture_modal)
        capture_png "${fname}"
        if [ -n "${modal_fname}" ]; then
          open_modal_and_capture "${modal_fname}"
        fi
        ;;
    esac
  done < "${PLAN_FILE}"
else
  echo "Warning: ${PLAN_FILE} not found; capturing dashboard only." >&2
fi

echo "Desktop comparison captures written to ${OUT_DIR}"
