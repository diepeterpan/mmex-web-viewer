#!/usr/bin/env python3
"""Automated AT-SPI + xdotool + scrot MMEX Desktop capture driver."""

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional, Tuple

import pyatspi


OUT_DIR = Path("/output")
PLAN_FILE = OUT_DIR / "desktop_plan.tsv"


def run(cmd: List[str]) -> str:
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return (res.stdout or "").strip()


def xdo(*args: str) -> str:
    return run(["xdotool", *[str(a) for a in args]])


def find_mmex_app():
    desk = pyatspi.Registry.getDesktop(0)
    for app in desk:
        if app and "mmex" in (app.name or "").lower():
            return app
    return None


def iter_tree(node, max_depth: int = 16, skip_menubar: bool = True):
    stack = [(node, 0)]
    while stack:
        cur, depth = stack.pop()
        if cur is None or depth > max_depth:
            continue
        try:
            role = cur.getRoleName()
        except Exception:
            continue
        if skip_menubar and role == "menu bar":
            continue
        yield cur, role, depth
        try:
            cnt = cur.childCount
        except Exception:
            cnt = 0
        for i in range(cnt - 1, -1, -1):
            try:
                stack.append((cur.getChildAtIndex(i), depth + 1))
            except Exception:
                pass


def get_extents(node) -> Optional[Tuple[int, int, int, int]]:
    try:
        ext = node.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
        if ext.width > 0 and ext.height > 0 and ext.x >= 0 and ext.y >= 0:
            return int(ext.x), int(ext.y), int(ext.width), int(ext.height)
    except Exception:
        pass
    return None


def click_button(win, names: Tuple[str, ...]) -> bool:
    targets = {n.strip().lower() for n in names}
    for node, role, _ in iter_tree(win, max_depth=14):
        if role == "push button":
            label = (node.name or "").strip().lower()
            if label in targets:
                ext = get_extents(node)
                if ext:
                    xdo("mousemove", "--sync", ext[0] + ext[2] // 2, ext[1] + ext[3] // 2, "click", "1")
                    return True
    return False


def dismiss_extra_windows(app, main_win_xid: str) -> None:
    """Close any unexpected dialog/popup windows cleanly via AT-SPI Cancel/OK/Close."""
    for _ in range(15):
        if app.childCount <= 1:
            break
        closed = False
        for i in range(app.childCount - 1, -1, -1):
            win = app.getChildAtIndex(i)
            if not win:
                continue
            wname = (win.name or "").lower()
            if "money manager ex" in wname and "64-bit" in wname:
                continue
            if click_button(win, ("Cancel", "Close", "OK", "No")):
                closed = True
                time.sleep(0.35)
                break
        if not closed:
            xdo("key", "Escape")
            time.sleep(0.35)
    if main_win_xid:
        xdo("windowactivate", "--sync", main_win_xid)


def get_main_frame(app):
    for i in range(app.childCount):
        w = app.getChildAtIndex(i)
        if w and "money manager ex" in (w.name or "").lower():
            return w
    return app.getChildAtIndex(0) if app.childCount > 0 else None


def find_navigator_box(app) -> Tuple[int, int, int, int]:
    frame = get_main_frame(app)
    if frame:
        for node, role, _ in iter_tree(frame, max_depth=8):
            if role == "scroll pane":
                ext = get_extents(node)
                if ext and ext[0] < 100 and ext[2] < 450 and ext[3] > 300:
                    return ext
    return (4, 110, 185, 740)


def read_frame_labels(app) -> List[str]:
    frame = get_main_frame(app)
    if not frame:
        return []
    out: List[str] = []
    for node, role, _ in iter_tree(frame, max_depth=12):
        if role in ("label", "heading") and node.name:
            out.append(node.name.strip())
    return out


def wait_for_expected(app, expected: str, timeout: float = 2.5) -> bool:
    if not expected:
        time.sleep(0.65)
        return True
    exp_low = expected.strip().lower()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        labels = read_frame_labels(app)
        if any(exp_low in lbl.lower() for lbl in labels):
            time.sleep(0.2)
            return True
        time.sleep(0.15)
    print(f"Warning: expected label {expected!r} not found; visible labels={read_frame_labels(app)[:6]}", file=sys.stderr)
    return False


def nav_focus(nav_box: Tuple[int, int, int, int]) -> None:
    nx, ny, nw, nh = nav_box
    click_x = nx + max(20, nw // 2)
    click_y = ny + max(40, nh - 25)
    xdo("mousemove", "--sync", click_x, click_y, "click", "1")
    time.sleep(0.2)


def to_desktop_name(fname: str) -> str:
    return fname[:-4] + "-desktop.png" if fname.endswith(".png") else fname + "-desktop.png"


def capture_png(fname: str, progress: str = "") -> None:
    if progress:
        print(progress, flush=True)
    time.sleep(0.25)
    out_file = OUT_DIR / to_desktop_name(fname)
    run(["scrot", "-o", str(out_file)])


def open_modal_and_capture(
    app,
    main_win_xid: str,
    nav_box: Tuple[int, int, int, int],
    modal_fname: str,
    progress: str = "",
) -> None:
    if not modal_fname:
        return
    frame = get_main_frame(app)
    if not frame:
        return

    # Locate the bottom-most visible list row (or Stock/Asset list item) via AT-SPI
    # so Desktop grids stay at the bottom and modals inspect the same last row as Web.
    list_row_ext = None
    best_y = -1
    for node, role, _ in iter_tree(frame, max_depth=14):
        if role == "list item":
            ext = get_extents(node)
            if ext and ext[0] >= 150 and ext[1] >= 100 and ext[1] < 820:
                if ext[1] > best_y:
                    best_y = ext[1]
                    list_row_ext = ext

    if not list_row_ext:
        print(f"Info: no visible list item for {modal_fname}; skipping modal capture.", file=sys.stderr)
        return

    # Select row at exact AT-SPI coordinates and double-click (never AT-SPI doAction, which blocks ShowModal)
    rx, ry, rw, rh = list_row_ext
    click_x = rx + min(120, max(20, rw // 4))
    click_y = ry + rh // 2
    xdo("mousemove", "--sync", click_x, click_y, "click", "1")
    time.sleep(0.2)
    if not click_button(frame, ("Edit", "Edit ")):
        xdo("mousemove", "--sync", click_x, click_y, "click", "--repeat", "2", "--delay", "80", "1")

    deadline = time.monotonic() + 3.5
    while time.monotonic() < deadline:
        if app.childCount > 1:
            break
        time.sleep(0.15)

    if app.childCount <= 1:
        print(f"Warning: modal did not open for {modal_fname}", file=sys.stderr)
        nav_focus(nav_box)
        return

    time.sleep(0.45)
    capture_png(modal_fname, progress)
    dismiss_extra_windows(app, main_win_xid)
    nav_focus(nav_box)


def main() -> int:
    main_win_xid = sys.argv[1] if len(sys.argv) > 1 else ""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for old_png in OUT_DIR.glob("*-desktop.png"):
        old_png.unlink(missing_ok=True)
    for legacy in ("desktop", "web", "01-desktop-main.png"):
        p = OUT_DIR / legacy
        if p.is_dir():
            import shutil
            shutil.rmtree(p, ignore_errors=True)
        elif p.exists():
            p.unlink(missing_ok=True)

    if main_win_xid:
        xdo("windowactivate", "--sync", main_win_xid)
        xdo("windowsize", main_win_xid, "1420", "880")
        xdo("windowmove", main_win_xid, "10", "10")
        time.sleep(0.5)

    app = find_mmex_app()
    if app is None:
        print("Error: MMEX not found in AT-SPI desktop", file=sys.stderr)
        return 1

    dismiss_extra_windows(app, main_win_xid)
    nav_box = find_navigator_box(app)
    print(f"AT-SPI Navigator box: {nav_box}")

    lines = [ln.rstrip("\n") for ln in PLAN_FILE.read_text(encoding="utf-8").splitlines() if ln.strip()] if PLAN_FILE.is_file() else []
    total_shots = 1
    for ln in lines:
        p = ln.split("\t")
        act = p[0]
        if act in ("capture", "capture_modal", "expand_capture"):
            total_shots += 1
        if act in ("capture_modal", "expand_capture") and len(p) > 2 and p[2]:
            total_shots += 1
    shot_idx = 1

    capture_png("00-dashboard.png", f"[Desktop {shot_idx}/{total_shots}] 00-dashboard.png")
    nav_focus(nav_box)
    xdo("key", "Home")
    time.sleep(0.3)

    if not PLAN_FILE.is_file():
        print(f"Warning: {PLAN_FILE} missing; captured dashboard only.", file=sys.stderr)
        return 0

    for ln in lines:
        parts = ln.split("\t")
        action = parts[0]
        fname = parts[1] if len(parts) > 1 else ""
        modal_fname = parts[2] if len(parts) > 2 else ""
        expected = parts[3] if len(parts) > 3 else ""

        if action == "collapse":
            # Collapse current section/group cleanly so tree never overflows
            xdo("key", "Left")
            time.sleep(0.2)
            xdo("key", "Left")
            time.sleep(0.25)
            continue

        xdo("key", "Down")
        time.sleep(0.35)

        if action == "skip":
            time.sleep(0.45)
            if app.childCount > 1:
                dismiss_extra_windows(app, main_win_xid)
                nav_focus(nav_box)
            continue
        elif action == "expand_skip":
            xdo("key", "Right")
            time.sleep(0.3)
        elif action == "expand_capture":
            wait_for_expected(app, expected)
            shot_idx += 1
            capture_png(fname, f"[Desktop {shot_idx}/{total_shots}] {fname}")
            if modal_fname:
                shot_idx += 1
                open_modal_and_capture(app, main_win_xid, nav_box, modal_fname, f"[Desktop {shot_idx}/{total_shots}] {modal_fname}")
            xdo("key", "Right")
            time.sleep(0.3)
        elif action == "capture":
            wait_for_expected(app, expected)
            if "fixed-vs-variable" in fname:
                time.sleep(2.5)
            shot_idx += 1
            capture_png(fname, f"[Desktop {shot_idx}/{total_shots}] {fname}")
        elif action == "capture_modal":
            wait_for_expected(app, expected)
            shot_idx += 1
            capture_png(fname, f"[Desktop {shot_idx}/{total_shots}] {fname}")
            if modal_fname:
                shot_idx += 1
                open_modal_and_capture(app, main_win_xid, nav_box, modal_fname, f"[Desktop {shot_idx}/{total_shots}] {modal_fname}")

    host_uid = os.environ.get("HOST_UID")
    host_gid = os.environ.get("HOST_GID")
    if host_uid and host_gid:
        run(["chown", "-R", f"{host_uid}:{host_gid}", str(OUT_DIR)])

    print(f"Desktop comparison captures written to {OUT_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
