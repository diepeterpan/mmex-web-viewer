import calendar
import json
import os
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.settings import load_db_settings, read_ini_setting


def _get_default_ranges() -> List[Tuple[str, str]]:
    manifest_path = Path(
        os.getenv("NATIVE_MANIFEST_PATH", str(Path(__file__).resolve().parent / "native_reports_manifest.json"))
    )
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            raw = data.get("default_date_ranges")
            if isinstance(raw, list) and raw:
                return [(str(pair[0]), str(pair[1])) for pair in raw if isinstance(pair, list) and len(pair) >= 2]
        except Exception:
            pass
    return REPORTING_RANGE_DEFAULT


REPORTING_RANGE_DEFAULT: List[Tuple[str, str]] = [
    ("A", "All"),
    ("A .. W", "All to week"),
    ("A .. M", "All to month"),
    ("A .. Q", "All to quarter"),
    ("A .. Y", "All to year"),
    ("Y", "Current year"),
    ("Y F", "Current financial year"),
    ("Q", "Current quarter"),
    ("M", "Current month"),
    ("W", "Current week"),
    ("T", "Today"),
    ("", ""),
    ("Y .. W", "From current year to week"),
    ("Y .. M", "From current year to month"),
    ("M .. W", "From current month to week"),
    ("-1 Y", "Previous year"),
    ("-1 M", "Previous month"),
    ("-1 W", "Previous week"),
    ("-1 Y .. A", "From previous year"),
    ("-1 Y .. M", "From previous year to month"),
    ("-1 M .. A", "From previous month"),
    ("-1 M .. W", "From previous month to week"),
    ("-1 W .. A", "From previous week"),
    ("-1 W .. W", "From previous to current week"),
    ("T .. A, -1 Y", "From 1 year ago"),
    ("T .. A, -1 Q", "From 1 quarter ago"),
    ("T .. A, -1 M", "From 1 month ago"),
    ("T .. A, -1 W", "From 1 week ago"),
    ("-2 Y", "Year before last"),
]

CHECKING_RANGE_DEFAULT: List[Tuple[str, str]] = [
    ("A", "All"),
    ("A .. W", "All to week"),
    ("A .. M", "All to month"),
    ("A .. Y", "All to year"),
    ("Y", "Current year"),
    ("Y F", "Current financial year"),
    ("Q", "Current quarter"),
    ("M", "Current month"),
    ("W", "Current week"),
    ("T", "Today"),
    ("S .. A", "From statement"),
    ("1 S .. A", "From 1 day after statement"),
    ("", ""),
    ("Y .. W", "From current year to week"),
    ("Y .. M", "From current year to month"),
    ("M .. W", "From current month to week"),
    ("-1 Y", "Previous year"),
    ("-1 M", "Previous month"),
    ("-1 W", "Previous week"),
    ("-1 Y .. A", "From previous year"),
    ("-1 Y .. M", "From previous year to month"),
    ("-1 M .. A", "From previous month"),
    ("-1 M .. W", "From previous month to week"),
    ("-1 W .. A", "From previous week"),
    ("-1 W .. W", "From previous to current week"),
    ("T .. A, -1 Y", "From 1 year ago"),
    ("T .. A, -1 Q", "From 1 quarter ago"),
    ("T .. A, -1 M", "From 1 month ago"),
    ("T .. A, -1 W", "From 1 week ago"),
    ("-2 Y", "Year before last"),
]

_TOKEN_RE = re.compile(r"^\s*(?:([-+]?\d+)\s+)?([AYQMWT])\b", re.IGNORECASE)


def _add_months(d: date, months: int) -> date:
    total = (d.year * 12 + (d.month - 1)) + months
    year, month_idx = divmod(total, 12)
    month = month_idx + 1
    max_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(d.day, max_day))


def _shift_date(d: date, offset: int, period: str) -> date:
    p = period.upper()
    if offset == 0 or p == "A":
        return d
    if p == "Y":
        return _add_months(d, offset * 12)
    if p == "Q":
        return _add_months(d, offset * 3)
    if p == "M":
        return _add_months(d, offset)
    if p == "W":
        return d + timedelta(days=offset * 7)
    if p == "T":
        return d + timedelta(days=offset)
    return d


def _period_bounds(
    today: date,
    offset: int,
    period: str,
    financial: bool,
    fy_month: int,
    fy_day: int,
    cal_day: int = 1,
    first_weekday: int = 0,
) -> Tuple[Optional[date], Optional[date]]:
    p = period.upper()
    if p == "A":
        return None, None

    if p == "T":
        d = today + timedelta(days=offset)
        return d, d

    if p == "W":
        days_since_start = (today.weekday() - first_weekday) % 7
        week_start = today - timedelta(days=days_since_start) + timedelta(days=offset * 7)
        return week_start, week_start + timedelta(days=6)

    anchor_day = min(fy_day if financial else cal_day, 28)
    anchor_month = fy_month if financial else 1

    if p == "M":
        base = date(today.year, today.month, anchor_day)
        if today < base:
            base = _add_months(base, -1)
        start = _add_months(base, offset)
        end = _add_months(start, 1) - timedelta(days=1)
        return start, end

    if p == "Q":
        year_start = date(today.year, anchor_month, anchor_day)
        if today < year_start:
            year_start = date(today.year - 1, anchor_month, anchor_day)
        q_start = year_start
        while _add_months(q_start, 3) <= today:
            q_start = _add_months(q_start, 3)
        start = _add_months(q_start, offset * 3)
        end = _add_months(start, 3) - timedelta(days=1)
        return start, end

    if p == "Y":
        year_start = date(today.year, anchor_month, anchor_day)
        if today < year_start:
            year_start = date(today.year - 1, anchor_month, anchor_day)
        start = _add_months(year_start, offset * 12)
        end = _add_months(start, 12) - timedelta(days=1)
        return start, end

    return None, None


def _parse_token(part: str) -> Tuple[int, str]:
    m = _TOKEN_RE.match(part.strip())
    if not m:
        return 0, "A"
    offset = int(m.group(1)) if m.group(1) is not None else 0
    return offset, m.group(2).upper()


def evaluate_range_label(
    label: str,
    today: Optional[date] = None,
    fy_month: int = 7,
    fy_day: int = 1,
    cal_day: int = 1,
    first_weekday: int = 0,
) -> Tuple[str, str]:
    """Evaluate an MMEX mmDateRange2 label (e.g. 'Y F', '-1 M .. W', 'T .. A, -1 Y') into (start_iso, end_iso)."""
    today = today or date.today()
    s = label.strip()
    if not s:
        return "", ""

    financial = False
    if re.search(r"\bF\b", s):
        financial = True
        s = re.sub(r"\bF\b", "", s).strip()

    secondary_shift: Optional[Tuple[int, str]] = None
    if "," in s:
        primary_part, sec_part = s.split(",", 1)
        secondary_shift = _parse_token(sec_part)
        s = primary_part.strip()

    if ".." in s:
        left_part, right_part = s.split("..", 1)
        eo, ep = _parse_token(right_part)
        if re.fullmatch(r"\s*[-+]?\d+\s*", left_part):
            so, sp = int(left_part.strip()), ep
        else:
            so, sp = _parse_token(left_part)
        start_d, _ = _period_bounds(today, so, sp, financial, fy_month, fy_day, cal_day, first_weekday)
        _, end_d = _period_bounds(today, eo, ep, financial, fy_month, fy_day, cal_day, first_weekday)
    else:
        o, p = _parse_token(s)
        start_d, end_d = _period_bounds(today, o, p, financial, fy_month, fy_day, cal_day, first_weekday)

    if secondary_shift and start_d is not None:
        start_d = _shift_date(start_d, secondary_shift[0], secondary_shift[1])

    return (start_d.isoformat() if start_d else ""), (end_d.isoformat() if end_d else "")


_SUBRANGE_RE = r"(?:(?:[-+]?\d+\s+)?[AYQMWT]|[-+]?\d+\s*\.\.\s*(?:[-+]?\d+\s+)?[AYQMWT])"
_LABEL_EXPR_RE = re.compile(
    rf"^\s*({_SUBRANGE_RE}(?:\s*\.\.\s*(?:[-+]?\d+\s+)?[AYQMWT])?(?:\s*,\s*{_SUBRANGE_RE})?(?:\s*F)?)\s*$",
    re.IGNORECASE,
)


def _split_label_name(entry: str) -> Optional[Tuple[str, str]]:
    """Parse an MMEX REPORTING_RANGE entry ('<label>; <name>', '<label>', or '<label> <name>')."""
    s = (entry or "").strip()
    if not s:
        return None

    # 1. Official MMEX mmDateRange2 format: '<label>; <name>'
    if ";" in s:
        label_part, name_part = s.split(";", 1)
        m = _LABEL_EXPR_RE.match(label_part)
        if m:
            label = m.group(1).strip()
            name = name_part.strip() or label
            return label, name
        return None

    # 2. Unnamed label: e.g. '-1 Y F'
    m_only = _LABEL_EXPR_RE.match(s)
    if m_only:
        label = m_only.group(1).strip()
        return label, label

    # 3. Legacy space-separated '<label> <name>'
    m = re.match(
        r"^\s*((?:(?:[-+]?\d+\s+)?[AYQMWT](?:\s*F)?)(?:\s*\.\.\s*(?:(?:[-+]?\d+\s+)?[AYQMWT](?:\s*F)?))?(?:\s*,\s*(?:[-+]?\d+\s+)?[AYQMWT])?)\s+(.*\S)\s*$",
        s,
        re.IGNORECASE,
    )
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return None


def _table_exists(cur, table_name: str) -> bool:
    cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (table_name,),
    )
    return cur.fetchone() is not None


def _parse_range_json(raw: Optional[str]) -> Optional[List[str]]:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list) and all(isinstance(x, str) for x in parsed):
            return parsed
    except (json.JSONDecodeError, TypeError):
        return None
    return None


def _read_db_range_setting(cur, setting_name: str) -> Tuple[Optional[List[str]], str]:
    ini_parsed = _parse_range_json(read_ini_setting(setting_name))
    if ini_parsed:
        return ini_parsed, "mmexini.db3"

    raw = None
    if _table_exists(cur, "SETTING_V1"):
        cur.execute("SELECT SETTINGVALUE FROM SETTING_V1 WHERE SETTINGNAME = ? LIMIT 1", (setting_name,))
        row = cur.fetchone()
        if row and row["SETTINGVALUE"]:
            raw = row["SETTINGVALUE"]

    if raw is None and _table_exists(cur, "INFOTABLE_V1"):
        cur.execute("SELECT INFOVALUE FROM INFOTABLE_V1 WHERE INFONAME = ? LIMIT 1", (setting_name,))
        row = cur.fetchone()
        if row and row["INFOVALUE"]:
            raw = row["INFOVALUE"]

    db_parsed = _parse_range_json(raw)
    if db_parsed:
        return db_parsed, "database"
    return None, "default"


def _evaluate_range_with_statement(
    label: str,
    today: date,
    fy_month: int,
    fy_day: int,
    cal_day: int,
    first_weekday: int,
    statement_date: Optional[date] = None,
) -> Tuple[str, str]:
    """Evaluate range label, handling 'S .. A' and '1 S .. A' statement date anchors."""
    norm = re.sub(r"\s+", " ", label.strip().upper())
    if statement_date is not None:
        if norm == "S .. A":
            return statement_date.isoformat(), ""
        if norm == "1 S .. A":
            return (statement_date + timedelta(days=1)).isoformat(), ""
    elif "S" in norm:
        return "", ""
    return evaluate_range_label(
        label,
        today=today,
        fy_month=fy_month,
        fy_day=fy_day,
        cal_day=cal_day,
        first_weekday=first_weekday,
    )


def _build_ranges_response(
    conn,
    setting_name: str,
    defaults: List[Tuple[str, str]],
    statement_date: Optional[date] = None,
) -> Dict[str, Any]:
    settings = load_db_settings(conn)
    fy_day = settings["financial_year"]["day"]
    fy_month = settings["financial_year"]["month"]
    cal_day = settings["reporting_first_day"]
    first_weekday = settings["reporting_first_weekday_idx"]

    cur = conn.cursor()
    db_entries, source = _read_db_range_setting(cur, setting_name)

    pairs: List[Tuple[str, str]] = []
    if db_entries:
        for item in db_entries:
            if not item.strip():
                pairs.append(("", ""))
            else:
                parsed = _split_label_name(item)
                if parsed:
                    pairs.append(parsed)
    if not pairs:
        source = "default"
        pairs = defaults

    today = date.today()
    group = "primary"
    ranges: List[Dict[str, str]] = []
    for idx, (label, name) in enumerate(pairs):
        if not label:
            group = "more"
            continue
        start_iso, end_iso = _evaluate_range_with_statement(
            label,
            today=today,
            fy_month=fy_month,
            fy_day=fy_day,
            cal_day=cal_day,
            first_weekday=first_weekday,
            statement_date=statement_date,
        )
        ranges.append(
            {
                "id": f"range-{idx}",
                "label": label,
                "name": name,
                "group": group,
                "start_date": start_iso,
                "end_date": end_iso,
            }
        )

    return {
        "source": source,
        "financial_year": settings["financial_year"],
        "reporting_first_day": cal_day,
        "reporting_first_weekday": settings["reporting_first_weekday"],
        "date_format": settings["date_format"],
        "ranges": ranges,
    }


def load_date_ranges(conn) -> Dict[str, Any]:
    """Load MMEX reporting date ranges from mmexini.db3, DB (SETTING_V1/INFOTABLE_V1), or defaults."""
    return _build_ranges_response(conn, "REPORTING_RANGE", _get_default_ranges())


def load_checking_date_ranges(conn, statement_date_str: Optional[str] = None) -> Dict[str, Any]:
    """Load MMEX checking date ranges from mmexini.db3, DB, or CHECKING_RANGE_DEFAULT."""
    stmt_d: Optional[date] = None
    if statement_date_str and re.fullmatch(r"\d{4}-\d{2}-\d{2}", statement_date_str.strip()):
        try:
            stmt_d = date.fromisoformat(statement_date_str.strip())
        except ValueError:
            stmt_d = None
    return _build_ranges_response(conn, "CHECKING_RANGE", CHECKING_RANGE_DEFAULT, statement_date=stmt_d)
