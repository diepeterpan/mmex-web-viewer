"""MMEX Desktop Options / Preferences (PrefManager + 8 src/pref/* panels) reader & writer."""

import json
import re
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.db import (
    get_active_mmb_path,
    is_settings_writable,
    open_mmb_readwrite,
    open_mmex_ini_readwrite,
    open_mmex_ini_readonly,
)
from app.settings import _safe_int, _table_exists, load_db_settings

# Exact MMEX v1.9.5 g_date_formats_map() masks (src/util/_util.cpp:1703-1739)
MMEX_DATE_FORMATS: List[Tuple[str, str]] = [
    ("%d %Mon %Y", "DD Mon YYYY"),
    ("%d %Mon %y", "DD Mon YY"),
    ("%d-%Mon-%Y", "DD-Mon-YYYY"),
    ("%d-%Mon-%y", "DD-Mon-YY"),
    ("%d %Mon'%y", "DD Mon'YY"),
    ("%d %m %y", "DD MM YY"),
    ("%d %m %Y", "DD MM YYYY"),
    ("%d,%m,%y", "DD,MM,YY"),
    ("%d.%m.%y", "DD.MM.YY"),
    ("%d.%m.%Y", "DD.MM.YYYY"),
    ("%d.%m'%Y", "DD.MM'YYYY"),
    ("%d,%m,%Y", "DD,MM,YYYY"),
    ("%d/%m %Y", "DD/MM YYYY"),
    ("%d/%m/%y", "DD/MM/YY"),
    ("%d/%m/%Y", "DD/MM/YYYY"),
    ("%d/%m'%y", "DD/MM'YY"),
    ("%d/%m'%Y", "DD/MM'YYYY"),
    ("%d-%m-%y", "DD-MM-YY"),
    ("%d-%m-%Y", "DD-MM-YYYY"),
    ("%w %d %Mon'%y", "Day DD Mon'YY"),
    ("%m.%d.%y", "MM.DD.YY"),
    ("%m.%d.%Y", "MM.DD.YYYY"),
    ("%m/%d/%y", "MM/DD/YY"),
    ("%m/%d/%Y", "MM/DD/YYYY"),
    ("%m/%d'%y", "MM/DD'YY"),
    ("%m/%d'%Y", "MM/DD'YYYY"),
    ("%m-%d-%y", "MM-DD-YY"),
    ("%m-%d-%Y", "MM-DD-YYYY"),
    ("%y/%m/%d", "YY/MM/DD"),
    ("%Y/%m/%d", "YYYY/MM/DD"),
    ("%Y-%m-%d", "YYYY-MM-DD"),
    ("%Y.%m.%d", "YYYY.MM.DD"),
]

# Maps POSIX %b / %a masks back to native MMEX %Mon / %w tokens for Desktop compatibility
_STRFTIME_TO_MMEX_MASK = {
    "%d %b %Y": "%d %Mon %Y",
    "%d %b %y": "%d %Mon %y",
    "%d-%b-%Y": "%d-%Mon-%Y",
    "%d-%b-%y": "%d-%Mon-%y",
    "%d %b'%y": "%d %Mon'%y",
    "%a %d %b'%y": "%w %d %Mon'%y",
}

_HOMEPAGE_RANGE_LABELS: List[str] = [
    "Current Month",
    "Current Month to Date",
    "Previous Month",
    "1 Month Ago to Date",
    "3 Months Ago to Date",
    "Latest 3 Months",
    "Latest 12 Months",
    "Current Year",
    "Current Year to Date",
    "Previous Year",
    "Year Before Last",
    "Current Financial Year",
    "Current Financial Year to Date",
    "Previous Financial Year",
    "Over Time",
    "1 Year Ago to Date",
    "Last N Days",
]

_DEFAULT_USER_COLORS_HEX = [
    "#ff7675",
    "#fdcb6e",
    "#55efc4",
    "#74b9ff",
    "#a29bfe",
    "#fd79a8",
    "#b2bec3",
]

# Default MMEX mmNavigatorList entries (mmNavigatorList.h + mmNavigatorList.cpp)
_DEFAULT_NAVIGATOR_ITEMS: List[Dict[str, Any]] = [
    {"id": 8, "name": "Dashboard", "active": True, "seq_no": 0},
    {"id": 9, "name": "All Transactions", "active": True, "seq_no": 1},
    {"id": 10, "name": "Scheduled Transactions", "active": True, "seq_no": 2},
    {"id": 11, "name": "Favorites", "active": True, "seq_no": 3},
    {"id": 1, "name": "Bank Accounts", "active": True, "seq_no": 4},
    {"id": 2, "name": "Credit Card Accounts", "active": True, "seq_no": 5},
    {"id": 0, "name": "Cash Accounts", "active": True, "seq_no": 6},
    {"id": 3, "name": "Loan Accounts", "active": True, "seq_no": 7},
    {"id": 4, "name": "Term Accounts", "active": True, "seq_no": 8},
    {"id": 5, "name": "Stock Portfolios", "active": True, "seq_no": 9},
    {"id": 7, "name": "Share Accounts", "active": True, "seq_no": 10},
    {"id": 6, "name": "Assets", "active": True, "seq_no": 11},
    {"id": 12, "name": "Budget Planner", "active": True, "seq_no": 12},
    {"id": 13, "name": "Transaction Report", "active": True, "seq_no": 13},
    {"id": 14, "name": "Reports", "active": True, "seq_no": 14},
    {"id": 15, "name": "General Report Manager", "active": True, "seq_no": 15},
    {"id": 16, "name": "Deleted Transactions", "active": True, "seq_no": 16},
    {"id": 17, "name": "Help", "active": True, "seq_no": 17},
]


def _color_to_hex(raw: str, fallback: str) -> str:
    s = (raw or "").strip()
    m = re.fullmatch(r"(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})", s)
    if m:
        r, g, b = (max(0, min(255, int(m.group(i)))) for i in (1, 2, 3))
        return f"#{r:02x}{g:02x}{b:02x}"
    m_rgb = re.fullmatch(r"rgb\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)", s, re.IGNORECASE)
    if m_rgb:
        r, g, b = (max(0, min(255, int(m_rgb.group(i)))) for i in (1, 2, 3))
        return f"#{r:02x}{g:02x}{b:02x}"
    if re.fullmatch(r"#[0-9a-fA-F]{6}", s):
        return s.lower()
    return fallback


def _hex_to_rgb_csv(hex_color: str, fallback_hex: str) -> str:
    s = (hex_color or "").strip()
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", s):
        s = fallback_hex
    return f"{int(s[1:3], 16)},{int(s[3:5], 16)},{int(s[5:7], 16)}"


def _bool_to_mmex(val: Any) -> str:
    return "TRUE" if bool(val) else "FALSE"


def _read_setting_map(conn) -> Dict[str, str]:
    """Merge SETTING_V1 from active mmexini.db3 (preferred) and fallback DB SETTING_V1."""
    merged: Dict[str, str] = {}
    cur = conn.cursor()
    if _table_exists(cur, "SETTING_V1"):
        cur.execute("SELECT SETTINGNAME, SETTINGVALUE FROM SETTING_V1")
        for r in cur.fetchall():
            name = str(r["SETTINGNAME"] or "").strip()
            if name:
                merged[name.upper()] = "" if r["SETTINGVALUE"] is None else str(r["SETTINGVALUE"])

    with open_mmex_ini_readonly() as ini_conn:
        if ini_conn is not None:
            icur = ini_conn.cursor()
            if _table_exists(icur, "SETTING_V1"):
                icur.execute("SELECT SETTINGNAME, SETTINGVALUE FROM SETTING_V1")
                for r in icur.fetchall():
                    name = str(r["SETTINGNAME"] or "").strip()
                    if name:
                        merged[name.upper()] = "" if r["SETTINGVALUE"] is None else str(r["SETTINGVALUE"])
    return merged


def _setting_bool(smap: Dict[str, str], key: str, default: bool) -> bool:
    raw = smap.get(key.upper())
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes")


def _setting_int(smap: Dict[str, str], key: str, default: int, min_v: int, max_v: int) -> int:
    return _safe_int(smap.get(key.upper()), default, min_v, max_v)


def _upsert_infotable(conn, key: str, value: str) -> None:
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS INFOTABLE_V1 (
            INFOID integer not null primary key,
            INFONAME TEXT COLLATE NOCASE NOT NULL UNIQUE,
            INFOVALUE TEXT NOT NULL
        );
        """
    )
    cur.execute("SELECT INFOID FROM INFOTABLE_V1 WHERE INFONAME = ? LIMIT 1", (key,))
    row = cur.fetchone()
    if row is not None:
        cur.execute("UPDATE INFOTABLE_V1 SET INFOVALUE = ? WHERE INFOID = ?", (value, row["INFOID"]))
    else:
        cur.execute("INSERT INTO INFOTABLE_V1 (INFONAME, INFOVALUE) VALUES (?, ?)", (key, value))


def _delete_infotable(conn, key: str) -> None:
    cur = conn.cursor()
    if _table_exists(cur, "INFOTABLE_V1"):
        cur.execute("DELETE FROM INFOTABLE_V1 WHERE INFONAME = ?", (key,))


def _upsert_setting(conn, key: str, value: str) -> None:
    cur = conn.cursor()
    cur.execute("SELECT SETTINGID FROM SETTING_V1 WHERE SETTINGNAME = ? LIMIT 1", (key,))
    row = cur.fetchone()
    if row is not None:
        cur.execute("UPDATE SETTING_V1 SET SETTINGVALUE = ? WHERE SETTINGID = ?", (value, row["SETTINGID"]))
    else:
        cur.execute("INSERT INTO SETTING_V1 (SETTINGNAME, SETTINGVALUE) VALUES (?, ?)", (key, value))


def load_navigator_items(infotable: Dict[str, str]) -> List[Dict[str, Any]]:
    info_upper = {k.upper(): v for k, v in (infotable or {}).items()}
    raw = info_upper.get("NAVIGATOR_SETTINGS", "")
    overrides: Dict[int, Dict[str, Any]] = {}
    if raw:
        try:
            doc = json.loads(raw)
            items = doc.get("data") if isinstance(doc, dict) else None
            if isinstance(items, list):
                for entry in items:
                    if isinstance(entry, dict) and isinstance(entry.get("id"), int):
                        overrides[entry["id"]] = entry
        except (json.JSONDecodeError, TypeError):
            pass

    resolved: List[Dict[str, Any]] = []
    for idx, base in enumerate(_DEFAULT_NAVIGATOR_ITEMS):
        item = dict(base)
        item["default_idx"] = idx
        ov = overrides.get(base["id"])
        if ov:
            ov_name = str(ov.get("name") or "").strip()
            if ov_name:
                item["name"] = ov_name
            if isinstance(ov.get("active"), bool):
                item["active"] = ov["active"]
            if isinstance(ov.get("seq_no"), int):
                item["seq_no"] = ov["seq_no"]
        resolved.append(item)
    resolved.sort(key=lambda x: (x["seq_no"], x["default_idx"]))
    return [{"id": x["id"], "name": x["name"], "active": x["active"], "seq_no": i} for i, x in enumerate(resolved)]


def load_preferences_payload(
    conn,
    mmb_path: Optional[str] = None,
    storage_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Return full 8-tab MMEX Options payload + metadata + writability."""
    settings = load_db_settings(conn)
    infotable = settings.get("infotable") or {}
    info_upper = {k.upper(): v for k, v in infotable.items()}
    smap = _read_setting_map(conn)

    cur = conn.cursor()
    currencies: List[Dict[str, Any]] = []
    if _table_exists(cur, "CURRENCYFORMATS_V1"):
        cur.execute("SELECT CURRENCYID, CURRENCYNAME, CURRENCY_SYMBOL FROM CURRENCYFORMATS_V1 ORDER BY CURRENCYNAME COLLATE NOCASE")
        currencies = [
            {
                "id": int(r["CURRENCYID"]),
                "name": str(r["CURRENCYNAME"] or ""),
                "symbol": str(r["CURRENCY_SYMBOL"] or ""),
            }
            for r in cur.fetchall()
        ]

    writable, ro_reason = is_settings_writable(mmb_path=mmb_path, storage_dir=storage_dir)
    raw_df = info_upper.get("DATEFORMAT") or "%Y-%m-%d"
    norm_df = _STRFTIME_TO_MMEX_MASK.get(raw_df, raw_df)
    if norm_df not in {m for m, _ in MMEX_DATE_FORMATS}:
        MMEX_DATE_FORMATS_OUT = [(norm_df, norm_df)] + MMEX_DATE_FORMATS
    else:
        MMEX_DATE_FORMATS_OUT = MMEX_DATE_FORMATS

    db_stem = Path(mmb_path or get_active_mmb_path()).stem or "database"
    view_accts_raw = (smap.get("VIEW_ACCOUNTS") or "ALL").strip()
    view_accts_norm = "ALL" if view_accts_raw.upper() == "ALL" else ("Favorites" if view_accts_raw.lower() == "favorites" else "Open")

    colors_hex = [
        _color_to_hex(info_upper.get(f"USER_COLOR{i}", ""), _DEFAULT_USER_COLORS_HEX[i - 1])
        for i in range(1, 8)
    ]

    # Icon size selection (16, 24, 32, 48)
    def _norm_icon_sz(key: str, default: int) -> int:
        v = _setting_int(smap, key, default, 16, 48)
        return v if v in (16, 24, 32, 48) else default

    use_cash_ledger = (
        _setting_bool(smap, "NAVIGATOR_SHOW_CASHLEDGER", True)
        if "NAVIGATOR_SHOW_CASHLEDGER" in smap
        else _setting_bool(smap, "SHOW_NAVIGATOR_CASH_LEDGER", True)
    )

    return {
        "editable": writable,
        "read_only_reason": ro_reason,
        "ini_exists": bool(settings.get("ini_loaded")),
        "db_stem": db_stem,
        "options": {
            "currencies": currencies,
            "date_formats": [{"mask": m, "label": lbl} for m, lbl in MMEX_DATE_FORMATS_OUT],
            "homepage_ranges": [{"id": i, "label": lbl} for i, lbl in enumerate(_HOMEPAGE_RANGE_LABELS)],
            "default_user_colors": list(_DEFAULT_USER_COLORS_HEX),
        },
        "navigator": load_navigator_items(infotable),
        "values": {
            "general": {
                "username": info_upper.get("USERNAME", ""),
                "language": _setting_int(smap, "LANGUAGE", -1, -1, 10000),
                "date_format": norm_df,
                "base_currency_id": int(settings.get("base_currency_id") or -1),
                "locale": info_upper.get("LOCALE", ""),
                "use_currency_history": info_upper.get("USECURRENCYHISTORY", "TRUE").strip().upper() in ("1", "TRUE", "YES"),
                "financial_year_start_day": _safe_int(info_upper.get("FINANCIAL_YEAR_START_DAY"), 1, 1, 31),
                "financial_year_start_month": _safe_int(info_upper.get("FINANCIAL_YEAR_START_MONTH"), 7, 1, 12),
            },
            "view": {
                "view_accounts": view_accts_norm,
                "categ_delimiter": info_upper.get("CATEG_DELIMITER", ":"),
                "show_navigator_cash_ledger": use_cash_ledger,
                "do_panel_resize": _setting_bool(smap, "RESIZE_TRANSACTION_PANEL", False),
                "do_not_color_future": _setting_bool(smap, "DO_NOT_COLOR_FUTURE_TRANSACTIONS", True),
                "do_special_color_reconciled": _setting_bool(smap, "SPECIAL_COLOR_RECONCILED_TRANSACTIONS", True),
                "show_tooltips": _setting_bool(smap, "IGNORE_SHOW_TOOLTIPS", True),
                "show_moneytips": _setting_bool(smap, "IGNORE_SHOW_MONEYTIPS", True),
                "theme_mode": _setting_int(smap, "THEMEMODE", 0, 0, 2),
                "html_scale": _setting_int(smap, "HTMLSCALE", 100, 25, 300),
                "font_size": _setting_int(smap, "UI_FONT_SIZE", 0, 0, 3),
                "toolbar_icon_size": _norm_icon_sz("TOOLBARICONSIZE", 32),
                "navigation_icon_size": _norm_icon_sz("NAVIGATIONICONSIZE", 24),
                "others_icon_size": _norm_icon_sz("ICONSIZE", 16),
            },
            "dashboard": {
                "homepage_incexp_range": _safe_int(info_upper.get("HOMEPAGE_INCEXP_RANGE"), 0, 0, 16),
                "homepage_incexp_days": _safe_int(info_upper.get("HOMEPAGE_INCEXP_DAYS"), 14, 1, 100000),
                "ignore_future_transactions_homepage": _setting_bool(smap, "IGNORE_FUTURE_TRANSACTIONS_HOMEPAGE", True),
                "show_reconciled_in_home_page": _setting_bool(smap, "SHOW_RECONCILED_IN_HOME_PAGE", True),
            },
            "transactions": {
                "trans_date_default": _setting_int(smap, "TRANSACTION_DATE_DEFAULT", 0, 0, 1),
                "trans_payee_none": _setting_int(smap, "TRANSACTION_PAYEE_NONE", 0, 0, 2),
                "trans_category_none": _setting_int(smap, "TRANSACTION_CATEGORY_NONE", 1, 0, 3),
                "trans_category_transfer_none": _setting_int(smap, "TRANSACTION_CATEGORY_TRANSFER_NONE", 0, 0, 1),
                "trx_status": _setting_int(smap, "TRANSACTION_STATUS_RECONCILED", 0, 0, 4),
                "use_org_date_copy_paste": _setting_bool(smap, "USEORIGDATEONCOPYPASTE", False),
                "use_org_date_duplicate": _setting_bool(smap, "USEORIGDATEONDUPLICATE", False),
                "use_org_state_duplicate_paste": _setting_bool(smap, "USEORIGSTATEONDUPLICATEPASTE", True),
                "use_sound": _setting_int(smap, "USETRANSSOUND", 0, 0, 2),
                "budget_financial_years": _setting_bool(smap, "BUDGET_FINANCIAL_YEARS", False),
                "budget_include_transfers": _setting_bool(smap, "BUDGET_INCLUDE_TRANSFERS", False),
                "budget_summary_without_categories": _setting_bool(smap, "BUDGET_SUMMARY_WITHOUT_CATEGORIES", True),
                "budget_override": _setting_bool(smap, "BUDGET_OVERRIDE", False),
                "budget_deduct_monthly": _setting_bool(smap, "BUDGET_DEDUCT_MONTH_FROM_YEAR", False),
                "budget_days_offset": _safe_int(info_upper.get("BUDGET_DAYS_OFFSET"), 0, -30, 30),
                "reporting_first_day": _safe_int(info_upper.get("REPORTING_FIRSTDAY"), 1, 1, 28),
                "reporting_first_weekday": 0 if str(info_upper.get("REPORTING_FIRST_WEEKDAY") or "").strip().lower().startswith("sun") else 1,
                "ignore_future_transactions": _setting_bool(smap, "IGNORE_FUTURE_TRANSACTIONS", False),
                "use_trans_date_time": _setting_bool(smap, "TRANSACTION_USE_DATE_TIME", False),
                "treat_date_as_sn": _setting_bool(smap, "TRANSACTION_TREAT_DATE_AS_SN", True),
                "user_colors": colors_hex,
            },
            "attachments": {
                "folder_win": info_upper.get("ATTACHMENTSFOLDER:WIN", ""),
                "folder_mac": info_upper.get("ATTACHMENTSFOLDER:MAC", ""),
                "folder_uni": info_upper.get("ATTACHMENTSFOLDER:UNI", ""),
                "attachments_subfolder": info_upper.get("ATTACHMENTSSUBFOLDER", "TRUE").strip().upper() in ("1", "TRUE", "YES"),
                "attachments_delete": info_upper.get("ATTACHMENTSDELETE", "FALSE").strip().upper() in ("1", "TRUE", "YES"),
                "attachments_trash": info_upper.get("ATTACHMENTSTRASH", "FALSE").strip().upper() in ("1", "TRUE", "YES"),
                "attachments_duplicate": info_upper.get("ATTACHMENTSDUPLICATE", "FALSE").strip().upper() in ("1", "TRUE", "YES"),
            },
            "network": {
                "webapp_url": info_upper.get("WEBAPPURL", ""),
                "webapp_guid": info_upper.get("WEBAPPGUID", ""),
                "proxy_ip": smap.get("PROXYIP", ""),
                "proxy_port": _setting_int(smap, "PROXYPORT", 0, 0, 65535),
                "send_usage_stats": _setting_bool(smap, "SENDUSAGESTATS", True),
                "check_news": _setting_bool(smap, "CHECKNEWS", True),
                "network_timeout": _setting_int(smap, "NETWORKTIMEOUT", 10, 1, 150),
                "update_check": _setting_bool(smap, "UPDATECHECK", True),
                "update_source": _setting_int(smap, "UPDATESOURCE", 0, 0, 1),
            },
            "pocketbase": {
                "url": smap.get("POCKETBASE_URL", ""),
                "email": smap.get("POCKETBASE_EMAIL", ""),
                "signed_in": bool((smap.get("POCKETBASE_TOKEN") or "").strip()),
            },
            "other": {
                "stock_url": info_upper.get("STOCKURL", "https://finance.yahoo.com/quote/%s"),
                "share_precision": _safe_int(info_upper.get("SHARE_PRECISION"), 4, 2, 10),
                "refresh_stock_quotes_on_open": _setting_bool(smap, "REFRESH_STOCK_QUOTES_ON_OPEN", False),
                "asset_compounding": {"Day": 0, "Week": 1, "Month": 2, "Year": 3}.get(
                    info_upper.get("ASSET_COMPOUNDING", "Day").strip().title(), 0
                ),
                "backup_db": _setting_bool(smap, "BACKUPDB", False),
                "backup_db_update": _setting_bool(smap, "BACKUPDB_UPDATE", True),
                "max_backup_files": _setting_int(smap, "MAX_BACKUP_FILES", 4, 1, 999),
                "deleted_trans_retain_days": _setting_int(smap, "DELETED_TRANS_RETAIN_DAYS", 30, 0, 999),
                "csv_delimiter": info_upper.get("DELIMITER", ","),
                "use_per_account_filter": _setting_bool(smap, "USE_PER_ACCOUNT_FILTER", True),
            },
        },
    }


def _apply_general(mmb_conn, ini_conn, data: Dict[str, Any], confirm_purge: bool) -> None:
    if "username" in data:
        _upsert_infotable(mmb_conn, "USERNAME", str(data["username"] or ""))
    if "language" in data:
        _upsert_setting(ini_conn, "LANGUAGE", str(_safe_int(data["language"], -1, -1, 10000)))
    if "date_format" in data:
        df = str(data["date_format"] or "%Y-%m-%d").strip() or "%Y-%m-%d"
        df = _STRFTIME_TO_MMEX_MASK.get(df, df)
        _upsert_infotable(mmb_conn, "DATEFORMAT", df)
    if "locale" in data:
        _upsert_infotable(mmb_conn, "LOCALE", str(data["locale"] or "").strip())
    if "use_currency_history" in data:
        _upsert_infotable(mmb_conn, "USECURRENCYHISTORY", _bool_to_mmex(data["use_currency_history"]))
    if "base_currency_id" in data:
        new_cid = _safe_int(data["base_currency_id"], -1, 1, 1_000_000_000)
        if new_cid > 0:
            cur = mmb_conn.cursor()
            old_cid = -1
            if _table_exists(cur, "INFOTABLE_V1"):
                cur.execute("SELECT INFOVALUE FROM INFOTABLE_V1 WHERE INFONAME = 'BASECURRENCYID' LIMIT 1")
                r = cur.fetchone()
                if r:
                    old_cid = _safe_int(r["INFOVALUE"], -1, 1, 1_000_000_000)
            if old_cid > 0 and new_cid != old_cid:
                use_hist = bool(data.get("use_currency_history", True))
                if use_hist and not confirm_purge:
                    raise ValueError("Changing base currency requires confirmation to purge currency history.")
                if use_hist and _table_exists(cur, "CURRENCYHISTORY_V1"):
                    cur.execute("DELETE FROM CURRENCYHISTORY_V1")
            _upsert_infotable(mmb_conn, "BASECURRENCYID", str(new_cid))
    if "financial_year_start_month" in data:
        fy_m = _safe_int(data["financial_year_start_month"], 7, 1, 12)
        _upsert_infotable(mmb_conn, "FINANCIAL_YEAR_START_MONTH", str(fy_m))
        if "financial_year_start_day" in data:
            import calendar
            max_d = calendar.monthrange(2015, fy_m)[1]
            fy_d = min(max_d, _safe_int(data["financial_year_start_day"], 1, 1, 31))
            _upsert_infotable(mmb_conn, "FINANCIAL_YEAR_START_DAY", str(fy_d))
    elif "financial_year_start_day" in data:
        _upsert_infotable(mmb_conn, "FINANCIAL_YEAR_START_DAY", str(_safe_int(data["financial_year_start_day"], 1, 1, 31)))


def _apply_view(mmb_conn, ini_conn, data: Dict[str, Any]) -> None:
    if "categ_delimiter" in data:
        delim = str(data["categ_delimiter"] or ":") or ":"
        _upsert_infotable(mmb_conn, "CATEG_DELIMITER", delim)
    if "view_accounts" in data:
        va = str(data["view_accounts"] or "ALL").strip()
        if va not in ("ALL", "Open", "Favorites"):
            va = "ALL"
        _upsert_setting(ini_conn, "VIEW_ACCOUNTS", va)
    if "theme_mode" in data:
        _upsert_setting(ini_conn, "THEMEMODE", str(_safe_int(data["theme_mode"], 0, 0, 2)))
    if "html_scale" in data:
        _upsert_setting(ini_conn, "HTMLSCALE", str(_safe_int(data["html_scale"], 100, 25, 300)))
    if "font_size" in data:
        _upsert_setting(ini_conn, "UI_FONT_SIZE", str(_safe_int(data["font_size"], 0, 0, 3)))
    for field, key, default in (
        ("toolbar_icon_size", "TOOLBARICONSIZE", 32),
        ("navigation_icon_size", "NAVIGATIONICONSIZE", 24),
        ("others_icon_size", "ICONSIZE", 16),
    ):
        if field in data:
            v = _safe_int(data[field], default, 16, 48)
            _upsert_setting(ini_conn, key, str(v if v in (16, 24, 32, 48) else default))
    for field, key in (
        ("do_not_color_future", "DO_NOT_COLOR_FUTURE_TRANSACTIONS"),
        ("do_special_color_reconciled", "SPECIAL_COLOR_RECONCILED_TRANSACTIONS"),
        ("do_panel_resize", "RESIZE_TRANSACTION_PANEL"),
        ("show_tooltips", "IGNORE_SHOW_TOOLTIPS"),
        ("show_moneytips", "IGNORE_SHOW_MONEYTIPS"),
        ("show_navigator_cash_ledger", "NAVIGATOR_SHOW_CASHLEDGER"),
    ):
        if field in data:
            _upsert_setting(ini_conn, key, _bool_to_mmex(data[field]))


def _apply_dashboard(mmb_conn, ini_conn, data: Dict[str, Any]) -> None:
    if "homepage_incexp_range" in data:
        rng = _safe_int(data["homepage_incexp_range"], 0, 0, 16)
        _upsert_infotable(mmb_conn, "HOMEPAGE_INCEXP_RANGE", str(rng))
        if rng == 16 and "homepage_incexp_days" in data:
            _upsert_infotable(mmb_conn, "HOMEPAGE_INCEXP_DAYS", str(_safe_int(data["homepage_incexp_days"], 14, 1, 100000)))
    elif "homepage_incexp_days" in data:
        _upsert_infotable(mmb_conn, "HOMEPAGE_INCEXP_DAYS", str(_safe_int(data["homepage_incexp_days"], 14, 1, 100000)))
    if "ignore_future_transactions_homepage" in data:
        _upsert_setting(ini_conn, "IGNORE_FUTURE_TRANSACTIONS_HOMEPAGE", _bool_to_mmex(data["ignore_future_transactions_homepage"]))
    if "show_reconciled_in_home_page" in data:
        _upsert_setting(ini_conn, "SHOW_RECONCILED_IN_HOME_PAGE", _bool_to_mmex(data["show_reconciled_in_home_page"]))


def _apply_transactions(mmb_conn, ini_conn, data: Dict[str, Any]) -> None:
    for field, key in (
        ("use_org_date_copy_paste", "USEORIGDATEONCOPYPASTE"),
        ("use_org_date_duplicate", "USEORIGDATEONDUPLICATE"),
        ("use_org_state_duplicate_paste", "USEORIGSTATEONDUPLICATEPASTE"),
        ("budget_financial_years", "BUDGET_FINANCIAL_YEARS"),
        ("budget_include_transfers", "BUDGET_INCLUDE_TRANSFERS"),
        ("budget_summary_without_categories", "BUDGET_SUMMARY_WITHOUT_CATEGORIES"),
        ("budget_override", "BUDGET_OVERRIDE"),
        ("budget_deduct_monthly", "BUDGET_DEDUCT_MONTH_FROM_YEAR"),
        ("ignore_future_transactions", "IGNORE_FUTURE_TRANSACTIONS"),
        ("use_trans_date_time", "TRANSACTION_USE_DATE_TIME"),
        ("treat_date_as_sn", "TRANSACTION_TREAT_DATE_AS_SN"),
    ):
        if field in data:
            _upsert_setting(ini_conn, key, _bool_to_mmex(data[field]))

    for field, key, default, lo, hi in (
        ("use_sound", "USETRANSSOUND", 0, 0, 2),
        ("trans_payee_none", "TRANSACTION_PAYEE_NONE", 0, 0, 2),
        ("trans_category_none", "TRANSACTION_CATEGORY_NONE", 1, 0, 3),
        ("trans_category_transfer_none", "TRANSACTION_CATEGORY_TRANSFER_NONE", 0, 0, 1),
        ("trx_status", "TRANSACTION_STATUS_RECONCILED", 0, 0, 4),
        ("trans_date_default", "TRANSACTION_DATE_DEFAULT", 0, 0, 1),
    ):
        if field in data:
            _upsert_setting(ini_conn, key, str(_safe_int(data[field], default, lo, hi)))

    if "budget_days_offset" in data:
        _upsert_infotable(mmb_conn, "BUDGET_DAYS_OFFSET", str(_safe_int(data["budget_days_offset"], 0, -30, 30)))
    if "reporting_first_day" in data:
        _upsert_infotable(mmb_conn, "REPORTING_FIRSTDAY", str(_safe_int(data["reporting_first_day"], 1, 1, 28)))
    if "reporting_first_weekday" in data:
        wd = _safe_int(data["reporting_first_weekday"], 1, 0, 1)
        _upsert_infotable(mmb_conn, "REPORTING_FIRST_WEEKDAY", "Sun" if wd == 0 else "Mon")
    if "user_colors" in data and isinstance(data["user_colors"], list):
        for idx in range(7):
            if idx < len(data["user_colors"]):
                rgb = _hex_to_rgb_csv(str(data["user_colors"][idx]), _DEFAULT_USER_COLORS_HEX[idx])
                _upsert_infotable(mmb_conn, f"USER_COLOR{idx + 1}", rgb)


def _apply_attachments(mmb_conn, _ini_conn, data: Dict[str, Any]) -> None:
    for field, key in (
        ("folder_win", "ATTACHMENTSFOLDER:Win"),
        ("folder_mac", "ATTACHMENTSFOLDER:Mac"),
        ("folder_uni", "ATTACHMENTSFOLDER:Uni"),
    ):
        if field in data:
            _upsert_infotable(mmb_conn, key, str(data[field] or "").strip())
    for field, key in (
        ("attachments_subfolder", "ATTACHMENTSSUBFOLDER"),
        ("attachments_delete", "ATTACHMENTSDELETE"),
        ("attachments_trash", "ATTACHMENTSTRASH"),
        ("attachments_duplicate", "ATTACHMENTSDUPLICATE"),
    ):
        if field in data:
            _upsert_infotable(mmb_conn, key, _bool_to_mmex(data[field]))


def _apply_network(mmb_conn, ini_conn, data: Dict[str, Any]) -> None:
    if "proxy_ip" in data:
        _upsert_setting(ini_conn, "PROXYIP", str(data["proxy_ip"] or "").strip())
    if "proxy_port" in data:
        _upsert_setting(ini_conn, "PROXYPORT", str(_safe_int(data["proxy_port"], 0, 0, 65535)))
    if "webapp_url" in data:
        _upsert_infotable(mmb_conn, "WEBAPPURL", str(data["webapp_url"] or "").strip())
    if "webapp_guid" in data:
        _upsert_infotable(mmb_conn, "WEBAPPGUID", str(data["webapp_guid"] or "").strip())
    for field, key in (
        ("send_usage_stats", "SENDUSAGESTATS"),
        ("check_news", "CHECKNEWS"),
        ("update_check", "UPDATECHECK"),
    ):
        if field in data:
            _upsert_setting(ini_conn, key, _bool_to_mmex(data[field]))
    if "network_timeout" in data:
        _upsert_setting(ini_conn, "NETWORKTIMEOUT", str(_safe_int(data["network_timeout"], 10, 1, 150)))
    if "update_source" in data:
        _upsert_setting(ini_conn, "UPDATESOURCE", str(_safe_int(data["update_source"], 0, 0, 1)))


def _apply_pocketbase(_mmb_conn, ini_conn, data: Dict[str, Any]) -> None:
    if "url" in data:
        _upsert_setting(ini_conn, "POCKETBASE_URL", str(data["url"] or "").strip())
    if "email" in data:
        _upsert_setting(ini_conn, "POCKETBASE_EMAIL", str(data["email"] or "").strip())


def _apply_other(mmb_conn, ini_conn, data: Dict[str, Any]) -> None:
    if "stock_url" in data:
        surl = str(data["stock_url"] or "").strip()
        if surl:
            _upsert_infotable(mmb_conn, "STOCKURL", surl)
        else:
            _delete_infotable(mmb_conn, "STOCKURL")
    if "share_precision" in data:
        _upsert_infotable(mmb_conn, "SHARE_PRECISION", str(_safe_int(data["share_precision"], 4, 2, 10)))
    if "asset_compounding" in data:
        idx = _safe_int(data["asset_compounding"], 0, 0, 3)
        _upsert_infotable(mmb_conn, "ASSET_COMPOUNDING", ["Day", "Week", "Month", "Year"][idx])
    for field, key in (
        ("backup_db", "BACKUPDB"),
        ("backup_db_update", "BACKUPDB_UPDATE"),
        ("refresh_stock_quotes_on_open", "REFRESH_STOCK_QUOTES_ON_OPEN"),
        ("use_per_account_filter", "USE_PER_ACCOUNT_FILTER"),
    ):
        if field in data:
            _upsert_setting(ini_conn, key, _bool_to_mmex(data[field]))
    if "max_backup_files" in data:
        _upsert_setting(ini_conn, "MAX_BACKUP_FILES", str(_safe_int(data["max_backup_files"], 4, 1, 999)))
    if "deleted_trans_retain_days" in data:
        _upsert_setting(ini_conn, "DELETED_TRANS_RETAIN_DAYS", str(_safe_int(data["deleted_trans_retain_days"], 30, 0, 999)))
    if "csv_delimiter" in data:
        delim = str(data["csv_delimiter"] or "")[:1]
        if delim:
            _upsert_infotable(mmb_conn, "DELIMITER", delim)


_PAGE_HANDLERS = {
    "general": lambda m, i, d, c: _apply_general(m, i, d, c),
    "view": lambda m, i, d, _c: _apply_view(m, i, d),
    "dashboard": lambda m, i, d, _c: _apply_dashboard(m, i, d),
    "transactions": lambda m, i, d, _c: _apply_transactions(m, i, d),
    "attachments": lambda m, i, d, _c: _apply_attachments(m, i, d),
    "network": lambda m, i, d, _c: _apply_network(m, i, d),
    "pocketbase": lambda m, i, d, _c: _apply_pocketbase(m, i, d),
    "other": lambda m, i, d, _c: _apply_other(m, i, d),
}


def save_preferences(
    password: str,
    values: Dict[str, Any],
    page: Optional[str] = None,
    confirm_purge_currency_history: bool = False,
    mmb_path: Optional[str] = None,
    storage_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Persist one tab ([Apply]) or all 8 tabs ([OK]) to INFOTABLE_V1 and mmexini.db3 SETTING_V1."""
    writable, reason = is_settings_writable(mmb_path=mmb_path, storage_dir=storage_dir)
    if not writable:
        raise PermissionError(reason or "Settings are read-only.")

    pages_to_save = [page] if page else list(_PAGE_HANDLERS.keys())
    for p in pages_to_save:
        if p not in _PAGE_HANDLERS:
            raise ValueError(f"Unknown preferences page: {p}")

    with open_mmb_readwrite(password, mmb_path=mmb_path) as mmb_conn:
        with open_mmex_ini_readwrite(storage_dir=storage_dir) as ini_conn:
            for p in pages_to_save:
                section_data = values.get(p) if isinstance(values.get(p), dict) else {}
                _PAGE_HANDLERS[p](mmb_conn, ini_conn, section_data, confirm_purge_currency_history)

    return {"status": "ok", "saved_page": page}


def save_navigator_settings(
    password: str,
    items: List[Dict[str, Any]],
    mmb_path: Optional[str] = None,
    storage_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Persist NAVIGATOR_SETTINGS JSON to INFOTABLE_V1."""
    writable, reason = is_settings_writable(mmb_path=mmb_path, storage_dir=storage_dir)
    if not writable:
        raise PermissionError(reason or "Settings are read-only.")

    cleaned = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict) or not isinstance(item.get("id"), int):
            continue
        cleaned.append(
            {
                "id": int(item["id"]),
                "name": str(item.get("name") or "").strip() or f"Item {item['id']}",
                "active": bool(item.get("active", True)),
                "seq_no": idx,
            }
        )
    doc = json.dumps({"data": cleaned}, separators=(",", ":"))
    with open_mmb_readwrite(password, mmb_path=mmb_path) as mmb_conn:
        _upsert_infotable(mmb_conn, "NAVIGATOR_SETTINGS", doc)
    return {"status": "ok", "navigator": cleaned}
