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
from typing import Dict, List, Optional, Tuple

from playwright.sync_api import sync_playwright

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def _slug(text: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in text.lower()).strip("-")


def build_desktop_plan(db_path: Path, password: str, ini_path: Optional[Path], out_dir: Path) -> Path:
    """Write desktop_plan.tsv mirroring MMEX Desktop's exact Navigator tree order & filenames."""
    import json
    from app.account_viewer import get_bank_accounts_payload
    from app.db import open_mmb_readonly
    from app.native_reports import build_visible_native_tree
    from app.settings import load_db_settings

    os.environ["MMB_PATH"] = str(db_path)
    if ini_path and ini_path.is_file():
        os.environ["MMEX_INI_PATH"] = str(ini_path)

    manifest = json.loads((ROOT_DIR / "app" / "native_reports_manifest.json").read_text(encoding="utf-8"))
    rows: List[Tuple[str, str, str, str]] = []  # (action, filename, modal_filename, expected_label)
    with open_mmb_readonly(password) as conn:
        payload = get_bank_accounts_payload(conn)
        settings = load_db_settings(conn)
        infotable = settings["infotable"]
        native_tree = build_visible_native_tree(
            conn,
            manifest=manifest,
            hidden_reports=settings.get("hidden_reports", []),
            infotable=infotable,
        )
        cur = conn.cursor()
        cur.execute(
            "SELECT REPORTID, REPORTNAME, COALESCE(GROUPNAME, '') AS GROUPNAME FROM REPORT_V1 WHERE ACTIVE = 1 ORDER BY GROUPNAME COLLATE NOCASE, REPORTNAME COLLATE NOCASE"
        )
        custom_reports = cur.fetchall()
        tx_acct_ids = set()
        cur.execute("SELECT ACCOUNTID, TOACCOUNTID FROM CHECKINGACCOUNT_V1 WHERE IFNULL(DELETEDTIME, '') = ''")
        for tr in cur.fetchall():
            if tr["ACCOUNTID"] is not None:
                tx_acct_ids.add(int(tr["ACCOUNTID"]))
            if tr["TOACCOUNTID"] is not None and int(tr["TOACCOUNTID"]) > 0:
                tx_acct_ids.add(int(tr["TOACCOUNTID"]))
        cur.execute("SELECT COUNT(*) FROM STOCK_V1")
        has_stocks = int(cur.fetchone()[0] or 0) > 0
        cur.execute("SELECT COUNT(*) FROM ASSETS_V1")
        has_assets = int(cur.fetchone()[0] or 0) > 0

    # From Dashboard (Home): Down=All Transactions, Down=Scheduled Transactions
    rows.append(("skip", "all-transactions", "", ""))
    rows.append(("capture_modal", "01-scheduled-transactions.png", "01-scheduled-modal.png", "Scheduled Transactions"))

    # Favorites (if any non-Investment favorite open accounts exist)
    has_fav = any(
        acct.get("favorite") and acct.get("status") == "Open" and sec.get("account_type") != "Investment"
        for sec in payload.get("sections", [])
        for acct in sec.get("accounts", [])
    )
    if has_fav:
        rows.append(("skip", "favorites", "", ""))

    idx = 2
    for sec in payload.get("sections", []):
        sec_slug = _slug(sec["name"])
        sec_atype = sec.get("account_type")
        sec_accts = sec.get("accounts", [])
        if sec_atype == "Shares":
            continue
        sec_modal = ""
        if sec_atype == "Asset" and has_assets:
            sec_modal = f"{idx:02d}-asset-modal.png"
        sec_exp = sec["name"] if sec_atype != "Investment" else ""
        if sec_accts:
            rows.append(("expand_capture", f"{idx:02d}-{sec_slug}.png", sec_modal, sec_exp))
        else:
            rows.append(("capture_modal", f"{idx:02d}-{sec_slug}.png", sec_modal, sec_exp))
        idx += 1

        for acct in sec_accts:
            as_slug = _slug(acct["name"])
            children = acct.get("children") or []
            if children:
                inv_modal = f"{idx:02d}-stock-modal.png" if (sec_atype == "Investment" and has_stocks) else ""
                rows.append(("expand_capture", f"{idx:02d}-acct-{as_slug}.png", inv_modal, acct["name"]))
                idx += 1
                if inv_modal:
                    idx += 1
                    # Keep Stock Portfolios modal numbering identical to Web UI (17-acct-..., 17-stock-modal)
                    idx -= 1
                for ch in children:
                    ch_slug = _slug(ch["name"])
                    ch_aid = int(ch.get("id") or -1)
                    ch_modal = f"{idx:02d}-acct-{ch_slug}-modal.png" if ch_aid in tx_acct_ids else ""
                    ch_exp = acct["name"] if ch["name"] == "Cash Ledger" else ch["name"]
                    rows.append(("capture_modal", f"{idx:02d}-acct-{ch_slug}.png", ch_modal, ch_exp))
                    idx += 1
                rows.append(("collapse", f"col-{as_slug}", "", ""))
            else:
                aid = int(acct.get("id") or -1)
                modal_name = f"{idx:02d}-acct-{as_slug}-modal.png" if (sec_atype != "Asset" and aid in tx_acct_ids) else ""
                rows.append(("capture_modal", f"{idx:02d}-acct-{as_slug}.png", modal_name, acct["name"]))
                idx += 1
        if sec_accts:
            rows.append(("collapse", f"col-{sec_slug}", "", ""))

    # Budget Planner & Transaction Report
    rows.append(("skip", "budget-planner", "", ""))
    rows.append(("skip", "transaction-report", "", ""))

    # Reports
    rows.append(("expand_skip", "reports-root", "", ""))
    for node in native_tree:
        children = node.get("children") or []
        if children:
            if node.get("clickable"):
                rows.append(("expand_capture", f"{idx:02d}-report-{_slug(node['name'])}.png", "", ""))
                idx += 1
            else:
                rows.append(("expand_skip", f"rep-grp-{_slug(node['name'])}", "", ""))
            for ch in children:
                rows.append(("capture", f"{idx:02d}-report-{_slug(ch['name'])}.png", "", ""))
                idx += 1
            rows.append(("collapse", f"col-rep-{_slug(node['name'])}", "", ""))
        else:
            rows.append(("capture", f"{idx:02d}-report-{_slug(node['name'])}.png", "", ""))
            idx += 1
    rows.append(("collapse", "col-reports-root", "", ""))

    # General Report Manager
    rows.append(("expand_skip", "grm-root", "", ""))
    seen_groups = set()
    open_grp = None
    for r in custom_reports:
        grp = str(r["GROUPNAME"] or "").strip()
        if grp and grp != open_grp:
            if open_grp is not None:
                rows.append(("collapse", f"col-grm-{_slug(open_grp)}", "", ""))
            open_grp = grp
            if grp not in seen_groups:
                seen_groups.add(grp)
                rows.append(("expand_skip", f"grm-grp-{_slug(grp)}", "", ""))
        elif not grp and open_grp is not None:
            rows.append(("collapse", f"col-grm-{_slug(open_grp)}", "", ""))
            open_grp = None
        rows.append(("capture", f"{idx:02d}-report-{_slug(str(r['REPORTNAME']))}.png", "", ""))
        idx += 1
    if open_grp is not None:
        rows.append(("collapse", f"col-grm-{_slug(open_grp)}", "", ""))
    if custom_reports:
        rows.append(("collapse", "col-grm-root", "", ""))

    out_dir.mkdir(parents=True, exist_ok=True)
    plan_path = out_dir / "desktop_plan.tsv"
    plan_path.write_text(
        "\n".join(f"{act}\t{fname}\t{mname}\t{exp}" for act, fname, mname, exp in rows) + "\n",
        encoding="utf-8",
    )
    return plan_path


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
    out_dir.mkdir(parents=True, exist_ok=True)
    for old_png in out_dir.glob("*-web.png"):
        old_png.unlink(missing_ok=True)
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

            # Pre-compute total Web screenshots for 1/N progress feedback
            plan_file = out_dir / "desktop_plan.tsv"
            web_total = 1
            if plan_file.is_file():
                for pln in plan_file.read_text(encoding="utf-8").splitlines():
                    p = pln.split("\t")
                    if p[0] in ("capture", "capture_modal", "expand_capture"):
                        web_total += 1
                    if p[0] in ("capture_modal", "expand_capture") and len(p) > 2 and p[2]:
                        web_total += 1

            def snap(filename: str, label: str) -> None:
                stem = filename[:-4] if filename.endswith(".png") else filename
                web_name = f"{stem}-web.png"
                n = len(captured) + 1
                total_part = f"/{web_total}" if web_total >= n else ""
                print(f"[Web {n}{total_part}] {label} ({web_name})", flush=True)
                page.screenshot(path=str(out_dir / web_name))
                captured.append((label, stem))

            # 0. Dashboard landing view
            page.wait_for_timeout(600)
            snap("00-dashboard.png", "Dashboard")

            # 1. Scheduled Transactions + modal
            sched = page.locator("#sidebar .nav-item", has_text="Scheduled Transactions").first
            if sched.count():
                sched.click()
                page.wait_for_selector("#sched-tbody tr", timeout=10000)
                snap("01-scheduled-transactions.png", "Scheduled Transactions")
                page.locator("#sched-tbody tr").last.click()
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
                    if sec_name == "Assets" and page.locator("#asset-view").is_visible() and page.locator("#asset-tbody tr").count() > 0:
                        page.locator("#asset-tbody tr").last.click()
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
                    if sec_name == "Stock Portfolios":
                        sub_link = sub_sums.nth(s_i).locator(".summary-link").first
                        if sub_link.count():
                            sname = sub_link.inner_text().strip()
                            sub_link.click()
                            page.wait_for_timeout(450)
                            snap(f"{idx:02d}-acct-{_slug(sname)}.png", f"Portfolio: {sname}")
                            if page.locator("#stock-view").is_visible() and page.locator("#stock-tbody tr").count() > 0:
                                page.locator("#stock-tbody tr").last.click()
                                page.click("#stock-view-btn")
                                page.wait_for_selector("#trx-view-modal.open", timeout=5000)
                                snap(f"{idx:02d}-stock-modal.png", "Modal: Stock Investment Details")
                                page.click("#trx-view-modal button:has-text('Cancel')")
                            idx += 1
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
                # Expand nested groups and capture clickable parents + leaf items in tree order
                top_nodes = root_det.locator(":scope > .tree-children > .nav-item, :scope > .tree-children > details.tree-group")
                for t_i in range(top_nodes.count()):
                    tnode = top_nodes.nth(t_i)
                    tag = tnode.evaluate("el => el.tagName.toLowerCase()")
                    if tag == "details":
                        tsum = tnode.locator(":scope > summary")
                        tsum.click(position={"x": 10, "y": 12})
                        page.wait_for_timeout(150)
                        slink = tsum.locator(".summary-link")
                        if slink.count() > 0:
                            rname = slink.inner_text().strip()
                            slink.click()
                            page.wait_for_timeout(900)
                            try:
                                rf = page.frame_locator("#report-frame")
                                if rf.locator("#chart0").count() > 0:
                                    rf.locator("#chart0 svg").first.wait_for(state="visible", timeout=5000)
                                    page.wait_for_timeout(250)
                            except Exception:
                                pass
                            snap(f"{idx:02d}-report-{_slug(rname)}.png", f"{root_label}: {rname}")
                            idx += 1
                        ch_items = tnode.locator(".nav-item")
                        for c_i in range(ch_items.count()):
                            cit = ch_items.nth(c_i)
                            cname = cit.inner_text().strip()
                            cit.click()
                            page.wait_for_timeout(900)
                            try:
                                rf = page.frame_locator("#report-frame")
                                if rf.locator("#chart0").count() > 0:
                                    rf.locator("#chart0 svg").first.wait_for(state="visible", timeout=5000)
                                    page.wait_for_timeout(250)
                            except Exception:
                                pass
                            snap(f"{idx:02d}-report-{_slug(cname)}.png", f"{root_label}: {cname}")
                            idx += 1
                    else:
                        rname = tnode.inner_text().strip()
                        tnode.click()
                        page.wait_for_timeout(900)
                        try:
                            rf = page.frame_locator("#report-frame")
                            if rf.locator("#chart0").count() > 0:
                                rf.locator("#chart0 svg").first.wait_for(state="visible", timeout=5000)
                                page.wait_for_timeout(250)
                        except Exception:
                            pass
                        snap(f"{idx:02d}-report-{_slug(rname)}.png", f"{root_label}: {rname}")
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
    desktop_stems = {p.name[:-12] for p in out_dir.glob("*-desktop.png")} if out_dir.is_dir() else set()
    web_map: Dict[str, str] = {
        (stem[:-8] if stem.endswith("-web.png") else (stem[:-4] if stem.endswith(".png") else stem)): label
        for label, stem in web_items
    }

    all_stems = sorted(desktop_stems | set(web_map.keys()))
    rows_html: List[str] = []
    for stem in all_stems:
        title = web_map.get(stem) or stem
        desk_file = f"{stem}-desktop.png"
        web_file = f"{stem}-web.png"
        desk_cell = (
            f'<a href="{html.escape(desk_file)}" target="_blank"><img src="{html.escape(desk_file)}" loading="lazy"></a>'
            if stem in desktop_stems
            else '<div class="missing">Not captured on Desktop</div>'
        )
        web_cell = (
            f'<a href="{html.escape(web_file)}" target="_blank"><img src="{html.escape(web_file)}" loading="lazy"></a>'
            if stem in web_map
            else '<div class="missing">Not captured on Web UI</div>'
        )
        rows_html.append(
            f'<section class="pair">'
            f'<div class="pair-head"><span>{html.escape(title)}</span><code>{html.escape(stem)}</code></div>'
            f'<div class="pair-grid"><div class="pane">{desk_cell}</div><div class="pane">{web_cell}</div></div>'
            f'</section>'
        )

    page_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>MMEX Desktop vs Web Viewer Comparison</title>
  <style>
    body {{ font-family: system-ui, sans-serif; margin: 0; background: #0f172a; color: #e2e8f0; }}
    header {{ padding: 14px 20px; background: #1e293b; border-bottom: 2px solid #2e7d32; position: sticky; top: 0; z-index: 10; }}
    h1 {{ font-size: 18px; margin: 0 0 4px; }}
    .sub {{ font-size: 13px; color: #94a3b8; }}
    .col-hdr {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; padding: 10px 16px 0; font-size: 14px; font-weight: 700; color: #86efac; }}
    .wrap {{ padding: 12px 16px 24px; }}
    .pair {{ background: #1e293b; border: 1px solid #334155; border-radius: 8px; padding: 10px; margin-bottom: 14px; }}
    .pair-head {{ display: flex; justify-content: space-between; align-items: center; font-size: 13px; font-weight: 600; margin-bottom: 8px; color: #f8fafc; }}
    .pair-head code {{ font-size: 11px; color: #94a3b8; font-weight: 400; }}
    .pair-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; align-items: start; }}
    .pane img {{ width: 100%; border-radius: 4px; display: block; border: 1px solid #334155; }}
    .missing {{ padding: 36px 12px; text-align: center; color: #64748b; background: #0f172a; border-radius: 4px; font-size: 12px; }}
  </style>
</head>
<body>
  <header>
    <h1>MMEX Desktop vs. MMEX Web Viewer — Visual Comparison</h1>
    <div class="sub">Desktop captures: {len(desktop_stems)} &bull; Web UI captures: {len(web_map)}</div>
  </header>
  <div class="col-hdr"><div>MMEX Desktop (Docker + Xvfb)</div><div>MMEX Web Viewer (Playwright)</div></div>
  <div class="wrap">
    {"".join(rows_html) or "<p>No captures found.</p>"}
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
    parser.add_argument("--plan-only", action="store_true", help="Only generate desktop_plan.tsv")
    args = parser.parse_args()

    out_dir = Path(args.out).resolve()
    ini_path = Path(args.ini).resolve() if args.ini else None
    db_path = Path(args.db).resolve()
    if args.plan_only:
        plan_path = build_desktop_plan(db_path, args.password, ini_path, out_dir)
        print(f"Desktop capture plan -> {plan_path}")
        return 0

    items = capture_web_compare(db_path, args.password, ini_path, out_dir)
    index_path = write_comparison_html(out_dir, items)
    print(f"Captured {len(items)} Web UI screenshots -> {out_dir}")
    print(f"Comparison gallery -> {index_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
