import calendar
import html
import json
import math
import re
from bisect import bisect_left
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

from app.db import open_mmex_ini_readonly
from app.html_builder import (
    COLOR_CREDIT,
    COLOR_DEBIT,
    COLOR_DELTA,
    COLOR_PERF,
    build_mmex_chart,
    date_cell,
    format_currency,
    format_date_heading,
    money_cell,
    month_cell,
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


def _build_drilldown_url(
    category_id: Optional[int] = None,
    include_subcategories: bool = False,
    payee_id: Optional[int] = None,
    account: Optional[str] = None,
    begin_date: Optional[str] = None,
    end_date: Optional[str] = None,
    trans_code: Optional[str] = None,
    trans_id: Optional[int] = None,
) -> str:
    params: Dict[str, str] = {}
    if category_id is not None and category_id > 0:
        params["category_id"] = str(category_id)
        if include_subcategories:
            params["include_subcategories"] = "true"
    if payee_id is not None and payee_id > 0:
        params["payee_id"] = str(payee_id)
    if account and account != "all":
        params["account"] = account
    if begin_date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", begin_date.strip()):
        params["begin_date"] = begin_date.strip()
    if end_date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", end_date.strip()):
        params["end_date"] = end_date.strip()
    if trans_code in ("Deposit", "Withdrawal"):
        params["trans_code"] = trans_code
    if trans_id is not None and trans_id > 0:
        params["trans_id"] = str(trans_id)
    qs = urlencode(params)
    return f"/api/reports/native/transaction-details?{qs}" if qs else "/api/reports/native/transaction-details"


def _add_months(d: date, months: int) -> date:
    total = (d.year * 12 + (d.month - 1)) + months
    year, month_idx = divmod(total, 12)
    month = month_idx + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def _resolve_accounts(
    conn,
    account_filter: Optional[str],
    include_investment: bool = False,
    include_closed: bool = False,
) -> Tuple[List[int], str]:
    """Resolve account filter ('all', 'open', 'favorites', or account_id) -> (account_ids, label)."""
    cur = conn.cursor()
    if not _table_exists(cur, "ACCOUNTLIST_V1"):
        return [], "All Accounts"

    inv_clause = "" if include_investment else " AND ACCOUNTTYPE != 'Investment'"
    mode = (account_filter or "all").strip().lower()
    if mode == "favorites":
        cur.execute(f"SELECT ACCOUNTID FROM ACCOUNTLIST_V1 WHERE STATUS = 'Open'{inv_clause} AND UPPER(FAVORITEACCT) = 'TRUE'")
        return [int(r["ACCOUNTID"]) for r in cur.fetchall()], "Favorite Accounts"
    if mode == "open":
        cur.execute(f"SELECT ACCOUNTID FROM ACCOUNTLIST_V1 WHERE STATUS = 'Open'{inv_clause}")
        return [int(r["ACCOUNTID"]) for r in cur.fetchall()], "Open Accounts"
    if mode.isdigit():
        aid = int(mode)
        cur.execute("SELECT ACCOUNTID, ACCOUNTNAME FROM ACCOUNTLIST_V1 WHERE ACCOUNTID = ?", (aid,))
        row = cur.fetchone()
        if row:
            return [int(row["ACCOUNTID"])], str(row["ACCOUNTNAME"])

    closed_clause = "1=1" if include_closed else "STATUS != 'Closed'"
    cur.execute(f"SELECT ACCOUNTID FROM ACCOUNTLIST_V1 WHERE {closed_clause}{inv_clause}")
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
        "LINE_DATETIME",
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

    account_ids, acct_label = _resolve_accounts(conn, account_filter, include_investment=True)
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
    cat_id_by_name: Dict[str, int] = {}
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
                cat_id_by_name.setdefault(cname, sp_cid if sp_cid in cat_names else -1)
                cat_grid[cname][m_idx] += sign * float(sp_amt) * rate
        else:
            cid = int(r["CATEGID"]) if r["CATEGID"] is not None else -1
            cname = cat_names.get(cid, "Uncategorized")
            cat_id_by_name.setdefault(cname, cid if cid in cat_names else -1)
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
        cid = cat_id_by_name.get(cname, -1)
        if cid > 0:
            cat_url = _build_drilldown_url(
                category_id=cid,
                account=account_filter,
                begin_date=period_start.isoformat(),
                end_date=period_end.isoformat(),
            )
            cat_cell = f"<a class='drill-link' href='{html.escape(cat_url)}'>{html.escape(cname)}</a>"
        else:
            cat_cell = html.escape(cname)

        cell_parts = []
        for idx, v in enumerate(vals):
            formatted = html.escape(format_currency(v, base_cur))
            if cid > 0 and abs(v) >= 1e-9:
                ms, me, _, _ = months_info[idx]
                m_url = _build_drilldown_url(
                    category_id=cid,
                    account=account_filter,
                    begin_date=ms,
                    end_date=me,
                )
                cell_parts.append(
                    f"<td class='money' sorttable_customkey='{v:.6f}'><a class='drill-link' href='{html.escape(m_url)}'>{formatted}</a></td>"
                )
            else:
                cell_parts.append(money_cell(v, base_cur))
        cells = "".join(cell_parts)
        trs.append(
            f"<tr><td>{cat_cell}</td>{cells}"
            f"{money_cell(overall, base_cur, bold=True)}</tr>"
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
    account_ids, acct_label = _resolve_accounts(conn, account_filter, include_investment=True)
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
    trans_code_filter = None

    def _matches_mode(val: float) -> bool:
        if mode == "goes":
            return val < -1e-9
        if mode == "comes":
            return val > 1e-9
        return abs(val) >= 1e-9

    def _has_visible_child(cid: int) -> bool:
        for ch_id in children_map.get(cid, []):
            if _matches_mode(direct_by_id.get(ch_id, 0.0)) or _matches_mode(subtotals.get(ch_id, 0.0)):
                return True
        return False

    def _append_rows(cid: int, level: int, row_pid: str, seen: set) -> None:
        if cid in seen:
            return
        seen.add(cid)
        direct = direct_by_id.get(cid, 0.0)
        sub = subtotals.get(cid, 0.0)
        if not _matches_mode(direct) and not _matches_mode(sub):
            return
        name = cat_meta[cid][0]
        full = cat_fullnames.get(cid, name)
        if direct < -1e-9:
            exp_items.append((full, direct))
        elif direct > 1e-9:
            inc_items.append((full, direct))

        row_id = f"{row_pid}{cid}." if row_pid != "0." else f"{cid}."
        indent = "&nbsp;&nbsp;&nbsp;&nbsp;" * level
        has_children = _has_visible_child(cid)
        is_group = (level == 0) or has_children

        if is_group and _matches_mode(sub):
            trs.append(
                f"<tr class='toggle' data-row-id='{row_id}' data-row-pid='{row_pid}'>"
                f"<td>{indent}<a>+&nbsp;{html.escape(name)}</a></td>"
                f"<td></td>"
                f"{money_cell(sub, base_cur)}</tr>"
            )

        if _matches_mode(direct):
            leaf_indent = f"{indent}&nbsp;&nbsp;&nbsp;&nbsp;" if is_group else indent
            leaf_pid = row_id if is_group else row_pid
            cls_attr = " class='xtoggle'" if (level > 0 or is_group) else ""
            drill_url = _build_drilldown_url(
                category_id=cid,
                account=account_filter,
                begin_date=begin_date,
                end_date=end_date,
                trans_code=trans_code_filter,
            )
            trs.append(
                f"<tr{cls_attr} data-row-id='{row_id}' data-row-pid='{leaf_pid}'>"
                f"<td>{leaf_indent}<a class='drill-link' href='{html.escape(drill_url)}'>{html.escape(name)}</a></td>"
                f"{money_cell(direct, base_cur)}"
                f"<td></td></tr>"
            )

        for ch_id in children_map.get(cid, []):
            _append_rows(ch_id, level + 1, row_id, seen)

    seen_ids: set = set()
    for root_id in children_map.get(-1, []):
        _append_rows(root_id, 0, "0.", seen_ids)
    uncat = direct_by_id.get(-1, 0.0)
    if abs(uncat) >= 1e-9:
        if uncat < 0:
            exp_items.append(("Uncategorized", uncat))
        else:
            inc_items.append(("Uncategorized", uncat))
        trs.append(
            f"<tr data-row-id='0.' data-row-pid='0.'><td>Uncategorized</td>"
            f"<td class='money'>{html.escape(format_currency(uncat, base_cur))}</td>"
            f"<td class='money'><strong>{html.escape(format_currency(uncat, base_cur))}</strong></td></tr>"
        )

    tot_exp = sum(v for v in direct_by_id.values() if v < 0)
    tot_inc = sum(v for v in direct_by_id.values() if v > 0)
    grand_total = tot_exp + tot_inc
    if mode == "summary":
        tfoot = (
            "<tfoot>"
            f"<tr><td><strong>Total Expenses:</strong></td><td></td><td class='money'><strong>{html.escape(format_currency(tot_exp, base_cur))}</strong></td></tr>"
            f"<tr><td><strong>Total Income:</strong></td><td></td><td class='money'><strong>{html.escape(format_currency(tot_inc, base_cur))}</strong></td></tr>"
            f"<tr class='success'><td><strong>Grand Total:</strong></td><td></td><td class='money'><strong>{html.escape(format_currency(grand_total, base_cur))}</strong></td></tr>"
            "</tfoot>"
        )
    else:
        tfoot = (
            f"<tfoot><tr class='success'><td><strong>Grand Total:</strong></td><td></td>"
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

    toggle_bar = (
        "<div class='toggle-bar'>"
        "<button type='button' onclick='collapseAllToggles()'>Collapse All</button>"
        "<button type='button' onclick='expandAllToggles()'>Expand All</button>"
        "</div>"
    )
    body = toggle_bar + render_table(["Category", "Amount", "Total"], "".join(trs), tfoot, sortable=False)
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
    account_ids, acct_label = _resolve_accounts(conn, account_filter, include_investment=True)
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
                f"<tr><td sorttable_customkey='{html.escape(p)}'>{html.escape(p)}</td>"
                f"{money_cell(inc, base_cur)}"
                f"{money_cell(-exp if exp else 0.0, base_cur)}"
                f"{money_cell(net, base_cur)}"
                f"{money_cell(cum, base_cur)}</tr>"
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
            COALESCE(t.PAYEEID, -1) AS PAYEEID,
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
    payee_id_map: Dict[str, int] = {}
    for r in cur.fetchall():
        pname = str(r["PAYEE"])
        pid = int(r["PAYEEID"]) if r["PAYEEID"] is not None else -1
        payee_id_map.setdefault(pname, pid)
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
    trs = []
    for pname, vals in table_payees:
        pid = payee_id_map.get(pname, -1)
        if pid > 0:
            p_url = _build_drilldown_url(payee_id=pid, begin_date=begin_date, end_date=end_date)
            p_cell = f"<a class='drill-link' href='{html.escape(p_url)}'>{html.escape(pname)}</a>"
        else:
            p_cell = html.escape(pname)
        trs.append(
            f"<tr><td>{p_cell}</td>"
            f"{money_cell(vals[0], base_cur)}"
            f"{money_cell(-vals[1] if vals[1] else 0.0, base_cur)}"
            f"{money_cell(vals[0] - vals[1], base_cur)}</tr>"
        )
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


def _compute_stock_account_balance(conn, account_id: int, is_open: bool, cp_iso: str) -> float:
    """Compute Investment account stock market balance at cp_iso matching StockModel::calculate_account_balance."""
    cur = conn.cursor()
    if not _table_exists(cur, "STOCK_V1"):
        return 0.0
    cur.execute(
        "SELECT STOCKID, SYMBOL, NUMSHARES, PURCHASEDATE, PURCHASEPRICE FROM STOCK_V1 WHERE HELDAT = ?",
        (account_id,),
    )
    stocks = cur.fetchall()
    if not stocks:
        return 0.0

    hist_by_sym: Dict[str, List[Tuple[str, float]]] = defaultdict(list)
    if _table_exists(cur, "STOCKHISTORY_V1"):
        cur.execute("SELECT SYMBOL, DATE, VALUE FROM STOCKHISTORY_V1 ORDER BY SYMBOL, DATE DESC")
        for hr in cur.fetchall():
            d_str = str(hr["DATE"] or "")[:10]
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d_str):
                hist_by_sym[str(hr["SYMBOL"] or "")].append((d_str, float(hr["VALUE"] or 0)))

    has_links = _table_exists(cur, "TRANSLINK_V1") and _table_exists(cur, "SHAREINFO_V1")
    total = 0.0
    for st in stocks:
        sid = int(st["STOCKID"])
        sym = str(st["SYMBOL"] or "")
        pdate = str(st["PURCHASEDATE"] or "")[:10]
        pprice = float(st["PURCHASEPRICE"] or 0)
        prev_date: Optional[str] = None
        prev_price = 0.0
        next_date: Optional[str] = None
        for hd, hval in hist_by_sym.get(sym, []):
            if hd == cp_iso:
                prev_date, prev_price, next_date = hd, hval, hd
                break
            if hd < cp_iso:
                prev_date, prev_price = hd, hval
                break
            next_date = hd
        if prev_date is None and pdate and pdate <= cp_iso:
            prev_date, prev_price = pdate, pprice
        if next_date is None and is_open:
            next_date = prev_date
        if prev_date is None or next_date is None:
            continue
        if pdate and (prev_date < pdate or next_date < pdate):
            continue

        num_shares = 0.0
        linked = False
        if has_links:
            cur.execute(
                """
                SELECT si.SHARENUMBER
                FROM TRANSLINK_V1 tl
                JOIN CHECKINGACCOUNT_V1 t ON t.TRANSID = tl.CHECKINGACCOUNTID
                JOIN SHAREINFO_V1 si ON si.CHECKINGACCOUNTID = tl.CHECKINGACCOUNTID
                WHERE tl.LINKTYPE = 'Stock' AND tl.LINKRECORDID = ?
                  AND IFNULL(t.DELETEDTIME, '') = '' AND substr(t.TRANSDATE, 1, 10) <= ?
                """,
                (sid, cp_iso),
            )
            link_rows = cur.fetchall()
            if link_rows:
                linked = True
                num_shares = sum(float(lr["SHARENUMBER"] or 0) for lr in link_rows)
        if not linked and (not pdate or pdate <= cp_iso):
            num_shares = float(st["NUMSHARES"] or 0)
        total += num_shares * prev_price
    return total


def _compute_assets_balance(conn, cp_iso: str, rate_resolver: _CurrencyRateResolver) -> float:
    """Compute total ASSETS_V1 value at cp_iso matching AssetModel::get_data_value_date."""
    cur = conn.cursor()
    if not _table_exists(cur, "ASSETS_V1"):
        return 0.0
    cur.execute(
        "SELECT ASSETID, STARTDATE, VALUE, VALUECHANGE, VALUECHANGERATE, CURRENCYID FROM ASSETS_V1"
    )
    assets = cur.fetchall()
    if not assets:
        return 0.0
    has_links = _table_exists(cur, "TRANSLINK_V1")
    cp_d = date.fromisoformat(cp_iso)
    total = 0.0
    for ar in assets:
        sdate_str = str(ar["STARTDATE"] or "")[:10]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", sdate_str) and cp_iso < sdate_str:
            continue
        change_type = str(ar["VALUECHANGE"] or "None")
        daily_rate = float(ar["VALUECHANGERATE"] or 0) / 36500.0
        cid = int(ar["CURRENCYID"] or -1) if "CURRENCYID" in ar.keys() and ar["CURRENCYID"] is not None else -1
        rate = rate_resolver.get_rate(cid, cp_iso)

        def _apply_change(val: float, from_d: date, to_d: date) -> float:
            days = (to_d - from_d).days
            if change_type == "Appreciates":
                return val * math.exp(daily_rate * days)
            if change_type == "Depreciates":
                return val * math.exp(-daily_rate * days)
            return val

        has_any_link = False
        linked_rows = []
        if has_links:
            cur.execute(
                "SELECT 1 FROM TRANSLINK_V1 WHERE LINKTYPE = 'Asset' AND LINKRECORDID = ? LIMIT 1",
                (int(ar["ASSETID"]),),
            )
            has_any_link = cur.fetchone() is not None
            if has_any_link:
                cur.execute(
                    """
                    SELECT t.ACCOUNTID, t.TOACCOUNTID, t.TRANSCODE, t.TRANSAMOUNT, t.TOTRANSAMOUNT,
                           substr(t.TRANSDATE, 1, 10) AS TDATE, a.CURRENCYID AS ACUR
                    FROM TRANSLINK_V1 tl
                    JOIN CHECKINGACCOUNT_V1 t ON t.TRANSID = tl.CHECKINGACCOUNTID
                    LEFT JOIN ACCOUNTLIST_V1 a ON a.ACCOUNTID = t.ACCOUNTID
                    WHERE tl.LINKTYPE = 'Asset' AND tl.LINKRECORDID = ?
                      AND IFNULL(t.DELETEDTIME, '') = '' AND substr(t.TRANSDATE, 1, 10) <= ?
                    ORDER BY substr(t.TRANSDATE, 1, 10) ASC, t.TRANSID ASC
                    """,
                    (int(ar["ASSETID"]), cp_iso),
                )
                linked_rows = cur.fetchall()

        if has_any_link:
            market = 0.0
            last_d: Optional[date] = None
            for lr in linked_rows:
                td_str = str(lr["TDATE"] or "")[:10]
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", td_str):
                    continue
                td = date.fromisoformat(td_str)
                if last_d is not None and last_d < td:
                    market = _apply_change(market, last_d, td)
                last_d = td
                tcode = str(lr["TRANSCODE"] or "")
                amt = float(lr["TRANSAMOUNT"] or 0)
                if tcode == "Transfer" and lr["ACCOUNTID"] == lr["TOACCOUNTID"]:
                    market = float(lr["TOTRANSAMOUNT"] or amt)
                else:
                    flow = amt if tcode == "Deposit" else (-amt if tcode == "Withdrawal" else -amt)
                    acur_rate = rate_resolver.get_rate(int(lr["ACUR"] or -1), td_str)
                    market += -(flow * acur_rate)
            if last_d is not None:
                market = _apply_change(market, last_d, cp_d)
            total += market * rate
        else:
            val = float(ar["VALUE"] or 0)
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", sdate_str):
                val = _apply_change(val, date.fromisoformat(sdate_str), cp_d)
            total += val * rate
    return total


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
    account_ids, acct_label = _resolve_accounts(conn, account_filter, include_investment=True, include_closed=True)
    rate_resolver = _CurrencyRateResolver(conn, settings)
    by_accounts = (view_mode or "account_types").strip().lower() == "accounts"

    today = date.today()
    s_iso = (begin_date or "").strip()
    e_iso = (end_date or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", e_iso):
        e_date = today
    else:
        e_date = min(date.fromisoformat(e_iso), today)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s_iso):
        s_date = date(1970, 1, 1)
    else:
        s_date = date.fromisoformat(s_iso)

    acct_set = set(account_ids)
    placeholders = ",".join("?" for _ in acct_set) if acct_set else "-1"
    cur.execute("PRAGMA table_info(ACCOUNTLIST_V1)")
    acct_cols = {str(r[1]).upper() for r in cur.fetchall()}
    init_date_sel = "INITIALDATE" if "INITIALDATE" in acct_cols else "'' AS INITIALDATE"
    cur.execute(
        f"""
        SELECT ACCOUNTID, ACCOUNTNAME, ACCOUNTTYPE, STATUS, INITIALBAL, {init_date_sel}, CURRENCYID
        FROM ACCOUNTLIST_V1
        WHERE ACCOUNTID IN ({placeholders})
        ORDER BY ACCOUNTTYPE COLLATE NOCASE, ACCOUNTNAME COLLATE NOCASE
        """,
        list(acct_set) if acct_set else [],
    )
    accts = [dict(r) for r in cur.fetchall()]

    # BalanceReport.cpp:207-208: skip leading periods before earliest account INITIALDATE
    open_dates = [
        date.fromisoformat(str(a["INITIALDATE"])[:10])
        for a in accts
        if a.get("INITIALDATE") and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(a["INITIALDATE"])[:10])
    ]
    if open_dates:
        earliest_open = min(open_dates)
        if s_date < earliest_open:
            s_date = earliest_open
    if s_date > e_date:
        s_date = e_date

    # Build period-end checkpoints stepping back from Dec 31 / month-end (BalanceReport.cpp:211-226)
    checkpoints: List[Tuple[str, str, int, int]] = []
    if period == "Yearly":
        cp = date(e_date.year, 12, 31)
        while s_date <= cp:
            checkpoints.append((cp.isoformat(), str(cp.year), cp.year, cp.month))
            cp = date(cp.year - 1, 12, 31)
    else:
        cp = date(e_date.year, e_date.month, calendar.monthrange(e_date.year, e_date.month)[1])
        while s_date <= cp:
            checkpoints.append((cp.isoformat(), f"{cp.strftime('%B')} {cp.year}", cp.year, cp.month))
            prev_m = _add_months(cp.replace(day=1), -1)
            cp = date(prev_m.year, prev_m.month, calendar.monthrange(prev_m.year, prev_m.month)[1])
    checkpoints.reverse()
    if not checkpoints:
        cp = date(e_date.year, 12, 31) if period == "Yearly" else date(e_date.year, e_date.month, calendar.monthrange(e_date.year, e_date.month)[1])
        lbl = str(cp.year) if period == "Yearly" else f"{cp.strftime('%B')} {cp.year}"
        checkpoints.append((cp.isoformat(), lbl, cp.year, cp.month))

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

    include_assets = (account_filter or "all").strip().lower() in ("all", "open", "")
    has_assets_table = include_assets and _table_exists(cur, "ASSETS_V1")

    type_label_map = {
        "Checking": "Bank Accounts",
        "Credit Card": "Credit Card Accounts",
        "Cash": "Cash Accounts",
        "Loan": "Loan Accounts",
        "Term": "Term Accounts",
        "Investment": "Stock Portfolios",
        "Shares": "Share Accounts",
        "Asset": "Assets",
    }
    nav_type_order = ["Checking", "Credit Card", "Cash", "Loan", "Term", "Investment", "Shares", "Asset"]

    if by_accounts:
        col_keys = [str(a["ACCOUNTNAME"]) for a in accts]
        if has_assets_table:
            col_keys.append("Assets")
    else:
        present_types = {str(a["ACCOUNTTYPE"]) for a in accts}
        col_keys = [type_label_map[t] for t in nav_type_order if t in present_types]
        for t in dict.fromkeys(str(a["ACCOUNTTYPE"]) for a in accts):
            lbl = type_label_map.get(t, t)
            if lbl not in col_keys:
                col_keys.append(lbl)
        if has_assets_table and "Assets" not in col_keys:
            col_keys.append("Assets")

    series_data: Dict[str, List[float]] = {k: [] for k in col_keys}
    bal_line: List[float] = []
    cp_rows: List[Tuple[int, int, Dict[str, float], float]] = []
    for cp_iso, _, cp_yr, cp_mo in checkpoints:
        row_vals: Dict[str, float] = {k: 0.0 for k in col_keys}
        for a in accts:
            aid = int(a["ACCOUNTID"])
            open_iso = str(a.get("INITIALDATE") or "")[:10]
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", open_iso) and cp_iso < open_iso:
                continue
            bal = float(a["INITIALBAL"] or 0)
            for tdate, delta in tx_by_acct.get(aid, []):
                if tdate <= cp_iso:
                    bal += delta
                else:
                    break
            if str(a["ACCOUNTTYPE"]) == "Investment":
                bal += _compute_stock_account_balance(conn, aid, str(a["STATUS"] or "") == "Open", cp_iso)
            rate = rate_resolver.get_rate(int(a["CURRENCYID"] or -1), cp_iso)
            atype = str(a["ACCOUNTTYPE"])
            key = str(a["ACCOUNTNAME"]) if by_accounts else type_label_map.get(atype, atype)
            row_vals[key] += bal * rate

        if has_assets_table:
            row_vals["Assets"] += _compute_assets_balance(conn, cp_iso, rate_resolver)

        tot = sum(row_vals.values())
        bal_line.append(round(tot, 2))
        for k in col_keys:
            series_data[k].append(round(row_vals[k], 2))
        cp_rows.append((cp_yr, cp_mo, row_vals, tot))

    # Hide all-zero columns/series matching BalanceReport.cpp:290-303
    visible_keys = [k for k in col_keys if any(abs(v) >= 1e-9 for v in series_data[k])]

    trs = []
    for cp_yr, cp_mo, row_vals, tot in cp_rows:
        date_td = f"<td sorttable_customkey='{cp_yr}'>{cp_yr}</td>" if period == "Yearly" else month_cell(cp_yr, cp_mo)
        cells = "".join(money_cell(row_vals[k], base_cur) for k in visible_keys)
        trs.append(f"<tr>{date_td}{cells}{money_cell(tot, base_cur, bold=True)}</tr>")

    chart_series = [{"name": k, "type": "column", "data": series_data[k]} for k in visible_keys]
    chart_series.append({"name": "Balance", "type": "line", "data": bal_line})
    chart_cfg = build_mmex_chart(
        "STACKEDBARLINE",
        chart_series,
        labels=[lbl for _, lbl, _, _ in checkpoints],
        currency=base_cur,
    )
    headers = ["Date"] + visible_keys + ["Balance"]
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
        SELECT COALESCE(b.CATEGID, -1) AS CATEGID, COALESCE(c.CATEGNAME, 'Uncategorized') AS CATEGORY, ROUND(SUM(b.AMOUNT), 2) AS BUDGET
        FROM BUDGETTABLE_V1 b
        LEFT JOIN CATEGORY_V1 c ON b.CATEGID = c.CATEGID
        GROUP BY b.CATEGID
        ORDER BY CATEGORY
        """
    )
    rows = cur.fetchall()
    trs = []
    for r in rows:
        cid = int(r["CATEGID"]) if r["CATEGID"] is not None else -1
        cname = str(r["CATEGORY"])
        if cid > 0:
            b_url = _build_drilldown_url(category_id=cid, include_subcategories=True)
            c_cell = f"<a class='drill-link' href='{html.escape(b_url)}'>{html.escape(cname)}</a>"
        else:
            c_cell = html.escape(cname)
        trs.append(
            f"<tr><td>{c_cell}</td>{money_cell(float(r['BUDGET'] or 0), base_cur)}</tr>"
        )
    chart_cfg = build_mmex_chart(
        "BAR",
        [{"name": "Budget", "data": [round(float(r["BUDGET"] or 0), 2) for r in rows]}],
        labels=[str(r["CATEGORY"]) for r in rows],
        currency=base_cur,
    )
    body = render_table(["Category", "Budget"], "".join(trs))
    return render_report_document(title, "", body, settings, chart_cfg, show_chart)


def _stocks_report(conn, title: str, settings: Dict[str, Any]) -> str:
    """Render MMEX StocksReport: portfolio-grouped 10-column summary with Realized/Unrealized G/L & totals."""
    cur = conn.cursor()
    base_cur = settings["base_currency"]
    date_fmt = settings.get("date_format", "%Y-%m-%d")
    if not _table_exists(cur, "STOCK_V1"):
        return render_report_document(title, "", "<div class='shadow'><p>No stock holdings found.</p></div>", settings, show_chart=False)

    has_acct = _table_exists(cur, "ACCOUNTLIST_V1")
    has_cur = _table_exists(cur, "CURRENCYFORMATS_V1")
    if has_acct and has_cur:
        cur.execute(
            """
            SELECT s.*, a.ACCOUNTNAME, a.CURRENCYID,
                   c.PFX_SYMBOL, c.SFX_SYMBOL, c.DECIMAL_POINT, c.GROUP_SEPARATOR, c.SCALE
            FROM STOCK_V1 s
            LEFT JOIN ACCOUNTLIST_V1 a ON a.ACCOUNTID = s.HELDAT
            LEFT JOIN CURRENCYFORMATS_V1 c ON c.CURRENCYID = a.CURRENCYID
            ORDER BY COALESCE(a.ACCOUNTNAME, '') COLLATE NOCASE, s.STOCKID ASC
            """
        )
    else:
        cur.execute("SELECT *, '' AS ACCOUNTNAME, -1 AS CURRENCYID, NULL AS SCALE FROM STOCK_V1 ORDER BY STOCKID ASC")
    rows = cur.fetchall()

    # Precompute realized gain/loss from TRANSLINK_V1 + SHAREINFO_V1
    realized_by_stock: Dict[int, float] = {}
    if _table_exists(cur, "TRANSLINK_V1") and _table_exists(cur, "SHAREINFO_V1") and _table_exists(cur, "CHECKINGACCOUNT_V1"):
        cur.execute("PRAGMA table_info(CHECKINGACCOUNT_V1)")
        del_clause = "AND IFNULL(t.DELETEDTIME, '') = ''" if any(str(c[1]).upper() == "DELETEDTIME" for c in cur.fetchall()) else ""
        cur.execute(
            f"""
            SELECT tl.LINKRECORDID AS STOCKID, si.SHARENUMBER, si.SHAREPRICE, si.SHARECOMMISSION
            FROM TRANSLINK_V1 tl
            JOIN CHECKINGACCOUNT_V1 t ON t.TRANSID = tl.CHECKINGACCOUNTID
            JOIN SHAREINFO_V1 si ON si.CHECKINGACCOUNTID = t.TRANSID
            WHERE tl.LINKTYPE = 'Stock' AND IFNULL(t.STATUS, '') != 'V' {del_clause}
            ORDER BY tl.LINKRECORDID, substr(t.TRANSDATE, 1, 10) ASC, t.TRANSID ASC
            """
        )
        trades_by_sid: Dict[int, List[Tuple[float, float, float]]] = defaultdict(list)
        for tr in cur.fetchall():
            trades_by_sid[int(tr["STOCKID"])].append(
                (float(tr["SHARENUMBER"] or 0.0), float(tr["SHAREPRICE"] or 0.0), float(tr["SHARECOMMISSION"] or 0.0))
            )
        for sid, trs in trades_by_sid.items():
            tot_sh = 0.0
            tot_cost = 0.0
            avg_p = 0.0
            rg = 0.0
            for num, price, comm in trs:
                if num > 0:
                    tot_sh += num
                    tot_cost += num * price + comm
                    avg_p = (tot_cost / tot_sh) if tot_sh > 1e-9 else 0.0
                elif num < 0:
                    sold = min(-num, tot_sh) if tot_sh > 0 else -num
                    rg += sold * (price - avg_p) - comm
                    tot_sh = max(0.0, tot_sh - sold)
                    tot_cost = tot_sh * avg_p
            realized_by_stock[sid] = rg

    rate_resolver = _CurrencyRateResolver(conn, settings)
    today_iso = date.today().isoformat()

    grouped: Dict[str, List[Any]] = defaultdict(list)
    for r in rows:
        grouped[str(r["ACCOUNTNAME"] or "Portfolio")].append(r)

    trs: List[str] = []
    grand_realized = 0.0
    grand_unrealized = 0.0
    grand_value = 0.0

    for port_name, port_rows in grouped.items():
        trs.append(f"<tr class='active'><td colspan='10'><strong>{html.escape(port_name)}</strong></td></tr>")
        port_realized = 0.0
        port_unrealized = 0.0
        port_value = 0.0
        for r in port_rows:
            sid = int(r["STOCKID"])
            row_cur = (
                {k: r[k] for k in ("PFX_SYMBOL", "SFX_SYMBOL", "DECIMAL_POINT", "GROUP_SEPARATOR", "SCALE")}
                if r["SCALE"] is not None
                else base_cur
            )
            row_cur_4 = dict(row_cur)
            row_cur_4["SCALE"] = 10000

            shares = float(r["NUMSHARES"] or 0.0)
            p_price = float(r["PURCHASEPRICE"] or 0.0)
            c_price = float(r["CURRENTPRICE"] or 0.0)
            comm = float(r["COMMISSION"] or 0.0)
            t_cost = float(r["VALUE"]) if ("VALUE" in r.keys() and r["VALUE"] is not None) else (shares * p_price + comm)
            c_val = shares * c_price
            unrealized = c_val - t_cost
            realized = realized_by_stock.get(sid, 0.0)

            rate = rate_resolver.get_rate(int(r["CURRENCYID"] or -1), today_iso)
            port_realized += realized * rate
            port_unrealized += unrealized * rate
            port_value += c_val * rate

            p_date = str(r["PURCHASEDATE"] or "")[:10]
            sh_disp = f"{shares:g}" if abs(shares - round(shares)) < 1e-6 else f"{shares:,.4f}"
            trs.append(
                f"<tr>"
                f"<td>{html.escape(str(r['STOCKNAME'] or ''))}</td>"
                f"<td>{html.escape(str(r['SYMBOL'] or ''))}</td>"
                f"<td sorttable_customkey='{html.escape(p_date)}'>{html.escape(format_mmex_date(p_date, date_fmt))}</td>"
                f"<td class='money' sorttable_customkey='{shares:.6f}'>{html.escape(sh_disp)}</td>"
                f"{money_cell(t_cost, row_cur_4, with_symbol=True)}"
                f"{money_cell(c_price, row_cur_4, with_symbol=True)}"
                f"{money_cell(comm, row_cur_4, with_symbol=True)}"
                f"{money_cell(realized, row_cur, with_symbol=True)}"
                f"{money_cell(unrealized, row_cur, with_symbol=True)}"
                f"{money_cell(c_val, row_cur, with_symbol=True)}"
                f"</tr>"
            )
        grand_realized += port_realized
        grand_unrealized += port_unrealized
        grand_value += port_value
        trs.append(
            f"<tr class='success'>"
            f"<td><strong>Total:</strong></td><td colspan='6'></td>"
            f"{money_cell(port_realized, base_cur, bold=True, with_symbol=True)}"
            f"{money_cell(port_unrealized, base_cur, bold=True, with_symbol=True)}"
            f"{money_cell(port_value, base_cur, bold=True, with_symbol=True)}"
            f"</tr>"
        )

    tfoot = (
        f"<tfoot><tr class='success'>"
        f"<td><strong>Grand Total:</strong></td><td colspan='6'></td>"
        f"{money_cell(grand_realized, base_cur, bold=True, with_symbol=True)}"
        f"{money_cell(grand_unrealized, base_cur, bold=True, with_symbol=True)}"
        f"{money_cell(grand_value, base_cur, bold=True, with_symbol=True)}"
        f"</tr></tfoot>"
    )
    headers = [
        "Name", "Symbol", "Purchase Date", "Quantity", "Total Cost",
        "Current Price", "Commission", "Realized Gain/Loss", "Unrealized Gain/Loss", "Current Value",
    ]
    body = render_table(headers, "".join(trs), footer_html=tfoot, right_cols=set(headers[3:]))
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

    flow_default_months = {
        "cash-flow-daily": 6,
        "cash-flow-monthly": 120,
        "cash-flow-transactions": 24,
    }

    def _defaults_for(nid: Optional[str], mid: Optional[int]) -> Dict[str, Any]:
        sd = extract_saved_report_defaults(info, mid) if mid is not None else {}
        if nid in flow_default_months and "forward_months" not in sd:
            sd["forward_months"] = flow_default_months[nid]
        return sd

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
                "saved_defaults": _defaults_for(node.get("id"), mmex_id),
                "children": [
                    {
                        "id": ch.get("id"),
                        "name": ch.get("name"),
                        "params": ch.get("params", []),
                        "mmex_report_id": ch.get("mmex_report_id"),
                        "saved_defaults": _defaults_for(ch.get("id"), ch.get("mmex_report_id")),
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


def _collect_category_subtree(conn, root_cat_id: int) -> set:
    cur = conn.cursor()
    if not _table_exists(cur, "CATEGORY_V1"):
        return {root_cat_id}
    cur.execute("SELECT CATEGID, PARENTID FROM CATEGORY_V1")
    children: Dict[int, List[int]] = defaultdict(list)
    for r in cur.fetchall():
        pid = int(r["PARENTID"]) if r["PARENTID"] is not None else -1
        children[pid].append(int(r["CATEGID"]))

    result = set()
    stack = [root_cat_id]
    while stack:
        cid = stack.pop()
        if cid in result:
            continue
        result.add(cid)
        stack.extend(children.get(cid, []))
    return result


def render_transaction_details(
    conn,
    category_id: Optional[int] = None,
    include_subcategories: bool = False,
    payee_id: Optional[int] = None,
    account: Optional[str] = None,
    begin_date: Optional[str] = None,
    end_date: Optional[str] = None,
    trans_code: Optional[str] = None,
    trans_id: Optional[int] = None,
) -> Optional[str]:
    """MMEX TrxFilter::getHTML() + single-transaction read-only detail card with nested drill-down."""
    settings = load_db_settings(conn)
    cur = conn.cursor()
    base_cur = settings["base_currency"]
    date_fmt = settings["date_format"]
    start_day = int(settings.get("reporting_first_day") or 1)
    rate_resolver = _CurrencyRateResolver(conn, settings)
    cat_fullnames = _load_category_fullnames(conn)
    trx_splits = _load_split_map(conn, "SPLITTRANSACTIONS_V1", "TRANSID")

    back_bar = "<div class='toggle-bar'><a class='back-link' href='javascript:history.back()'>&laquo; Back</a></div>"

    # 1. Single-transaction detail card (?trans_id=...)
    if trans_id is not None:
        cur.execute(
            """
            SELECT
                t.*, a.ACCOUNTNAME, a.CURRENCYID,
                COALESCE(p.PAYEENAME, '') AS PAYEENAME,
                ta.ACCOUNTNAME AS TOACCOUNTNAME,
                c.PFX_SYMBOL, c.SFX_SYMBOL, c.DECIMAL_POINT, c.GROUP_SEPARATOR, c.SCALE
            FROM CHECKINGACCOUNT_V1 t
            LEFT JOIN ACCOUNTLIST_V1 a ON t.ACCOUNTID = a.ACCOUNTID
            LEFT JOIN ACCOUNTLIST_V1 ta ON t.TOACCOUNTID = ta.ACCOUNTID
            LEFT JOIN PAYEE_V1 p ON t.PAYEEID = p.PAYEEID
            LEFT JOIN CURRENCYFORMATS_V1 c ON a.CURRENCYID = c.CURRENCYID
            WHERE t.TRANSID = ?
            LIMIT 1
            """,
            (trans_id,),
        )
        r = cur.fetchone()
        if not r:
            return None

        tdate = str(r["TRANSDATE"] or "")[:10]
        tcode = str(r["TRANSCODE"] or "")
        aid = int(r["ACCOUNTID"])
        toid = int(r["TOACCOUNTID"]) if r["TOACCOUNTID"] is not None else -1
        pid = int(r["PAYEEID"]) if r["PAYEEID"] is not None else -1
        cid = int(r["CATEGID"]) if r["CATEGID"] is not None else -1
        amt = float(r["TRANSAMOUNT"] or 0)
        rate = rate_resolver.get_rate(int(r["CURRENCYID"] or -1), tdate)
        row_cur = {k: r[k] for k in ("PFX_SYMBOL", "SFX_SYMBOL", "DECIMAL_POINT", "GROUP_SEPARATOR", "SCALE")}

        acct_url = _build_drilldown_url(account=str(aid), begin_date=begin_date, end_date=end_date)
        acct_html = f"<a class='drill-link' href='{html.escape(acct_url)}'>{html.escape(str(r['ACCOUNTNAME'] or ''))}</a>"
        if tcode == "Transfer" and toid > 0:
            payee_html = html.escape(f"> {r['TOACCOUNTNAME'] or ''}")
        elif pid > 0:
            p_url = _build_drilldown_url(payee_id=pid, begin_date=begin_date, end_date=end_date)
            payee_html = f"<a class='drill-link' href='{html.escape(p_url)}'>{html.escape(str(r['PAYEENAME'] or ''))}</a>"
        else:
            payee_html = html.escape(str(r["PAYEENAME"] or ""))

        sp_rows = trx_splits.get(trans_id)
        if sp_rows:
            cat_html = "Split Transaction"
        elif cid > 0:
            c_url = _build_drilldown_url(category_id=cid, begin_date=begin_date, end_date=end_date)
            cat_html = f"<a class='drill-link' href='{html.escape(c_url)}'>{html.escape(cat_fullnames.get(cid, ''))}</a>"
        else:
            cat_html = "Uncategorized"

        signed_amt = -amt if tcode == "Withdrawal" else amt
        card_html = (
            "<div class='shadow detail-card'><div class='detail-grid'>"
            f"<div class='detail-item'><label>Date</label><span>{html.escape(format_mmex_date(tdate, date_fmt))}</span></div>"
            f"<div class='detail-item'><label>Account</label><span>{acct_html}</span></div>"
            f"<div class='detail-item'><label>Payee</label><span>{payee_html}</span></div>"
            f"<div class='detail-item'><label>Category</label><span>{cat_html}</span></div>"
            f"<div class='detail-item'><label>Type</label><span>{html.escape(tcode)}</span></div>"
            f"<div class='detail-item'><label>Status</label><span>{html.escape(str(r['STATUS'] or ''))}</span></div>"
            f"<div class='detail-item'><label>Number</label><span>{html.escape(str(r['TRANSACTIONNUMBER'] or '—'))}</span></div>"
            f"<div class='detail-item'><label>Amount</label><span class='money'>{html.escape(format_currency(signed_amt, row_cur, with_symbol=True))}</span></div>"
            f"<div class='detail-item'><label>Base Amount (Rate {rate:g})</label><span class='money'>{html.escape(format_currency(signed_amt * rate, base_cur, with_symbol=True))}</span></div>"
            f"<div class='detail-item'><label>Notes</label><span>{html.escape(str(r['NOTES'] or '—'))}</span></div>"
            "</div></div>"
        )

        splits_html = ""
        if sp_rows:
            cur.execute(
                "SELECT CATEGID, SPLITTRANSAMOUNT, COALESCE(NOTES, '') AS NOTES FROM SPLITTRANSACTIONS_V1 WHERE TRANSID = ?",
                (trans_id,),
            )
            sp_trs = []
            for sr in cur.fetchall():
                scid = int(sr["CATEGID"]) if sr["CATEGID"] is not None else -1
                samt = float(sr["SPLITTRANSAMOUNT"] or 0)
                if tcode == "Withdrawal":
                    samt = -samt
                scname = cat_fullnames.get(scid, "Uncategorized")
                if scid > 0:
                    sc_url = _build_drilldown_url(category_id=scid, begin_date=begin_date, end_date=end_date)
                    sc_cell = f"<a class='drill-link' href='{html.escape(sc_url)}'>{html.escape(scname)}</a>"
                else:
                    sc_cell = html.escape(scname)
                sp_trs.append(
                    f"<tr><td>{sc_cell}</td>"
                    f"<td class='money'>{html.escape(format_currency(samt, row_cur, with_symbol=True))}</td>"
                    f"<td>{html.escape(str(sr['NOTES'] or ''))}</td></tr>"
                )
            splits_html = render_table(["Split Category", "Amount", "Notes"], "".join(sp_trs), sortable=False)

        return render_report_document(
            f"Transaction #{trans_id}",
            "",
            back_bar + card_html + splits_html,
            settings,
            show_chart=False,
        )

    # 2. Filtered Transaction Details list mode (TrxFilter::getHTML)
    account_ids, acct_label = _resolve_accounts(conn, account, include_investment=True)
    clauses = ["IFNULL(t.DELETEDTIME, '') = ''"]
    params: List[Any] = []
    if account and account != "all" and account_ids:
        ph = ",".join("?" for _ in account_ids)
        clauses.append(f"(t.ACCOUNTID IN ({ph}) OR t.TOACCOUNTID IN ({ph}))")
        params.extend(account_ids + account_ids)
    if payee_id is not None and payee_id > 0:
        clauses.append("t.PAYEEID = ?")
        params.append(payee_id)
    if trans_code in ("Deposit", "Withdrawal"):
        clauses.append("t.TRANSCODE = ?")
        params.append(trans_code)
    d_sql, d_params = _date_clause(begin_date, end_date, "t.TRANSDATE")
    if d_sql:
        clauses.append(d_sql.replace(" AND ", "", 1))
        params.extend(d_params)

    cat_filter_set: Optional[set] = None
    if category_id is not None and category_id > 0:
        cat_filter_set = _collect_category_subtree(conn, category_id) if include_subcategories else {category_id}

    cur.execute("PRAGMA table_info(CHECKINGACCOUNT_V1)")
    trx_cols = {str(col[1]).upper() for col in cur.fetchall()}
    color_sel = "t.COLOR" if "COLOR" in trx_cols else "-1 AS COLOR"
    user_colors = settings.get("user_colors") or {}

    order_sql = "t.TRANSDATE ASC, t.TRANSID ASC" if settings.get("use_trans_datetime") else "substr(t.TRANSDATE, 1, 10) ASC, t.TRANSID ASC"
    cur.execute(
        f"""
        SELECT
            t.TRANSID, t.ACCOUNTID, t.TOACCOUNTID, t.PAYEEID, t.CATEGID,
            t.TRANSCODE, t.TRANSAMOUNT, t.TOTRANSAMOUNT, t.STATUS,
            t.TRANSACTIONNUMBER, t.NOTES, t.TRANSDATE, {color_sel},
            a.ACCOUNTNAME, a.CURRENCYID,
            ta.ACCOUNTNAME AS TOACCOUNTNAME,
            COALESCE(p.PAYEENAME, '') AS PAYEENAME,
            c.PFX_SYMBOL, c.SFX_SYMBOL, c.DECIMAL_POINT, c.GROUP_SEPARATOR, c.SCALE
        FROM CHECKINGACCOUNT_V1 t
        LEFT JOIN ACCOUNTLIST_V1 a ON t.ACCOUNTID = a.ACCOUNTID
        LEFT JOIN ACCOUNTLIST_V1 ta ON t.TOACCOUNTID = ta.ACCOUNTID
        LEFT JOIN PAYEE_V1 p ON t.PAYEEID = p.PAYEEID
        LEFT JOIN CURRENCYFORMATS_V1 c ON a.CURRENCYID = c.CURRENCYID
        WHERE {' AND '.join(clauses)}
        ORDER BY {order_sql}
        """,
        params,
    )

    trs: List[str] = []
    grand_total_base = 0.0
    for r in cur.fetchall():
        tid = int(r["TRANSID"])
        aid = int(r["ACCOUNTID"])
        toid = int(r["TOACCOUNTID"]) if r["TOACCOUNTID"] is not None else -1
        pid = int(r["PAYEEID"]) if r["PAYEEID"] is not None else -1
        cid = int(r["CATEGID"]) if r["CATEGID"] is not None else -1
        tcode = str(r["TRANSCODE"] or "")
        tdate = str(r["TRANSDATE"] or "")[:10]
        rate = rate_resolver.get_rate(int(r["CURRENCYID"] or -1), tdate)
        row_cur = {k: r[k] for k in ("PFX_SYMBOL", "SFX_SYMBOL", "DECIMAL_POINT", "GROUP_SEPARATOR", "SCALE")}

        sp_rows = trx_splits.get(tid)
        items: List[Tuple[int, float]] = []
        if sp_rows:
            for sp_cid, sp_amt in sp_rows:
                if cat_filter_set is None or sp_cid in cat_filter_set:
                    items.append((sp_cid, float(sp_amt)))
        else:
            if cat_filter_set is None or cid in cat_filter_set:
                items.append((cid, float(r["TRANSAMOUNT"] or 0)))

        if not items:
            continue

        id_url = _build_drilldown_url(trans_id=tid, begin_date=begin_date, end_date=end_date)
        acct_url = _build_drilldown_url(
            category_id=category_id,
            include_subcategories=include_subcategories,
            payee_id=payee_id,
            account=str(aid),
            begin_date=begin_date,
            end_date=end_date,
            trans_code=trans_code,
        )
        if tcode == "Transfer" and toid > 0:
            payee_cell = html.escape(f"> {r['TOACCOUNTNAME'] or ''}")
        elif pid > 0:
            p_url = _build_drilldown_url(
                category_id=category_id,
                include_subcategories=include_subcategories,
                payee_id=pid,
                account=account,
                begin_date=begin_date,
                end_date=end_date,
                trans_code=trans_code,
            )
            payee_cell = f"<a class='drill-link' href='{html.escape(p_url)}'>{html.escape(str(r['PAYEENAME'] or ''))}</a>"
        else:
            payee_cell = html.escape(str(r["PAYEENAME"] or ""))

        tstatus = str(r["STATUS"] or "")
        is_void = tstatus.upper() == "V"
        try:
            color_id = int(r["COLOR"]) if r["COLOR"] is not None else -1
        except (ValueError, TypeError):
            color_id = -1
        color_hex = user_colors.get(color_id, "")
        color_cell = (
            f"<td class='text-center'><span style='font-family: serif; color: {html.escape(color_hex)}'>&#9608;</span></td>"
            if color_hex
            else "<td class='text-center'></td>"
        )

        for item_cid, item_amt in items:
            if is_void:
                signed_amt = 0.0
            else:
                signed_amt = -item_amt if tcode == "Withdrawal" else (item_amt if tcode == "Deposit" else (
                    -item_amt if (account and account.isdigit() and int(account) == aid) else item_amt
                ))
                if tcode != "Transfer":
                    grand_total_base += signed_amt * rate

            cname = cat_fullnames.get(item_cid, "Uncategorized")
            if item_cid > 0:
                c_url = _build_drilldown_url(
                    category_id=item_cid,
                    payee_id=payee_id,
                    account=account,
                    begin_date=begin_date,
                    end_date=end_date,
                    trans_code=trans_code,
                )
                cat_cell = f"<a class='drill-link' href='{html.escape(c_url)}'>{html.escape(cname)}</a>"
            else:
                cat_cell = html.escape(cname)

            trs.append(
                f"<tr>"
                f"<td class='text-right' sorttable_customkey='{tid}'><a class='drill-link' href='{html.escape(id_url)}'>{tid}</a></td>"
                f"{color_cell}"
                f"{date_cell(tdate, date_fmt)}"
                f"<td>{html.escape(str(r['TRANSACTIONNUMBER'] or ''))}</td>"
                f"<td><a class='drill-link' href='{html.escape(acct_url)}'>{html.escape(str(r['ACCOUNTNAME'] or ''))}</a></td>"
                f"<td>{payee_cell}</td>"
                f"<td class='text-center'>{html.escape(tstatus)}</td>"
                f"<td>{cat_cell}</td>"
                f"<td>{html.escape(tcode)}</td>"
                f"{money_cell(signed_amt, row_cur, with_symbol=True)}"
                f"<td>{html.escape(str(r['NOTES'] or ''))}</td>"
                f"</tr>"
            )

    tfoot = (
        f"<tfoot><tr class='success'><td colspan='9'><strong>Grand Total:</strong></td>"
        f"<td class='money'><strong>{html.escape(format_currency(grand_total_base, base_cur, with_symbol=True))}</strong></td>"
        f"<td></td></tr></tfoot>"
    )
    subtitle_parts = [f"Accounts: {acct_label}"]
    if category_id is not None and category_id > 0:
        subtitle_parts.append(f"Category: {cat_fullnames.get(category_id, str(category_id))}")
    if payee_id is not None and payee_id > 0:
        cur.execute("SELECT PAYEENAME FROM PAYEE_V1 WHERE PAYEEID = ?", (payee_id,))
        prow = cur.fetchone()
        if prow:
            subtitle_parts.append(f"Payee: {prow['PAYEENAME']}")

    body = back_bar + render_table(
        ["ID", "Color", "Date", "Number", "Account", "Payee", "Status", "Category", "Type", "Amount", "Notes"],
        "".join(trs),
        tfoot,
        right_cols={"ID", "Amount"},
    )
    return render_report_document(
        "Transaction Details",
        " | ".join(subtitle_parts),
        body,
        settings,
        show_chart=False,
        date_heading=format_date_heading(begin_date, end_date, date_fmt),
        start_day=1,
    )
