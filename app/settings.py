import json
import re
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

from app.db import open_mmex_ini_readonly


_WEEKDAY_MAP = {
    "mon": 0, "monday": 0, "1": 0,
    "tue": 1, "tuesday": 1, "2": 1,
    "wed": 2, "wednesday": 2, "3": 2,
    "thu": 3, "thursday": 3, "4": 3,
    "fri": 4, "friday": 4, "5": 4,
    "sat": 5, "saturday": 5, "6": 5,
    "sun": 6, "sunday": 6, "0": 6,
}

_WEEKDAY_LABELS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _table_exists(cur, table_name: str) -> bool:
    cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (table_name,),
    )
    return cur.fetchone() is not None


def _safe_int(value: Any, default: int, min_val: int, max_val: int) -> int:
    if value is None:
        return default
    try:
        parsed = int(str(value).strip())
        return parsed if min_val <= parsed <= max_val else default
    except (ValueError, TypeError):
        return default


def _parse_weekday(value: Optional[str]) -> int:
    """Return Python weekday index (0=Mon .. 6=Sun), defaulting to Monday (0)."""
    if not value:
        return 0
    key = str(value).strip().lower()
    if key in _WEEKDAY_MAP:
        return _WEEKDAY_MAP[key]
    if len(key) >= 3 and key[:3] in _WEEKDAY_MAP:
        return _WEEKDAY_MAP[key[:3]]
    return 0


def format_mmex_date(iso_str: str, date_format: str = "%Y-%m-%d") -> str:
    """Format an ISO YYYY-MM-DD date string using an MMEX INFOTABLE_V1 DATEFORMAT.

    Mirrors MMEX Desktop's mmGetDateForDisplay() (src/util/_util.cpp) by translating
    MMEX-specific %Mon (short month) and %w (short weekday) tokens before strftime,
    while remaining compatible with standard POSIX %b / %a masks.
    """
    if not iso_str or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso_str.strip()):
        return iso_str or ""
    fmt = (date_format or "%Y-%m-%d").strip()
    # Translate MMEX custom tokens (%Mon -> %b, %w -> %a) so strftime never
    # misinterprets %Mon as %M (minute '00') + 'on' (e.g. '28-00on-2026').
    fmt = fmt.replace("%Mon", "%b").replace("%w", "%a")
    try:
        d = date.fromisoformat(iso_str.strip())
        return d.strftime(fmt)
    except Exception:
        return iso_str.strip()


def format_mmex_utc_datetime(raw_utc: str, date_format: str = "%Y-%m-%d") -> str:
    """Convert an MMEX UTC ISO datetime string (e.g. DELETEDTIME) to local DATEFORMAT + ' %H:%M:%S'."""
    s = (raw_utc or "").strip()
    if not s:
        return ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return format_mmex_date(s, date_format)
    fmt = (date_format or "%Y-%m-%d").strip().replace("%Mon", "%b").replace("%w", "%a")
    try:
        iso = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local_dt = dt.astimezone()
        return local_dt.strftime(f"{fmt} %H:%M:%S")
    except Exception:
        return s


# MMEX NavTreeIconImages index mapping (mmImage::img 0..18 + mmImage::acc_img 19..32)
MMEX_NAVTREE_ICON_MAP: Dict[int, str] = {
    0: "/static/icons/NAV_HOME.svg",
    1: "/static/icons/ALLTRANSACTIONS.svg",
    2: "/static/icons/RECURRING.svg",
    3: "/static/icons/BUDGET.svg",
    4: "/static/icons/PIE_CHART.svg",
    5: "/static/icons/NAV_HELP.svg",
    6: "/static/icons/FAVOURITE.svg",
    7: "/static/icons/NAV_FILTER.svg",
    8: "/static/icons/ASSET_NORMAL.svg",
    9: "/static/icons/NAV_GRM.svg",
    10: "/static/icons/NAV_GRM.svg",
    11: "/static/icons/SAVINGS_NORMAL.svg",
    12: "/static/icons/CC_NORMAL.svg",
    13: "/static/icons/TERM_NORMAL.svg",
    14: "/static/icons/STOCKS_NORMAL.svg",
    15: "/static/icons/CASH_NORMAL.svg",
    16: "/static/icons/TRASH.svg",
    17: "/static/icons/LOAN_ACC_NORMAL.svg",
    18: "/static/icons/ACCOUNT_CLOSED.svg",
    19: "/static/icons/ACC_MONEY.svg",
    20: "/static/icons/ACC_EURO.svg",
    21: "/static/icons/ACC_FLAG.svg",
    22: "/static/icons/ACC_COINS.svg",
    23: "/static/icons/ACC_ABOUT.svg",
    24: "/static/icons/ACC_CLOCK.svg",
    25: "/static/icons/ACC_CAT.svg",
    26: "/static/icons/ACC_DOG.svg",
    27: "/static/icons/ACC_TREES.svg",
    28: "/static/icons/ACC_HOURGLASS.svg",
    29: "/static/icons/ACC_WORK.svg",
    30: "/static/icons/ACC_PAYPAL.svg",
    31: "/static/icons/ACC_WALLET.svg",
    32: "/static/icons/ACC_RUBIK.svg",
}


def parse_grm_icon_mapping(infotable: Optional[Dict[str, str]]) -> Dict[str, str]:
    """Parse INFOTABLE_V1.GRM_REPORT_IMAGE_STATUS into relative path -> icon URL."""
    if not infotable:
        return {}
    info_upper = {k.upper(): v for k, v in infotable.items()}
    raw_json = info_upper.get("GRM_REPORT_IMAGE_STATUS", "")
    if not raw_json:
        return {}
    try:
        doc = json.loads(raw_json)
    except (json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(doc, dict):
        return {}

    resolved: Dict[str, str] = {}
    for raw_path, raw_val in doc.items():
        parts = [p for p in str(raw_path or "").split("/") if p]
        if len(parts) < 2:
            continue
        rel_path = "/".join(parts[1:])
        val_str = str(raw_val or "").strip()
        if not val_str or val_str.startswith("CI:"):
            continue
        try:
            idx = int(val_str)
        except (ValueError, TypeError):
            continue
        icon_url = MMEX_NAVTREE_ICON_MAP.get(idx)
        if icon_url:
            resolved[rel_path] = icon_url
    return resolved


def read_ini_setting(setting_name: str) -> Optional[str]:
    """Read a SETTINGVALUE from optional desktop mmexini.db3 (SETTING_V1), or None if unavailable."""
    with open_mmex_ini_readonly() as ini_conn:
        if ini_conn is None:
            return None
        try:
            cur = ini_conn.cursor()
            if not _table_exists(cur, "SETTING_V1"):
                return None
            cur.execute(
                "SELECT SETTINGVALUE FROM SETTING_V1 WHERE SETTINGNAME = ? LIMIT 1",
                (setting_name,),
            )
            row = cur.fetchone()
            if row and row["SETTINGVALUE"] is not None:
                return str(row["SETTINGVALUE"])
        except Exception:
            return None
    return None


def load_db_settings(conn) -> Dict[str, Any]:
    """Load MMEX database settings from INFOTABLE_V1, CURRENCYFORMATS_V1, and SETTING_V1."""
    cur = conn.cursor()

    infotable: Dict[str, str] = {}
    infotable_loop: List[Dict[str, str]] = []
    if _table_exists(cur, "INFOTABLE_V1"):
        cur.execute("SELECT INFONAME, INFOVALUE FROM INFOTABLE_V1 ORDER BY INFONAME")
        for row in cur.fetchall():
            name = str(row["INFONAME"] or "")
            val = str(row["INFOVALUE"] if row["INFOVALUE"] is not None else "")
            if name:
                infotable[name] = val
                infotable_loop.append({"INFONAME": name, "INFOVALUE": val})

    # Case-insensitive lookup helper over INFOTABLE_V1
    info_upper = {k.upper(): v for k, v in infotable.items()}

    date_format = info_upper.get("DATEFORMAT") or "%Y-%m-%d"
    username = info_upper.get("USERNAME", "")
    # Matches MMEX PrefModel.cpp defaults: day=1, month=7 (July 1)
    fy_day = _safe_int(info_upper.get("FINANCIAL_YEAR_START_DAY"), 1, 1, 28)
    fy_month = _safe_int(info_upper.get("FINANCIAL_YEAR_START_MONTH"), 7, 1, 12)
    reporting_first_day = _safe_int(info_upper.get("REPORTING_FIRSTDAY"), 1, 1, 28)
    first_weekday_idx = _parse_weekday(info_upper.get("REPORTING_FIRST_WEEKDAY"))
    first_weekday_label = _WEEKDAY_LABELS[first_weekday_idx]

    hidden_reports: List[str] = []
    raw_hidden = info_upper.get("HIDDEN_REPORTS", "")
    if raw_hidden:
        try:
            parsed_hidden = json.loads(raw_hidden)
            if isinstance(parsed_hidden, list):
                hidden_reports = [str(x).strip() for x in parsed_hidden if str(x).strip()]
        except (json.JSONDecodeError, TypeError):
            hidden_reports = []

    base_currency_id = _safe_int(info_upper.get("BASECURRENCYID"), -1, 1, 1_000_000_000)
    base_currency: Dict[str, Any] = {}
    if _table_exists(cur, "CURRENCYFORMATS_V1"):
        row = None
        if base_currency_id > 0:
            cur.execute("SELECT * FROM CURRENCYFORMATS_V1 WHERE CURRENCYID = ? LIMIT 1", (base_currency_id,))
            row = cur.fetchone()
        if row is None:
            cur.execute("SELECT * FROM CURRENCYFORMATS_V1 ORDER BY CURRENCYID LIMIT 1")
            row = cur.fetchone()
        if row is not None:
            base_currency = {k: row[k] for k in row.keys()}

    html_scale = 100
    ini_html_scale = read_ini_setting("HTMLSCALE")
    ini_use_dt = read_ini_setting("TRANSACTION_USE_DATE_TIME")
    ini_loaded = False
    with open_mmex_ini_readonly() as ini_conn:
        ini_loaded = ini_conn is not None
    if ini_html_scale is not None:
        html_scale = _safe_int(ini_html_scale, 100, 25, 300)
    elif _table_exists(cur, "SETTING_V1"):
        cur.execute("SELECT SETTINGVALUE FROM SETTING_V1 WHERE SETTINGNAME = 'HTMLSCALE' LIMIT 1")
        row = cur.fetchone()
        if row and row["SETTINGVALUE"] is not None:
            html_scale = _safe_int(row["SETTINGVALUE"], 100, 25, 300)

    raw_use_dt = ini_use_dt
    if raw_use_dt is None and _table_exists(cur, "SETTING_V1"):
        cur.execute("SELECT SETTINGVALUE FROM SETTING_V1 WHERE SETTINGNAME = 'TRANSACTION_USE_DATE_TIME' LIMIT 1")
        row = cur.fetchone()
        if row and row["SETTINGVALUE"] is not None:
            raw_use_dt = str(row["SETTINGVALUE"])
    use_trans_datetime = str(raw_use_dt or "").strip().lower() in ("1", "true", "yes")

    def _read_bool_setting(key: str, default: bool) -> bool:
        val = read_ini_setting(key)
        if val is None and _table_exists(cur, "SETTING_V1"):
            cur.execute("SELECT SETTINGVALUE FROM SETTING_V1 WHERE SETTINGNAME = ? LIMIT 1", (key,))
            srow = cur.fetchone()
            if srow and srow["SETTINGVALUE"] is not None:
                val = str(srow["SETTINGVALUE"])
        if val is None:
            return default
        return str(val).strip().lower() in ("1", "true", "yes")

    raw_view_accts = read_ini_setting("VIEW_ACCOUNTS")
    if raw_view_accts is None and _table_exists(cur, "SETTING_V1"):
        cur.execute("SELECT SETTINGVALUE FROM SETTING_V1 WHERE SETTINGNAME = 'VIEW_ACCOUNTS' LIMIT 1")
        vrow = cur.fetchone()
        if vrow and vrow["SETTINGVALUE"] is not None:
            raw_view_accts = str(vrow["SETTINGVALUE"])
    view_accounts = str(raw_view_accts or "All").strip() or "All"
    do_not_color_future = _read_bool_setting("DO_NOT_COLOR_FUTURE_TRANSACTIONS", True)
    raw_special_rec = read_ini_setting("SPECIAL_COLOR_RECONCILED_TRANSACTIONS")
    if raw_special_rec is None:
        raw_special_rec = read_ini_setting("DO_SPECIAL_COLOR_RECONCILED")
    if raw_special_rec is None and _table_exists(cur, "SETTING_V1"):
        cur.execute(
            "SELECT SETTINGVALUE FROM SETTING_V1 WHERE SETTINGNAME IN ('SPECIAL_COLOR_RECONCILED_TRANSACTIONS', 'DO_SPECIAL_COLOR_RECONCILED') LIMIT 1"
        )
        srow = cur.fetchone()
        if srow and srow["SETTINGVALUE"] is not None:
            raw_special_rec = str(srow["SETTINGVALUE"])
    do_special_color_reconciled = (
        True if raw_special_rec is None else str(raw_special_rec).strip().lower() in ("1", "true", "yes")
    )
    treat_date_as_sn = _read_bool_setting("TRANSACTION_TREAT_DATE_AS_SN", True)
    use_per_account_filter = _read_bool_setting("USE_PER_ACCOUNT_FILTER", True)
    hide_share_accounts = _read_bool_setting("HIDE_SHARE_ACCOUNTS", True)
    raw_nav_cash = read_ini_setting("NAVIGATOR_SHOW_CASHLEDGER")
    if raw_nav_cash is None:
        raw_nav_cash = read_ini_setting("SHOW_NAVIGATOR_CASH_LEDGER")
    if raw_nav_cash is None and _table_exists(cur, "SETTING_V1"):
        cur.execute(
            "SELECT SETTINGVALUE FROM SETTING_V1 WHERE SETTINGNAME IN ('NAVIGATOR_SHOW_CASHLEDGER', 'SHOW_NAVIGATOR_CASH_LEDGER') LIMIT 1"
        )
        crow = cur.fetchone()
        if crow and crow["SETTINGVALUE"] is not None:
            raw_nav_cash = str(crow["SETTINGVALUE"])
    show_navigator_cash_ledger = (
        True if raw_nav_cash is None else str(raw_nav_cash).strip().lower() in ("1", "true", "yes")
    )
    stock_show_non_zero = _read_bool_setting("STOCKPANEL_SHOW_NON_ZERO", False)
    homepage_incexp_range = _safe_int(info_upper.get("HOMEPAGE_INCEXP_RANGE"), 0, 0, 16)
    homepage_incexp_days = _safe_int(info_upper.get("HOMEPAGE_INCEXP_DAYS"), 14, 1, 100000)
    ignore_future_transactions = _read_bool_setting("IGNORE_FUTURE_TRANSACTIONS", False)
    ignore_future_transactions_homepage = _read_bool_setting("IGNORE_FUTURE_TRANSACTIONS_HOMEPAGE", True)
    show_reconciled_in_home_page = _read_bool_setting("SHOW_RECONCILED_IN_HOME_PAGE", True)
    hide_deleted_transactions = _read_bool_setting("HIDE_DELETED_TRANSACTIONS", False)
    home_page_status: Dict[str, bool] = {}
    raw_home_status = info_upper.get("HOME_PAGE_STATUS", "")
    if raw_home_status:
        try:
            parsed_status = json.loads(raw_home_status)
            if isinstance(parsed_status, dict):
                home_page_status = {str(k): bool(v) for k, v in parsed_status.items() if isinstance(v, bool)}
        except (json.JSONDecodeError, TypeError):
            home_page_status = {}

    default_user_colors = {
        1: "#ff7675",
        2: "#fdcb6e",
        3: "#55efc4",
        4: "#74b9ff",
        5: "#a29bfe",
        6: "#fd79a8",
        7: "#b2bec3",
    }
    user_colors: Dict[int, str] = {}
    for cid in range(1, 8):
        key = f"USER_COLOR{cid}"
        raw_c = info_upper.get(key) or read_ini_setting(key)
        if not raw_c and _table_exists(cur, "SETTING_V1"):
            cur.execute("SELECT SETTINGVALUE FROM SETTING_V1 WHERE SETTINGNAME = ? LIMIT 1", (key,))
            crow = cur.fetchone()
            if crow and crow["SETTINGVALUE"] is not None:
                raw_c = str(crow["SETTINGVALUE"])
        c_str = str(raw_c or "").strip()
        if re.fullmatch(r"\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}", c_str):
            c_str = f"rgb({c_str})"
        elif not c_str:
            c_str = default_user_colors[cid]
        user_colors[cid] = c_str

    return {
        "username": username,
        "date_format": date_format,
        "financial_year": {"month": fy_month, "day": fy_day},
        "reporting_first_day": reporting_first_day,
        "reporting_first_weekday": first_weekday_label,
        "reporting_first_weekday_idx": first_weekday_idx,
        "hidden_reports": hidden_reports,
        "base_currency_id": base_currency.get("CURRENCYID", base_currency_id),
        "base_currency": base_currency,
        "html_scale": html_scale,
        "use_trans_datetime": use_trans_datetime,
        "view_accounts": view_accounts,
        "do_not_color_future": do_not_color_future,
        "do_special_color_reconciled": do_special_color_reconciled,
        "treat_date_as_sn": treat_date_as_sn,
        "use_per_account_filter": use_per_account_filter,
        "hide_share_accounts": hide_share_accounts,
        "show_navigator_cash_ledger": show_navigator_cash_ledger,
        "stock_show_non_zero": stock_show_non_zero,
        "homepage_incexp_range": homepage_incexp_range,
        "homepage_incexp_days": homepage_incexp_days,
        "ignore_future_transactions": ignore_future_transactions,
        "ignore_future_transactions_homepage": ignore_future_transactions_homepage,
        "show_reconciled_in_home_page": show_reconciled_in_home_page,
        "hide_deleted_transactions": hide_deleted_transactions,
        "home_page_status": home_page_status,
        "user_colors": user_colors,
        "ini_loaded": ini_loaded,
        "infotable": infotable,
        "infotable_loop": infotable_loop,
    }


_DEFAULT_FORWARD_MONTHS_BY_REPORT_ID: Dict[int, int] = {
    12: 120,  # MonthlyCashFlow
    13: 12,   # DailyCashFlow
    14: 24,   # TransactionsCashFlow
}
_DEFAULT_CHART_HIDDEN_REPORT_IDS = {6, 11}  # Categories Summary (6), Budget Category Summary (11)


def extract_saved_report_defaults(infotable: Dict[str, str], report_id: Optional[int]) -> Dict[str, Any]:
    """Read MMEX per-report saved filter (REPORT_FILTER_DEDICATED_<id>/ALL) & settings (REPORT_<id>)."""
    info_upper = {k.upper(): v for k, v in (infotable or {}).items()}
    result: Dict[str, Any] = {}

    if report_id in _DEFAULT_FORWARD_MONTHS_BY_REPORT_ID:
        result["forward_months"] = _DEFAULT_FORWARD_MONTHS_BY_REPORT_ID[report_id]
    if report_id in _DEFAULT_CHART_HIDDEN_REPORT_IDS:
        result["chart"] = "hide"

    if not info_upper:
        return result

    raw_filter = None
    if report_id is not None:
        raw_filter = info_upper.get(f"REPORT_FILTER_DEDICATED_{report_id}")
    if not raw_filter:
        raw_filter = info_upper.get("REPORT_FILTER_ALL")

    if raw_filter:
        try:
            doc = json.loads(raw_filter)
            if isinstance(doc, dict):
                fid = doc.get("FILTER_ID")
                if fid == 2:
                    result["filter_mode"] = "picker"
                    b = str(doc.get("FILTER_DATE_BEGIN") or "").strip()
                    e = str(doc.get("FILTER_DATE_END") or "").strip()
                    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", b):
                        result["begin_date"] = b
                    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", e):
                        result["end_date"] = e
                elif fid == 1 or doc.get("FILTER_DATE"):
                    fdate = str(doc.get("FILTER_DATE") or "").strip()
                    if fdate:
                        result["filter_mode"] = "range"
                        result["filter_date"] = fdate
                sidx = doc.get("FILTER_STOCK_NAME_IDX")
                if isinstance(sidx, int) and sidx >= 0:
                    result["stock_idx"] = sidx
        except (json.JSONDecodeError, TypeError):
            pass

    if report_id is not None:
        raw_rep = info_upper.get(f"REPORT_{report_id}")
        if raw_rep:
            try:
                rdoc = json.loads(raw_rep)
                if isinstance(rdoc, dict):
                    fm = rdoc.get("FORWARDMONTHS")
                    if isinstance(fm, int) and 1 <= fm <= 120:
                        result["forward_months"] = fm
                    ch = rdoc.get("CHART")
                    if ch in (0, 1):
                        result["chart"] = "hide" if ch == 1 else "show"
                    gs = rdoc.get("GENERIC_SELECTION")
                    if gs in (0, 1):
                        result["view_mode"] = "accounts" if gs == 1 else "account_types"
                    sn = rdoc.get("STOCK_NAMES")
                    if isinstance(sn, str) and sn.strip():
                        result["stock_name"] = sn.strip()
                    ssel = rdoc.get("STOCK_SEL")
                    if isinstance(ssel, int) and ssel >= 0 and "stock_idx" not in result:
                        result["stock_idx"] = ssel
                    rp = rdoc.get("REPORTPERIOD")
                    if report_id in (10, 11) and isinstance(rp, int) and rp > 0:
                        result["budget_id"] = rp
            except (json.JSONDecodeError, TypeError):
                pass

    return result


# MMEX JournalList::LIST_ID mapping (src/panel/JournalList.h)
JOURNAL_LIST_COLUMNS = [
    {"id": 0, "key": "icon", "label": "", "default_width": 28, "align": "center", "sortable": False},
    {"id": 1, "key": "id", "label": "ID", "default_width": 70, "align": "right", "sortable": True},
    {"id": 2, "key": "date", "label": "Date", "default_width": 92, "align": "center", "sortable": True},
    {"id": 3, "key": "time", "label": "Time", "default_width": 70, "align": "left", "sortable": True},
    {"id": 4, "key": "number", "label": "Number", "default_width": 75, "align": "left", "sortable": True},
    {"id": 5, "key": "account", "label": "Account", "default_width": 120, "align": "left", "sortable": True},
    {"id": 6, "key": "payee", "label": "Payee", "default_width": 160, "align": "left", "sortable": True},
    {"id": 7, "key": "status", "label": "Status", "default_width": 55, "align": "center", "sortable": True},
    {"id": 8, "key": "category", "label": "Category", "default_width": 160, "align": "left", "sortable": True},
    {"id": 9, "key": "tags", "label": "Tags", "default_width": 140, "align": "left", "sortable": True},
    {"id": 10, "key": "withdrawal", "label": "Withdrawal", "default_width": 100, "align": "right", "sortable": True},
    {"id": 11, "key": "deposit", "label": "Deposit", "default_width": 100, "align": "right", "sortable": True},
    {"id": 12, "key": "balance", "label": "Balance", "default_width": 110, "align": "right", "sortable": True},
    {"id": 13, "key": "credit", "label": "Credit", "default_width": 100, "align": "right", "sortable": True},
    {"id": 14, "key": "notes", "label": "Notes", "default_width": 220, "align": "left", "sortable": True},
    {"id": 15, "key": "deleted_time", "label": "Deleted On", "default_width": 120, "align": "left", "sortable": True},
    {"id": 16, "key": "udfc01", "label": "Field 1", "default_width": 100, "align": "left", "sortable": True},
    {"id": 17, "key": "udfc02", "label": "Field 2", "default_width": 100, "align": "left", "sortable": True},
    {"id": 18, "key": "udfc03", "label": "Field 3", "default_width": 100, "align": "left", "sortable": True},
    {"id": 19, "key": "udfc04", "label": "Field 4", "default_width": 100, "align": "left", "sortable": True},
    {"id": 20, "key": "udfc05", "label": "Field 5", "default_width": 100, "align": "left", "sortable": True},
    {"id": 21, "key": "updated_time", "label": "Last Updated", "default_width": 120, "align": "left", "sortable": True},
    {"id": 22, "key": "sn", "label": "SN", "default_width": 55, "align": "right", "sortable": True},
]


# MMEX SchedList::LIST_ID mapping (src/panel/SchedList.h & SchedList.cpp)
SCHED_LIST_COLUMNS = [
    {"id": 0, "key": "icon", "label": "", "default_width": 28, "align": "center", "sortable": False},
    {"id": 1, "key": "id", "label": "ID", "default_width": 70, "align": "right", "sortable": True},
    {"id": 2, "key": "payment_date", "label": "Date Paid", "default_width": 96, "align": "center", "sortable": True},
    {"id": 3, "key": "due_date", "label": "Date Due", "default_width": 96, "align": "center", "sortable": True},
    {"id": 4, "key": "account", "label": "Account", "default_width": 120, "align": "left", "sortable": True},
    {"id": 5, "key": "payee", "label": "Payee", "default_width": 150, "align": "left", "sortable": True},
    {"id": 6, "key": "status", "label": "Status", "default_width": 55, "align": "center", "sortable": True},
    {"id": 7, "key": "category", "label": "Category", "default_width": 150, "align": "left", "sortable": True},
    {"id": 8, "key": "tags", "label": "Tags", "default_width": 140, "align": "left", "sortable": True},
    {"id": 9, "key": "withdrawal", "label": "Withdrawal", "default_width": 100, "align": "right", "sortable": True},
    {"id": 10, "key": "deposit", "label": "Deposit", "default_width": 100, "align": "right", "sortable": True},
    {"id": 11, "key": "frequency", "label": "Frequency", "default_width": 115, "align": "left", "sortable": True},
    {"id": 12, "key": "repeats", "label": "Repetitions", "default_width": 85, "align": "right", "sortable": True},
    {"id": 13, "key": "auto", "label": "Autorepeat", "default_width": 95, "align": "left", "sortable": True},
    {"id": 14, "key": "remaining", "label": "Remaining", "default_width": 115, "align": "right", "sortable": True},
    {"id": 15, "key": "number", "label": "Number", "default_width": 75, "align": "left", "sortable": True},
    {"id": 16, "key": "notes", "label": "Notes", "default_width": 160, "align": "left", "sortable": True},
]


def _resolve_list_prefs(
    conn,
    setting_name: str,
    col_by_id: Dict[int, Dict[str, Any]],
    default_order: List[int],
    default_hidden: set[int],
    default_sort_cols: List[int],
    default_sort_asc: List[bool],
) -> Dict[str, Any]:
    """Shared MMEX ListBase LIST_<name> parser from mmexini.db3 or DB SETTING_V1."""
    cur = conn.cursor()
    key = f"LIST_{setting_name}"
    raw_pref = read_ini_setting(key)
    if raw_pref is None and _table_exists(cur, "SETTING_V1"):
        cur.execute("SELECT SETTINGVALUE FROM SETTING_V1 WHERE SETTINGNAME = ? LIMIT 1", (key,))
        srow = cur.fetchone()
        if srow and srow["SETTINGVALUE"]:
            raw_pref = str(srow["SETTINGVALUE"])

    col_order = list(default_order)
    hidden_ids = set(default_hidden)
    width_by_id: Dict[int, int] = {cid: c["default_width"] for cid, c in col_by_id.items()}
    sort_col_ids = list(default_sort_cols)
    sort_asc = list(default_sort_asc)

    if raw_pref:
        try:
            doc = json.loads(raw_pref)
            if isinstance(doc, dict):
                raw_vo = doc.get("col_id_vo")
                if isinstance(raw_vo, list) and raw_vo:
                    allowed = set(default_order)
                    parsed_vo = [int(x) for x in raw_vo if isinstance(x, (int, float)) and int(x) in allowed]
                    for cid in default_order:
                        if cid not in parsed_vo:
                            parsed_vo.append(cid)
                    if parsed_vo:
                        col_order = parsed_vo
                # Match _ListBase.cpp:261: a saved LIST_* object clears hidden_ids even if col_hidden_id is omitted
                hidden_ids = set()
                raw_hidden = doc.get("col_hidden_id")
                if isinstance(raw_hidden, list):
                    hidden_ids = {int(x) for x in raw_hidden if isinstance(x, (int, float))}
                raw_widths = doc.get("col_width_id")
                if isinstance(raw_widths, list):
                    for cid, w in enumerate(raw_widths):
                        if isinstance(w, (int, float)) and int(w) > 0 and cid in width_by_id:
                            width_by_id[cid] = max(24, min(600, int(w)))
                raw_sc = doc.get("sort_col_id")
                raw_sa = doc.get("sort_asc")
                if isinstance(raw_sc, list) and isinstance(raw_sa, list) and len(raw_sc) == len(raw_sa) and raw_sc:
                    sort_col_ids = [int(x) for x in raw_sc[:2]]
                    sort_asc = [bool(x) for x in raw_sa[:2]]
                    if len(sort_col_ids) == 1 and len(default_sort_cols) > 1:
                        sort_col_ids.append(default_sort_cols[1])
                        sort_asc.append(sort_asc[0])
        except (json.JSONDecodeError, TypeError, ValueError):
            pass

    visible_columns: List[Dict[str, Any]] = []
    for cid in col_order:
        if cid in hidden_ids or cid not in col_by_id:
            continue
        c = dict(col_by_id[cid])
        c["width"] = width_by_id.get(cid, c["default_width"])
        visible_columns.append(c)

    return {
        "setting_name": setting_name,
        "columns": visible_columns,
        "sort_col_ids": sort_col_ids,
        "sort_asc": sort_asc,
    }


def load_journal_list_prefs(
    conn,
    setting_name: str,
    is_account: bool = True,
    has_credit: bool = False,
    use_trans_datetime: bool = False,
    is_deleted: bool = False,
) -> Dict[str, Any]:
    """Load saved MMEX LIST_<setting_name> columns, widths, and sort order from mmexini.db3 or DB."""
    col_by_id = {c["id"]: dict(c) for c in JOURNAL_LIST_COLUMNS}
    cur = conn.cursor()

    # Load custom field names for UDFC01..05 if configured
    udfc_ids: List[int] = []
    if _table_exists(cur, "FIELD_V1"):
        cur.execute(
            "SELECT FIELDID, DESCRIPTION FROM FIELD_V1 WHERE REFTYPE = 'Transaction' ORDER BY FIELDID LIMIT 5"
        )
        for idx, fr in enumerate(cur.fetchall()):
            cid = 16 + idx
            desc = str(fr["DESCRIPTION"] or "").strip()
            if desc and cid in col_by_id:
                col_by_id[cid]["label"] = desc
                udfc_ids.append(cid)

    # Default MMEX column list for this view (JournalList::setColumnsInfo)
    default_order: List[int] = [0, 22, 1, 2]
    if use_trans_datetime:
        default_order.append(3)
    default_order.append(4)
    if not is_account:
        default_order.append(5)
    default_order.extend([6, 7, 8, 9, 10, 11])
    if is_account:
        default_order.append(12)
        if has_credit:
            default_order.append(13)
    default_order.append(14)
    if is_deleted:
        default_order.append(15)
    default_order.extend(udfc_ids)
    default_order.append(21)

    return _resolve_list_prefs(
        conn,
        setting_name=setting_name,
        col_by_id=col_by_id,
        default_order=default_order,
        default_hidden=set(),
        default_sort_cols=[2, 1],
        default_sort_asc=[True, True],
    )


def load_sched_list_prefs(conn) -> Dict[str, Any]:
    """Load saved MMEX LIST_SCHEDULED columns, widths, and sort order from mmexini.db3 or DB."""
    col_by_id = {c["id"]: dict(c) for c in SCHED_LIST_COLUMNS}
    default_order = [c["id"] for c in SCHED_LIST_COLUMNS]
    return _resolve_list_prefs(
        conn,
        setting_name="SCHEDULED",
        col_by_id=col_by_id,
        default_order=default_order,
        default_hidden=set(),
        default_sort_cols=[2],
        default_sort_asc=[True],
    )


# MMEX StockList::LIST_ID mapping (src/panel/StockList.h & StockList.cpp)
STOCK_LIST_COLUMNS = [
    {"id": 0, "key": "icon", "label": "", "default_width": 28, "align": "center", "sortable": False},
    {"id": 1, "key": "id", "label": "ID", "default_width": 65, "align": "right", "sortable": True},
    {"id": 2, "key": "date", "label": "*Date", "default_width": 95, "align": "center", "sortable": True},
    {"id": 3, "key": "name", "label": "Company Name", "default_width": 180, "align": "left", "sortable": True},
    {"id": 4, "key": "symbol", "label": "Symbol", "default_width": 90, "align": "left", "sortable": True},
    {"id": 5, "key": "number", "label": "Share Total", "default_width": 95, "align": "right", "sortable": True},
    {"id": 6, "key": "price", "label": "Avg Share Price", "default_width": 110, "align": "right", "sortable": True},
    {"id": 7, "key": "value", "label": "Total Cost", "default_width": 110, "align": "right", "sortable": True},
    {"id": 8, "key": "real_gain_loss", "label": "Realized Gain/Loss", "default_width": 120, "align": "right", "sortable": True},
    {"id": 9, "key": "gain_loss", "label": "Unrealized Gain/Loss", "default_width": 130, "align": "right", "sortable": True},
    {"id": 10, "key": "current", "label": "Curr. Share Price", "default_width": 115, "align": "right", "sortable": True},
    {"id": 11, "key": "currvalue", "label": "Curr. Total Value", "default_width": 120, "align": "right", "sortable": True},
    {"id": 12, "key": "pricedate", "label": "Price Date", "default_width": 95, "align": "center", "sortable": True},
    {"id": 13, "key": "commission", "label": "Commission", "default_width": 95, "align": "right", "sortable": True},
    {"id": 14, "key": "notes", "label": "Notes", "default_width": 200, "align": "left", "sortable": True},
    {"id": 15, "key": "currency", "label": "Currency", "default_width": 75, "align": "center", "sortable": True},
]


# MMEX AssetList::LIST_ID mapping (src/panel/AssetList.h & AssetList.cpp)
ASSET_LIST_COLUMNS = [
    {"id": 0, "key": "icon", "label": "", "default_width": 28, "align": "center", "sortable": False},
    {"id": 1, "key": "id", "label": "ID", "default_width": 65, "align": "right", "sortable": True},
    {"id": 2, "key": "name", "label": "Name", "default_width": 160, "align": "left", "sortable": True},
    {"id": 3, "key": "date", "label": "Date", "default_width": 95, "align": "center", "sortable": True},
    {"id": 4, "key": "type", "label": "Type", "default_width": 120, "align": "left", "sortable": True},
    {"id": 5, "key": "value_initial", "label": "Initial Value", "default_width": 120, "align": "right", "sortable": True},
    {"id": 6, "key": "value_current", "label": "Current Value", "default_width": 120, "align": "right", "sortable": True},
    {"id": 7, "key": "notes", "label": "Notes", "default_width": 260, "align": "left", "sortable": True},
]


def load_stock_list_prefs(conn) -> Dict[str, Any]:
    """Load saved MMEX LIST_STOCKS columns, widths, and sort order from mmexini.db3 or DB."""
    col_by_id = {c["id"]: dict(c) for c in STOCK_LIST_COLUMNS}
    default_order = [c["id"] for c in STOCK_LIST_COLUMNS]
    return _resolve_list_prefs(
        conn,
        setting_name="STOCKS",
        col_by_id=col_by_id,
        default_order=default_order,
        default_hidden=set(),
        default_sort_cols=[2],
        default_sort_asc=[True],
    )


def load_asset_list_prefs(conn) -> Dict[str, Any]:
    """Load saved MMEX LIST_ASSETS columns, widths, and sort order from mmexini.db3 or DB."""
    col_by_id = {c["id"]: dict(c) for c in ASSET_LIST_COLUMNS}
    default_order = [c["id"] for c in ASSET_LIST_COLUMNS]
    return _resolve_list_prefs(
        conn,
        setting_name="ASSETS",
        col_by_id=col_by_id,
        default_order=default_order,
        default_hidden=set(),
        default_sort_cols=[3],
        default_sort_asc=[True],
    )
