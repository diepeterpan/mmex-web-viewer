#!/usr/bin/env python3
"""Interrogate moneymanagerex/moneymanagerex source (mmFrame.cpp & _ReportBase.cpp) to align native Reports tree & params."""

import argparse
import json
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.native_reports import NATIVE_REPORT_HANDLERS

REPO = "moneymanagerex/moneymanagerex"

# Maps MMEX C++ report classes in mmFrame.cpp:DoUpdateReportNavigation to our Python handlers
CLASS_TO_HANDLER = {
    "mmReportCashFlowDaily": "cash-flow-daily",
    "mmReportCashFlowMonthly": "cash-flow-monthly",
    "mmReportCashFlowTransactions": "cash-flow-transactions",
    "mmReportCategoryOverTimePerformance": "categories-monthly",
    "mmReportCategoryExpensesCategories": "categories-summary",
    "mmReportCategoryExpensesGoes": "categories-goes",
    "mmReportCategoryExpensesComes": "categories-comes",
    "ForecastReport": "forecast",
    "InExReport": "income-vs-expenses",
    "mmReportIncomeExpensesMonthly": "income-vs-expenses-monthly",
    "UsageReport": "my-usage",
    "PayeeReport": "payees",
    "BalanceReport(BalanceReport::PERIOD_ID::MONTH)": "summary-accounts-monthly",
    "BalanceReport(BalanceReport::PERIOD_ID::YEAR)": "summary-accounts-yearly",
    "mmReportBudgetingPerformance": "budget-performance",
    "mmReportBudgetCategorySummary": "budget-category-summary",
    "mmReportChartStocks": "stocks-report",
    "StocksReport": "stocks-summary",
}

HANDLER_TO_REPORT_ID_ENUM = {
    "cash-flow-daily": "DailyCashFlow",
    "cash-flow-monthly": "MonthlyCashFlow",
    "cash-flow-transactions": "TransactionsCashFlow",
    "categories-monthly": "CategoryOverTimePerformance",
    "categories-summary": "CategoriesMonthly",
    "categories-goes": "WheretheMoneyGoes",
    "categories-comes": "WheretheMoneyComesFrom",
    "forecast": "ForecastReport",
    "income-vs-expenses": "IncomevsExpensesSummary",
    "income-vs-expenses-monthly": "IncomevsExpensesMonthly",
    "my-usage": "MyUsage",
    "payees": "Payees",
    "summary-accounts-monthly": "MonthlySummaryofAccounts",
    "summary-accounts-yearly": "YearlySummaryofAccounts",
    "budget-performance": "BudgetPerformance",
    "budget-category-summary": "BudgetCategorySummary",
    "stocks-report": "StocksReportPerformance",
    "stocks-summary": "StocksReportSummary",
}

MASK_TO_PARAM = [
    ("M_ACCOUNT", "account"),
    ("M_FORWARD_MONTHS", "forward_months"),
    ("M_MONTHS", "months_shift"),
    ("M_DATE_RANGE", "date_range"),
    ("M_BUDGET", "budget"),
    ("M_STOCK_NAMES", "stock_name"),
    ("M_GENERIC_SELECTION", "view_mode"),
    ("M_CHART", "chart"),
]


def _http_get_text(url: str) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "mmex-web-viewer-native-sync/1.0",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_reporting_range_defaults(pref_model_cpp: str) -> List[List[str]]:
    """Parse PrefModel::REPORTING_RANGE_DEFAULT from PrefModel.cpp into [[label, name], ...]."""
    m = re.search(
        r"PrefModel::REPORTING_RANGE_DEFAULT\s*=\s*\{(.*?)\n[ \t]*\};",
        pref_model_cpp,
        re.DOTALL,
    )
    if not m:
        return []
    body = m.group(1)
    pairs: List[List[str]] = []
    entry_re = re.compile(r'\{\s*"([^"]*)"\s*,\s*(?:_n\("([^"]*)"\)|"([^"]*)")\s*\}')
    for em in entry_re.finditer(body):
        label = em.group(1)
        name = em.group(2) if em.group(2) is not None else (em.group(3) or "")
        pairs.append([label, name])
    return pairs


def parse_report_id_enum(report_base_h: str) -> Dict[str, int]:
    """Parse ReportBase::REPORT_ID enum values from _ReportBase.h into {enum_name: int_id}."""
    m = re.search(r"enum\s+REPORT_ID\s*\{(.*?)\};", report_base_h, re.DOTALL)
    if not m:
        return {}
    body = m.group(1)
    result: Dict[str, int] = {}
    current = 0
    for raw_line in body.splitlines():
        line = re.sub(r"//.*", "", raw_line).strip().rstrip(",")
        if not line:
            continue
        for part in line.split(","):
            item = part.strip()
            if not item:
                continue
            if "=" in item:
                name, val_str = [x.strip() for x in item.split("=", 1)]
                try:
                    current = int(val_str)
                except ValueError:
                    continue
            else:
                name = item
            result[name] = current
            current += 1
    return result


def parse_report_base_params(report_base_cpp: str) -> Dict[str, List[str]]:
    """Parse ReportBase::setReportParameters from _ReportBase.cpp into {enum_name: [param_names]}."""
    params_by_enum: Dict[str, List[str]] = {}
    case_re = re.compile(r"case\s+(\w+)\s*:\s*m_parameters\s*=\s*([^;]+);")
    for m in case_re.finditer(report_base_cpp):
        enum_name = m.group(1)
        expr = m.group(2)
        params = [param for mask, param in MASK_TO_PARAM if mask in expr]
        params_by_enum[enum_name] = params
    return params_by_enum


def parse_mmframe_reports(
    cpp_source: str,
    report_base_cpp: Optional[str] = None,
    report_base_h: Optional[str] = None,
) -> Dict[str, Any]:
    """Parse mmFrame::DoUpdateReportNavigation (and optional _ReportBase.cpp/.h) into a structured tree."""
    m = re.search(
        r"void\s+mmFrame::DoUpdateReportNavigation\s*\([^)]*\)\s*\{(.*?)\n[ \t]*\}\s*\n\s*void\s+mmFrame::DoUpdateGRMNavigation",
        cpp_source,
        re.DOTALL,
    )
    if not m:
        raise ValueError("Could not locate mmFrame::DoUpdateReportNavigation in mmFrame.cpp")

    body = m.group(1)
    params_by_enum = parse_report_base_params(report_base_cpp) if report_base_cpp else {}
    report_ids_by_enum = parse_report_id_enum(report_base_h) if report_base_h else {}

    block_re = re.compile(
        r'(?P<cond_budget>BudgetPeriodModel::instance\(\)\.find_count\(\)\s*>\s*0)?'
        r'(?P<cond_stock>AccountModel::instance\(\)\.find_count[^)]*\)[^&]*&&\s*)?'
        r'hidden_reports\.Index\("(?P<hidden_key>[^"]+)"\)\s*==\s*wxNOT_FOUND',
        re.DOTALL,
    )
    append_re = re.compile(
        r'wxTreeItemId\s+(?P<var>\w+)\s*=\s*m_nav_tree_ctrl->AppendItem\(\s*(?P<parent>\w+)\s*,\s*_t\("(?P<label>[^"]+)"\)',
        re.DOTALL,
    )
    setdata_re = re.compile(
        r'm_nav_tree_ctrl->SetItemData\(\s*(?P<var>\w+)\s*,\s*new\s+mmTreeItemData\((?P<args>.*?)\)\s*\)\s*;',
        re.DOTALL,
    )

    matches = list(block_re.finditer(body))
    tree: List[Dict[str, Any]] = []
    unmapped_classes: List[str] = []

    def _params_for(handler_id: Optional[str]) -> List[str]:
        if not handler_id:
            return []
        enum_name = HANDLER_TO_REPORT_ID_ENUM.get(handler_id)
        if enum_name and enum_name in params_by_enum:
            return params_by_enum[enum_name]
        return ["date_range"]

    def _report_id_for(handler_id: Optional[str]) -> Optional[int]:
        if not handler_id:
            return None
        enum_name = HANDLER_TO_REPORT_ID_ENUM.get(handler_id)
        return report_ids_by_enum.get(enum_name) if enum_name else None

    for idx, bm in enumerate(matches):
        hidden_key = bm.group("hidden_key")
        start = bm.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        chunk = body[start:end]

        cond_text = body[max(0, bm.start() - 250):bm.end()]
        condition: Optional[str] = None
        if "BudgetPeriodModel" in cond_text:
            condition = "has_budgets"
        elif "getInvestmentAccountStr" in cond_text or "AccountModel" in cond_text:
            condition = "has_investments"

        var_to_node: Dict[str, Dict[str, Any]] = {}
        root_node: Optional[Dict[str, Any]] = None

        for am in append_re.finditer(chunk):
            var = am.group("var")
            parent_var = am.group("parent")
            label = am.group("label")
            node: Dict[str, Any] = {"name": label, "id": None, "clickable": False, "params": [], "children": []}
            var_to_node[var] = node
            if parent_var == "parent_item" and root_node is None:
                root_node = node
            elif parent_var in var_to_node:
                var_to_node[parent_var]["children"].append(node)

        for sm in setdata_re.finditer(chunk):
            var = sm.group("var")
            args = sm.group("args")
            if var not in var_to_node or "MENU_REPORT" in args:
                continue
            handler_id: Optional[str] = None
            for cpp_cls, hid in CLASS_TO_HANDLER.items():
                if cpp_cls in args:
                    handler_id = hid
                    break
            if handler_id is None:
                cls_match = re.search(r"new\s+([A-Za-z0-9_:]+)\s*\(", args)
                if cls_match:
                    unmapped_classes.append(cls_match.group(1))
            else:
                var_to_node[var]["id"] = handler_id
                var_to_node[var]["clickable"] = True
                var_to_node[var]["params"] = _params_for(handler_id)
                mmex_id = _report_id_for(handler_id)
                if mmex_id is not None:
                    var_to_node[var]["mmex_report_id"] = mmex_id

        if root_node is not None:
            if not root_node["id"]:
                root_node["id"] = re.sub(r"[^a-z0-9]+", "-", hidden_key.lower()).strip("-")
            if condition:
                root_node["condition"] = condition
            root_node["hidden_key"] = hidden_key
            tree.append(root_node)

    missing_handlers = []
    for node in tree:
        if node.get("clickable") and node["id"] not in NATIVE_REPORT_HANDLERS:
            missing_handlers.append(node["id"])
        for ch in node.get("children", []):
            if ch["id"] not in NATIVE_REPORT_HANDLERS:
                missing_handlers.append(ch["id"])

    return {
        "tree": tree,
        "unmapped_classes": sorted(set(unmapped_classes)),
        "missing_handlers": sorted(set(missing_handlers)),
    }


def sync_native_manifest(output_path: Path, tag: Optional[str] = None) -> Dict[str, Any]:
    if tag:
        resolved_tag = tag
    else:
        rel = json.loads(_http_get_text(f"https://api.github.com/repos/{REPO}/releases/latest"))
        resolved_tag = rel["tag_name"]

    base_raw = f"https://raw.githubusercontent.com/{REPO}/{resolved_tag}"
    print(f"Interrogating {REPO}@{resolved_tag} (mmFrame.cpp + _ReportBase.cpp/.h + PrefModel.cpp)...")
    cpp_source = _http_get_text(f"{base_raw}/src/app/mmFrame.cpp")
    report_base_cpp = _http_get_text(f"{base_raw}/src/report/_ReportBase.cpp")
    report_base_h = _http_get_text(f"{base_raw}/src/report/_ReportBase.h")
    pref_model_cpp = _http_get_text(f"{base_raw}/src/model/PrefModel.cpp")
    parsed = parse_mmframe_reports(cpp_source, report_base_cpp=report_base_cpp, report_base_h=report_base_h)
    default_date_ranges = parse_reporting_range_defaults(pref_model_cpp)

    manifest = {
        "repo": REPO,
        "tag": resolved_tag,
        "synced_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "default_date_ranges": default_date_ranges,
        "tree": parsed["tree"],
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(f"Wrote {len(parsed['tree'])} native report groups ({resolved_tag}) -> {output_path}")
    if parsed["unmapped_classes"]:
        print(f"WARNING: New/unmapped C++ report classes in {resolved_tag}: {parsed['unmapped_classes']}", file=sys.stderr)
    if parsed["missing_handlers"]:
        print(f"WARNING: Missing Python handlers in app/native_reports.py: {parsed['missing_handlers']}", file=sys.stderr)
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync native Reports tree & params from moneymanagerex/moneymanagerex.")
    parser.add_argument("--tag", default=None, help="MMEX release tag (e.g. v1.9.5). Defaults to latest stable release.")
    parser.add_argument("--output", default="app/native_reports_manifest.json", help="Output manifest JSON path")
    args = parser.parse_args()

    try:
        sync_native_manifest(Path(args.output), tag=args.tag)
    except Exception as exc:
        print(f"Error syncing MMEX native reports: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
