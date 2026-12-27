import json
import re
from datetime import date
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
    """Format an ISO YYYY-MM-DD date string using an MMEX INFOTABLE_V1 DATEFORMAT."""
    if not iso_str or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso_str.strip()):
        return iso_str or ""
    fmt = (date_format or "%Y-%m-%d").strip()
    try:
        d = date.fromisoformat(iso_str.strip())
        return d.strftime(fmt)
    except Exception:
        return iso_str.strip()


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
        html_scale = _safe_int(ini_html_scale, 100, 50, 200)
    elif _table_exists(cur, "SETTING_V1"):
        cur.execute("SELECT SETTINGVALUE FROM SETTING_V1 WHERE SETTINGNAME = 'HTMLSCALE' LIMIT 1")
        row = cur.fetchone()
        if row and row["SETTINGVALUE"] is not None:
            html_scale = _safe_int(row["SETTINGVALUE"], 100, 50, 200)

    raw_use_dt = ini_use_dt
    if raw_use_dt is None and _table_exists(cur, "SETTING_V1"):
        cur.execute("SELECT SETTINGVALUE FROM SETTING_V1 WHERE SETTINGNAME = 'TRANSACTION_USE_DATE_TIME' LIMIT 1")
        row = cur.fetchone()
        if row and row["SETTINGVALUE"] is not None:
            raw_use_dt = str(row["SETTINGVALUE"])
    use_trans_datetime = str(raw_use_dt or "").strip().lower() in ("1", "true", "yes")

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
        "user_colors": user_colors,
        "ini_loaded": ini_loaded,
        "infotable": infotable,
        "infotable_loop": infotable_loop,
    }


def extract_saved_report_defaults(infotable: Dict[str, str], report_id: Optional[int]) -> Dict[str, Any]:
    """Read MMEX per-report saved filter (REPORT_FILTER_DEDICATED_<id>/ALL) & settings (REPORT_<id>)."""
    if not infotable:
        return {}
    info_upper = {k.upper(): v for k, v in infotable.items()}
    result: Dict[str, Any] = {}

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
            except (json.JSONDecodeError, TypeError):
                pass

    return result
