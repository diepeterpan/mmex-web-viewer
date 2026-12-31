#!/usr/bin/env python3
"""Sync official MMEX CSS, JS libraries, logos, and icons from moneymanagerex/moneymanagerex."""

import argparse
import json
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

REPO = "moneymanagerex/moneymanagerex"


def _http_get_bytes(url: str) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "mmex-web-viewer-asset-sync/1.0",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def _http_get_json(url: str) -> Any:
    return json.loads(_http_get_bytes(url).decode("utf-8", errors="replace"))


def _get_submodule_sha(tag: str, path: str) -> str:
    data = _http_get_json(f"https://api.github.com/repos/{REPO}/contents/{path}?ref={tag}")
    return data["sha"]


def sync_assets(output_dir: Path, tag: Optional[str] = None) -> Dict[str, Any]:
    if tag:
        resolved_tag = tag
    else:
        rel = _http_get_json(f"https://api.github.com/repos/{REPO}/releases/latest")
        resolved_tag = rel["tag_name"]

    print(f"Syncing official MMEX assets from {REPO}@{resolved_tag}...")
    themes_sha = _get_submodule_sha(resolved_tag, "themes")
    apex_sha = _get_submodule_sha(resolved_tag, "3rd/apexcharts.js")
    chartnew_sha = _get_submodule_sha(resolved_tag, "3rd/ChartNew.js")

    downloads = {
        "master.css": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/master.css",
        "icons/NAV_HOME.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/NAV_HOME.svg",
        "icons/ALLTRANSACTIONS.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/ALLTRANSACTIONS.svg",
        "icons/BUDGET.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/BUDGET.svg",
        "icons/PIE_CHART.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/PIE_CHART.svg",
        "icons/NAV_HELP.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/NAV_HELP.svg",
        "icons/FAVOURITE.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/FAVOURITE.svg",
        "icons/NAV_FILTER.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/NAV_FILTER.svg",
        "icons/NAV_GRM.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/NAV_GRM.svg",
        "icons/SAVINGS_NORMAL.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/SAVINGS_NORMAL.svg",
        "icons/CC_NORMAL.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/CC_NORMAL.svg",
        "icons/CASH_NORMAL.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/CASH_NORMAL.svg",
        "icons/LOAN_ACC_NORMAL.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/LOAN_ACC_NORMAL.svg",
        "icons/TERM_NORMAL.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/TERM_NORMAL.svg",
        "icons/STOCKS_NORMAL.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/STOCKS_NORMAL.svg",
        "icons/ASSET_NORMAL.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/ASSET_NORMAL.svg",
        "icons/TRASH.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/TRASH.svg",
        "icons/ACC_MONEY.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/accounticons/ACC_MONEY.svg",
        "icons/ACC_EURO.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/accounticons/ACC_EURO.svg",
        "icons/ACC_FLAG.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/accounticons/ACC_FLAG.svg",
        "icons/ACC_COINS.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/accounticons/ACC_COINS.svg",
        "icons/ACC_ABOUT.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/accounticons/ACC_ABOUT.svg",
        "icons/ACC_CLOCK.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/accounticons/ACC_CLOCK.svg",
        "icons/ACC_CAT.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/accounticons/ACC_CAT.svg",
        "icons/ACC_DOG.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/accounticons/ACC_DOG.svg",
        "icons/ACC_TREES.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/accounticons/ACC_TREES.svg",
        "icons/ACC_HOURGLASS.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/accounticons/ACC_HOURGLASS.svg",
        "icons/ACC_WORK.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/accounticons/ACC_WORK.svg",
        "icons/ACC_PAYPAL.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/accounticons/ACC_PAYPAL.svg",
        "icons/ACC_WALLET.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/accounticons/ACC_WALLET.svg",
        "icons/ACC_RUBIK.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/accounticons/ACC_RUBIK.svg",
        "icons/PROPERTY.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/assets/PROPERTY.svg",
        "icons/CAR.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/assets/CAR.svg",
        "icons/HOUSEHOLD_OBJ.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/assets/HOUSEHOLD_OBJ.svg",
        "icons/ART.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/assets/ART.svg",
        "icons/JEWELLERY.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/assets/JEWELLERY.svg",
        "icons/RECURRING.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/RECURRING.svg",
        "icons/ACCOUNT_CLOSED.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/navigation/ACCOUNT_CLOSED.svg",
        "icons/TRANSFILTER.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/controls/TRANSFILTER.svg",
        "icons/TRANSFILTER_ACTIVE.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/controls/TRANSFILTER_ACTIVE.svg",
        "icons/CLEAR.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/controls/CLEAR.svg",
        "icons/UNRECONCILED.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/status/UNRECONCILED.svg",
        "icons/RECONCILED.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/status/RECONCILED.svg",
        "icons/VOID_STAT.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/status/VOID_STAT.svg",
        "icons/FOLLOW_UP.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/status/FOLLOW_UP.svg",
        "icons/DUPLICATE_STAT.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/status/DUPLICATE_STAT.svg",
        "icons/RUN.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/status/RUN.svg",
        "icons/RUN_AUTO.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/status/RUN_AUTO.svg",
        "icons/PROFIT.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/status/PROFIT.svg",
        "icons/LOSS.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/status/LOSS.svg",
        "icons/OPTIONS.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/toolbar/OPTIONS.svg",
        "icons/GENERAL.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/settings/GENERAL.svg",
        "icons/VIEW.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/settings/VIEW.svg",
        "icons/HOME.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/toolbar/HOME.svg",
        "icons/NEW_TRX.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/toolbar/NEW_TRX.svg",
        "icons/ATTACHMENTS.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/settings/ATTACHMENTS.svg",
        "icons/NETWORK.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/settings/NETWORK.svg",
        "icons/POCKETBASE.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/settings/POCKETBASE.svg",
        "icons/OTHERS.svg": f"https://raw.githubusercontent.com/moneymanagerex/themes/{themes_sha}/system-themes/default/light/settings/OTHERS.svg",
        "apexcharts.min.js": f"https://raw.githubusercontent.com/apexcharts/apexcharts.js/{apex_sha}/dist/apexcharts.min.js",
        "ChartNew.js": f"https://raw.githubusercontent.com/FVANCOP/ChartNew.js/{chartnew_sha}/ChartNew.js",
        "jquery.min.js": f"https://raw.githubusercontent.com/{REPO}/{resolved_tag}/resources/jquery.min.js",
        "sorttable.js": f"https://raw.githubusercontent.com/{REPO}/{resolved_tag}/resources/sorttable.js",
        "mmex.svg": f"https://raw.githubusercontent.com/{REPO}/{resolved_tag}/resources/mmex.svg",
        "mmex.ico": f"https://raw.githubusercontent.com/{REPO}/{resolved_tag}/resources/mmex.ico",
        "mmex.png": f"https://raw.githubusercontent.com/{REPO}/{resolved_tag}/resources/mmex.png",
        "mmexlogo.png": f"https://raw.githubusercontent.com/{REPO}/{resolved_tag}/resources/mmexlogo.png",
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    for rel_path, url in downloads.items():
        dest = output_dir / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(_http_get_bytes(url))

    manifest = {
        "repo": REPO,
        "tag": resolved_tag,
        "synced_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "submodules": {
            "themes": themes_sha,
            "apexcharts.js": apex_sha,
            "ChartNew.js": chartnew_sha,
        },
        "files": sorted(downloads.keys()),
    }
    (output_dir / "assets_manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Synced {len(downloads)} official MMEX assets ({resolved_tag}) -> {output_dir}")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync official MMEX static assets from GitHub.")
    parser.add_argument("--tag", default=None, help="MMEX release tag (e.g. v1.9.5). Defaults to latest release.")
    parser.add_argument("--output", default="app/static", help="Destination static directory (default: app/static)")
    args = parser.parse_args()

    try:
        sync_assets(Path(args.output), tag=args.tag)
    except Exception as exc:
        print(f"Error syncing MMEX assets: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
