import calendar
import html
import re
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

from app.html_builder import format_currency, render_report_document, render_table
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
        clauses.append(f"{col} >= ?")
        params.append(begin_date.strip())
    if end_date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", end_date.strip()):
        clauses.append(f"{col} <= ?")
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


def _advance_schedule(d: date, repeats: int) -> Optional[date]:
    """Expand MMEX BILLSDEPOSITS_V1 REPEATS codes into the next occurrence date."""
    # MMEX REPEATS: 1=Weekly, 2=Bi-Weekly, 3=Monthly, 4=Bi-Monthly, 5=Quarterly,
    # 6=Half-Yearly, 7=Yearly, 8=Four Months, 9=Four Weeks, 10=Daily,
    # 11..14=In X Days/Weeks/Months/Years (handled as single/interval), >100=Auto-execute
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
    return None


def _compute_flow_projection(
    conn,
    account_ids: List[int],
    forward_months: int,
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

    placeholders = ",".join("?" for _ in acct_set)
    cur.execute(
        f"""
        SELECT a.ACCOUNTID, a.INITIALBAL, COALESCE(ch.CURRVALUE, 1.0) AS CURRVALUE
        FROM ACCOUNTLIST_V1 a
        LEFT JOIN CURRENCYHISTORY_V1 ch ON a.CURRENCYID = ch.CURRENCYID
            AND ch.CURRDATE = (SELECT MAX(CURRDATE) FROM CURRENCYHISTORY_V1 WHERE CURRENCYID = ch.CURRENCYID)
        WHERE a.ACCOUNTID IN ({placeholders})
        """,
        list(acct_set),
    )
    rates: Dict[int, float] = {}
    start_balance = 0.0
    for r in cur.fetchall():
        aid = int(r["ACCOUNTID"])
        rate = float(r["CURRVALUE"] or 1.0)
        rates[aid] = rate
        start_balance += float(r["INITIALBAL"] or 0) * rate

    # Past & today transactions establish starting balance as of today
    cur.execute(
        """
        SELECT ACCOUNTID, TOACCOUNTID, TRANSCODE, TRANSAMOUNT, TOTRANSAMOUNT, TRANSDATE
        FROM CHECKINGACCOUNT_V1
        WHERE STATUS != 'V' AND IFNULL(DELETEDTIME, '') = '' AND TRANSDATE <= ?
        """,
        (end_iso,),
    )
    events: List[Dict[str, Any]] = []
    for r in cur.fetchall():
        aid = int(r["ACCOUNTID"])
        toid = int(r["TOACCOUNTID"]) if r["TOACCOUNTID"] is not None else -1
        tcode = str(r["TRANSCODE"] or "")
        amt = float(r["TRANSAMOUNT"] or 0)
        to_amt = float(r["TOTRANSAMOUNT"] or amt)
        tdate = str(r["TRANSDATE"] or "")[:10]

        in_a = aid in acct_set
        in_b = toid in acct_set
        if not in_a and not in_b:
            continue

        if tcode == "Deposit" and in_a:
            delta = amt * rates.get(aid, 1.0)
        elif tcode == "Withdrawal" and in_a:
            delta = -amt * rates.get(aid, 1.0)
        elif tcode == "Transfer":
            if in_a and in_b:
                delta = 0.0
            elif in_a:
                delta = -amt * rates.get(aid, 1.0)
            else:
                delta = to_amt * rates.get(toid, 1.0)
        else:
            delta = 0.0

        if tdate <= today_iso:
            start_balance += delta
        elif delta != 0.0:
            events.append({"date": tdate, "amount": delta, "source": "Transaction", "type": tcode})

    # Expand scheduled recurring transactions from BILLSDEPOSITS_V1
    if _table_exists(cur, "BILLSDEPOSITS_V1"):
        cur.execute(
            """
            SELECT ACCOUNTID, TOACCOUNTID, TRANSCODE, TRANSAMOUNT, TOTRANSAMOUNT, NEXTOCCURRENCEDATE, REPEATS, NUMOCCURRENCES
            FROM BILLSDEPOSITS_V1
            """
        )
        for r in cur.fetchall():
            aid = int(r["ACCOUNTID"])
            toid = int(r["TOACCOUNTID"]) if r["TOACCOUNTID"] is not None else -1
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

            if tcode == "Deposit" and in_a:
                delta = amt * rates.get(aid, 1.0)
            elif tcode == "Withdrawal" and in_a:
                delta = -amt * rates.get(aid, 1.0)
            elif tcode == "Transfer":
                if in_a and in_b:
                    delta = 0.0
                elif in_a:
                    delta = -amt * rates.get(aid, 1.0)
                else:
                    delta = to_amt * rates.get(toid, 1.0)
            else:
                delta = 0.0

            if delta == 0.0:
                continue

            occ_date = date.fromisoformat(next_str)
            remaining = num_occ
            guard = 0
            while occ_date <= end_date and guard < 1000:
                guard += 1
                if occ_date > today:
                    events.append(
                        {"date": occ_date.isoformat(), "amount": delta, "source": "Scheduled", "type": tcode}
                    )
                if remaining > 0:
                    remaining -= 1
                    if remaining == 0:
                        break
                nxt = _advance_schedule(occ_date, repeats)
                if nxt is None or nxt <= occ_date:
                    break
                occ_date = nxt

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
    start_bal, events = _compute_flow_projection(conn, account_ids, months)
    cur = settings["base_currency"]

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
                f"<tr><td>{html.escape(ev['date'])}</td>"
                f"<td>{html.escape(ev['source'])} ({html.escape(ev['type'])})</td>"
                f"<td class='money'>{html.escape(format_currency(bal, cur))}</td>"
                f"<td class='money'>{html.escape(format_currency(diff, cur))}</td>"
                f"<td class='money'>{html.escape(format_currency(cum, cur))}</td></tr>"
            )
        body = render_table(["Date", "Source", "Total", "Difference", "Cumulative Difference"], "".join(trs))
        title = f"Cash Flow - Transactions ({months} months)"
    elif mode == "monthly":
        by_month: Dict[str, float] = defaultdict(float)
        for ev in events:
            by_month[ev["date"][:7]] += ev["amount"]
        cum = 0.0
        bal = start_bal
        trs = []
        labels = []
        series = []
        for m in range(0, months + 1):
            ym = _add_months(today, m).strftime("%Y-%m")
            diff = by_month.get(ym, 0.0)
            cum += diff
            bal += diff
            labels.append(ym)
            series.append(round(bal, 2))
            trs.append(
                f"<tr><td>{html.escape(ym)}</td>"
                f"<td class='money'>{html.escape(format_currency(bal, cur))}</td>"
                f"<td class='money'>{html.escape(format_currency(diff, cur))}</td>"
                f"<td class='money'>{html.escape(format_currency(cum, cur))}</td></tr>"
            )
        body = render_table(["Date", "Total", "Difference", "Cumulative Difference"], "".join(trs))
        title = f"Cash Flow - Monthly ({months} months)"
    else:
        by_day: Dict[str, float] = defaultdict(float)
        for ev in events:
            by_day[ev["date"]] += ev["amount"]
        cum = 0.0
        bal = start_bal
        trs = []
        labels = []
        series = []
        d = today
        while d <= end_date:
            d_iso = d.isoformat()
            diff = by_day.get(d_iso, 0.0)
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
            d += timedelta(days=1)
        body = render_table(["Date", "Total", "Difference", "Cumulative Difference"], "".join(trs))
        title = f"Cash Flow - Daily ({months} months)"

    chart_cfg = {
        "chart": {"type": "line", "height": 320, "zoom": {"enabled": True}},
        "series": [{"name": "Projected Balance", "data": series}],
        "xaxis": {"categories": labels, "type": "datetime" if mode != "monthly" else "category"},
        "stroke": {"curve": "straight", "width": 3},
        "colors": ["#1e90ff"],
    }
    return render_report_document(
        title=title,
        subtitle=f"Accounts: {acct_label}",
        body_html=body,
        settings=settings,
        chart_config=chart_cfg,
        show_chart=show_chart,
    )


def _categories_report(
    conn,
    mode: str,
    account_filter: Optional[str],
    begin_date: Optional[str],
    end_date: Optional[str],
    show_chart: bool,
    settings: Dict[str, Any],
) -> str:
    cur = conn.cursor()
    base_cur = settings["base_currency"]
    account_ids, acct_label = _resolve_accounts(conn, account_filter)
    acct_sql = f"AND t.ACCOUNTID IN ({','.join('?' for _ in account_ids)})" if account_ids else ""
    d_sql, d_params = _date_clause(begin_date, end_date, "t.TRANSDATE")
    params = account_ids + d_params

    if mode == "monthly":
        cur.execute(
            f"""
            SELECT
                strftime('%Y-%m', t.TRANSDATE) AS MONTH,
                COALESCE(c.CATEGNAME, 'Uncategorized') AS CATEGORY,
                ROUND(SUM(CASE WHEN t.TRANSCODE = 'Deposit' THEN t.TRANSAMOUNT WHEN t.TRANSCODE = 'Withdrawal' THEN -t.TRANSAMOUNT ELSE 0 END), 2) AS NET
            FROM CHECKINGACCOUNT_V1 t
            LEFT JOIN CATEGORY_V1 c ON t.CATEGID = c.CATEGID
            WHERE t.STATUS != 'V' AND IFNULL(t.DELETEDTIME, '') = '' AND t.TRANSCODE != 'Transfer' {acct_sql} {d_sql}
            GROUP BY MONTH, c.CATEGID
            ORDER BY MONTH DESC, ABS(NET) DESC
            """,
            params,
        )
        rows = cur.fetchall()
        trs = [
            f"<tr><td>{html.escape(str(r['MONTH'] or ''))}</td><td>{html.escape(str(r['CATEGORY']))}</td>"
            f"<td class='money'>{html.escape(format_currency(float(r['NET'] or 0), base_cur))}</td></tr>"
            for r in rows
        ]
        by_month: Dict[str, float] = defaultdict(float)
        for r in rows:
            by_month[str(r["MONTH"] or "")] += float(r["NET"] or 0)
        months_sorted = sorted(by_month.keys())
        chart_cfg = {
            "chart": {"type": "bar", "height": 300},
            "series": [{"name": "Net", "data": [round(by_month[m], 2) for m in months_sorted]}],
            "xaxis": {"categories": months_sorted},
        }
        body = render_table(["Month", "Category", "Net"], "".join(trs))
        return render_report_document("Categories - Monthly", f"Accounts: {acct_label}", body, settings, chart_cfg, show_chart)

    if mode == "goes":
        filter_sql, title = "AND t.TRANSCODE = 'Withdrawal'", "Where the Money Goes"
    elif mode == "comes":
        filter_sql, title = "AND t.TRANSCODE = 'Deposit'", "Where the Money Comes From"
    else:
        filter_sql, title = "AND t.TRANSCODE != 'Transfer'", "Categories - Summary"

    cur.execute(
        f"""
        SELECT
            COALESCE(c.CATEGNAME, 'Uncategorized') AS CATEGORY,
            COUNT(*) AS TX_COUNT,
            ROUND(SUM(CASE WHEN t.TRANSCODE = 'Deposit' THEN t.TRANSAMOUNT ELSE -t.TRANSAMOUNT END), 2) AS NET
        FROM CHECKINGACCOUNT_V1 t
        LEFT JOIN CATEGORY_V1 c ON t.CATEGID = c.CATEGID
        WHERE t.STATUS != 'V' AND IFNULL(t.DELETEDTIME, '') = '' {filter_sql} {acct_sql} {d_sql}
        GROUP BY c.CATEGID
        ORDER BY ABS(NET) DESC
        """,
        params,
    )
    rows = cur.fetchall()
    total = sum(float(r["NET"] or 0) for r in rows)
    trs = [
        f"<tr><td>{html.escape(str(r['CATEGORY']))}</td><td class='text-right'>{int(r['TX_COUNT'])}</td>"
        f"<td class='money'>{html.escape(format_currency(float(r['NET'] or 0), base_cur))}</td></tr>"
        for r in rows
    ]
    tfoot = f"<tfoot><tr class='success'><td>Total</td><td></td><td class='money'><strong>{html.escape(format_currency(total, base_cur))}</strong></td></tr></tfoot>"
    chart_cfg = {
        "chart": {"type": "donut", "height": 300},
        "series": [round(abs(float(r["NET"] or 0)), 2) for r in rows[:10]],
        "labels": [str(r["CATEGORY"]) for r in rows[:10]],
    }
    body = render_table(["Category", "Count", "Amount"], "".join(trs), tfoot)
    return render_report_document(title, f"Accounts: {acct_label}", body, settings, chart_cfg, show_chart)


def _forecast_report(conn, begin_date: Optional[str], end_date: Optional[str], settings: Dict[str, Any]) -> str:
    return _flow_report(conn, "monthly", "all", 12, False, settings).replace("Cash Flow - Monthly (12 months)", "Forecast Report")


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
    account_ids, acct_label = _resolve_accounts(conn, account_filter)
    acct_sql = f"AND ACCOUNTID IN ({','.join('?' for _ in account_ids)})" if account_ids else ""
    d_sql, d_params = _date_clause(begin_date, end_date, "TRANSDATE")
    params = account_ids + d_params

    if monthly:
        cur.execute(
            f"""
            SELECT
                strftime('%Y-%m', TRANSDATE) AS PERIOD,
                ROUND(SUM(CASE WHEN TRANSCODE = 'Deposit' THEN TRANSAMOUNT ELSE 0 END), 2) AS INCOME,
                ROUND(SUM(CASE WHEN TRANSCODE = 'Withdrawal' THEN TRANSAMOUNT ELSE 0 END), 2) AS EXPENSES
            FROM CHECKINGACCOUNT_V1
            WHERE STATUS != 'V' AND IFNULL(DELETEDTIME, '') = '' {acct_sql} {d_sql}
            GROUP BY PERIOD
            ORDER BY PERIOD ASC
            """,
            params,
        )
        rows = cur.fetchall()
        trs = []
        tot_in, tot_out = 0.0, 0.0
        for r in rows:
            inc, exp = float(r["INCOME"] or 0), float(r["EXPENSES"] or 0)
            net = inc - exp
            tot_in += inc
            tot_out += exp
            trs.append(
                f"<tr><td>{html.escape(str(r['PERIOD'] or ''))}</td>"
                f"<td class='money'>{html.escape(format_currency(inc, base_cur))}</td>"
                f"<td class='money'>{html.escape(format_currency(-exp if exp else 0.0, base_cur))}</td>"
                f"<td class='money'>{html.escape(format_currency(net, base_cur))}</td></tr>"
            )
        tfoot = (
            f"<tfoot><tr class='success'><td>Total</td>"
            f"<td class='money'><strong>{html.escape(format_currency(tot_in, base_cur))}</strong></td>"
            f"<td class='money'><strong>{html.escape(format_currency(-tot_out if tot_out else 0.0, base_cur))}</strong></td>"
            f"<td class='money'><strong>{html.escape(format_currency(tot_in - tot_out, base_cur))}</strong></td></tr></tfoot>"
        )
        chart_cfg = {
            "chart": {"type": "bar", "height": 300},
            "series": [
                {"name": "Income", "data": [round(float(r["INCOME"] or 0), 2) for r in rows]},
                {"name": "Expenses", "data": [round(float(r["EXPENSES"] or 0), 2) for r in rows]},
            ],
            "xaxis": {"categories": [str(r["PERIOD"] or "") for r in rows]},
            "colors": ["#15803d", "#dc2626"],
        }
        body = render_table(["Period", "Income", "Expenses", "Difference"], "".join(trs), tfoot)
        return render_report_document("Income vs. Expenses - Monthly", f"Accounts: {acct_label}", body, settings, chart_cfg, show_chart)

    cur.execute(
        f"""
        SELECT
            ROUND(SUM(CASE WHEN TRANSCODE = 'Deposit' THEN TRANSAMOUNT ELSE 0 END), 2) AS INCOME,
            ROUND(SUM(CASE WHEN TRANSCODE = 'Withdrawal' THEN TRANSAMOUNT ELSE 0 END), 2) AS EXPENSES
        FROM CHECKINGACCOUNT_V1
        WHERE STATUS != 'V' AND IFNULL(DELETEDTIME, '') = '' {acct_sql} {d_sql}
        """,
        params,
    )
    r = cur.fetchone()
    inc, exp = float(r["INCOME"] or 0), float(r["EXPENSES"] or 0)
    net = inc - exp
    trs = (
        f"<tr><td>Income</td><td class='money'>{html.escape(format_currency(inc, base_cur))}</td></tr>"
        f"<tr><td>Expenses</td><td class='money'>{html.escape(format_currency(-exp if exp else 0.0, base_cur))}</td></tr>"
        f"<tr class='success'><td>Difference</td><td class='money'><strong>{html.escape(format_currency(net, base_cur))}</strong></td></tr>"
    )
    body = render_table(["Type", "Amount"], trs)
    return render_report_document("Income vs. Expenses", f"Accounts: {acct_label}", body, settings, show_chart=False)


def _my_usage(conn, show_chart: bool, settings: Dict[str, Any]) -> str:
    cur = conn.cursor()
    stats: List[Tuple[str, int]] = []
    for label, table in [
        ("Accounts", "ACCOUNTLIST_V1"),
        ("Transactions", "CHECKINGACCOUNT_V1"),
        ("Scheduled", "BILLSDEPOSITS_V1"),
        ("Payees", "PAYEE_V1"),
        ("Categories", "CATEGORY_V1"),
        ("Currencies", "CURRENCYFORMATS_V1"),
        ("Custom Reports (REPORT_V1)", "REPORT_V1"),
    ]:
        if _table_exists(cur, table):
            cur.execute(f"SELECT COUNT(*) FROM {table}")
            stats.append((label, int(cur.fetchone()[0])))
    trs = "".join(f"<tr><td>{html.escape(k)}</td><td class='text-right'>{v}</td></tr>" for k, v in stats)
    chart_cfg = {
        "chart": {"type": "bar", "height": 280},
        "series": [{"name": "Count", "data": [v for _, v in stats]}],
        "xaxis": {"categories": [k for k, _ in stats]},
    }
    body = render_table(["Entity", "Count"], trs)
    return render_report_document("My Usage", "", body, settings, chart_cfg, show_chart)


def _payees_report(conn, begin_date: Optional[str], end_date: Optional[str], show_chart: bool, settings: Dict[str, Any]) -> str:
    cur = conn.cursor()
    base_cur = settings["base_currency"]
    d_sql, d_params = _date_clause(begin_date, end_date, "t.TRANSDATE")
    cur.execute(
        f"""
        SELECT
            COALESCE(p.PAYEENAME, 'Unknown') AS PAYEE,
            COUNT(*) AS TX_COUNT,
            ROUND(SUM(CASE WHEN t.TRANSCODE = 'Deposit' THEN t.TRANSAMOUNT ELSE 0 END), 2) AS INCOME,
            ROUND(SUM(CASE WHEN t.TRANSCODE = 'Withdrawal' THEN t.TRANSAMOUNT ELSE 0 END), 2) AS EXPENSES
        FROM CHECKINGACCOUNT_V1 t
        LEFT JOIN PAYEE_V1 p ON t.PAYEEID = p.PAYEEID
        WHERE t.STATUS != 'V' AND IFNULL(t.DELETEDTIME, '') = '' AND t.TRANSCODE != 'Transfer' {d_sql}
        GROUP BY p.PAYEEID
        ORDER BY (INCOME + EXPENSES) DESC
        """,
        d_params,
    )
    rows = cur.fetchall()
    trs = [
        f"<tr><td>{html.escape(str(r['PAYEE']))}</td><td class='text-right'>{int(r['TX_COUNT'])}</td>"
        f"<td class='money'>{html.escape(format_currency(float(r['INCOME'] or 0), base_cur))}</td>"
        f"<td class='money'>{html.escape(format_currency(-float(r['EXPENSES'] or 0) if r['EXPENSES'] else 0.0, base_cur))}</td></tr>"
        for r in rows
    ]
    top = rows[:10]
    chart_cfg = {
        "chart": {"type": "bar", "height": 300},
        "series": [{"name": "Activity", "data": [round(float(r["INCOME"] or 0) + float(r["EXPENSES"] or 0), 2) for r in top]}],
        "xaxis": {"categories": [str(r["PAYEE"]) for r in top]},
    }
    body = render_table(["Payee", "Count", "Income", "Expenses"], "".join(trs))
    return render_report_document("Payees", "", body, settings, chart_cfg, show_chart)


def _summary_of_accounts(
    conn,
    period: str,
    account_filter: Optional[str],
    begin_date: Optional[str],
    end_date: Optional[str],
    show_chart: bool,
    settings: Dict[str, Any],
) -> str:
    cur = conn.cursor()
    account_ids, acct_label = _resolve_accounts(conn, account_filter)
    acct_sql = f"AND a.ACCOUNTID IN ({','.join('?' for _ in account_ids)})" if account_ids else ""
    d_sql, d_params = _date_clause(begin_date, end_date, "t.TRANSDATE")
    cur.execute(
        f"""
        SELECT
            a.ACCOUNTNAME,
            a.ACCOUNTTYPE,
            c.PFX_SYMBOL, c.SFX_SYMBOL, c.DECIMAL_POINT, c.GROUP_SEPARATOR, c.SCALE,
            ROUND(a.INITIALBAL + COALESCE(SUM(CASE
                WHEN t.TRANSCODE = 'Deposit' THEN t.TRANSAMOUNT
                WHEN t.TRANSCODE = 'Withdrawal' THEN -t.TRANSAMOUNT
                WHEN t.TRANSCODE = 'Transfer' AND t.ACCOUNTID = a.ACCOUNTID THEN -t.TRANSAMOUNT
                WHEN t.TRANSCODE = 'Transfer' AND t.TOACCOUNTID = a.ACCOUNTID THEN t.TOTRANSAMOUNT
                ELSE 0 END), 0), 2) AS BALANCE
        FROM ACCOUNTLIST_V1 a
        LEFT JOIN CURRENCYFORMATS_V1 c ON a.CURRENCYID = c.CURRENCYID
        LEFT JOIN CHECKINGACCOUNT_V1 t
            ON (t.ACCOUNTID = a.ACCOUNTID OR t.TOACCOUNTID = a.ACCOUNTID)
            AND t.STATUS != 'V' AND IFNULL(t.DELETEDTIME, '') = '' {d_sql}
        WHERE a.STATUS = 'Open' {acct_sql}
        GROUP BY a.ACCOUNTID
        ORDER BY a.ACCOUNTTYPE, a.ACCOUNTNAME
        """,
        d_params + account_ids,
    )
    rows = cur.fetchall()
    total = sum(float(r["BALANCE"] or 0) for r in rows)
    base_cur = settings["base_currency"]
    trs = []
    for r in rows:
        row_cur = {k: r[k] for k in ("PFX_SYMBOL", "SFX_SYMBOL", "DECIMAL_POINT", "GROUP_SEPARATOR", "SCALE")}
        trs.append(
            f"<tr><td>{html.escape(str(r['ACCOUNTNAME'] or ''))}</td><td>{html.escape(str(r['ACCOUNTTYPE'] or ''))}</td>"
            f"<td class='money'>{html.escape(format_currency(float(r['BALANCE'] or 0), row_cur, with_symbol=True))}</td></tr>"
        )
    tfoot = f"<tfoot><tr class='success'><td colspan='2'>Total</td><td class='money'><strong>{html.escape(format_currency(total, base_cur, with_symbol=True))}</strong></td></tr></tfoot>"
    chart_cfg = {
        "chart": {"type": "bar", "height": 280},
        "series": [{"name": "Balance", "data": [round(float(r["BALANCE"] or 0), 2) for r in rows]}],
        "xaxis": {"categories": [str(r["ACCOUNTNAME"] or "") for r in rows]},
    }
    body = render_table(["Account", "Type", "Balance"], "".join(trs), tfoot)
    return render_report_document(f"Summary of Accounts - {period}", f"Accounts: {acct_label}", body, settings, chart_cfg, show_chart)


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
    "cash-flow-daily": lambda conn, b, e, a, fm, ch, s: _flow_report(conn, "daily", a, fm, ch, s),
    "cash-flow-monthly": lambda conn, b, e, a, fm, ch, s: _flow_report(conn, "monthly", a, fm, ch, s),
    "cash-flow-transactions": lambda conn, b, e, a, fm, ch, s: _flow_report(conn, "transactions", a, fm, ch, s),
    "categories-monthly": lambda conn, b, e, a, fm, ch, s: _categories_report(conn, "monthly", a, b, e, ch, s),
    "categories-summary": lambda conn, b, e, a, fm, ch, s: _categories_report(conn, "summary", a, b, e, ch, s),
    "categories-goes": lambda conn, b, e, a, fm, ch, s: _categories_report(conn, "goes", a, b, e, ch, s),
    "categories-comes": lambda conn, b, e, a, fm, ch, s: _categories_report(conn, "comes", a, b, e, ch, s),
    "forecast": lambda conn, b, e, a, fm, ch, s: _forecast_report(conn, b, e, s),
    "income-vs-expenses": lambda conn, b, e, a, fm, ch, s: _income_vs_expenses(conn, False, a, b, e, ch, s),
    "income-vs-expenses-monthly": lambda conn, b, e, a, fm, ch, s: _income_vs_expenses(conn, True, a, b, e, ch, s),
    "my-usage": lambda conn, b, e, a, fm, ch, s: _my_usage(conn, ch, s),
    "payees": lambda conn, b, e, a, fm, ch, s: _payees_report(conn, b, e, ch, s),
    "summary-accounts-monthly": lambda conn, b, e, a, fm, ch, s: _summary_of_accounts(conn, "Monthly", a, b, e, ch, s),
    "summary-accounts-yearly": lambda conn, b, e, a, fm, ch, s: _summary_of_accounts(conn, "Yearly", a, b, e, ch, s),
    "budget-performance": lambda conn, b, e, a, fm, ch, s: _budget_report(conn, "Budget Performance", False, s),
    "budget-category-summary": lambda conn, b, e, a, fm, ch, s: _budget_report(conn, "Budget Category Summary", ch, s),
    "stocks-report": lambda conn, b, e, a, fm, ch, s: _stocks_report(conn, "Stocks Report", s),
    "stocks-summary": lambda conn, b, e, a, fm, ch, s: _stocks_report(conn, "Summary of Stocks", s),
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
) -> Optional[str]:
    handler = NATIVE_REPORT_HANDLERS.get(report_id)
    if handler is None:
        return None
    settings = load_db_settings(conn)
    show_chart = (chart or "show").strip().lower() != "hide"
    return handler(conn, begin_date, end_date, account, forward_months, show_chart, settings)
