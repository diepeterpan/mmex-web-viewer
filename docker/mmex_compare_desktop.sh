#!/usr/bin/env bash
set -euo pipefail

# Automated MMEX Desktop Navigator & Dialog capture helper (runs inside Xvfb container)
MAIN_WIN="${1:-}"
OUT_DIR="/output/desktop"
mkdir -p "${OUT_DIR}"

if [ -n "${MAIN_WIN}" ]; then
  xdotool windowactivate --sync "${MAIN_WIN}" 2>/dev/null || true
  xdotool windowsize "${MAIN_WIN}" 1420 880 2>/dev/null || true
  xdotool windowmove "${MAIN_WIN}" 10 10 2>/dev/null || true
  sleep 0.5
fi

# Focus Navigator tree (left sidebar) and jump to top (Dashboard)
nav_focus() {
  xdotool mousemove 95 125 click 1
  sleep 0.25
}

capture_png() {
  local name="$1"
  sleep 0.7
  scrot -o "${OUT_DIR}/${name}.png"
}

open_modal_and_capture() {
  local name="$1"
  # Move focus to main list/grid pane and open selected item
  xdotool mousemove 600 300 click 1
  sleep 0.25
  xdotool key End Return
  sleep 0.9
  scrot -o "${OUT_DIR}/${name}.png"
  xdotool key Escape
  sleep 0.4
}

capture_png "00-dashboard"

# Navigate to Scheduled Transactions (Dashboard -> All Transactions -> Scheduled Transactions)
nav_focus
xdotool key Home Down Down
capture_png "01-scheduled-transactions"
open_modal_and_capture "01-scheduled-modal"

# Walk through the Navigator tree, expanding sections with Right and stepping Down
# Sequence from Dashboard:
#   Down -> All Transactions
#   Down -> Scheduled Transactions
#   Down -> Favorites
#   Down -> Bank Accounts ... through Assets, Budget Planner, Transaction Report, Reports, GRM
nav_focus
xdotool key Home Down Down Down

# Step through Account Sections, Reports, and General Report Manager
# We expand each expandable group (Right) and capture each item.
idx=2
for step in $(seq 1 42); do
  xdotool key Down
  sleep 0.45
  # Expand if it's a collapsible node (harmless on leaf nodes)
  xdotool key Right
  sleep 0.35
  fname="$(printf '%02d' "${idx}")-nav-item"
  scrot -o "${OUT_DIR}/${fname}.png"
  # For account rows (early in the tree), also capture the first/last item detail modal
  if [ "${step}" -le 18 ]; then
    open_modal_and_capture "$(printf '%02d' "${idx}")-nav-modal"
    nav_focus
  fi
  idx=$((idx + 1))
done

echo "Desktop comparison captures written to ${OUT_DIR}"
