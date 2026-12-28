#!/usr/bin/env python3
"""Capture Web UI comparison screenshots + generate side-by-side HTML gallery."""

import argparse
import html
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import List, Tuple

from playwright.sync_api import sync_playwright


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_ready(url: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError(f"Server did not start in time: {url}")


def capture_web_compare(db_path: Path, password: str, ini_path: Path | None, out_dir: Path) -> List[Tuple[str, str]]:
    web_dir = out_dir / "web"
    web_dir.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    root_dir = Path(__file__).resolve().parent.parent

    env = os.environ.copy()
    env["MMB_PATH"] = str(db_path)
    env["OIDC_ENABLED"] = "false"
    if ini_path and ini_path.is_file():
        env["MMEX_INI_PATH"] = str(ini_path)

    uvicorn_bin = root_dir / ".venv" / "bin" / "uvicorn"
    cmd = [
        str(uvicorn_bin if uvicorn_bin.is_file() else sys.executable),
        *([] if uvicorn_bin.is_file() else ["-m", "uvicorn"]),
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--log-level",
        "warning",
    ]
    proc = subprocess.Popen(cmd, cwd=str(root_dir), env=env)
    base_url = f"http://127.0.0.1:{port}"
    captured: List[Tuple[str, str]] = []

    try:
        _wait_ready(f"{base_url}/api/status")
        exec_path = next(
            (shutil.which(b) for b in ("google-chrome", "chromium", "chromium-browser") if shutil.which(b)),
            None,
        )
        with sync_playwright() as pw:
            launch_kwargs = {"headless": True}
            if exec_path:
                launch_kwargs["executable_path"] = exec_path
            browser = pw.chromium.launch(**launch_kwargs)
            page = browser.new_page(viewport={"width": 1420, "height": 880})
            page.goto(base_url, wait_until="networkidle")
            page.fill("#db-password", password)
            page.click("#unlock-form button[type='submit']")
            page.wait_for_selector("#app-view", state="visible", timeout=10000)
            page.wait_for_selector("#sidebar", state="visible", timeout=10000)
            page.wait_for_timeout(400)

            def snap(filename: str, label: str) -> None:
                page.screenshot(path=str(web_dir / filename))
                captured.append((label, filename))

            # 1. Scheduled Transactions + modal
            sched = page.locator("#sidebar .nav-item", has_text="Scheduled Transactions").first
            if sched.count():
                sched.click()
                page.wait_for_selector("#sched-tbody tr", timeout=10000)
                snap("01-scheduled-transactions.png", "Scheduled Transactions")
                page.locator("#sched-tbody tr").first.click()
                page.click("#sched-view-btn")
                page.wait_for_selector("#trx-view-modal.open", timeout=5000)
                snap("01-scheduled-modal.png", "Scheduled Transaction Modal")
                page.click("#trx-view-modal button:has-text('Cancel')")

            # 2. All account sections & individual accounts + modals
            acct_sections = [
                "Bank Accounts",
                "Credit Card Accounts",
                "Cash Accounts",
                "Loan Accounts",
                "Term Accounts",
                "Stock Portfolios",
                "Share Accounts",
                "Assets",
            ]
            idx = 2
            for sec_name in acct_sections:
                sec_sum = page.locator("#sidebar > details > summary", has_text=sec_name).first
                if not sec_sum.count():
                    continue
                sec_link = sec_sum.locator(".summary-link").first
                if sec_link.count():
                    sec_link.click()
                    page.wait_for_timeout(500)
                    snap(f"{idx:02d}-{sec_name.lower().replace(' ', '-')}.png", f"Section: {sec_name}")
                    idx += 1
                    if sec_name == "Stock Portfolios" and page.locator("#stock-view").is_visible() and page.locator("#stock-tbody tr").count() > 0:
                        page.locator("#stock-tbody tr").first.click()
                        page.click("#stock-view-btn")
                        page.wait_for_selector("#trx-view-modal.open", timeout=5000)
                        snap(f"{idx:02d}-stock-modal.png", "Modal: Stock Investment Details")
                        page.click("#trx-view-modal button:has-text('Cancel')")
                        idx += 1
                    if sec_name == "Assets" and page.locator("#asset-view").is_visible() and page.locator("#asset-tbody tr").count() > 0:
                        page.locator("#asset-tbody tr").first.click()
                        page.click("#asset-view-btn")
                        page.wait_for_selector("#trx-view-modal.open", timeout=5000)
                        snap(f"{idx:02d}-asset-modal.png", "Modal: Asset Details")
                        page.click("#trx-view-modal button:has-text('Cancel')")
                        idx += 1
                # Expand section + any nested sub-groups (e.g. Stock Portfolio -> Cash Ledger)
                sec_sum.click(position={"x": 10, "y": 12})
                page.wait_for_timeout(200)
                sec_det = sec_sum.locator("..")
                sub_sums = sec_det.locator("details > summary")
                for s_i in range(sub_sums.count()):
                    sub_sums.nth(s_i).click(position={"x": 10, "y": 12})
                page.wait_for_timeout(200)
                # Click child nav-items
                items = sec_det.locator(".nav-item")
                for i in range(items.count()):
                    it = items.nth(i)
                    it_name = it.inner_text().strip()
                    it.click()
                    page.wait_for_timeout(450)
                    slug = "".join(c if c.isalnum() else "-" for c in it_name.lower()).strip("-")
                    snap(f"{idx:02d}-acct-{slug}.png", f"Account: {sec_name} / {it_name}")
                    if page.locator("#account-view").is_visible() and page.locator("#acct-tbody tr.acct-data-row").count() > 0:
                        page.locator("#acct-tbody tr.acct-data-row").last.click()
                        page.click("#acct-view-trx-btn")
                        page.wait_for_selector("#trx-view-modal.open", timeout=5000)
                        snap(f"{idx:02d}-acct-{slug}-modal.png", f"Modal: {it_name}")
                        page.click("#trx-view-modal button:has-text('Cancel')")
                    idx += 1

            # 3. Reports & General Report Manager
            for root_label in ("Reports", "General Report Manager"):
                root_sum = page.locator("#sidebar > details > summary", has_text=root_label).first
                if not root_sum.count():
                    continue
                root_sum.click(position={"x": 10, "y": 12})
                page.wait_for_timeout(200)
                root_det = root_sum.locator("..")
                # Expand nested groups
                sub_sums = root_det.locator("details > summary")
                for s_i in range(sub_sums.count()):
                    sub_sums.nth(s_i).click(position={"x": 10, "y": 12})
                page.wait_for_timeout(200)
                rep_items = root_det.locator(".nav-item")
                for r_i in range(rep_items.count()):
                    rit = rep_items.nth(r_i)
                    rname = rit.inner_text().strip()
                    rit.click()
                    page.wait_for_timeout(900)
                    slug = "".join(c if c.isalnum() else "-" for c in rname.lower()).strip("-")
                    snap(f"{idx:02d}-report-{slug}.png", f"{root_label}: {rname}")
                    idx += 1

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    return captured


def write_comparison_html(out_dir: Path, web_items: List[Tuple[str, str]]) -> Path:
    desktop_dir = out_dir / "desktop"
    desktop_pngs = sorted(p.name for p in desktop_dir.glob("*.png")) if desktop_dir.is_dir() else []

    cards_web = "\n".join(
        f'<div class="card"><div class="cap">{html.escape(label)}</div>'
        f'<a href="web/{html.escape(fname)}" target="_blank"><img src="web/{html.escape(fname)}" loading="lazy"></a></div>'
        for label, fname in web_items
    )
    cards_desk = "\n".join(
        f'<div class="card"><div class="cap">{html.escape(fname)}</div>'
        f'<a href="desktop/{html.escape(fname)}" target="_blank"><img src="desktop/{html.escape(fname)}" loading="lazy"></a></div>'
        for fname in desktop_pngs
    )

    page_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>MMEX Desktop vs Web Viewer Comparison</title>
  <style>
    body {{ font-family: system-ui, sans-serif; margin: 0; background: #0f172a; color: #e2e8f0; }}
    header {{ padding: 14px 20px; background: #1e293b; border-bottom: 2px solid #2e7d32; }}
    h1 {{ font-size: 18px; margin: 0 0 4px; }}
    .sub {{ font-size: 13px; color: #94a3b8; }}
    .cols {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; padding: 16px; }}
    .col h2 {{ font-size: 15px; margin: 0 0 10px; color: #86efac; }}
    .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 8px; padding: 8px; margin-bottom: 12px; }}
    .cap {{ font-size: 12px; font-weight: 600; margin-bottom: 6px; color: #cbd5e1; }}
    img {{ width: 100%; border-radius: 4px; display: block; }}
  </style>
</head>
<body>
  <header>
    <h1>MMEX Desktop vs. MMEX Web Viewer — Visual Comparison</h1>
    <div class="sub">Desktop captures: {len(desktop_pngs)} &bull; Web UI captures: {len(web_items)}</div>
  </header>
  <div class="cols">
    <div class="col">
      <h2>MMEX Desktop (Docker + Xvfb)</h2>
      {cards_desk or '<p>No desktop captures found.</p>'}
    </div>
    <div class="col">
      <h2>MMEX Web Viewer (Playwright)</h2>
      {cards_web or '<p>No web captures found.</p>'}
    </div>
  </div>
</body>
</html>
"""
    index_path = out_dir / "index.html"
    index_path.write_text(page_html, encoding="utf-8")
    return index_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Capture Web UI screenshots and build comparison HTML.")
    parser.add_argument("--db", default="database.mmb", help="Path to .mmb/.emb database")
    parser.add_argument("--password", default="demo1234", help="Database password")
    parser.add_argument("--ini", default="mmexini.db3", help="Optional mmexini.db3 path")
    parser.add_argument("--out", default="docs/desktop_compare", help="Output directory")
    args = parser.parse_args()

    out_dir = Path(args.out).resolve()
    ini_path = Path(args.ini).resolve() if args.ini else None
    items = capture_web_compare(Path(args.db).resolve(), args.password, ini_path, out_dir)
    index_path = write_comparison_html(out_dir, items)
    print(f"Captured {len(items)} Web UI screenshots -> {out_dir / 'web'}")
    print(f"Comparison gallery -> {index_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
