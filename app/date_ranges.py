import calendar
import json
import re
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple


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
) -> Tuple[Optional[date], Optional[date]]:
    p = period.upper()
    if p == "A":
        return None, None

    if p == "T":
        d = today + timedelta(days=offset)
        return d, d

    if p == "W":
        # Monday-based week containing today, shifted by offset weeks
        week_start = today - timedelta(days=today.weekday()) + timedelta(days=offset * 7)
        return week_start, week_start + timedelta(days=6)

    if p == "M":
        if financial and 1 < fy_day <= 28:
            base = date(today.year, today.month, fy_day)
            if today < base:
                base = _add_months(base, -1)
            start = _add_months(base, offset)
            end = _add_months(start, 1) - timedelta(days=1)
            return start, end
        base = date(today.year, today.month, 1)
        start = _add_months(base, offset)
        end = _add_months(start, 1) - timedelta(days=1)
        return start, end

    if p == "Q":
        if financial:
            fy_start = date(today.year, fy_month, min(fy_day, 28))
            if today < fy_start:
                fy_start = date(today.year - 1, fy_month, min(fy_day, 28))
            q_start = fy_start
            while _add_months(q_start, 3) <= today:
                q_start = _add_months(q_start, 3)
            start = _add_months(q_start, offset * 3)
            end = _add_months(start, 3) - timedelta(days=1)
            return start, end
        q_month = ((today.month - 1) // 3) * 3 + 1
        base = date(today.year, q_month, 1)
        start = _add_months(base, offset * 3)
        end = _add_months(start, 3) - timedelta(days=1)
        return start, end

    if p == "Y":
        if financial:
            fy_start = date(today.year, fy_month, min(fy_day, 28))
            if today < fy_start:
                fy_start = date(today.year - 1, fy_month, min(fy_day, 28))
            start = _add_months(fy_start, offset * 12)
            end = _add_months(start, 12) - timedelta(days=1)
            return start, end
        start = date(today.year + offset, 1, 1)
        end = date(today.year + offset, 12, 31)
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
    fy_month: int = 1,
    fy_day: int = 1,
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

    # Split optional secondary shift (e.g. "T .. A, -1 Y")
    secondary_shift: Optional[Tuple[int, str]] = None
    if "," in s:
        primary_part, sec_part = s.split(",", 1)
        secondary_shift = _parse_token(sec_part)
        s = primary_part.strip()

    if ".." in s:
        left_part, right_part = s.split("..", 1)
        so, sp = _parse_token(left_part)
        eo, ep = _parse_token(right_part)
        start_d, _ = _period_bounds(today, so, sp, financial, fy_month, fy_day)
        _, end_d = _period_bounds(today, eo, ep, financial, fy_month, fy_day)
    else:
        o, p = _parse_token(s)
        start_d, end_d = _period_bounds(today, o, p, financial, fy_month, fy_day)

    if secondary_shift and start_d is not None:
        start_d = _shift_date(start_d, secondary_shift[0], secondary_shift[1])

    return (start_d.isoformat() if start_d else ""), (end_d.isoformat() if end_d else "")


def _split_label_name(entry: str) -> Optional[Tuple[str, str]]:
    """Split an MMEX REPORTING_RANGE entry ('<label> <name>') into (label, name)."""
    # Match leading mmDateRange2 specification tokens followed by descriptive name
    m = re.match(
        r"^\s*((?:(?:[-+]?\d+\s+)?[AYQMWT](?:\s*F)?)(?:\s*\.\.\s*(?:(?:[-+]?\d+\s+)?[AYQMWT](?:\s*F)?))?(?:\s*,\s*(?:[-+]?\d+\s+)?[AYQMWT])?)\s+(.*\S)\s*$",
        entry,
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


def _read_info_int(cur, key: str, default: int, min_val: int, max_val: int) -> int:
    if not _table_exists(cur, "INFOTABLE_V1"):
        return default
    cur.execute("SELECT INFOVALUE FROM INFOTABLE_V1 WHERE INFONAME = ? LIMIT 1", (key,))
    row = cur.fetchone()
    if not row or row["INFOVALUE"] is None:
        return default
    try:
        val = int(str(row["INFOVALUE"]).strip())
        return val if min_val <= val <= max_val else default
    except ValueError:
        return default


def _read_db_reporting_range(cur) -> Optional[List[str]]:
    raw = None
    if _table_exists(cur, "SETTING_V1"):
        cur.execute("SELECT SETTINGVALUE FROM SETTING_V1 WHERE SETTINGNAME = 'REPORTING_RANGE' LIMIT 1")
        row = cur.fetchone()
        if row and row["SETTINGVALUE"]:
            raw = row["SETTINGVALUE"]

    if raw is None and _table_exists(cur, "INFOTABLE_V1"):
        cur.execute("SELECT INFOVALUE FROM INFOTABLE_V1 WHERE INFONAME = 'REPORTING_RANGE' LIMIT 1")
        row = cur.fetchone()
        if row and row["INFOVALUE"]:
            raw = row["INFOVALUE"]

    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list) and all(isinstance(x, str) for x in parsed):
            return parsed
    except (json.JSONDecodeError, TypeError):
        return None
    return None


def load_date_ranges(conn) -> Dict[str, Any]:
    """Load MMEX reporting date ranges from DB (SETTING_V1/INFOTABLE_V1) or fallback to defaults."""
    cur = conn.cursor()
    fy_day = _read_info_int(cur, "FINANCIAL_YEAR_START_DAY", 1, 1, 28)
    fy_month = _read_info_int(cur, "FINANCIAL_YEAR_START_MONTH", 1, 1, 12)

    db_entries = _read_db_reporting_range(cur)
    source = "database" if db_entries else "default"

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
        pairs = REPORTING_RANGE_DEFAULT

    today = date.today()
    group = "primary"
    ranges: List[Dict[str, str]] = []
    for idx, (label, name) in enumerate(pairs):
        if not label:
            group = "more"
            continue
        start_iso, end_iso = evaluate_range_label(label, today=today, fy_month=fy_month, fy_day=fy_day)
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
        "financial_year": {"month": fy_month, "day": fy_day},
        "ranges": ranges,
    }
