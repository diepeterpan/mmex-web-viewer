import html
import re
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from app.settings import format_mmex_date, load_db_settings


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


def _fmt_money(val: float, pfx: str, sfx: str) -> str:
    return f"{pfx}{val:,.2f}{sfx}".strip()


def _wrap_html(
    title: str,
    body_html: str,
    date_format: str,
    begin_date: Optional[str],
    end_date: Optional[str],
    html_scale: int = 100,
) -> str:
    today_disp = format_mmex_date(date.today().isoformat(), date_format)
    b_disp = format_mmex_date(begin_date, date_format) if begin_date else "All"
    e_disp = format_mmex_date(end_date, date_format) if end_date else "All"
    scale_css = f"body {{ zoom: {html_scale}%; }}" if html_scale != 100 else ""
    return f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)}</title>
  <link rel="stylesheet" href="/static/master.css">
  <script src="/static/sorttable.js"></script>
  <style>{scale_css}</style>
</head>
<body>
  <div class="container">
    <h3>{html.escape(title)}</h3>
    <div style="color:#64748b;font-size:13px;margin-bottom:8px;">
      {html.escape(today_disp)} • Period: {html.escape(b_disp)} – {html.escape(e_disp)}
    </div>
    <hr>
    {body_html}
  </div>
</body>
</html>"""


def _render_table(headers: List[str], rows_html: str, footer_html: str = "") -> str:
    ths = "".join(
        f'<th class="text-right">{html.escape(h)}</th>' if h in ("Amount", "Income", "Expenses", "Net", "Balance", "Change", "Budget", "Actual", "Difference", "Value", "Shares", "Count", "Total")
        else f"<th>{html.escape(h)}</th>"
        for h in headers
    )
    return f'<table class="table table-striped sortable"><thead><tr>{ths}</tr></thead><tbody>{rows_html}</tbody>{footer_html}</table>'


def _cash_flow_grouped(conn, fmt_expr: str, title: str, begin_date: Optional[str], end_date: Optional[str], settings: Dict[str, Any]) -> str:
    cur = conn.cursor()
    pfx = settings["base_currency"].get("PFX_SYMBOL", "") or ""
    sfx = settings["base_currency"].get("SFX_SYMBOL", "") or ""
    d_sql, d_params = _date_clause(begin_date, end_date, "TRANSDATE")
    cur.execute(
        f"""
        SELECT
            {fmt_expr} AS PERIOD,
            ROUND(SUM(CASE WHEN TRANSCODE = 'Deposit' THEN TRANSAMOUNT ELSE 0 END), 2) AS INCOME,
            ROUND(SUM(CASE WHEN TRANSCODE = 'Withdrawal' THEN TRANSAMOUNT ELSE 0 END), 2) AS EXPENSES
        FROM CHECKINGACCOUNT_V1
        WHERE STATUS != 'V' AND IFNULL(DELETEDTIME, '') = '' {d_sql}
        GROUP BY PERIOD
        ORDER BY PERIOD DESC
        """,
        d_params,
    )
    rows = cur.fetchall()
    tot_in, tot_out = 0.0, 0.0
    trs = []
    for r in rows:
        inc = float(r["INCOME"] or 0)
        exp = float(r["EXPENSES"] or 0)
        net = inc - exp
        tot_in += inc
        tot_out += exp
        color = "#15803d" if net >= 0 else "#b91c1c"
        trs.append(
            f"<tr><td>{html.escape(str(r['PERIOD'] or ''))}</td>"
            f"<td class='money' style='color:#15803d'>{html.escape(_fmt_money(inc, pfx, sfx))}</td>"
            f"<td class='money' style='color:#b91c1c'>{html.escape(_fmt_money(exp, pfx, sfx))}</td>"
            f"<td class='money' style='color:{color};font-weight:600'>{html.escape(_fmt_money(net, pfx, sfx))}</td></tr>"
        )
    tot_net = tot_in - tot_out
    tfoot = (
        f"<tfoot><tr class='grand-total'><td>Total</td>"
        f"<td class='money'>{html.escape(_fmt_money(tot_in, pfx, sfx))}</td>"
        f"<td class='money'>{html.escape(_fmt_money(tot_out, pfx, sfx))}</td>"
        f"<td class='money'>{html.escape(_fmt_money(tot_net, pfx, sfx))}</td></tr></tfoot>"
    )
    body = _render_table(["Period", "Income", "Expenses", "Net"], "".join(trs), tfoot)
    return _wrap_html(title, body, settings["date_format"], begin_date, end_date, settings["html_scale"])


def _cash_flow_transactions(conn, begin_date: Optional[str], end_date: Optional[str], settings: Dict[str, Any]) -> str:
    cur = conn.cursor()
    pfx = settings["base_currency"].get("PFX_SYMBOL", "") or ""
    sfx = settings["base_currency"].get("SFX_SYMBOL", "") or ""
    d_sql, d_params = _date_clause(begin_date, end_date, "t.TRANSDATE")
    cur.execute(
        f"""
        SELECT
            t.TRANSDATE,
            a.ACCOUNTNAME,
            COALESCE(p.PAYEENAME, '') AS PAYEENAME,
            t.TRANSCODE,
            ROUND(CASE WHEN t.TRANSCODE = 'Deposit' THEN t.TRANSAMOUNT WHEN t.TRANSCODE = 'Withdrawal' THEN -t.TRANSAMOUNT ELSE 0 END, 2) AS SIGNED_AMT
        FROM CHECKINGACCOUNT_V1 t
        JOIN ACCOUNTLIST_V1 a ON t.ACCOUNTID = a.ACCOUNTID
        LEFT JOIN PAYEE_V1 p ON t.PAYEEID = p.PAYEEID
        WHERE t.STATUS != 'V' AND IFNULL(t.DELETEDTIME, '') = '' AND t.TRANSCODE != 'Transfer' {d_sql}
        ORDER BY t.TRANSDATE DESC, t.TRANSID DESC
        LIMIT 500
        """,
        d_params,
    )
    rows = cur.fetchall()
    total = 0.0
    trs = []
    for r in rows:
        amt = float(r["SIGNED_AMT"] or 0)
        total += amt
        color = "#15803d" if amt >= 0 else "#b91c1c"
        trs.append(
            f"<tr><td>{html.escape(format_mmex_date(str(r['TRANSDATE'] or ''), settings['date_format']))}</td>"
            f"<td>{html.escape(str(r['ACCOUNTNAME'] or ''))}</td>"
            f"<td>{html.escape(str(r['PAYEENAME'] or ''))}</td>"
            f"<td>{html.escape(str(r['TRANSCODE'] or ''))}</td>"
            f"<td class='money' style='color:{color}'>{html.escape(_fmt_money(amt, pfx, sfx))}</td></tr>"
        )
    tfoot = f"<tfoot><tr class='grand-total'><td colspan='4'>Net Cash Flow</td><td class='money'>{html.escape(_fmt_money(total, pfx, sfx))}</td></tr></tfoot>"
    body = _render_table(["Date", "Account", "Payee", "Type", "Amount"], "".join(trs), tfoot)
    return _wrap_html("Cash Flow - Transactions", body, settings["date_format"], begin_date, end_date, settings["html_scale"])


def _categories_report(conn, mode: str, begin_date: Optional[str], end_date: Optional[str], settings: Dict[str, Any]) -> str:
    cur = conn.cursor()
    pfx = settings["base_currency"].get("PFX_SYMBOL", "") or ""
    sfx = settings["base_currency"].get("SFX_SYMBOL", "") or ""
    d_sql, d_params = _date_clause(begin_date, end_date, "t.TRANSDATE")

    if mode == "monthly":
        cur.execute(
            f"""
            SELECT
                strftime('%Y-%m', t.TRANSDATE) AS MONTH,
                COALESCE(c.CATEGNAME, 'Uncategorized') AS CATEGORY,
                ROUND(SUM(CASE WHEN t.TRANSCODE = 'Deposit' THEN t.TRANSAMOUNT WHEN t.TRANSCODE = 'Withdrawal' THEN -t.TRANSAMOUNT ELSE 0 END), 2) AS NET
            FROM CHECKINGACCOUNT_V1 t
            LEFT JOIN CATEGORY_V1 c ON t.CATEGID = c.CATEGID
            WHERE t.STATUS != 'V' AND IFNULL(t.DELETEDTIME, '') = '' AND t.TRANSCODE != 'Transfer' {d_sql}
            GROUP BY MONTH, c.CATEGID
            ORDER BY MONTH DESC, ABS(NET) DESC
            """,
            d_params,
        )
        trs = [
            f"<tr><td>{html.escape(str(r['MONTH'] or ''))}</td><td>{html.escape(str(r['CATEGORY']))}</td>"
            f"<td class='money'>{html.escape(_fmt_money(float(r['NET'] or 0), pfx, sfx))}</td></tr>"
            for r in cur.fetchall()
        ]
        body = _render_table(["Month", "Category", "Net"], "".join(trs))
        return _wrap_html("Categories - Monthly", body, settings["date_format"], begin_date, end_date, settings["html_scale"])

    if mode == "goes":
        filter_sql = "AND t.TRANSCODE = 'Withdrawal'"
        title = "Where the Money Goes"
    elif mode == "comes":
        filter_sql = "AND t.TRANSCODE = 'Deposit'"
        title = "Where the Money Comes From"
    else:
        filter_sql = "AND t.TRANSCODE != 'Transfer'"
        title = "Categories - Summary"

    cur.execute(
        f"""
        SELECT
            COALESCE(c.CATEGNAME, 'Uncategorized') AS CATEGORY,
            COUNT(*) AS TX_COUNT,
            ROUND(SUM(CASE WHEN t.TRANSCODE = 'Deposit' THEN t.TRANSAMOUNT ELSE -t.TRANSAMOUNT END), 2) AS NET
        FROM CHECKINGACCOUNT_V1 t
        LEFT JOIN CATEGORY_V1 c ON t.CATEGID = c.CATEGID
        WHERE t.STATUS != 'V' AND IFNULL(t.DELETEDTIME, '') = '' {filter_sql} {d_sql}
        GROUP BY c.CATEGID
        ORDER BY ABS(NET) DESC
        """,
        d_params,
    )
    rows = cur.fetchall()
    total = sum(float(r["NET"] or 0) for r in rows)
    trs = [
        f"<tr><td>{html.escape(str(r['CATEGORY']))}</td>"
        f"<td class='text-right'>{int(r['TX_COUNT'])}</td>"
        f"<td class='money'>{html.escape(_fmt_money(float(r['NET'] or 0), pfx, sfx))}</td></tr>"
        for r in rows
    ]
    tfoot = f"<tfoot><tr class='grand-total'><td colspan='2'>Total</td><td class='money'>{html.escape(_fmt_money(total, pfx, sfx))}</td></tr></tfoot>"
    body = _render_table(["Category", "Count", "Amount"], "".join(trs), tfoot)
    return _wrap_html(title, body, settings["date_format"], begin_date, end_date, settings["html_scale"])


def _forecast_report(conn, begin_date: Optional[str], end_date: Optional[str], settings: Dict[str, Any]) -> str:
    cur = conn.cursor()
    pfx = settings["base_currency"].get("PFX_SYMBOL", "") or ""
    sfx = settings["base_currency"].get("SFX_SYMBOL", "") or ""
    cur.execute(
        """
        SELECT COALESCE(SUM(
            a.INITIALBAL + COALESCE((
                SELECT SUM(CASE
                    WHEN t.TRANSCODE = 'Deposit' THEN t.TRANSAMOUNT
                    WHEN t.TRANSCODE = 'Withdrawal' THEN -t.TRANSAMOUNT
                    WHEN t.TRANSCODE = 'Transfer' AND t.ACCOUNTID = a.ACCOUNTID THEN -t.TRANSAMOUNT
                    WHEN t.TRANSCODE = 'Transfer' AND t.TOACCOUNTID = a.ACCOUNTID THEN t.TOTRANSAMOUNT
                    ELSE 0 END)
                FROM CHECKINGACCOUNT_V1 t
                WHERE (t.ACCOUNTID = a.ACCOUNTID OR t.TOACCOUNTID = a.ACCOUNTID)
                  AND t.STATUS != 'V' AND IFNULL(t.DELETEDTIME, '') = ''
            ), 0)
        ), 0) AS CURRENT_BAL
        FROM ACCOUNTLIST_V1 a
        WHERE a.STATUS = 'Open'
        """
    )
    current_bal = float(cur.fetchone()["CURRENT_BAL"] or 0)
    cur.execute(
        """
        SELECT
            COALESCE(AVG(CASE WHEN TRANSCODE = 'Deposit' THEN TRANSAMOUNT END), 0) AS AVG_IN,
            COALESCE(AVG(CASE WHEN TRANSCODE = 'Withdrawal' THEN TRANSAMOUNT END), 0) AS AVG_OUT
        FROM CHECKINGACCOUNT_V1
        WHERE STATUS != 'V' AND IFNULL(DELETEDTIME, '') = '' AND TRANSDATE >= date('now', '-6 months')
        """
    )
    row = cur.fetchone()
    monthly_net = float(row["AVG_IN"] or 0) - float(row["AVG_OUT"] or 0)
    trs = []
    projected = current_bal
    for m in range(0, 7):
        trs.append(
            f"<tr><td>Month +{m}</td><td class='money'>{html.escape(_fmt_money(projected, pfx, sfx))}</td></tr>"
        )
        projected += monthly_net
    body = (
        f"<p style='font-size:13px;color:#475569;margin-bottom:8px;'>Starting Net Balance: <strong>{html.escape(_fmt_money(current_bal, pfx, sfx))}</strong> • Avg Monthly Net (6m): <strong>{html.escape(_fmt_money(monthly_net, pfx, sfx))}</strong></p>"
        + _render_table(["Horizon", "Balance"], "".join(trs))
    )
    return _wrap_html("Forecast Report", body, settings["date_format"], begin_date, end_date, settings["html_scale"])


def _income_vs_expenses(conn, monthly: bool, begin_date: Optional[str], end_date: Optional[str], settings: Dict[str, Any]) -> str:
    if monthly:
        return _cash_flow_grouped(conn, "strftime('%Y-%m', TRANSDATE)", "Income vs. Expenses - Monthly", begin_date, end_date, settings)
    cur = conn.cursor()
    pfx = settings["base_currency"].get("PFX_SYMBOL", "") or ""
    sfx = settings["base_currency"].get("SFX_SYMBOL", "") or ""
    d_sql, d_params = _date_clause(begin_date, end_date, "TRANSDATE")
    cur.execute(
        f"""
        SELECT
            ROUND(SUM(CASE WHEN TRANSCODE = 'Deposit' THEN TRANSAMOUNT ELSE 0 END), 2) AS INCOME,
            ROUND(SUM(CASE WHEN TRANSCODE = 'Withdrawal' THEN TRANSAMOUNT ELSE 0 END), 2) AS EXPENSES
        FROM CHECKINGACCOUNT_V1
        WHERE STATUS != 'V' AND IFNULL(DELETEDTIME, '') = '' {d_sql}
        """,
        d_params,
    )
    r = cur.fetchone()
    inc = float(r["INCOME"] or 0)
    exp = float(r["EXPENSES"] or 0)
    net = inc - exp
    trs = (
        f"<tr><td>Total Income</td><td class='money' style='color:#15803d'>{html.escape(_fmt_money(inc, pfx, sfx))}</td></tr>"
        f"<tr><td>Total Expenses</td><td class='money' style='color:#b91c1c'>{html.escape(_fmt_money(exp, pfx, sfx))}</td></tr>"
        f"<tr class='grand-total'><td>Net Difference</td><td class='money'>{html.escape(_fmt_money(net, pfx, sfx))}</td></tr>"
    )
    body = _render_table(["Metric", "Amount"], trs)
    return _wrap_html("Income vs. Expenses", body, settings["date_format"], begin_date, end_date, settings["html_scale"])


def _my_usage(conn, begin_date: Optional[str], end_date: Optional[str], settings: Dict[str, Any]) -> str:
    cur = conn.cursor()
    stats: List[Tuple[str, int]] = []
    for label, table in [
        ("Accounts", "ACCOUNTLIST_V1"),
        ("Transactions", "CHECKINGACCOUNT_V1"),
        ("Payees", "PAYEE_V1"),
        ("Categories", "CATEGORY_V1"),
        ("Currencies", "CURRENCYFORMATS_V1"),
        ("Custom Reports (REPORT_V1)", "REPORT_V1"),
    ]:
        if _table_exists(cur, table):
            cur.execute(f"SELECT COUNT(*) FROM {table}")
            stats.append((label, int(cur.fetchone()[0])))
    trs = "".join(f"<tr><td>{html.escape(k)}</td><td class='text-right'>{v}</td></tr>" for k, v in stats)
    body = _render_table(["Database Entity", "Count"], trs)
    return _wrap_html("My Usage", body, settings["date_format"], begin_date, end_date, settings["html_scale"])


def _payees_report(conn, begin_date: Optional[str], end_date: Optional[str], settings: Dict[str, Any]) -> str:
    cur = conn.cursor()
    pfx = settings["base_currency"].get("PFX_SYMBOL", "") or ""
    sfx = settings["base_currency"].get("SFX_SYMBOL", "") or ""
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
        f"<td class='money' style='color:#15803d'>{html.escape(_fmt_money(float(r['INCOME'] or 0), pfx, sfx))}</td>"
        f"<td class='money' style='color:#b91c1c'>{html.escape(_fmt_money(float(r['EXPENSES'] or 0), pfx, sfx))}</td></tr>"
        for r in rows
    ]
    body = _render_table(["Payee", "Count", "Income", "Expenses"], "".join(trs))
    return _wrap_html("Payees", body, settings["date_format"], begin_date, end_date, settings["html_scale"])


def _summary_of_accounts(conn, period: str, begin_date: Optional[str], end_date: Optional[str], settings: Dict[str, Any]) -> str:
    cur = conn.cursor()
    d_sql, d_params = _date_clause(begin_date, end_date, "t.TRANSDATE")
    cur.execute(
        f"""
        SELECT
            a.ACCOUNTNAME,
            a.ACCOUNTTYPE,
            COALESCE(c.PFX_SYMBOL, '') AS PFX,
            COALESCE(c.SFX_SYMBOL, '') AS SFX,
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
        WHERE a.STATUS = 'Open'
        GROUP BY a.ACCOUNTID
        ORDER BY a.ACCOUNTTYPE, a.ACCOUNTNAME
        """,
        d_params,
    )
    rows = cur.fetchall()
    total = sum(float(r["BALANCE"] or 0) for r in rows)
    pfx = settings["base_currency"].get("PFX_SYMBOL", "") or ""
    sfx = settings["base_currency"].get("SFX_SYMBOL", "") or ""
    trs = [
        f"<tr><td>{html.escape(str(r['ACCOUNTNAME'] or ''))}</td><td>{html.escape(str(r['ACCOUNTTYPE'] or ''))}</td>"
        f"<td class='money'>{html.escape(_fmt_money(float(r['BALANCE'] or 0), r['PFX'], r['SFX']))}</td></tr>"
        for r in rows
    ]
    tfoot = f"<tfoot><tr class='grand-total'><td colspan='2'>Total Open Balances</td><td class='money'>{html.escape(_fmt_money(total, pfx, sfx))}</td></tr></tfoot>"
    title = f"Summary of Accounts - {period}"
    body = _render_table(["Account", "Type", "Balance"], "".join(trs), tfoot)
    return _wrap_html(title, body, settings["date_format"], begin_date, end_date, settings["html_scale"])


def _budget_report(conn, title: str, begin_date: Optional[str], end_date: Optional[str], settings: Dict[str, Any]) -> str:
    cur = conn.cursor()
    pfx = settings["base_currency"].get("PFX_SYMBOL", "") or ""
    sfx = settings["base_currency"].get("SFX_SYMBOL", "") or ""
    if not _table_exists(cur, "BUDGETTABLE_V1"):
        body = "<p>No budget entries configured in this database.</p>"
        return _wrap_html(title, body, settings["date_format"], begin_date, end_date, settings["html_scale"])
    cur.execute(
        """
        SELECT
            COALESCE(c.CATEGNAME, 'Uncategorized') AS CATEGORY,
            ROUND(SUM(b.AMOUNT), 2) AS BUDGET
        FROM BUDGETTABLE_V1 b
        LEFT JOIN CATEGORY_V1 c ON b.CATEGID = c.CATEGID
        GROUP BY b.CATEGID
        ORDER BY CATEGORY
        """
    )
    trs = [
        f"<tr><td>{html.escape(str(r['CATEGORY']))}</td><td class='money'>{html.escape(_fmt_money(float(r['BUDGET'] or 0), pfx, sfx))}</td></tr>"
        for r in cur.fetchall()
    ]
    body = _render_table(["Category", "Budget"], "".join(trs))
    return _wrap_html(title, body, settings["date_format"], begin_date, end_date, settings["html_scale"])


def _stocks_report(conn, title: str, begin_date: Optional[str], end_date: Optional[str], settings: Dict[str, Any]) -> str:
    cur = conn.cursor()
    pfx = settings["base_currency"].get("PFX_SYMBOL", "") or ""
    sfx = settings["base_currency"].get("SFX_SYMBOL", "") or ""
    if not _table_exists(cur, "STOCK_V1"):
        body = "<p>No stock holdings found in this database.</p>"
        return _wrap_html(title, body, settings["date_format"], begin_date, end_date, settings["html_scale"])
    cur.execute(
        """
        SELECT STOCKNAME, SYMBOL, NUMSHARES, CURRENTPRICE, ROUND(NUMSHARES * CURRENTPRICE, 2) AS VALUE
        FROM STOCK_V1
        ORDER BY STOCKNAME
        """
    )
    trs = [
        f"<tr><td>{html.escape(str(r['STOCKNAME'] or ''))}</td><td>{html.escape(str(r['SYMBOL'] or ''))}</td>"
        f"<td class='text-right'>{float(r['NUMSHARES'] or 0):,.4f}</td>"
        f"<td class='money'>{html.escape(_fmt_money(float(r['VALUE'] or 0), pfx, sfx))}</td></tr>"
        for r in cur.fetchall()
    ]
    body = _render_table(["Stock", "Symbol", "Shares", "Value"], "".join(trs))
    return _wrap_html(title, body, settings["date_format"], begin_date, end_date, settings["html_scale"])


NATIVE_REPORT_HANDLERS = {
    "cash-flow-daily": lambda conn, b, e, s: _cash_flow_grouped(conn, "TRANSDATE", "Cash Flow - Daily", b, e, s),
    "cash-flow-monthly": lambda conn, b, e, s: _cash_flow_grouped(conn, "strftime('%Y-%m', TRANSDATE)", "Cash Flow - Monthly", b, e, s),
    "cash-flow-transactions": _cash_flow_transactions,
    "categories-monthly": lambda conn, b, e, s: _categories_report(conn, "monthly", b, e, s),
    "categories-summary": lambda conn, b, e, s: _categories_report(conn, "summary", b, e, s),
    "categories-goes": lambda conn, b, e, s: _categories_report(conn, "goes", b, e, s),
    "categories-comes": lambda conn, b, e, s: _categories_report(conn, "comes", b, e, s),
    "forecast": _forecast_report,
    "income-vs-expenses": lambda conn, b, e, s: _income_vs_expenses(conn, False, b, e, s),
    "income-vs-expenses-monthly": lambda conn, b, e, s: _income_vs_expenses(conn, True, b, e, s),
    "my-usage": _my_usage,
    "payees": _payees_report,
    "summary-accounts-monthly": lambda conn, b, e, s: _summary_of_accounts(conn, "Monthly", b, e, s),
    "summary-accounts-yearly": lambda conn, b, e, s: _summary_of_accounts(conn, "Yearly", b, e, s),
    "budget-performance": lambda conn, b, e, s: _budget_report(conn, "Budget Performance", b, e, s),
    "budget-category-summary": lambda conn, b, e, s: _budget_report(conn, "Budget Category Summary", b, e, s),
    "stocks-report": lambda conn, b, e, s: _stocks_report(conn, "Stocks Report", b, e, s),
    "stocks-summary": lambda conn, b, e, s: _stocks_report(conn, "Summary of Stocks", b, e, s),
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

    return {
        "has_budgets": has_budgets,
        "has_investments": has_investments,
    }


def build_visible_native_tree(conn, manifest: Dict[str, Any], hidden_reports: List[str]) -> List[Dict[str, Any]]:
    """Filter the extracted MMEX native report tree by DB conditions and HIDDEN_REPORTS."""
    conditions = _evaluate_db_conditions(conn)
    hidden_lower = {h.strip().lower() for h in hidden_reports if h.strip()}

    visible: List[Dict[str, Any]] = []
    for node in manifest.get("tree", []):
        cond = node.get("condition")
        if cond and not conditions.get(cond, False):
            continue
        hidden_key = (node.get("hidden_key") or node.get("name") or "").strip().lower()
        if hidden_key in hidden_lower:
            continue
        item = {
            "id": node.get("id"),
            "name": node.get("name"),
            "clickable": bool(node.get("clickable", False)),
            "children": [
                {
                    "id": ch.get("id"),
                    "name": ch.get("name"),
                }
                for ch in node.get("children", [])
                if (ch.get("name") or "").strip().lower() not in hidden_lower
            ],
        }
        visible.append(item)
    return visible


def render_native_report(conn, report_id: str, begin_date: Optional[str] = None, end_date: Optional[str] = None) -> Optional[str]:
    handler = NATIVE_REPORT_HANDLERS.get(report_id)
    if handler is None:
        return None
    settings = load_db_settings(conn)
    return handler(conn, begin_date, end_date, settings)
