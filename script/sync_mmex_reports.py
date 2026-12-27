#!/usr/bin/env python3
"""Sync official standard reports from moneymanagerex/general-reports GitHub Releases."""

import argparse
import io
import json
import os
import re
import shutil
import sys
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional


REPO = "moneymanagerex/general-reports"
REPORT_FILES = ("sqlcontent.sql", "luacontent.lua", "template.htt", "description.txt")


def _humanize_name(raw: str) -> str:
    s = raw.replace("_", " ").replace(".", " ").strip()
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s


def _humanize_group(raw: str) -> str:
    if raw == "Income_Expenses":
        return "Income & Expenses"
    return raw.replace("_", " ")


def _http_get(url: str) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "mmex-web-reports-sync/1.0",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def sync_reports(output_dir: Path, tag: Optional[str] = None) -> Dict:
    if tag:
        meta_url = f"https://api.github.com/repos/{REPO}/releases/tags/{tag}"
    else:
        meta_url = f"https://api.github.com/repos/{REPO}/releases/latest"

    release = json.loads(_http_get(meta_url).decode("utf-8"))
    resolved_tag = release["tag_name"]
    published_at = release.get("published_at", "")
    zipball_url = release["zipball_url"]

    print(f"Downloading {REPO} release {resolved_tag}...")
    zip_bytes = _http_get(zipball_url)

    # Collect files grouped by (group, report_dir)
    grouped_files: Dict[tuple, Dict[str, bytes]] = {}
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            parts = info.filename.split("/")
            # Expected: <repo-sha>/packages/<Group>/<ReportName>/<filename>
            if len(parts) == 5 and parts[1] == "packages" and parts[4] in REPORT_FILES:
                group_name, report_dir, fname = parts[2], parts[3], parts[4]
                grouped_files.setdefault((group_name, report_dir), {})[fname] = zf.read(info)

    # Write into a fresh directory atomically
    staging_dir = output_dir.parent / f".{output_dir.name}.staging"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)

    reports_meta: List[Dict[str, str]] = []
    for (group_name, report_dir), files in sorted(grouped_files.items()):
        if "template.htt" not in files and "sqlcontent.sql" not in files:
            continue
        rel_path = f"{group_name}/{report_dir}"
        dest = staging_dir / group_name / report_dir
        dest.mkdir(parents=True, exist_ok=True)
        for fname, content in files.items():
            (dest / fname).write_bytes(content)

        desc = ""
        if "description.txt" in files:
            desc = files["description.txt"].decode("utf-8", errors="replace").strip()

        reports_meta.append(
            {
                "id": f"{group_name}__{report_dir}",
                "group": group_name,
                "group_label": _humanize_group(group_name),
                "name": _humanize_name(report_dir),
                "description": desc,
                "path": rel_path,
            }
        )

    reports_meta.sort(key=lambda r: (r["group_label"].lower(), r["name"].lower()))

    manifest = {
        "repo": REPO,
        "tag": resolved_tag,
        "published_at": published_at,
        "synced_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "report_count": len(reports_meta),
        "reports": reports_meta,
    }
    (staging_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    if output_dir.exists():
        shutil.rmtree(output_dir)
    staging_dir.rename(output_dir)

    print(f"Synced {len(reports_meta)} standard MMEX reports ({resolved_tag}) into {output_dir}")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync standard reports from moneymanagerex/general-reports.")
    parser.add_argument("--tag", default=None, help="Release tag (e.g. v2.0.3). Defaults to latest release.")
    parser.add_argument("--output", default="standard_reports", help="Destination directory (default: standard_reports)")
    args = parser.parse_args()

    try:
        sync_reports(Path(args.output), tag=args.tag)
    except Exception as exc:
        print(f"Error syncing MMEX standard reports: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
