import calendar
import html
import json
import re
from bisect import bisect_left
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

from app.db import open_mmex_ini_readonly
from app.html_builder import (
    COLOR_CREDIT,
    COLOR_DEBIT,
    COLOR_DELTA,
    COLOR_PERF,
    build_mmex_chart,
    format_currency,
    format_date_heading,
    render_report_document,
    render_table,
)
from app.settings import extract_saved_report_defaults, format_mmex_date, load_db_settings


def _table_exists(cur, table_name: str) -> bool:
    cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (table_name,),
    )
    return cur.fetchone() is not None


def _date_clause(begin_date: Optional[str], end_date: Optional[str], col: str = "t.TRANSDATE") -> Tuple[str, List[str]]:
    clauses: List[str] = []
    params: List[str] = []
    if begin_date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", begin_date.strip()):
        clauses.append(f"substr({col}, 1, 10) >= ?")
        params.append(begin_date.strip())
    if end_date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", end_date.strip()):
        clauses.append(f"substr({col}, 1, 10) <= ?")
        params.append(end_date.strip())
    return (" AND " + " AND ".join(clauses)) if clauses else "", params


def _add_months(d: date, months: int) -> date:
    total = (d.year * 12 + (d.month - 1)) + months
    year, month_idx = divmod(total, 12)
    month = month_idx + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def _resolve_accounts(conn, account_filter: Optional[str]) -> Tuple[List[int], str]:
    """Resolve account filter ('all', 'open', 'favorites', or account_id) -> (account_ids, label)."""
    cur = conn.cursor()
    if not _table_exists(cur, "ACCOUNTLIST_V1"):
        return [], "All Accounts"

    mode = (account_filter or "all").strip().lower()
    if mode == "favorites":
        cur.execute("SELECT ACCOUNTID FROM ACCOUNTLIST_V1 WHERE STATUS = 'Open' AND ACCOUNTTYPE != 'Investment' AND UPPER(FAVORITEACCT) = 'TRUE'")
        return [int(r["ACCOUNTID"]) for r in cur.fetchall()], "Favorite Accounts"
    if mode == "open":
        cur.execute("SELECT ACCOUNTID FROM ACCOUNTLIST_V1 WHERE STATUS = 'Open' AND ACCOUNTTYPE != 'Investment'")
        return [int(r["ACCOUNTID"]) for r in cur.fetchall()], "Open Accounts"
    if mode.isdigit():
        aid = int(mode)
        cur.execute("SELECT ACCOUNTID, ACCOUNTNAME FROM ACCOUNTLIST_V1 WHERE ACCOUNTID = ?", (aid,))
        row = cur.fetchone()
        if row:
            return [int(row["ACCOUNTID"])], str(row["ACCOUNTNAME"])

    cur.execute("SELECT ACCOUNTID FROM ACCOUNTLIST_V1 WHERE STATUS != 'Closed' AND ACCOUNTTYPE != 'Investment'")
    return [int(r["ACCOUNTID"]) for r in cur.fetchall()], "All Accounts"


class _CurrencyRateResolver:
    """Matches MMEX CurrencyHistoryModel::get_id_date_rate() with BASECONVRATE fallback."""

    def __init__(self, conn, settings: Dict[str, Any]):
        self.base_cur_id = int(settings.get("base_currency_id") or -1)
        info_upper = {k.upper(): v for k, v in (settings.get("infotable") or {}).items()}
        raw_use_hist = str(info_upper.get("USECURRENCYHISTORY", "1")).strip().lower()
        self.use_history = raw_use_hist not in ("0", "false", "no")

        self.base_rates: Dict[int, float] = {}
        self.history: Dict[int, List[Tuple[str, float]]] = {}
        self._history_dates: Dict[int, List[str]] = {}

        cur = conn.cursor()
        if _table_exists(cur, "CURRENCYFORMATS_V1"):
            cur.execute("SELECT CURRENCYID, BASECONVRATE FROM CURRENCYFORMATS_V1")
            for r in cur.fetchall():
                cid = int(r["CURRENCYID"])
                rate = float(r["BASECONVRATE"] or 1.0)
                self.base_rates[cid] = rate if rate > 0 else 1.0

        if self.use_history and _table_exists(cur, "CURRENCYHISTORY_V1"):
            cur.execute("SELECT CURRENCYID, CURRDATE, CURRVALUE FROM CURRENCYHISTORY_V1 ORDER BY CURRENCYID, CURRDATE ASC")
            grouped: Dict[int, List[Tuple[str, float]]] = defaultdict(list)
            for r in cur.fetchall():
                cid = int(r["CURRENCYID"])
                d_str = str(r["CURRDATE"] or "")[:10]
                val = float(r["CURRVALUE"] or 0)
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d_str) and val > 0:
                    grouped[cid].append((d_str, val))
            for cid, items in grouped.items():
                self.history[cid] = items
                self._history_dates[cid] = [d for d, _ in items]

    def get_rate(self, currency_id: Optional[int], tx_date: Optional[str] = None) -> float:
        if currency_id is None or currency_id <= 0 or currency_id == self.base_cur_id:
            return 1.0

        base_rate = self.base_rates.get(currency_id, 1.0)
        if not self.use_history:
            return base_rate

        hist = self.history.get(currency_id)
        if not hist:
            return base_rate

        target_str = (tx_date or date.today().isoformat())[:10]
        dates = self._history_dates[currency_id]
        idx = bisect_left(dates, target_str)
        if idx < len(dates) and dates[idx] == target_str:
            return hist[idx][1]
        if idx == 0:
            return hist[0][1]
        if idx >= len(hist):
            return hist[-1][1]

        try:
            target_d = date.fromisoformat(target_str)
            prev_d = date.fromisoformat(hist[idx - 1][0])
            next_d = date.fromisoformat(hist[idx][0])
            prev_days = (target_d - prev_d).days
            next_days = (next_d - target_d).days
            return hist[idx - 1][1] if prev_days <= next_days else hist[idx][1]
        except ValueError:
            return hist[-1][1]


def _load_category_fullnames(conn) -> Dict[int, str]:
    """Build CATEGID -> 'Parent:Child:...' lookup matching CategoryModel::get_id_fullname."""
    cur = conn.cursor()
    if not _table_exists(cur, "CATEGORY_V1"):
        return {}
    cur.execute("SELECT CATEGID, CATEGNAME, PARENTID FROM CATEGORY_V1")
    raw: Dict[int, Tuple[str, int]] = {}
    for r in cur.fetchall():
        cid = int(r["CATEGID"])
        name = str(r["CATEGNAME"] or "").strip()
        pid = int(r["PARENTID"]) if r["PARENTID"] is not None else -1
        raw[cid] = (name, pid)

    cache: Dict[int, str] = {}

    def resolve(cid: int, seen: Optional[set] = None) -> str:
        if cid in cache:
            return cache[cid]
        if cid not in raw:
            return "Uncategorized"
        seen = seen or set()
        if cid in seen:
            return raw[cid][0]
        seen.add(cid)
        name, pid = raw[cid]
        full = f"{resolve(pid, seen)}:{name}" if (pid > 0 and pid in raw) else name
        cache[cid] = full
        return full

    for cid in raw:
        resolve(cid)
    return cache


def _load_split_map(conn, table_name: str, fk_col: str) -> Dict[int, List[Tuple[int, float]]]:
    """Load split rows as fk_id -> [(CATEGID, SPLITTRANSAMOUNT), ...]."""
    cur = conn.cursor()
    if not _table_exists(cur, table_name):
        return {}
    cur.execute(f"SELECT {fk_col}, CATEGID, SPLITTRANSAMOUNT FROM {table_name}")
    splits: Dict[int, List[Tuple[int, float]]] = defaultdict(list)
    for r in cur.fetchall():
        fk = int(r[fk_col])
        cid = int(r["CATEGID"]) if r["CATEGID"] is not None else -1
        amt = float(r["SPLITTRANSAMOUNT"] or 0)
        splits[fk].append((cid, amt))
    return splits


def _last_day_of_next_month(d: date) -> date:
    nxt = _add_months(d.replace(day=1), 1)
    return date(nxt.year, nxt.month, calendar.monthrange(nxt.year, nxt.month)[1])


def _advance_schedule(d: date, repeats: int, x_val: int = 1) -> Optional[date]:
    """Advance date by one interval per MMEX _Repeat.cpp (codes 0..16, +100 auto-exec)."""
    code = repeats % 100
    if code == 0:
        return None
    if code == 1:
        return d + timedelta(days=7)
    if code == 2:
        return d + timedelta(days=14)
    if code == 3:
        return _add_months(d, 1)
    if code == 4:
        return _add_months(d, 2)
    if code == 5:
        return _add_months(d, 3)
    if code == 6:
        return _add_months(d, 6)
    if code == 7:
        return _add_months(d, 12)
    if code == 8:
        return _add_months(d, 4)
    if code == 9:
        return d + timedelta(days=28)
    if code == 10:
        return d + timedelta(days=1)
    if code in (11, 13):
        return d + timedelta(days=x_val) if x_val > 0 else None
    if code in (12, 14):
        return _add_months(d, x_val) if x_val > 0 else None
    if code == 15:
        return _last_day_of_next_month(d)
    if code == 16:
        last_d = _last_day_of_next_month(d)
        while last_d.weekday() >= 5:
            last_d -= timedelta(days=1)
        return last_d
    return None


def _expand_schedule_dates(
    start_date: date,
    repeats: int,
    num_occurrences: Optional[int],
    end_date: date,
) -> List[date]:
    """Expand BILLSDEPOSITS_V1 schedule dates matching MMEX Repeat::from_row / FlowReport.cpp."""
    if start_date > end_date:
        return []
    code = repeats % 100
    num = -1 if num_occurrences is None else int(num_occurrences)

    if code == 0:
        return [start_date]

    if code in (11, 12):
        # In X Days / In X Months: NUMOCCURRENCES stores X; fires twice (start_date and +X)
        dates = [start_date]
        nxt = _advance_schedule(start_date, repeats, x_val=num)
        if nxt and nxt > start_date and nxt <= end_date:
            dates.append(nxt)
        return dates

    if code in (13, 14):
        # Every X Days / Every X Months: NUMOCCURRENCES stores X; repeats indefinitely
        if num <= 0:
            return [start_date]
        x_val = num
        remaining = -1
    else:
        x_val = 1
        remaining = num if num > 0 else -1

    dates: List[date] = []
    occ_date = start_date
    guard = 0
    while occ_date <= end_date and guard < 2000:
        guard += 1
        dates.append(occ_date)
        if remaining == 1:
            break
        if remaining > 1:
            remaining -= 1
        nxt = _advance_schedule(occ_date, repeats, x_val=x_val)
        if nxt is None or nxt <= occ_date:
            break
        occ_date = nxt
    return dates


def _compute_flow_projection(
    conn,
    account_ids: List[int],
    forward_months: int,
    settings: Dict[str, Any],
) -> Tuple[float, List[Dict[str, Any]]]:
    """Compute MMEX FlowReport starting balance as of today + future transactions & BILLSDEPOSITS_V1 events."""
    cur = conn.cursor()
    today = date.today()
    today_iso = today.isoformat()
    end_date = _add_months(today, max(1, min(120, forward_months)))
    end_iso = end_date.isoformat()
    acct_set = set(account_ids)

    if not acct_set:
        return 0.0, []

    rate_resolver = _CurrencyRateResolver(conn, settings)
    cat_names = _load_category_fullnames(conn)

    acct_names: Dict[int, str] = {}
    acct_currencies: Dict[int, int] = {}
    placeholders = ",".join("?" for _ in acct_set)
    cur.execute(
        f"SELECT ACCOUNTID, ACCOUNTNAME, INITIALBAL, CURRENCYID FROM ACCOUNTLIST_V1 WHERE ACCOUNTID IN ({placeholders})",
        list(acct_set),
    )
    start_balance = 0.0
    for r in cur.fetchall():
        aid = int(r["ACCOUNTID"])
        cid = int(r["CURRENCYID"] or -1)
        acct_names[aid] = str(r["ACCOUNTNAME"] or "")
        acct_currencies[aid] = cid
        start_balance += float(r["INITIALBAL"] or 0) * rate_resolver.get_rate(cid, today_iso)

    # Also load all account names for transfer destination display
    cur.execute("SELECT ACCOUNTID, ACCOUNTNAME, CURRENCYID FROM ACCOUNTLIST_V1")
    for r in cur.fetchall():
        aid = int(r["ACCOUNTID"])
        acct_names.setdefault(aid, str(r["ACCOUNTNAME"] or ""))
        acct_currencies.setdefault(aid, int(r["CURRENCYID"] or -1))

    payee_names: Dict[int, str] = {}
    if _table_exists(cur, "PAYEE_V1"):
        cur.execute("SELECT PAYEEID, PAYEENAME FROM PAYEE_V1")
        for r in cur.fetchall():
            payee_names[int(r["PAYEEID"])] = str(r["PAYEENAME"] or "")

    trx_splits = _load_split_map(conn, "SPLITTRANSACTIONS_V1", "TRANSID")
    sched_splits = _load_split_map(conn, "BUDGETSPLITTRANSACTIONS_V1", "TRANSID")

    def _true_amount(
        aid: int,
        toid: int,
        tcode: str,
        amt: float,
        to_amt: float,
        tx_date: str,
    ) -> float:
        in_a = aid in acct_set
        in_b = toid in acct_set
        if in_a and in_b:
            return 0.0
        rate_a = rate_resolver.get_rate(acct_currencies.get(aid), tx_date)
        if tcode == "Withdrawal":
            return -amt * rate_a if in_a else 0.0
        if tcode == "Deposit":
            return amt * rate_a if in_a else 0.0
        if tcode == "Transfer":
            if toid < 0 or toid == aid:
                return 0.0
            if in_a:
                return -amt * rate_a
            rate_b = rate_resolver.get_rate(acct_currencies.get(toid), tx_date)
            return to_amt * rate_b
        return 0.0

    # Past & today transactions establish starting balance as of today; future transactions become events
    cur.execute(
        """
        SELECT TRANSID, ACCOUNTID, TOACCOUNTID, PAYEEID, CATEGID, TRANSCODE, TRANSAMOUNT, TOTRANSAMOUNT, TRANSDATE
        FROM CHECKINGACCOUNT_V1
        WHERE STATUS != 'V' AND IFNULL(DELETEDTIME, '') = '' AND substr(TRANSDATE, 1, 10) <= ?
        """,
        (end_iso,),
    )
    events: List[Dict[str, Any]] = []
    for r in cur.fetchall():
        tid = int(r["TRANSID"])
        aid = int(r["ACCOUNTID"])
        toid = int(r["TOACCOUNTID"]) if r["TOACCOUNTID"] is not None else -1
        pid = int(r["PAYEEID"]) if r["PAYEEID"] is not None else -1
        cid = int(r["CATEGID"]) if r["CATEGID"] is not None else -1
        tcode = str(r["TRANSCODE"] or "")
        amt = float(r["TRANSAMOUNT"] or 0)
        to_amt = float(r["TOTRANSAMOUNT"] or amt)
        tdate = str(r["TRANSDATE"] or "")[:10]

        in_a = aid in acct_set
        in_b = toid in acct_set
        if not in_a and not in_b:
            continue

        if tdate <= today_iso:
            # For today/past balance, exclude foreign-as-transfer (toid < 0 or toid == aid)
            if tcode == "Transfer" and (toid < 0 or toid == aid):
                continue
            start_balance += _true_amount(aid, toid, tcode, amt, to_amt, tdate)
            continue

        payee_label = f"> {acct_names.get(toid, '')}" if tcode == "Transfer" and toid > 0 else payee_names.get(pid, "")
        acct_label = acct_names.get(aid, "")
        sp_rows = trx_splits.get(tid)
        if sp_rows:
            for sp_cid, sp_amt in sp_rows:
                delta = _true_amount(aid, toid, tcode, sp_amt, sp_amt, tdate)
                events.append(
                    {
                        "date": tdate,
                        "amount": delta,
                        "account": acct_label,
                        "payee": payee_label,
                        "category": cat_names.get(sp_cid, ""),
                    }
                )
        else:
            delta = _true_amount(aid, toid, tcode, amt, to_amt, tdate)
            events.append(
                {
                    "date": tdate,
                    "amount": delta,
                    "account": acct_label,
                    "payee": payee_label,
                    "category": cat_names.get(cid, ""),
                }
            )

    # Expand scheduled recurring transactions from BILLSDEPOSITS_V1
    if _table_exists(cur, "BILLSDEPOSITS_V1"):
        cur.execute(
            """
            SELECT BDID, ACCOUNTID, TOACCOUNTID, PAYEEID, CATEGID, TRANSCODE, TRANSAMOUNT, TOTRANSAMOUNT,
                   NEXTOCCURRENCEDATE, REPEATS, NUMOCCURRENCES
            FROM BILLSDEPOSITS_V1
            WHERE COALESCE(STATUS, '') != 'V'
            """
        )
        for r in cur.fetchall():
            bdid = int(r["BDID"])
            aid = int(r["ACCOUNTID"])
            toid = int(r["TOACCOUNTID"]) if r["TOACCOUNTID"] is not None else -1
            pid = int(r["PAYEEID"]) if r["PAYEEID"] is not None else -1
            cid = int(r["CATEGID"]) if r["CATEGID"] is not None else -1
            tcode = str(r["TRANSCODE"] or "")
            amt = float(r["TRANSAMOUNT"] or 0)
            to_amt = float(r["TOTRANSAMOUNT"] or amt)
            next_str = str(r["NEXTOCCURRENCEDATE"] or "")[:10]
            repeats = int(r["REPEATS"] or 0)
            num_occ = int(r["NUMOCCURRENCES"] if r["NUMOCCURRENCES"] is not None else -1)

            in_a = aid in acct_set
            in_b = toid in acct_set
            if not in_a and not in_b:
                continue
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", next_str):
                continue

            occ_dates = _expand_schedule_dates(date.fromisoformat(next_str), repeats, num_occ, end_date)
            payee_label = f"> {acct_names.get(toid, '')}" if tcode == "Transfer" and toid > 0 else payee_names.get(pid, "")
            acct_label = acct_names.get(aid, "")
            sp_rows = sched_splits.get(bdid)

            for occ_date in occ_dates:
                occ_iso = occ_date.isoformat()
                if sp_rows:
                    for sp_cid, sp_amt in sp_rows:
                        delta = _true_amount(aid, toid, tcode, sp_amt, sp_amt, occ_iso)
                        events.append(
                            {
                                "date": occ_iso,
                                "amount": delta,
                                "account": acct_label,
                                "payee": payee_label,
                                "category": cat_names.get(sp_cid, ""),
                            }
                        )
                else:
                    delta = _true_amount(aid, toid, tcode, amt, to_amt, occ_iso)
                    events.append(
                        {
                            "date": occ_iso,
                            "amount": delta,
                            "account": acct_label,
                            "payee": payee_label,
                            "category": cat_names.get(cid, ""),
                        }
                    )

    events.sort(key=lambda e: e["date"])
    return start_balance, events


def _flow_report(
    conn,
    mode: str,
    account_filter: Optional[str],
    forward_months: int,
    show_chart: bool,
    settings: Dict[str, Any],
) -> str:
    months = max(1, min(120, forward_months))
    account_ids, acct_label = _resolve_accounts(conn, account_filter)
    start_bal, events = _compute_flow_projection(conn, account_ids, months, settings)
    cur = settings["base_currency"]
    date_fmt = settings["date_format"]

    today = date.today()
    end_date = _add_months(today, months)

    if mode == "transactions":
        cum = 0.0
        bal = start_bal
        trs = []
        labels = [today.isoformat()]
        series = [round(start_bal, 2)]
        for ev in events:
            diff = ev["amount"]
            cum += diff
            bal += diff
            labels.append(ev["date"])
            series.append(round(bal, 2))
            trs.append(
                f"<tr><td>{html.escape(format_mmex_date(ev['date'], date_fmt))}</td>"
                f"<td>{html.escape(ev['account'])}</td>"
                f"<td>{html.escape(ev['payee'])}</td>"
                f"<td>{html.escape(ev['category'])}</td>"
                f"<td class='money'>{html.escape(format_currency(diff, cur))}</td>"
                f"<td class='money'>{html.escape(format_currency(bal, cur))}</td>"
                f"<td class='money'>{html.escape(format_currency(cum, cur))}</td></tr>"
            )
        body = render_table(
            ["Date", "Account", "Payee", "Category", "Amount", "Balance", "Cumulative Difference"],
            "".join(trs),
        )
        title = f"Cash Flow - Transactions ({months} months)"
    elif mode == "monthly":
        by_month: Dict[str, float] = {}
        dt = today.replace(day=1)
        while dt < end_date:
            by_month[dt.isoformat()] = 0.0
            dt = _add_months(dt, 1)
        for ev in events:
            ym_first = f"{ev['date'][:7]}-01"
            by_month[ym_first] = by_month.get(ym_first, 0.0) + ev["amount"]

        cum = 0.0
        bal = start_bal
        trs = []
        labels = []
        series = []
        for ym_first in sorted(by_month.keys()):
            diff = by_month[ym_first]
            cum += diff
            bal += diff
            labels.append(ym_first)
            series.append(round(bal, 2))
            trs.append(
                f"<tr><td>{html.escape(ym_first)}</td>"
                f"<td class='money'>{html.escape(format_currency(bal, cur))}</td>"
                f"<td class='money'>{html.escape(format_currency(diff, cur))}</td>"
                f"<td class='money'>{html.escape(format_currency(cum, cur))}</td></tr>"
            )
        body = render_table(["Date", "Total", "Difference", "Cumulative Difference"], "".join(trs))
        title = f"Cash Flow - Monthly ({months} months)"
    else:
        by_day: Dict[str, float] = {}
        d = today
        while d < end_date:
            by_day[d.isoformat()] = 0.0
            d += timedelta(days=1)
        for ev in events:
            by_day[ev["date"]] = by_day.get(ev["date"], 0.0) + ev["amount"]

        cum = 0.0
        bal = start_bal
        trs = []
        labels = []
        series = []
        for d_iso in sorted(by_day.keys()):
            diff = by_day[d_iso]
            cum += diff
            bal += diff
            labels.append(d_iso)
            series.append(round(bal, 2))
            trs.append(
                f"<tr><td>{html.escape(d_iso)}</td>"
                f"<td class='money'>{html.escape(format_currency(bal, cur))}</td>"
                f"<td class='money'>{html.escape(format_currency(diff, cur))}</td>"
                f"<td class='money'>{html.escape(format_currency(cum, cur))}</td></tr>"
            )
        body = render_table(["Date", "Total", "Difference", "Cumulative Difference"], "".join(trs))
        title = f"Cash Flow - Daily ({months} months)"

    chart_cfg = build_mmex_chart(
        "LINE_DATETIME" if mode != "monthly" else "LINE",
        [{"name": "Projected Balance", "data": series}],
        labels=labels,
        colors=["#1e90ff"],
        currency=cur,
    )
    return render_report_document(
        title=title,
        subtitle=f"Accounts: {acct_label}",
        body_html=body,
        settings=settings,
        chart_config=chart_cfg,
        show_chart=show_chart,
    )


def _categories_monthly_over_time(
    conn,
    account_filter: Optional[str],
    month_shift: int,
    show_chart: bool,
    settings: Dict[str, Any],
) -> str:
    """MMEX mmReportCategoryOverTimePerformance: 12-month pivot grid + BARLINE chart."""
    cur = conn.cursor()
    base_cur = settings["base_currency"]
    date_fmt = settings["date_format"]
    start_day = int(settings.get("reporting_first_day") or 1)
    cal_day = min(max(1, start_day), 28)

    today = date.today()
    base_month = date(today.year, today.month, cal_day)
    if today < base_month:
        base_month = _add_months(base_month, -1)

    period_start = _add_months(base_month, -11 + month_shift)
    period_end = _add_months(period_start, 12) - timedelta(days=1)

    months_info: List[Tuple[str, str, str, str]] = []
    for i in range(12):
        ms = _add_months(period_start, i)
        me = _add_months(ms, 1) - timedelta(days=1)
        months_info.append(
            (
                ms.isoformat(),
                me.isoformat(),
                f"{ms.strftime('%b')}<br>{ms.year}",
                f"{ms.strftime('%B')} {ms.year}",
            )
        )

    account_ids, acct_label = _resolve_accounts(conn, account_filter)
    acct_sql = f"AND t.ACCOUNTID IN ({','.join('?' for _ in account_ids)})" if account_ids else ""
    d_sql, d_params = _date_clause(period_start.isoformat(), period_end.isoformat(), "t.TRANSDATE")
    params = account_ids + d_params

    rate_resolver = _CurrencyRateResolver(conn, settings)
    cat_names = _load_category_fullnames(conn)
    trx_splits = _load_split_map(conn, "SPLITTRANSACTIONS_V1", "TRANSID")

    cur.execute(
        f"""
        SELECT t.TRANSID, t.TRANSCODE, t.TRANSAMOUNT, t.TRANSDATE, t.CATEGID, a.CURRENCYID
        FROM CHECKINGACCOUNT_V1 t
        LEFT JOIN ACCOUNTLIST_V1 a ON t.ACCOUNTID = a.ACCOUNTID
        WHERE t.STATUS != 'V' AND IFNULL(t.DELETEDTIME, '') = '' AND t.TRANSCODE != 'Transfer'
              {acct_sql} {d_sql}
        """,
        params,
    )

    cat_grid: Dict[str, List[float]] = defaultdict(lambda: [0.0] * 12)
    for r in cur.fetchall():
        tcode = str(r["TRANSCODE"] or "")
        sign = 1.0 if tcode == "Deposit" else (-1.0 if tcode == "Withdrawal" else 0.0)
        if sign == 0.0:
            continue
        tdate = str(r["TRANSDATE"] or "")[:10]
        m_idx = next((idx for idx, (ms, me, _, _) in enumerate(months_info) if ms <= tdate <= me), None)
        if m_idx is None:
            continue
        rate = rate_resolver.get_rate(int(r["CURRENCYID"] or -1), tdate)
        tid = int(r["TRANSID"])
        sp_rows = trx_splits.get(tid)
        if sp_rows:
            for sp_cid, sp_amt in sp_rows:
                cname = cat_names.get(sp_cid, "Uncategorized")
                cat_grid[cname][m_idx] += sign * float(sp_amt) * rate
        else:
            cid = int(r["CATEGID"]) if r["CATEGID"] is not None else -1
            cname = cat_names.get(cid, "Uncategorized")
            cat_grid[cname][m_idx] += sign * float(r["TRANSAMOUNT"] or 0) * rate

    incomes = [0.0] * 12
    expenses = [0.0] * 12
    totals = [0.0] * 12
    trs = []
    for cname in sorted(cat_grid.keys(), key=str.lower):
        vals = cat_grid[cname]
        overall = sum(vals)
        if abs(overall) < 1e-9 and all(abs(v) < 1e-9 for v in vals):
            continue
        cells = "".join(
            f"<td class='money'>{html.escape(format_currency(v, base_cur))}</td>"
            for v in vals
        )
        trs.append(
            f"<tr><td>{html.escape(cname)}</td>{cells}"
            f"<td class='money'><strong>{html.escape(format_currency(overall, base_cur))}</strong></td></tr>"
        )
        for i, v in enumerate(vals):
            if v > 0:
                incomes[i] += v
            elif v < 0:
                expenses[i] += v
            totals[i] += v

    def _footer_row(label: str, arr: List[float], cls: str = "") -> str:
        ov = sum(arr)
        cells = "".join(
            f"<td class='money'>{html.escape(format_currency(v, base_cur))}</td>" for v in arr
        )
        return (
            f"<tr class='{cls}'><td><strong>{html.escape(label)}</strong></td>{cells}"
            f"<td class='money'><strong>{html.escape(format_currency(ov, base_cur))}</strong></td></tr>"
        )

    tfoot = (
        "<tfoot>"
        + _footer_row("Incomes", incomes)
        + _footer_row("Expenses", expenses)
        + _footer_row("Total", totals, "success")
        + "</tfoot>"
    )
    headers = ["Category"] + [m[2] for m in months_info] + ["Overall"]
    right_cols = set(headers[1:])
    body = render_table(headers, "".join(trs), tfoot, right_cols=right_cols)

    pos_series = [round(v, 2) for v in incomes]
    neg_series = [round(-v, 2) for v in expenses]
    diff_series = [round(t, 2) for t in totals]
    chart_cfg = build_mmex_chart(
        "BARLINE",
        [
            {"name": "Difference", "type": "line", "data": diff_series},
            {"name": "Income", "type": "column", "data": pos_series},
            {"name": "Expenses", "type": "column", "data": neg_series},
        ],
        labels=[m[3] for m in months_info],
        colors=[COLOR_DELTA, COLOR_CREDIT, COLOR_DEBIT],
        currency=base_cur,
    )
    return render_report_document(
        title="Category Income/Expenses",
        subtitle=f"Accounts: {acct_label}",
        body_html=body,
        settings=settings,
        chart_config=chart_cfg,
        show_chart=show_chart,
        date_heading=format_date_heading(period_start.isoformat(), period_end.isoformat(), date_fmt),
        start_day=start_day,
    )


def _categories_report(
    conn,
    mode: str,
    account_filter: Optional[str],
    begin_date: Optional[str],
    end_date: Optional[str],
    show_chart: bool,
    settings: Dict[str, Any],
    month_shift: int = 0,
) -> str:
    if mode == "monthly":
        return _categories_monthly_over_time(conn, account_filter, month_shift, show_chart, settings)

    cur = conn.cursor()
    base_cur = settings["base_currency"]
    date_fmt = settings["date_format"]
    start_day = int(settings.get("reporting_first_day") or 1)
    account_ids, acct_label = _resolve_accounts(conn, account_filter)
    acct_sql = f"AND t.ACCOUNTID IN ({','.join('?' for _ in account_ids)})" if account_ids else ""
    d_sql, d_params = _date_clause(begin_date, end_date, "t.TRANSDATE")
    params = account_ids + d_params

    rate_resolver = _CurrencyRateResolver(conn, settings)
    trx_splits = _load_split_map(conn, "SPLITTRANSACTIONS_V1", "TRANSID")

    # Load category hierarchy for parent:child totals matching CategoryReport.cpp
    cat_meta: Dict[int, Tuple[str, int]] = {}
    children_map: Dict[int, List[int]] = defaultdict(list)
    if _table_exists(cur, "CATEGORY_V1"):
        cur.execute("SELECT CATEGID, CATEGNAME, PARENTID FROM CATEGORY_V1 ORDER BY CATEGNAME COLLATE NOCASE")
        for cr in cur.fetchall():
            cid = int(cr["CATEGID"])
            pid = int(cr["PARENTID"]) if cr["PARENTID"] is not None else -1
            cat_meta[cid] = (str(cr["CATEGNAME"] or ""), pid)
            children_map[pid].append(cid)

    cur.execute(
        f"""
        SELECT
            t.TRANSID, t.TRANSCODE, t.TRANSAMOUNT, t.TRANSDATE, t.CATEGID, a.CURRENCYID
        FROM CHECKINGACCOUNT_V1 t
        LEFT JOIN ACCOUNTLIST_V1 a ON t.ACCOUNTID = a.ACCOUNTID
        WHERE t.STATUS != 'V' AND IFNULL(t.DELETEDTIME, '') = '' AND t.TRANSCODE != 'Transfer'
              {acct_sql} {d_sql}
        """,
        params,
    )

    direct_by_id: Dict[int, float] = defaultdict(float)
    for r in cur.fetchall():
        tcode = str(r["TRANSCODE"] or "")
        if mode == "goes" and tcode != "Withdrawal":
            continue
        if mode == "comes" and tcode != "Deposit":
            continue
        sign = 1.0 if tcode == "Deposit" else (-1.0 if tcode == "Withdrawal" else 0.0)
        if sign == 0.0:
            continue
        tdate = str(r["TRANSDATE"] or "")[:10]
        rate = rate_resolver.get_rate(int(r["CURRENCYID"] or -1), tdate)
        tid = int(r["TRANSID"])
        sp_rows = trx_splits.get(tid)
        if sp_rows:
            for sp_cid, sp_amt in sp_rows:
                direct_by_id[sp_cid if sp_cid in cat_meta else -1] += sign * float(sp_amt) * rate
        else:
            cid = int(r["CATEGID"]) if r["CATEGID"] is not None else -1
            direct_by_id[cid if cid in cat_meta else -1] += sign * float(r["TRANSAMOUNT"] or 0) * rate

    if mode == "goes":
        title = "Where the Money Goes"
    elif mode == "comes":
        title = "Where the Money Comes From"
    else:
        title = "Categories Summary"

    subtotals: Dict[int, float] = {}

    def _calc_sub(cid: int, seen: Optional[set] = None) -> float:
        if cid in subtotals:
            return subtotals[cid]
        seen = seen or set()
        if cid in seen:
            return 0.0
        seen.add(cid)
        val = direct_by_id.get(cid, 0.0)
        for ch_id in children_map.get(cid, []):
            val += _calc_sub(ch_id, seen)
        subtotals[cid] = val
        return val

    for cid in list(cat_meta.keys()):
        _calc_sub(cid)

    trs: List[str] = []
    exp_items: List[Tuple[str, float]] = []
    inc_items: List[Tuple[str, float]] = []
    cat_fullnames = _load_category_fullnames(conn)

    def _append_rows(cid: int, level: int, seen: set) -> None:
        if cid in seen:
            return
        seen.add(cid)
        direct = direct_by_id.get(cid, 0.0)
        sub = subtotals.get(cid, 0.0)
        if abs(direct) < 1e-9 and abs(sub) < 1e-9:
            return
        name = cat_meta[cid][0]
        full = cat_fullnames.get(cid, name)
        if direct < -1e-9:
            exp_items.append((full, direct))
        elif direct > 1e-9:
            inc_items.append((full, direct))

        pad = f" style='padding-left:{10 + level * 18}px;'" if level > 0 else ""
        amt_html = html.escape(format_currency(direct, base_cur)) if abs(direct) >= 1e-9 else ""
        tot_html = html.escape(format_currency(sub, base_cur)) if level == 0 or abs(sub - direct) >= 1e-9 else ""
        trs.append(
            f"<tr><td{pad}>{html.escape(name)}</td>"
            f"<td class='money'>{amt_html}</td>"
            f"<td class='money'><strong>{tot_html}</strong></td></tr>"
        )
        for ch_id in children_map.get(cid, []):
            _append_rows(ch_id, level + 1, seen)

    seen_ids: set = set()
    for root_id in children_map.get(-1, []):
        _append_rows(root_id, 0, seen_ids)
    uncat = direct_by_id.get(-1, 0.0)
    if abs(uncat) >= 1e-9:
        if uncat < 0:
            exp_items.append(("Uncategorized", uncat))
        else:
            inc_items.append(("Uncategorized", uncat))
        trs.append(
            f"<tr><td>Uncategorized</td><td class='money'>{html.escape(format_currency(uncat, base_cur))}</td>"
            f"<td class='money'><strong>{html.escape(format_currency(uncat, base_cur))}</strong></td></tr>"
        )

    grand_total = sum(direct_by_id.values())
    tfoot = (
        f"<tfoot><tr class='success'><td><strong>Total</strong></td><td></td>"
        f"<td class='money'><strong>{html.escape(format_currency(grand_total, base_cur))}</strong></td></tr></tfoot>"
    )

    charts: List[Dict[str, Any]] = []
    exp_items.sort(key=lambda kv: abs(kv[1]), reverse=True)
    inc_items.sort(key=lambda kv: abs(kv[1]), reverse=True)
    if mode in ("summary", "goes") and exp_items:
        charts.append(
            build_mmex_chart(
                "PIE",
                [v for _, v in exp_items],
                labels=[k for k, _ in exp_items],
                title="Expenses",
                currency=base_cur,
            )
        )
    if mode in ("summary", "comes") and inc_items:
        charts.append(
            build_mmex_chart(
                "PIE",
                [v for _, v in inc_items],
                labels=[k for k, _ in inc_items],
                title="Income",
                currency=base_cur,
            )
        )

    body = render_table(["Category", "Amount", "Total"], "".join(trs), tfoot, sortable=False)
    return render_report_document(
        title=title,
        subtitle=f"Accounts: {acct_label}",
        body_html=body,
        settings=settings,
        charts=charts,
        show_chart=show_chart,
        date_heading=format_date_heading(begin_date, end_date, date_fmt),
        start_day=start_day,
    )


def _forecast_report(conn, begin_date: Optional[str], end_date: Optional[str], settings: Dict[str, Any]) -> str:
    """MMEX ForecastReport.cpp: chart-only LINE_DATETIME plotting daily Deposit vs Withdrawal."""
    cur = conn.cursor()
    base_cur = settings["base_currency"]
    date_fmt = settings["date_format"]
    start_day = int(settings.get("reporting_first_day") or 1)
    d_sql, d_params = _date_clause(begin_date, end_date, "t.TRANSDATE")
    rate_resolver = _CurrencyRateResolver(conn, settings)

    cur.execute(
        f"""
        SELECT t.TRANSDATE, t.TRANSCODE, t.TRANSAMOUNT, a.CURRENCYID
        FROM CHECKINGACCOUNT_V1 t
        LEFT JOIN ACCOUNTLIST_V1 a ON t.ACCOUNTID = a.ACCOUNTID
        WHERE t.STATUS != 'V' AND IFNULL(t.DELETEDTIME, '') = '' AND t.TRANSCODE != 'Transfer' {d_sql}
        ORDER BY substr(t.TRANSDATE, 1, 10) ASC
        """,
        d_params,
    )

    by_day: Dict[str, List[float]] = defaultdict(lambda: [0.0, 0.0])
    for r in cur.fetchall():
        tdate = str(r["TRANSDATE"] or "")[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", tdate):
            continue
        tcode = str(r["TRANSCODE"] or "")
        rate = rate_resolver.get_rate(int(r["CURRENCYID"] or -1), tdate)
        amt = float(r["TRANSAMOUNT"] or 0) * rate
        if tcode == "Deposit":
            by_day[tdate][0] += amt
        elif tcode == "Withdrawal":
            by_day[tdate][1] += amt

    days = sorted(by_day.keys())
    chart_cfg = build_mmex_chart(
        "LINE_DATETIME",
        [
            {"name": "Deposit", "data": [round(by_day[d][0], 2) for d in days]},
            {"name": "Withdrawal", "data": [round(by_day[d][1], 2) for d in days]},
        ],
        labels=days,
        colors=[COLOR_CREDIT, COLOR_DEBIT],
        currency=base_cur,
    )
    return render_report_document(
        "Forecast",
        "",
        "",
        settings,
        chart_config=chart_cfg,
        show_chart=True,
        date_heading=format_date_heading(begin_date, end_date, date_fmt),
        start_day=start_day,
    )


def _income_vs_expenses(
    conn,
    monthly: bool,
    account_filter: Optional[str],
    begin_date: Optional[str],
    end_date: Optional[str],
    show_chart: bool,
    settings: Dict[str, Any],
) -> str:
    cur = conn.cursor()
    base_cur = settings["base_currency"]
    date_fmt = settings["date_format"]
    start_day = int(settings.get("reporting_first_day") or 1)
    account_ids, acct_label = _resolve_accounts(conn, account_filter)
    acct_sql = f"AND t.ACCOUNTID IN ({','.join('?' for _ in account_ids)})" if account_ids else ""
    d_sql, d_params = _date_clause(begin_date, end_date, "t.TRANSDATE")
    params = account_ids + d_params
    rate_resolver = _CurrencyRateResolver(conn, settings)

    cur.execute(
        f"""
        SELECT t.TRANSDATE, t.TRANSCODE, t.TRANSAMOUNT, a.CURRENCYID
        FROM CHECKINGACCOUNT_V1 t
        LEFT JOIN ACCOUNTLIST_V1 a ON t.ACCOUNTID = a.ACCOUNTID
        WHERE t.STATUS != 'V' AND IFNULL(t.DELETEDTIME, '') = '' AND t.TRANSCODE != 'Transfer'
              {acct_sql} {d_sql}
        ORDER BY t.TRANSDATE ASC
        """,
        params,
    )
    rows = cur.fetchall()
    date_heading = format_date_heading(begin_date, end_date, date_fmt)

    if monthly:
        by_period: Dict[str, List[float]] = defaultdict(lambda: [0.0, 0.0])
        for r in rows:
            tdate = str(r["TRANSDATE"] or "")[:10]
            ym = tdate[:7]
            tcode = str(r["TRANSCODE"] or "")
            rate = rate_resolver.get_rate(int(r["CURRENCYID"] or -1), tdate)
            amt = float(r["TRANSAMOUNT"] or 0) * rate
            if tcode == "Deposit":
                by_period[ym][0] += amt
            elif tcode == "Withdrawal":
                by_period[ym][1] += amt

        periods = sorted(by_period.keys())
        trs = []
        tot_in, tot_out, cum = 0.0, 0.0, 0.0
        inc_vals, exp_vals, diff_vals, cum_vals = [], [], [], []
        for p in periods:
            inc, exp = by_period[p]
            net = inc - exp
            tot_in += inc
            tot_out += exp
            cum += net
            inc_vals.append(round(inc, 2))
            exp_vals.append(round(exp, 2))
            diff_vals.append(round(net, 2))
            cum_vals.append(round(cum, 2))
            trs.append(
                f"<tr><td>{html.escape(p)}</td>"
                f"<td class='money'>{html.escape(format_currency(inc, base_cur))}</td>"
                f"<td class='money'>{html.escape(format_currency(-exp if exp else 0.0, base_cur))}</td>"
                f"<td class='money'>{html.escape(format_currency(net, base_cur))}</td>"
                f"<td class='money'>{html.escape(format_currency(cum, base_cur))}</td></tr>"
            )
        tfoot = (
            f"<tfoot><tr class='success'><td><strong>Total</strong></td>"
            f"<td class='money'><strong>{html.escape(format_currency(tot_in, base_cur))}</strong></td>"
            f"<td class='money'><strong>{html.escape(format_currency(-tot_out if tot_out else 0.0, base_cur))}</strong></td>"
            f"<td class='money'><strong>{html.escape(format_currency(tot_in - tot_out, base_cur))}</strong></td>"
            f"<td class='money'><strong>{html.escape(format_currency(cum, base_cur))}</strong></td></tr></tfoot>"
        )
        chart_cfg = build_mmex_chart(
            "BARLINE",
            [
                {"name": "Cumulative", "type": "line", "data": cum_vals},
                {"name": "Difference", "type": "line", "data": diff_vals},
                {"name": "Income", "type": "column", "data": inc_vals},
                {"name": "Expenses", "type": "column", "data": exp_vals},
            ],
            labels=periods,
            colors=[COLOR_PERF, COLOR_DELTA, COLOR_CREDIT, COLOR_DEBIT],
            currency=base_cur,
        )
        body = render_table(["Date", "Income", "Expenses", "Difference", "Cumulative"], "".join(trs), tfoot)
        return render_report_document(
            "Income vs. Expenses - Monthly",
            f"Accounts: {acct_label}",
            body,
            settings,
            chart_config=chart_cfg,
            show_chart=show_chart,
            date_heading=date_heading,
            start_day=start_day,
        )

    inc = 0.0
    exp = 0.0
    for r in rows:
        tdate = str(r["TRANSDATE"] or "")[:10]
        tcode = str(r["TRANSCODE"] or "")
        rate = rate_resolver.get_rate(int(r["CURRENCYID"] or -1), tdate)
        amt = float(r["TRANSAMOUNT"] or 0) * rate
        if tcode == "Deposit":
            inc += amt
        elif tcode == "Withdrawal":
            exp += amt
    net = inc - exp
    trs = (
        f"<tr><td>Income</td><td class='money'>{html.escape(format_currency(inc, base_cur))}</td></tr>"
        f"<tr><td>Expenses</td><td class='money'>{html.escape(format_currency(-exp if exp else 0.0, base_cur))}</td></tr>"
        f"<tr class='success'><td><strong>Difference</strong></td><td class='money'><strong>{html.escape(format_currency(net, base_cur))}</strong></td></tr>"
    )
    chart_cfg = build_mmex_chart(
        "BAR",
        [
            {"name": "Income", "data": [round(inc, 2)]},
            {"name": "Expenses", "data": [round(exp, 2)]},
        ],
        labels=["Summary"],
        colors=[COLOR_CREDIT, COLOR_DEBIT],
        currency=base_cur,
    )
    body = render_table(["Type", "Amount"], trs)
    return render_report_document(
        "Income vs. Expenses",
        f"Accounts: {acct_label}",
        body,
        settings,
        chart_config=chart_cfg,
        show_chart=True,
        date_heading=date_heading,
        start_day=start_day,
    )


def _my_usage(conn, begin_date: Optional[str], end_date: Optional[str], show_chart: bool, settings: Dict[str, Any]) -> str:
    """MMEX UsageReport.cpp: reads USAGE_V1 from mmexini.db3 and renders PIE + Reports/Frequency table."""
    date_fmt = settings["date_format"]
    start_day = int(settings.get("reporting_first_day") or 1)
    usage_by_module: Dict[str, int] = defaultdict(int)
    ini_note = ""

    with open_mmex_ini_readonly() as ini_conn:
        if ini_conn is None:
            ini_note = "<p style='margin:8px 10px;font-size:12px;color:#64748b;'>Usage history is stored in desktop MMEX's <code>mmexini.db3</code> (not currently loaded).</p>"
        else:
            icur = ini_conn.cursor()
            if _table_exists(icur, "USAGE_V1"):
                d_sql, d_params = _date_clause(begin_date, end_date, "USAGEDATE")
                icur.execute(f"SELECT USAGEDATE, JSONCONTENT FROM USAGE_V1 WHERE 1=1 {d_sql}", d_params)
                for row in icur.fetchall():
                    raw_json = row["JSONCONTENT"]
                    if not raw_json:
                        continue
                    try:
                        doc = json.loads(raw_json)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    usage_arr = doc.get("usage") if isinstance(doc, dict) else None
                    if not isinstance(usage_arr, list):
                        continue
                    for item in usage_arr:
                        if not isinstance(item, dict):
                            continue
                        module = str(item.get("module") or "").strip()
                        name = str(item.get("name") or "").strip()
                        seconds = item.get("seconds")
                        if not module or not name or not isinstance(seconds, (int, float)):
                            continue
                        key = f"{module} / {name}"
                        usage_by_module[key] += 1

    if not usage_by_module:
        usage_by_module["Empty value"] = 0

    sorted_usage = sorted(usage_by_module.items(), key=lambda kv: (-kv[1], kv[0].lower()))
    chart_cfg = build_mmex_chart(
        "PIE",
        [v for _, v in sorted_usage],
        labels=[k for k, _ in sorted_usage],
        title="Reports",
        precision=0,
    )
    trs = "".join(
        f"<tr><td>{html.escape(k)}</td><td class='text-right'>{v}</td></tr>"
        for k, v in sorted(usage_by_module.items(), key=lambda kv: kv[0].lower())
    )
    body = render_table(["Reports", "Frequency"], trs, sortable=False) + ini_note
    return render_report_document(
        "MMEX Usage Frequency",
        "",
        body,
        settings,
        chart_config=chart_cfg,
        show_chart=show_chart,
        date_heading=format_date_heading(begin_date, end_date, date_fmt),
        start_day=start_day,
    )


def _payees_report(conn, begin_date: Optional[str], end_date: Optional[str], show_chart: bool, settings: Dict[str, Any]) -> str:
    cur = conn.cursor()
    base_cur = settings["base_currency"]
    date_fmt = settings["date_format"]
    start_day = int(settings.get("reporting_first_day") or 1)
    d_sql, d_params = _date_clause(begin_date, end_date, "t.TRANSDATE")
    rate_resolver = _CurrencyRateResolver(conn, settings)
    trx_splits = _load_split_map(conn, "SPLITTRANSACTIONS_V1", "TRANSID")

    cur.execute(
        f"""
        SELECT
            t.TRANSID,
            COALESCE(p.PAYEENAME, 'Unknown') AS PAYEE,
            t.TRANSCODE,
            t.TRANSAMOUNT,
            t.TRANSDATE,
            a.CURRENCYID
        FROM CHECKINGACCOUNT_V1 t
        LEFT JOIN PAYEE_V1 p ON t.PAYEEID = p.PAYEEID
        LEFT JOIN ACCOUNTLIST_V1 a ON t.ACCOUNTID = a.ACCOUNTID
        WHERE t.STATUS != 'V' AND IFNULL(t.DELETEDTIME, '') = '' AND t.TRANSCODE != 'Transfer' {d_sql}
        """,
        d_params,
    )
    by_payee: Dict[str, List[float]] = {}
    for r in cur.fetchall():
        pname = str(r["PAYEE"])
        tdate = str(r["TRANSDATE"] or "")[:10]
        tcode = str(r["TRANSCODE"] or "")
        rate = rate_resolver.get_rate(int(r["CURRENCYID"] or -1), tdate)
        tid = int(r["TRANSID"])
        sp_rows = trx_splits.get(tid)
        amt = sum(float(sp_amt) for _, sp_amt in sp_rows) * rate if sp_rows else float(r["TRANSAMOUNT"] or 0) * rate
        entry = by_payee.setdefault(pname, [0.0, 0.0])
        if tcode == "Deposit":
            entry[0] += amt
        elif tcode == "Withdrawal":
            entry[1] += amt

    # Table ordered by net_flow ascending (PayeeReport.cpp:128-136)
    table_payees = sorted(by_payee.items(), key=lambda kv: (kv[1][0] - kv[1][1], kv[0].lower()))
    # Pie ordered by abs(net_flow) descending, all payees included (no "Other" grouping)
    pie_payees = sorted(
        [(pname, vals[0] - vals[1]) for pname, vals in by_payee.items() if abs(vals[0] - vals[1]) >= 1e-9],
        key=lambda kv: (-abs(kv[1]), kv[0].lower()),
    )

    tot_in = sum(v[0] for _, v in table_payees)
    tot_out = sum(v[1] for _, v in table_payees)
    trs = [
        f"<tr><td>{html.escape(pname)}</td>"
        f"<td class='money'>{html.escape(format_currency(vals[0], base_cur))}</td>"
        f"<td class='money'>{html.escape(format_currency(-vals[1] if vals[1] else 0.0, base_cur))}</td>"
        f"<td class='money'>{html.escape(format_currency(vals[0] - vals[1], base_cur))}</td></tr>"
        for pname, vals in table_payees
    ]
    tfoot = (
        f"<tfoot><tr class='success'><td><strong>Total</strong></td>"
        f"<td class='money'><strong>{html.escape(format_currency(tot_in, base_cur))}</strong></td>"
        f"<td class='money'><strong>{html.escape(format_currency(-tot_out if tot_out else 0.0, base_cur))}</strong></td>"
        f"<td class='money'><strong>{html.escape(format_currency(tot_in - tot_out, base_cur))}</strong></td></tr></tfoot>"
    )
    chart_cfg = build_mmex_chart(
        "PIE",
        [v for _, v in pie_payees],
        labels=[k for k, _ in pie_payees],
        title="Payees",
        currency=base_cur,
    )
    body = render_table(["Payee", "Incomes", "Expenses", "Net flow"], "".join(trs), tfoot)
    return render_report_document(
        "Payees",
        "",
        body,
        settings,
        chart_config=chart_cfg,
        show_chart=show_chart,
        date_heading=format_date_heading(begin_date, end_date, date_fmt),
        start_day=start_day,
    )


def _summary_of_accounts(
    conn,
    period: str,
    account_filter: Optional[str],
    begin_date: Optional[str],
    end_date: Optional[str],
    show_chart: bool,
    settings: Dict[str, Any],
    view_mode: Optional[str] = None,
) -> str:
    """MMEX BalanceReport: Monthly/Yearly historical balance pivot grid + STACKEDBARLINE."""
    cur = conn.cursor()
    base_cur = settings["base_currency"]
    date_fmt = settings["date_format"]
    start_day = int(settings.get("reporting_first_day") or 1)
    account_ids, acct_label = _resolve_accounts(conn, account_filter)
    rate_resolver = _CurrencyRateResolver(conn, settings)
    by_accounts = (view_mode or "account_types").strip().lower() == "accounts"

    today = date.today()
    s_iso = (begin_date or "").strip()
    e_iso = (end_date or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", e_iso):
        e_date = today
    else:
        e_date = date.fromisoformat(e_iso)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s_iso):
        s_date = _add_months(e_date, -60 if period == "Yearly" else -12)
    else:
        s_date = date.fromisoformat(s_iso)
    if s_date > e_date:
        s_date = e_date

    # Build period-end checkpoint dates matching BalanceReport.cpp
    checkpoints: List[Tuple[str, str]] = []
    if period == "Yearly":
        for yr in range(s_date.year, e_date.year + 1):
            d = min(date(yr, 12, 31), e_date)
            if d >= s_date:
                checkpoints.append((d.isoformat(), str(yr)))
    else:
        cursor_m = s_date.replace(day=1)
        while cursor_m <= e_date:
            last_dom = date(cursor_m.year, cursor_m.month, calendar.monthrange(cursor_m.year, cursor_m.month)[1])
            d = min(last_dom, e_date)
            checkpoints.append((d.isoformat(), d.strftime("%b %Y")))
            cursor_m = _add_months(cursor_m, 1)
    if not checkpoints:
        checkpoints.append((e_date.isoformat(), e_date.strftime("%Y-%m-%d")))

    acct_set = set(account_ids)
    placeholders = ",".join("?" for _ in acct_set) if acct_set else "-1"
    cur.execute(
        f"""
        SELECT ACCOUNTID, ACCOUNTNAME, ACCOUNTTYPE, INITIALBAL, CURRENCYID
        FROM ACCOUNTLIST_V1
        WHERE ACCOUNTID IN ({placeholders})
        ORDER BY ACCOUNTTYPE COLLATE NOCASE, ACCOUNTNAME COLLATE NOCASE
        """,
        list(acct_set) if acct_set else [],
    )
    accts = [dict(r) for r in cur.fetchall()]
    max_cp = checkpoints[-1][0]

    tx_by_acct: Dict[int, List[Tuple[str, float]]] = defaultdict(list)
    if acct_set:
        cur.execute(
            """
            SELECT ACCOUNTID, TOACCOUNTID, TRANSCODE, TRANSAMOUNT, TOTRANSAMOUNT, substr(TRANSDATE, 1, 10) AS TDATE
            FROM CHECKINGACCOUNT_V1
            WHERE STATUS != 'V' AND IFNULL(DELETEDTIME, '') = '' AND substr(TRANSDATE, 1, 10) <= ?
            ORDER BY TDATE ASC
            """,
            (max_cp,),
        )
        for r in cur.fetchall():
            aid = int(r["ACCOUNTID"])
            toid = int(r["TOACCOUNTID"]) if r["TOACCOUNTID"] is not None else -1
            tcode = str(r["TRANSCODE"] or "")
            amt = float(r["TRANSAMOUNT"] or 0)
            to_amt = float(r["TOTRANSAMOUNT"] or amt)
            tdate = str(r["TDATE"] or "")
            if tcode == "Deposit" and aid in acct_set:
                tx_by_acct[aid].append((tdate, amt))
            elif tcode == "Withdrawal" and aid in acct_set:
                tx_by_acct[aid].append((tdate, -amt))
            elif tcode == "Transfer":
                if aid in acct_set:
                    tx_by_acct[aid].append((tdate, -amt))
                if toid in acct_set and toid != aid:
                    tx_by_acct[toid].append((tdate, to_amt))

    if by_accounts:
        col_keys = [str(a["ACCOUNTNAME"]) for a in accts]
    else:
        col_keys = list(dict.fromkeys(str(a["ACCOUNTTYPE"]) for a in accts))

    series_data: Dict[str, List[float]] = {k: [] for k in col_keys}
    bal_line: List[float] = []
    trs = []
    for cp_iso, cp_label in checkpoints:
        row_vals: Dict[str, float] = {k: 0.0 for k in col_keys}
        for a in accts:
            aid = int(a["ACCOUNTID"])
            bal = float(a["INITIALBAL"] or 0)
            for tdate, delta in tx_by_acct.get(aid, []):
                if tdate <= cp_iso:
                    bal += delta
                else:
                    break
            rate = rate_resolver.get_rate(int(a["CURRENCYID"] or -1), cp_iso)
            key = str(a["ACCOUNTNAME"]) if by_accounts else str(a["ACCOUNTTYPE"])
            row_vals[key] += bal * rate

        tot = sum(row_vals.values())
        bal_line.append(round(tot, 2))
        cells = "".join(
            f"<td class='money'>{html.escape(format_currency(row_vals[k], base_cur))}</td>"
            for k in col_keys
        )
        for k in col_keys:
            series_data[k].append(round(row_vals[k], 2))
        trs.append(
            f"<tr><td>{html.escape(format_mmex_date(cp_iso, date_fmt))}</td>{cells}"
            f"<td class='money'><strong>{html.escape(format_currency(tot, base_cur))}</strong></td></tr>"
        )

    chart_series = [{"name": k, "type": "column", "data": series_data[k]} for k in col_keys]
    chart_series.append({"name": "Balance", "type": "line", "data": bal_line})
    chart_cfg = build_mmex_chart(
        "STACKEDBARLINE",
        chart_series,
        labels=[lbl for _, lbl in checkpoints],
        currency=base_cur,
    )
    headers = ["Date"] + col_keys + ["Balance"]
    body = render_table(headers, "".join(trs), right_cols=set(headers[1:]))
    return render_report_document(
        f"Accounts Balance - {period} Report",
        f"Accounts: {acct_label}",
        body,
        settings,
        chart_config=chart_cfg,
        show_chart=show_chart,
        date_heading=format_date_heading(begin_date, end_date, date_fmt),
        start_day=start_day,
    )


def _budget_report(conn, title: str, show_chart: bool, settings: Dict[str, Any]) -> str:
    cur = conn.cursor()
    base_cur = settings["base_currency"]
    if not _table_exists(cur, "BUDGETTABLE_V1"):
        return render_report_document(title, "", "<div class='shadow'><p>No budget entries configured.</p></div>", settings, show_chart=False)
    cur.execute(
        """
        SELECT COALESCE(c.CATEGNAME, 'Uncategorized') AS CATEGORY, ROUND(SUM(b.AMOUNT), 2) AS BUDGET
        FROM BUDGETTABLE_V1 b
        LEFT JOIN CATEGORY_V1 c ON b.CATEGID = c.CATEGID
        GROUP BY b.CATEGID
        ORDER BY CATEGORY
        """
    )
    rows = cur.fetchall()
    trs = [
        f"<tr><td>{html.escape(str(r['CATEGORY']))}</td><td class='money'>{html.escape(format_currency(float(r['BUDGET'] or 0), base_cur))}</td></tr>"
        for r in rows
    ]
    chart_cfg = {
        "chart": {"type": "bar", "height": 280},
        "series": [{"name": "Budget", "data": [round(float(r["BUDGET"] or 0), 2) for r in rows]}],
        "xaxis": {"categories": [str(r["CATEGORY"]) for r in rows]},
    }
    body = render_table(["Category", "Budget"], "".join(trs))
    return render_report_document(title, "", body, settings, chart_cfg, show_chart)


def _stocks_report(conn, title: str, settings: Dict[str, Any]) -> str:
    cur = conn.cursor()
    base_cur = settings["base_currency"]
    if not _table_exists(cur, "STOCK_V1"):
        return render_report_document(title, "", "<div class='shadow'><p>No stock holdings found.</p></div>", settings, show_chart=False)
    cur.execute("SELECT STOCKNAME, SYMBOL, NUMSHARES, CURRENTPRICE, ROUND(NUMSHARES * CURRENTPRICE, 2) AS VALUE FROM STOCK_V1 ORDER BY STOCKNAME")
    rows = cur.fetchall()
    trs = [
        f"<tr><td>{html.escape(str(r['STOCKNAME'] or ''))}</td><td>{html.escape(str(r['SYMBOL'] or ''))}</td>"
        f"<td class='text-right'>{float(r['NUMSHARES'] or 0):,.4f}</td>"
        f"<td class='money'>{html.escape(format_currency(float(r['VALUE'] or 0), base_cur))}</td></tr>"
        for r in rows
    ]
    body = render_table(["Stock", "Symbol", "Shares", "Value"], "".join(trs))
    return render_report_document(title, "", body, settings, show_chart=False)


NATIVE_REPORT_HANDLERS = {
    "cash-flow-daily": lambda conn, b, e, a, fm, ch, s, ms, vm: _flow_report(conn, "daily", a, fm, ch, s),
    "cash-flow-monthly": lambda conn, b, e, a, fm, ch, s, ms, vm: _flow_report(conn, "monthly", a, fm, ch, s),
    "cash-flow-transactions": lambda conn, b, e, a, fm, ch, s, ms, vm: _flow_report(conn, "transactions", a, fm, ch, s),
    "categories-monthly": lambda conn, b, e, a, fm, ch, s, ms, vm: _categories_report(conn, "monthly", a, b, e, ch, s, ms),
    "categories-summary": lambda conn, b, e, a, fm, ch, s, ms, vm: _categories_report(conn, "summary", a, b, e, ch, s),
    "categories-goes": lambda conn, b, e, a, fm, ch, s, ms, vm: _categories_report(conn, "goes", a, b, e, ch, s),
    "categories-comes": lambda conn, b, e, a, fm, ch, s, ms, vm: _categories_report(conn, "comes", a, b, e, ch, s),
    "forecast": lambda conn, b, e, a, fm, ch, s, ms, vm: _forecast_report(conn, b, e, s),
    "income-vs-expenses": lambda conn, b, e, a, fm, ch, s, ms, vm: _income_vs_expenses(conn, False, a, b, e, ch, s),
    "income-vs-expenses-monthly": lambda conn, b, e, a, fm, ch, s, ms, vm: _income_vs_expenses(conn, True, a, b, e, ch, s),
    "my-usage": lambda conn, b, e, a, fm, ch, s, ms, vm: _my_usage(conn, b, e, ch, s),
    "payees": lambda conn, b, e, a, fm, ch, s, ms, vm: _payees_report(conn, b, e, ch, s),
    "summary-accounts-monthly": lambda conn, b, e, a, fm, ch, s, ms, vm: _summary_of_accounts(conn, "Monthly", a, b, e, ch, s, vm),
    "summary-accounts-yearly": lambda conn, b, e, a, fm, ch, s, ms, vm: _summary_of_accounts(conn, "Yearly", a, b, e, ch, s, vm),
    "budget-performance": lambda conn, b, e, a, fm, ch, s, ms, vm: _budget_report(conn, "Budget Performance", False, s),
    "budget-category-summary": lambda conn, b, e, a, fm, ch, s, ms, vm: _budget_report(conn, "Budget Category Summary", ch, s),
    "stocks-report": lambda conn, b, e, a, fm, ch, s, ms, vm: _stocks_report(conn, "Stocks Report", s),
    "stocks-summary": lambda conn, b, e, a, fm, ch, s, ms, vm: _stocks_report(conn, "Summary of Stocks", s),
}


def _evaluate_db_conditions(conn) -> Dict[str, bool]:
    cur = conn.cursor()
    has_budgets = False
    if _table_exists(cur, "BUDGETYEAR_V1"):
        cur.execute("SELECT COUNT(*) FROM BUDGETYEAR_V1")
        has_budgets = int(cur.fetchone()[0]) > 0

    has_investments = False
    if _table_exists(cur, "ACCOUNTLIST_V1"):
        cur.execute("SELECT COUNT(*) FROM ACCOUNTLIST_V1 WHERE ACCOUNTTYPE = 'Investment'")
        has_investments = int(cur.fetchone()[0]) > 0

    return {"has_budgets": has_budgets, "has_investments": has_investments}


def build_visible_native_tree(
    conn,
    manifest: Dict[str, Any],
    hidden_reports: List[str],
    infotable: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Filter the extracted MMEX native report tree by DB conditions and HIDDEN_REPORTS."""
    conditions = _evaluate_db_conditions(conn)
    hidden_lower = {h.strip().lower() for h in hidden_reports if h.strip()}
    info = infotable or {}

    visible: List[Dict[str, Any]] = []
    for node in manifest.get("tree", []):
        cond = node.get("condition")
        if cond and not conditions.get(cond, False):
            continue
        hidden_key = (node.get("hidden_key") or node.get("name") or "").strip().lower()
        if hidden_key in hidden_lower:
            continue
        mmex_id = node.get("mmex_report_id")
        visible.append(
            {
                "id": node.get("id"),
                "name": node.get("name"),
                "clickable": bool(node.get("clickable", False)),
                "params": node.get("params", []),
                "mmex_report_id": mmex_id,
                "saved_defaults": extract_saved_report_defaults(info, mmex_id) if mmex_id is not None else {},
                "children": [
                    {
                        "id": ch.get("id"),
                        "name": ch.get("name"),
                        "params": ch.get("params", []),
                        "mmex_report_id": ch.get("mmex_report_id"),
                        "saved_defaults": (
                            extract_saved_report_defaults(info, ch.get("mmex_report_id"))
                            if ch.get("mmex_report_id") is not None
                            else {}
                        ),
                    }
                    for ch in node.get("children", [])
                    if (ch.get("name") or "").strip().lower() not in hidden_lower
                ],
            }
        )
    return visible


def render_native_report(
    conn,
    report_id: str,
    begin_date: Optional[str] = None,
    end_date: Optional[str] = None,
    account: Optional[str] = None,
    forward_months: int = 12,
    chart: Optional[str] = None,
    month_shift: int = 0,
    view_mode: Optional[str] = None,
) -> Optional[str]:
    handler = NATIVE_REPORT_HANDLERS.get(report_id)
    if handler is None:
        return None
    settings = load_db_settings(conn)
    show_chart = (chart or "show").strip().lower() != "hide"
    return handler(conn, begin_date, end_date, account, forward_months, show_chart, settings, month_shift, view_mode)
