#!/usr/bin/env python3
"""Capture UI screenshots of MMEX Web Viewer into docs/screenshots/ using Playwright + headless Chrome."""

import argparse
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Optional

from playwright.sync_api import sync_playwright

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from script.create_sample_db import create_sample_db, create_sample_ini_db  # noqa: E402


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _find_browser_executable() -> Optional[str]:
    for candidate in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _wait_for_server(base_url: str, timeout_s: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/api/status", timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError(f"Server did not become ready at {base_url} within {timeout_s}s")


def _wait_for_veil_clear(page) -> None:
    page.wait_for_function(
        "!document.getElementById('global-veil')?.classList.contains('open') && "
        "!document.getElementById('content-veil')?.classList.contains('open')",
        timeout=15000,
    )


def _expand_sidebar_root(page, prefix_text: str) -> None:
    page.evaluate(
        """(prefix) => {
            document.querySelectorAll('details.tree-root').forEach(det => {
                const sum = det.querySelector('summary');
                if (sum && sum.textContent.includes(prefix)) det.open = true;
            });
        }""",
        prefix_text,
    )


def capture_screenshots(output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"

    with tempfile.TemporaryDirectory(prefix="mmex_screenshots_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        mmb_path = tmp_path / "demo_finances.mmb"
        ini_path = tmp_path / "mmexini.db3"
        create_sample_db(str(mmb_path), "demo1234", compat=4, force=True)
        create_sample_ini_db(str(ini_path), force=True)

        env = os.environ.copy()
        env["MMB_PATH"] = str(mmb_path)
        env["MMEX_INI_PATH"] = str(ini_path)
        env["WEBDAV_ENABLE"] = "false"

        uvicorn_bin = ROOT_DIR / ".venv" / "bin" / "uvicorn"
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
        proc = subprocess.Popen(cmd, cwd=str(ROOT_DIR), env=env)
        try:
            _wait_for_server(base_url)
            exec_path = _find_browser_executable()

            with sync_playwright() as pw:
                launch_kwargs = {"headless": True}
                if exec_path:
                    launch_kwargs["executable_path"] = exec_path
                browser = pw.chromium.launch(**launch_kwargs)

                # Desktop 1440x900 captures
                context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
                page = context.new_page()
                page.goto(base_url, wait_until="networkidle")

                # 1. Unlock screen with Database Browser expanded
                page.click("#browse-db-btn")
                page.wait_for_selector("#db-browser", state="visible")
                page.screenshot(path=str(output_dir / "01-unlock-browser.png"))

                # Login & wait for Dashboard landing page
                page.fill("#db-password", "demo1234")
                page.click("#unlock-form button[type='submit']")
                page.wait_for_selector("#app-view", state="visible")
                _wait_for_veil_clear(page)
                frame = page.frame_locator("#report-frame")
                frame.locator(".apexcharts-canvas").first.wait_for(state="visible", timeout=15000)
                page.wait_for_timeout(300)
                page.screenshot(path=str(output_dir / "09-dashboard.png"))

                # 2. Bank Account Register (Main Checking)
                _expand_sidebar_root(page, "Bank Accounts")
                _expand_sidebar_root(page, "Credit Card Accounts")
                _expand_sidebar_root(page, "Reports")
                page.locator("#sidebar button.nav-item", has_text="Main Checking").click()
                page.wait_for_selector("#account-view", state="visible")
                _wait_for_veil_clear(page)
                page.wait_for_selector("#acct-tbody tr")
                page.screenshot(path=str(output_dir / "02-bank-transactions.png"))

                # 3. Transaction Details Modal (open on Split groceries & utilities row)
                split_row = page.locator("#acct-tbody tr", has_text="Split groceries & utilities").first
                if split_row.count() > 0:
                    split_row.dblclick()
                else:
                    page.locator("#acct-tbody tr").last.dblclick()
                page.wait_for_selector("#trx-view-modal.open", state="visible")
                page.wait_for_timeout(150)
                page.screenshot(path=str(output_dir / "04-transaction-details-modal.png"))
                page.click("#trx-view-modal button:has-text('Cancel')")
                page.wait_for_selector("#trx-view-modal.open", state="hidden")

                # 4. Credit Card Register with Available Credit & Usage Bar
                page.locator("#sidebar button.nav-item", has_text="Everyday Rewards & Cashback").click()
                _wait_for_veil_clear(page)
                page.wait_for_selector(".acct-credit-meter", state="visible")
                page.screenshot(path=str(output_dir / "03-credit-card-usage.png"))

                # 5. Scheduled Transactions + Side-by-Side Modal
                page.locator("#sidebar button.nav-item", has_text="Scheduled Transactions").click()
                page.wait_for_selector("#sched-view", state="visible")
                _wait_for_veil_clear(page)
                page.wait_for_selector("#sched-tbody tr")
                page.locator("#sched-tbody tr", has_text="Recurring rent").first.dblclick()
                page.wait_for_selector("#trx-view-modal.open", state="visible")
                page.wait_for_timeout(150)
                page.screenshot(path=str(output_dir / "05-scheduled-transactions-modal.png"))
                page.click("#trx-view-modal button:has-text('Cancel')")
                page.wait_for_selector("#trx-view-modal.open", state="hidden")

                # 6. Native MMEX Report with ApexCharts (Income vs. Expenses -> Monthly)
                page.evaluate(
                    """() => {
                        document.querySelectorAll('details.tree-group').forEach(det => {
                            const sum = det.querySelector('summary');
                            if (sum && sum.textContent.includes('Income vs. Expenses')) det.open = true;
                        });
                    }"""
                )
                page.locator("details.tree-group", has_text="Income vs. Expenses").locator("button.nav-item", has_text="Monthly").first.click()
                page.wait_for_selector("#report-frame", state="visible")
                _wait_for_veil_clear(page)
                frame = page.frame_locator("#report-frame")
                frame.locator(".apexcharts-canvas").first.wait_for(state="visible", timeout=15000)
                page.wait_for_timeout(350)
                page.screenshot(path=str(output_dir / "06-native-report-chart.png"))
                context.close()

                # 7 & 11. Custom GRM Reports (device_scale_factor=1 avoids Chromium headless
                # OOPIF clipping on sandbox="allow-scripts" iframes; 1540x900 shows 2-column chart wrap)
                grm_ctx = browser.new_context(viewport={"width": 1540, "height": 900}, device_scale_factor=1)
                grm_page = grm_ctx.new_page()
                grm_page.goto(base_url, wait_until="networkidle")
                grm_page.fill("#db-password", "demo1234")
                grm_page.click("#unlock-form button[type='submit']")
                grm_page.wait_for_selector("#app-view", state="visible")
                _wait_for_veil_clear(grm_page)
                _expand_sidebar_root(grm_page, "General Report Manager")
                grm_page.evaluate(
                    """() => {
                        document.querySelectorAll('details.tree-root').forEach(det => {
                            const sum = det.querySelector('summary');
                            if (sum && sum.textContent.includes('General Report Manager')) {
                                det.querySelectorAll('details.tree-group').forEach(g => { g.open = true; });
                            }
                        });
                    }"""
                )
                grm_frame = grm_page.frame_locator("#report-frame")
                grm_page.locator("#sidebar button.nav-item", has_text="Detailed Ledger & Section Subtotals").click()
                _wait_for_veil_clear(grm_page)
                grm_frame.get_by_text("Detailed Ledger & Section Subtotals").first.wait_for(state="visible", timeout=15000)
                grm_frame.locator("table").first.wait_for(state="visible", timeout=15000)
                grm_page.wait_for_timeout(350)
                grm_page.screenshot(path=str(output_dir / "07-custom-grm-report.png"))

                # 11. Exported Custom GRM Report with Google Charts (Fixed vs Variable Trends)
                grm_page.locator("#sidebar button.nav-item", has_text="Fixed vs Variable Trends").click()
                _wait_for_veil_clear(grm_page)
                grm_frame.locator("#chart5 svg").first.wait_for(state="visible", timeout=15000)
                grm_page.wait_for_timeout(400)
                grm_page.screenshot(path=str(output_dir / "11-custom-grm-charts.png"))
                grm_ctx.close()

                # 8. iPad Portrait Responsive View (820x1180)
                ipad_ctx = browser.new_context(viewport={"width": 820, "height": 1180}, device_scale_factor=2)
                ipad_page = ipad_ctx.new_page()
                ipad_page.goto(base_url, wait_until="networkidle")
                ipad_page.fill("#db-password", "demo1234")
                ipad_page.click("#unlock-form button[type='submit']")
                ipad_page.wait_for_selector("#app-view", state="visible")
                _wait_for_veil_clear(ipad_page)
                _expand_sidebar_root(ipad_page, "Bank Accounts")
                ipad_page.locator("#sidebar button.nav-item", has_text="Main Checking").click()
                _wait_for_veil_clear(ipad_page)
                ipad_page.wait_for_selector("#acct-tbody tr")
                # Collapse sidebar on iPad so full register is showcased
                ipad_page.click("#menu-btn")
                ipad_page.wait_for_timeout(200)
                ipad_page.screenshot(path=str(output_dir / "08-ipad-responsive.png"))
                ipad_ctx.close()

                # 10. Multi-User OIDC Admin View (1440x900)
                oidc_port = _find_free_port()
                oidc_url = f"http://127.0.0.1:{oidc_port}"
                oidc_data = tmp_path / "oidc_data"
                oidc_data.mkdir(parents=True, exist_ok=True)
                oidc_env = os.environ.copy()
                oidc_env["MMB_PATH"] = str(oidc_data / "database.mmb")
                oidc_env["DATA_DIR"] = str(oidc_data)
                oidc_env["OIDC_ENABLED"] = "true"
                oidc_env["OIDC_ISSUER_URL"] = "https://auth.example.com"
                oidc_env["OIDC_CLIENT_ID"] = "mmex-web-viewer"
                oidc_env["OIDC_REDIRECT_URI"] = f"{oidc_url}/api/auth/oidc/callback"
                oidc_env["WEBDAV_ENABLE"] = "true"
                oidc_env["ADMIN_USERNAME"] = "admin"
                oidc_env["ADMIN_PASSWORD"] = "adminpass123"
                oidc_cmd = [
                    str(uvicorn_bin if uvicorn_bin.is_file() else sys.executable),
                    *([] if uvicorn_bin.is_file() else ["-m", "uvicorn"]),
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(oidc_port),
                    "--log-level",
                    "warning",
                ]
                oidc_proc = subprocess.Popen(oidc_cmd, cwd=str(ROOT_DIR), env=oidc_env)
                try:
                    _wait_for_server(oidc_url)
                    admin_ctx = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
                    admin_page = admin_ctx.new_page()
                    admin_page.goto(oidc_url, wait_until="networkidle")
                    admin_page.wait_for_selector("#sso-login-view", state="visible")
                    admin_page.locator("#sso-login-view summary").click()
                    admin_page.fill("#admin-login-user", "admin")
                    admin_page.fill("#admin-login-pass", "adminpass123")
                    admin_page.click("#sso-login-view button:has-text('Sign In as Admin')")
                    admin_page.wait_for_selector("#admin-view", state="visible")
                    admin_page.fill("#new-oidc-username", "alice")
                    admin_page.click("#admin-view button:has-text('Add OIDC User')")
                    admin_page.wait_for_selector("#admin-view table tbody tr", state="visible")
                    admin_page.wait_for_timeout(150)
                    admin_page.screenshot(path=str(output_dir / "10-multiuser-admin.png"))
                    admin_ctx.close()
                finally:
                    oidc_proc.terminate()
                    try:
                        oidc_proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        oidc_proc.kill()

                browser.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    print(f"Captured 11 screenshots -> {output_dir}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Capture MMEX Web Viewer UI screenshots.")
    parser.add_argument(
        "--output",
        default=str(ROOT_DIR / "docs" / "screenshots"),
        help="Destination directory for PNG screenshots (default: docs/screenshots)",
    )
    args = parser.parse_args()
    capture_screenshots(Path(args.output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
