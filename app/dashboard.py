"""MMEX Desktop Dashboard (Home Page) HTML renderer."""

import html
import json
import math
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

from app.account_viewer import _resolve_navigator_sections
from app.date_ranges import _add_months
from app.html_builder import (
    COLOR_CREDIT,
    COLOR_DEBIT,
    COLOR_FORECOLOR,
    _currency_precision,
    format_currency,
)
from app.native_reports import (
    _CurrencyRateResolver,
    _load_category_fullnames,
    _load_split_map,
    _table_exists,
)
from app.settings import load_db_settings

# Maps MMEX account type to Dashboard toggle id (DashboardPanel::onLinkClicked)
_ACCOUNT_TYPE_TOGGLE_ID: Dict[str, str] = {
    "Checking": "ACCOUNTS_INFO",
    "Credit Card": "CARD_ACCOUNTS_INFO",
    "Cash": "CASH_ACCOUNTS_INFO",
    "Loan": "LOAN_ACCOUNTS_INFO",
    "Term": "TERM_ACCOUNTS_INFO",
}

_ACCOUNT_TYPE_DEFAULT_TITLE: Dict[str, str] = {
    "Checking": "Bank Accounts",
    "Credit Card": "Credit Card Accounts",
    "Cash": "Cash Accounts",
    "Loan": "Loan Accounts",
    "Term": "Term Accounts",
}


def _js_str(val: str) -> str:
    """Escape a string for safe embedding inside single-quoted JS string literals."""
    return (
        val.replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\n", "\\n")
        .replace("\r", "")
        .replace("<", "\\x3c")
    )


def _plural_days(n: int, singular: str, plural: str) -> str:
    return f"{n} {singular if n == 1 else plural}"


def _mmex_month_bounds(ref: date, today: date, start_day: int) -> Tuple[date, date]:
    """Mirror mmDateRange::findBeginOfMonth() / findEndOfMonth() using REPORTING_FIRSTDAY."""
    sd = max(1, min(28, start_day))
    base = _add_months(ref, -1) if today.day < sd else ref
    start_d = date(base.year, base.month, sd)
    end_d = _add_months(start_d, 1) - timedelta(days=1)
    return start_d, end_d


def _mmex_last_30_days_bounds(today: date) -> Tuple[str, str, str]:
    """Mirror mmLast30Days (mmDateRange.cpp:104-112): 1 month ago + 1 day .. today."""
    start_d = _add_months(today, -1) + timedelta(days=1)
    return ("1 Month Ago to Date", start_d.isoformat(), today.isoformat())


def _resolve_incexp_range(settings: Dict[str, Any], today: date) -> Tuple[str, Optional[str], Optional[str]]:
    """Mirror DashboardPref.cpp m_all_date_ranges[0..16] + mmDateRange.cpp exactly."""
    sel_id = int(settings.get("homepage_incexp_range") or 0)
    if sel_id < 0 or sel_id > 16:
        sel_id = 0
    start_day = max(1, min(28, int(settings.get("reporting_first_day") or 1)))
    fy = settings.get("financial_year") or {"month": 7, "day": 1}
    fy_month = max(1, min(12, int(fy.get("month") or 7)))
    fy_day = max(1, min(28, int(fy.get("day") or 1)))
    ignore_future = bool(settings.get("ignore_future_transactions", False))

    def _clamp(d: Optional[date]) -> Optional[date]:
        if ignore_future and (d is None or d > today):
            return today
        return d

    def _fy_start() -> date:
        cand = date(today.year, fy_month, fy_day)
        return date(today.year - 1, fy_month, fy_day) if cand > today else cand

    cur_m_start, cur_m_end = _mmex_month_bounds(today, today, start_day)
    start_d: Optional[date]
    end_d: Optional[date]

    if sel_id == 0:  # mmCurrentMonth
        title, start_d, end_d = "Current Month", cur_m_start, _clamp(cur_m_end)
    elif sel_id == 1:  # mmCurrentMonthToDate
        title, start_d, end_d = "Current Month to Date", cur_m_start, today
    elif sel_id == 2:  # mmLastMonth
        prev_ref = _add_months(today, -1)
        start_d, end_d = _mmex_month_bounds(prev_ref, today, start_day)
        title = "Previous Month"
    elif sel_id == 3:  # mmLast30Days
        return _mmex_last_30_days_bounds(today)
    elif sel_id == 4:  # mmLast90Days
        title = "3 Months Ago to Date"
        start_d, end_d = _add_months(today, -3) + timedelta(days=1), today
    elif sel_id == 5:  # mmLast3Months
        start_d, _ = _mmex_month_bounds(_add_months(today, -2), today, start_day)
        title, end_d = "Latest 3 Months", _clamp(cur_m_end)
    elif sel_id == 6:  # mmLast12Months
        start_d, _ = _mmex_month_bounds(_add_months(today, -11), today, start_day)
        title, end_d = "Latest 12 Months", _clamp(cur_m_end)
    elif sel_id == 7:  # mmCurrentYear
        start_d = date(cur_m_start.year, 1, start_day)
        end_d = _clamp(_add_months(start_d, 12) - timedelta(days=1))
        title = "Current Year"
    elif sel_id == 8:  # mmCurrentYearToDate
        start_d, end_d = date(cur_m_start.year, 1, start_day), today
        title = "Current Year to Date"
    elif sel_id == 9:  # mmLastYear
        start_d = date(cur_m_start.year - 1, 1, start_day)
        end_d = _add_months(start_d, 12) - timedelta(days=1)
        title = "Previous Year"
    elif sel_id == 10:  # mmLastYearBefore
        start_d = date(cur_m_start.year - 2, 1, start_day)
        end_d = _add_months(start_d, 12) - timedelta(days=1)
        title = "Year Before Last"
    elif sel_id == 11:  # mmCurrentFinancialYear
        start_d = _fy_start()
        end_d = _clamp(_add_months(start_d, 12) - timedelta(days=1))
        title = "Current Financial Year"
    elif sel_id == 12:  # mmCurrentFinancialYearToDate
        start_d, end_d = _fy_start(), today
        title = "Current Financial Year to Date"
    elif sel_id == 13:  # mmLastFinancialYear
        fy_s = _fy_start()
        start_d = date(fy_s.year - 1, fy_s.month, fy_s.day)
        end_d = _add_months(start_d, 12) - timedelta(days=1)
        title = "Previous Financial Year"
    elif sel_id == 14:  # mmAllTime
        title, start_d, end_d = "Over Time", None, _clamp(None)
    elif sel_id == 15:  # mmLast365Days
        title = "1 Year Ago to Date"
        start_d, end_d = _add_months(today, -12) + timedelta(days=1), today
    else:  # 16: mmLastNDays
        days = max(1, int(settings.get("homepage_incexp_days") or 14))
        title = f"Last {days} Days"
        start_d, end_d = today - timedelta(days=days) + timedelta(days=1), today

    return (
        title,
        start_d.isoformat() if start_d else None,
        end_d.isoformat() if end_d else None,
    )


def _load_currencies(conn) -> Dict[int, Dict[str, Any]]:
    cur = conn.cursor()
    currencies: Dict[int, Dict[str, Any]] = {}
    if _table_exists(cur, "CURRENCYFORMATS_V1"):
        cur.execute("SELECT * FROM CURRENCYFORMATS_V1")
        for row in cur.fetchall():
            currencies[int(row["CURRENCYID"])] = {k: row[k] for k in row.keys()}
    return currencies


def _load_foreign_transfer_links(conn) -> set:
    """Return CHECKINGACCOUNTIDs linked as foreign-as-transfer in TRANSLINK_V1."""
    cur = conn.cursor()
    if not _table_exists(cur, "TRANSLINK_V1"):
        return set()
    cur.execute("SELECT CHECKINGACCOUNTID, LINKTYPE, LINKRECORDID FROM TRANSLINK_V1")
    linked = set()
    for r in cur.fetchall():
        cid = r["CHECKINGACCOUNTID"]
        if cid is not None:
            linked.add(int(cid))
    return linked


def _is_foreign_as_transfer(row, foreign_links: set) -> bool:
    tid = int(row["TRANSID"])
    if tid not in foreign_links:
        return False
    to_id = row["TOACCOUNTID"]
    acct_id = row["ACCOUNTID"]
    return to_id == -1 or (to_id is not None and to_id == acct_id)


def _compute_account_flows(
    conn, ignore_future: bool, today_iso: str
) -> Tuple[Dict[int, Tuple[float, float]], List[Any]]:
    """Return ({account_id: (reconciled_flow, total_flow)}, valid_non_deleted_rows)."""
    cur = conn.cursor()
    flows: Dict[int, List[float]] = {}
    if not _table_exists(cur, "CHECKINGACCOUNT_V1"):
        return {}, []

    cur.execute("PRAGMA table_info(CHECKINGACCOUNT_V1)")
    cols = {str(r["name"]).upper() for r in cur.fetchall()}
    has_deleted = "DELETEDTIME" in cols

    where = []
    params: List[Any] = []
    if has_deleted:
        where.append("IFNULL(DELETEDTIME, '') = ''")
    if ignore_future:
        where.append("substr(TRANSDATE, 1, 10) <= ?")
        params.append(today_iso)

    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    cur.execute(
        f"""
        SELECT TRANSID, ACCOUNTID, TOACCOUNTID, TRANSCODE, TRANSAMOUNT, TOTRANSAMOUNT,
               STATUS, TRANSDATE, CATEGID
        FROM CHECKINGACCOUNT_V1
        {where_sql}
        """,
        params,
    )
    rows = cur.fetchall()
    for r in rows:
        status = str(r["STATUS"] or "").strip().upper()
        if status in ("V", "D"):
            continue
        code = str(r["TRANSCODE"] or "").strip()
        aid = int(r["ACCOUNTID"])
        to_id = int(r["TOACCOUNTID"]) if r["TOACCOUNTID"] is not None else -1
        amt = float(r["TRANSAMOUNT"] or 0.0)
        to_amt = float(r["TOTRANSAMOUNT"] if r["TOTRANSAMOUNT"] is not None else amt)
        is_rec = status == "R"

        if code == "Withdrawal":
            f = flows.setdefault(aid, [0.0, 0.0])
            f[1] -= amt
            if is_rec:
                f[0] -= amt
        elif code == "Deposit":
            f = flows.setdefault(aid, [0.0, 0.0])
            f[1] += amt
            if is_rec:
                f[0] += amt
        elif code == "Transfer":
            if to_id > 0 and to_id != aid:
                fa = flows.setdefault(aid, [0.0, 0.0])
                fa[1] -= amt
                if is_rec:
                    fa[0] -= amt
                ft = flows.setdefault(to_id, [0.0, 0.0])
                ft[1] += to_amt
                if is_rec:
                    ft[0] += to_amt

    return {k: (v[0], v[1]) for k, v in flows.items()}, rows


def _render_account_table(
    accounts: List[Any],
    flows: Dict[int, Tuple[float, float]],
    currencies: Dict[int, Dict[str, Any]],
    base_currency: Dict[str, Any],
    rate_resolver: _CurrencyRateResolver,
    title: str,
    toggle_id: str,
    view_mode: str,
    show_reconciled: bool,
) -> Tuple[str, float, float]:
    """Render one account-type table matching htmlWidgetAccounts::displayAccounts()."""
    body_rows: List[str] = []
    tab_balance = 0.0
    tab_reconciled = 0.0

    for acc in accounts:
        aid = int(acc["ACCOUNTID"])
        cid = int(acc["CURRENCYID"] or -1)
        cur_fmt = currencies.get(cid, base_currency)
        rate = rate_resolver.get_rate(cid)
        init_bal = float(acc["INITIALBAL"] or 0.0)
        rec_flow, tot_flow = flows.get(aid, (0.0, 0.0))
        bal = init_bal + tot_flow
        rec_bal = init_bal + rec_flow
        tab_balance += bal * rate
        tab_reconciled += rec_bal * rate

        status = str(acc["STATUS"] or "Open").strip()
        is_open = status != "Closed"
        is_fav = str(acc["FAVORITEACCT"] or "").strip().upper() == "TRUE"
        visible = (
            (view_mode == "open" and is_open)
            or (view_mode == "favorites" and is_fav)
            or (view_mode == "all")
        )
        if not visible:
            continue

        name = str(acc["ACCOUNTNAME"] or "")
        website = str(acc["WEBSITE"] or "").strip()
        www_html = (
            f'&nbsp;&nbsp;&nbsp;&nbsp;(<a href="{html.escape(website)}" oncontextmenu="return false;" target="_blank">WWW</a>)'
            if website
            else ""
        )
        rec_td = ""
        if show_reconciled:
            rec_td = (
                f"\n<td class='money' sorttable_customkey='{rec_bal:.6f}' nowrap>"
                f"{html.escape(format_currency(rec_bal, cur_fmt, with_symbol=True))}</td>\n"
            )
        bal_td = (
            f"<td class='money' sorttable_customkey='{bal:.6f}' colspan='2' nowrap>"
            f"{html.escape(format_currency(bal, cur_fmt, with_symbol=True))}</td>\n"
        )
        body_rows.append(
            f"<tr><td sorttable_customkey='*{html.escape(name)}*' nowrap>"
            f"<a href='acct:{aid}' oncontextmenu='return false;' target='_blank'>{html.escape(name)}</a>"
            f"{www_html}</td>{rec_td}{bal_td}</tr>\n"
        )

    if not body_rows:
        return "", tab_balance, tab_reconciled

    cols_html = (
        '<col style="width:50%"><col style="width:25%"><col style="width:25%">'
        if show_reconciled
        else '<col style="width:67%"><col style="width:33%">'
    )
    rec_th = "<th class='text-right'>Reconciled</th>\n" if show_reconciled else ""
    rec_foot = (
        f"<td class='money'>{html.escape(format_currency(tab_reconciled, base_currency, with_symbol=True))}</td>\n"
        if show_reconciled
        else ""
    )

    out = (
        f"<table class='sortable table'>\n{cols_html}"
        f"<thead><tr><th nowrap>{html.escape(title)}</th>\n"
        f"{rec_th}"
        f"<th class='text-right'>Balance</th>\n"
        f"<th nowrap class='text-right sorttable_nosort'>"
        f"<a id='{html.escape(toggle_id)}_label' onclick=\"toggleTable('{html.escape(toggle_id)}');\" "
        f"href='#{html.escape(toggle_id)}' oncontextmenu='return false;'>[-]</a></th>\n"
        f"</tr></thead>\n"
        f"<tbody id='{html.escape(toggle_id)}'>\n"
        + "".join(body_rows)
        + "</tbody><tfoot><tr class='total'><td>Total:</td>\n"
        + rec_foot
        + f"<td class='money' colspan='2'>{html.escape(format_currency(tab_balance, base_currency, with_symbol=True))}</td></tr></tfoot></table>\n"
    )
    return out, tab_balance, tab_reconciled


def _render_stocks_widget(
    conn,
    flows: Dict[int, Tuple[float, float]],
    currencies: Dict[int, Dict[str, Any]],
    base_currency: Dict[str, Any],
    rate_resolver: _CurrencyRateResolver,
) -> Tuple[str, float]:
    """Render htmlWidgetStocks matching DashboardWidget.cpp."""
    cur = conn.cursor()
    if not _table_exists(cur, "ACCOUNTLIST_V1"):
        return "", 0.0

    cur.execute(
        """
        SELECT ACCOUNTID, ACCOUNTNAME, STATUS, INITIALBAL, CURRENCYID, WEBSITE
        FROM ACCOUNTLIST_V1
        WHERE ACCOUNTTYPE = 'Investment'
        ORDER BY ACCOUNTNAME COLLATE NOCASE
        """
    )
    accounts = cur.fetchall()
    if not accounts:
        return "", 0.0

    stock_by_acct: Dict[int, Tuple[float, float]] = {}
    if _table_exists(cur, "STOCK_V1"):
        cur.execute("SELECT HELDAT, NUMSHARES, CURRENTPRICE, PURCHASEPRICE, COMMISSION FROM STOCK_V1")
        for s in cur.fetchall():
            hid = int(s["HELDAT"] or -1)
            shares = float(s["NUMSHARES"] or 0.0)
            cprice = float(s["CURRENTPRICE"] or 0.0)
            pprice = float(s["PURCHASEPRICE"] or 0.0)
            comm = float(s["COMMISSION"] or 0.0)
            mkt = shares * cprice
            cost = shares * pprice + comm
            prev = stock_by_acct.get(hid, (0.0, 0.0))
            stock_by_acct[hid] = (prev[0] + mkt, prev[1] + cost)

    assets_all: List[Any] = []
    if _table_exists(cur, "ASSETS_V1"):
        cur.execute("SELECT ASSETNAME, ASSETTYPE, VALUE, VALUECHANGE, VALUECHANGERATE, STARTDATE FROM ASSETS_V1")
        assets_all = cur.fetchall()

    grand_gain_loss = 0.0
    grand_market = 0.0
    grand_cash = 0.0
    total_all = 0.0
    body_rows: List[str] = []

    for acc in accounts:
        if str(acc["STATUS"] or "Open").strip() == "Closed":
            continue
        aid = int(acc["ACCOUNTID"])
        name = str(acc["ACCOUNTNAME"] or "")
        cid = int(acc["CURRENCYID"] or -1)
        cur_fmt = currencies.get(cid, base_currency)
        rate = rate_resolver.get_rate(cid)

        mkt_val, cost_val = stock_by_acct.get(aid, (0.0, 0.0))
        for a in assets_all:
            if str(a["ASSETNAME"] or "") == name or str(a["ASSETTYPE"] or "") == name:
                val = float(a["VALUE"] or 0.0)
                mkt_val += val
                cost_val += val

        cash_bal = float(acc["INITIALBAL"] or 0.0) + flows.get(aid, (0.0, 0.0))[1]
        gain_loss = mkt_val - cost_val

        grand_gain_loss += gain_loss * rate
        grand_market += mkt_val * rate
        grand_cash += cash_bal * rate
        total_all += (mkt_val + cash_bal) * rate

        website = str(acc["WEBSITE"] or "").strip()
        www_html = (
            f'&nbsp;&nbsp;&nbsp;&nbsp;(<a href="{html.escape(website)}" oncontextmenu="return false;" target="_blank">WWW</a>)'
            if website
            else ""
        )
        body_rows.append(
            "<tr>"
            f"<td sorttable_customkey='*{html.escape(name)}*'>"
            f"<a href='stock:{aid}' oncontextmenu='return false;' target='_blank'>{html.escape(name)}</a>"
            f"{www_html}</td>\n"
            f"<td class='money' sorttable_customkey='{gain_loss:.6f}'>{html.escape(format_currency(gain_loss, cur_fmt, with_symbol=True))}</td>\n"
            f"<td class='money' sorttable_customkey='{mkt_val:.6f}'>{html.escape(format_currency(mkt_val, cur_fmt, with_symbol=True))}</td>\n"
            f"<td class='money' sorttable_customkey='{cash_bal:.6f}'>{html.escape(format_currency(cash_bal, cur_fmt, with_symbol=True))}</td>\n"
            f"<td colspan='2' class='money' sorttable_customkey='{mkt_val + cash_bal:.6f}'>{html.escape(format_currency(mkt_val + cash_bal, cur_fmt, with_symbol=True))}</td>"
            "</tr>"
        )

    if not body_rows:
        return "", 0.0

    out = (
        '<div class="shadow">'
        "<table class='sortable table'>"
        "<col style='width: 50%'><col style='width: 12.5%'><col style='width: 12.5%'>"
        "<col style='width: 12.5%'><col style='width: 12.5%'>"
        "<thead><tr class='active'>"
        "<th>Stocks</th><th class='text-right'>Gain/Loss</th>\n"
        "<th class='text-right'>Market Value</th>\n"
        "<th class='text-right'>Cash Balance</th>\n"
        "<th class='text-right'>Total</th>\n"
        "<th nowrap class='text-right sorttable_nosort'>"
        "<a id='INVEST_label' onclick=\"toggleTable('INVEST');\" href='#INVEST' oncontextmenu='return false;'>[-]</a></th>\n"
        "</tr></thead><tbody id='INVEST'>\n"
        + "".join(body_rows)
        + "</tbody><tfoot><tr class='total'><td>Total:</td>"
        + f"<td class='money'>{html.escape(format_currency(grand_gain_loss, base_currency, with_symbol=True))}</td>"
        + f"<td class='money'>{html.escape(format_currency(grand_market, base_currency, with_symbol=True))}</td>"
        + f"<td class='money'>{html.escape(format_currency(grand_cash, base_currency, with_symbol=True))}</td>"
        + f"<td colspan='2' class='money'>{html.escape(format_currency(total_all, base_currency, with_symbol=True))}</td>"
        + "</tr></tfoot></table>\n</div>"
    )
    return out, total_all


def _asset_current_value(asset_row, today: date) -> Tuple[float, float]:
    """Return (initial_value, current_value) matching AssetModel::get_data_value."""
    init_val = float(asset_row["VALUE"] or 0.0)
    change_type = str(asset_row["VALUECHANGE"] or "None").strip()
    rate = float(asset_row["VALUECHANGERATE"] or 0.0)
    if change_type == "None" or rate == 0.0:
        return init_val, init_val

    start_raw = str(asset_row["STARTDATE"] or "")[:10]
    try:
        start_d = date.fromisoformat(start_raw)
    except ValueError:
        return init_val, init_val

    years = (today - start_d).days / 365.25
    if years <= 0:
        return init_val, init_val
    factor = (1.0 + rate / 100.0) if change_type == "Appreciates" else max(0.0, 1.0 - rate / 100.0)
    return init_val, init_val * (factor ** years)


def _compute_total_assets_value(conn, rate_resolver: _CurrencyRateResolver, today: date) -> float:
    cur = conn.cursor()
    if not _table_exists(cur, "ASSETS_V1"):
        return 0.0
    cur.execute("SELECT VALUE, VALUECHANGE, VALUECHANGERATE, STARTDATE, CURRENCYID FROM ASSETS_V1")
    total = 0.0
    for r in cur.fetchall():
        _, curr_val = _asset_current_value(r, today)
        cid = int(r["CURRENCYID"] or -1) if "CURRENCYID" in r.keys() and r["CURRENCYID"] is not None else -1
        total += curr_val * rate_resolver.get_rate(cid)
    return total


def _render_assets_widget(
    conn,
    flows: Dict[int, Tuple[float, float]],
    base_currency: Dict[str, Any],
    rate_resolver: _CurrencyRateResolver,
    today: date,
) -> str:
    """Render htmlWidgetAssets matching DashboardWidget.cpp."""
    cur = conn.cursor()
    if not _table_exists(cur, "ACCOUNTLIST_V1"):
        return ""

    cur.execute(
        """
        SELECT ACCOUNTID, ACCOUNTNAME, STATUS, INITIALBAL, CURRENCYID
        FROM ACCOUNTLIST_V1
        WHERE ACCOUNTTYPE = 'Asset'
        ORDER BY ACCOUNTNAME COLLATE NOCASE
        """
    )
    asset_accounts = cur.fetchall()
    if not asset_accounts:
        return ""

    assets_all: List[Any] = []
    if _table_exists(cur, "ASSETS_V1"):
        cur.execute("SELECT ASSETNAME, ASSETTYPE, VALUE, VALUECHANGE, VALUECHANGERATE, STARTDATE FROM ASSETS_V1")
        assets_all = cur.fetchall()

    max_assets = 10
    rows_count = 0
    init_disp = cur_disp = cash_disp = 0.0
    init_tot = cur_tot = cash_tot = 0.0
    row_html: List[str] = []

    def _row(name: str, initial: float, current: float, cash: float, href_link: bool = True) -> str:
        name_cell = (
            f"<a href='assets:' oncontextmenu='return false;' target='_blank'>{html.escape(name)}</a>"
            if href_link
            else html.escape(name)
        )
        return (
            "<tr>"
            f"<td sorttable_customkey='*{html.escape(name)}*'>{name_cell}</td>\n"
            f"<td class='money' sorttable_customkey='{initial:.2f}'>{html.escape(format_currency(initial, base_currency, with_symbol=True))}</td>\n"
            f"<td class='money' sorttable_customkey='{current:.2f}'>{html.escape(format_currency(current, base_currency, with_symbol=True))}</td>\n"
            f"<td class='money' sorttable_customkey='{cash:.2f}'>{html.escape(format_currency(cash, base_currency, with_symbol=True))}</td>\n"
            f"<td colspan='2' class='money' sorttable_customkey='{current + cash:.2f}'>{html.escape(format_currency(current + cash, base_currency, with_symbol=True))}</td>\n"
            "</tr>\n"
        )

    for acc in asset_accounts:
        if str(acc["STATUS"] or "Open").strip() == "Closed":
            continue
        aid = int(acc["ACCOUNTID"])
        name = str(acc["ACCOUNTNAME"] or "")
        cid = int(acc["CURRENCYID"] or -1)
        rate = rate_resolver.get_rate(cid)
        cash = (float(acc["INITIALBAL"] or 0.0) + flows.get(aid, (0.0, 0.0))[1]) * rate

        initial = current = 0.0
        for a in assets_all:
            if str(a["ASSETNAME"] or "") == name or str(a["ASSETTYPE"] or "") == name:
                iv, cv = _asset_current_value(a, today)
                initial += iv * rate
                current += cv * rate

        init_tot += initial
        cur_tot += current
        cash_tot += cash
        if rows_count < max_assets:
            init_disp += initial
            cur_disp += current
            cash_disp += cash
            row_html.append(_row(name, initial, current, cash))
        rows_count += 1

    if rows_count == 0:
        return ""

    if rows_count > max_assets:
        row_html.append(
            _row(
                f"Other Assets ({rows_count - max_assets})",
                init_tot - init_disp,
                cur_tot - cur_disp,
                cash_tot - cash_disp,
                href_link=False,
            )
        )

    return (
        '<div class="shadow">'
        "<table class='sortable table'><col style='width: 50%'><col style='width: 12.5%'>"
        "<col style='width: 12.5%'><col style='width: 12.5%'><col style='width: 12.5%'>"
        "<thead><tr class='active'>\n"
        "<th><a href='assets:' oncontextmenu='return false;' target='_blank'>Assets</a></th>"
        "<th class='text-right'>Initial Value</th>\n"
        "<th class='text-right'>Current Value</th>\n"
        "<th class='text-right'>Cash Balance</th>\n"
        "<th class='text-right'>Total</th>\n"
        "<th nowrap class='text-right sorttable_nosort'>"
        "<a id='ASSETS_label' onclick=\"toggleTable('ASSETS');\" href='#ASSETS' oncontextmenu='return false;'>[-]</a></th>\n"
        "</tr></thead><tbody id='ASSETS'>\n"
        + "".join(row_html)
        + "</tbody><tfoot><tr class='total'><td>Total:</td>\n"
        + f"<td class='money'>{html.escape(format_currency(init_tot, base_currency, with_symbol=True))}</td>\n"
        + f"<td class='money'>{html.escape(format_currency(cur_tot, base_currency, with_symbol=True))}</td>\n"
        + f"<td class='money'>{html.escape(format_currency(cash_tot, base_currency, with_symbol=True))}</td>\n"
        + f"<td colspan='2' class='money'>{html.escape(format_currency(cur_tot + cash_tot, base_currency, with_symbol=True))}</td>"
        + "</tr></tfoot></table>\n</div>"
    )


def _render_currency_rates_widget(
    conn,
    currencies: Dict[int, Dict[str, Any]],
    base_currency_id: int,
    rate_resolver: _CurrencyRateResolver,
) -> str:
    """Render htmlWidgetCurrency matching DashboardWidget.cpp."""
    cur = conn.cursor()
    used_ids = set()
    if base_currency_id > 0:
        used_ids.add(base_currency_id)

    if _table_exists(cur, "ACCOUNTLIST_V1"):
        cur.execute("SELECT DISTINCT CURRENCYID FROM ACCOUNTLIST_V1 WHERE STATUS != 'Closed'")
        for r in cur.fetchall():
            if r["CURRENCYID"] is not None:
                used_ids.add(int(r["CURRENCYID"]))

    if _table_exists(cur, "ASSETS_V1"):
        cur.execute("PRAGMA table_info(ASSETS_V1)")
        acols = {str(r["name"]).upper() for r in cur.fetchall()}
        if "CURRENCYID" in acols:
            cur.execute("SELECT DISTINCT CURRENCYID FROM ASSETS_V1")
            for r in cur.fetchall():
                if r["CURRENCYID"] is not None:
                    used_ids.add(int(r["CURRENCYID"]))

    used_rates: List[Tuple[str, float]] = []
    for cid in sorted(currencies.keys()):
        if cid not in used_ids:
            continue
        sym = str(currencies[cid].get("CURRENCY_SYMBOL") or "").strip()
        if not sym:
            continue
        rate = rate_resolver.get_rate(cid)
        if rate <= 0:
            rate = 1.0
        used_rates.append((sym, rate))
        if len(used_rates) >= 10:
            break

    if len(used_rates) <= 1:
        return ""

    header = "".join(f"<th class='text-center'>{html.escape(sym)}</th>" for sym, _ in used_rates)
    rows_html: List[str] = []
    for sym_i, rate_i in used_rates:
        cells = []
        for sym_j, rate_j in used_rates:
            if sym_j == sym_i:
                cells.append("<td class='active'></td>")
            else:
                val = rate_j / rate_i
                cells.append(f"<td class='money'>{val:.4f}</td>")
        rows_html.append(f"<tr><td class='success'>{html.escape(sym_i)}</td>{''.join(cells)}</tr>")

    return (
        '<div class="shadow"><table class="table"><thead>'
        "<tr class='active'><th>Currency Exchange Rates</th>"
        "<th nowrap class='text-right sorttable_nosort'>"
        "<a id='CURRENCY_RATES_label' onclick=\"toggleTable('CURRENCY_RATES');\" href='#CURRENCY_RATES' oncontextmenu='return false;'>[-]</a>"
        "</th></tr></thead><tbody id='CURRENCY_RATES'><tr>"
        "<td style='padding: 0px; padding-left: 0px; padding-right: 0px; width: 100%;' colspan='2'>"
        '<table class="table"><thead><tr><th nowrap class="text-right sorttable_nosort"></th>'
        + header
        + "</tr></thead><tbody>"
        + "".join(rows_html)
        + "</tbody></table></td></tr></tbody></table></div>"
    )


def _render_bills_and_deposits_widget(
    conn,
    currencies: Dict[int, Dict[str, Any]],
    base_currency: Dict[str, Any],
    today: date,
) -> str:
    """Render htmlWidgetBillsAndDeposits matching DashboardWidget.cpp."""
    cur = conn.cursor()
    if not _table_exists(cur, "BILLSDEPOSITS_V1"):
        return ""

    acct_map: Dict[int, Tuple[str, int]] = {}
    if _table_exists(cur, "ACCOUNTLIST_V1"):
        cur.execute("SELECT ACCOUNTID, ACCOUNTNAME, CURRENCYID FROM ACCOUNTLIST_V1")
        for r in cur.fetchall():
            acct_map[int(r["ACCOUNTID"])] = (str(r["ACCOUNTNAME"] or ""), int(r["CURRENCYID"] or -1))

    payee_map: Dict[int, str] = {}
    if _table_exists(cur, "PAYEE_V1"):
        cur.execute("SELECT PAYEEID, PAYEENAME FROM PAYEE_V1")
        for r in cur.fetchall():
            payee_map[int(r["PAYEEID"])] = str(r["PAYEENAME"] or "")

    cur.execute(
        """
        SELECT BDID, ACCOUNTID, TOACCOUNTID, PAYEEID, TRANSCODE, TRANSAMOUNT,
               TRANSDATE, NEXTOCCURRENCEDATE, NOTES
        FROM BILLSDEPOSITS_V1
        ORDER BY TRANSDATE ASC
        """
    )
    items: List[Tuple[int, str, str, float, Dict[str, Any], str]] = []
    for r in cur.fetchall():
        pay_raw = str(r["TRANSDATE"] or "")[:10]
        due_raw = str(r["NEXTOCCURRENCEDATE"] or pay_raw)[:10]
        try:
            pay_date = date.fromisoformat(pay_raw)
        except ValueError:
            continue
        pay_days = (pay_date - today).days
        if pay_days > 14:
            continue
        try:
            due_date = date.fromisoformat(due_raw)
            due_days = (due_date - today).days
        except ValueError:
            due_days = pay_days

        if pay_days > 0:
            desc = _plural_days(pay_days, "day", "days")
        else:
            desc = "*" + _plural_days(-pay_days, "day delay", "days delay")
        if due_days < 0:
            desc = "*" + _plural_days(-due_days, "day overdue", "days overdue")

        aid = int(r["ACCOUNTID"] or -1)
        acc_name, acc_cid = acct_map.get(aid, ("", -1))
        cur_fmt = currencies.get(acc_cid, base_currency)
        code = str(r["TRANSCODE"] or "").strip()

        if code == "Transfer":
            to_id = int(r["TOACCOUNTID"] or -1)
            to_name = acct_map.get(to_id, ("", -1))[0]
            label_html = f"{html.escape(to_name)} &larr; {html.escape(acc_name)}"
        else:
            pid = int(r["PAYEEID"] or -1)
            pname = payee_map.get(pid, "")
            arrow = " &rarr; " if code == "Withdrawal" else " &larr; "
            label_html = f"{html.escape(acc_name)}{arrow}{html.escape(pname)}"

        amt = float(r["TRANSAMOUNT"] or 0.0)
        if code == "Withdrawal":
            amt = -amt
        notes = str(r["NOTES"] or "").strip()
        if len(notes) > 150:
            notes = notes[:150] + "\u2026"
        items.append((pay_days, label_html, desc, amt, cur_fmt, notes))

    if not items:
        return ""

    rows_html: List[str] = []
    for pay_days, label_html, desc, amt, cur_fmt, notes in items:
        tr_cls = "class='danger'" if pay_days < 0 else ""
        notes_html = f"<br><i>{html.escape(notes)}</i>" if notes else ""
        rows_html.append(
            f"<tr {tr_cls}>\n"
            f"<td>{label_html}{notes_html}</td>"
            f"<td class='money'>{html.escape(format_currency(amt, cur_fmt, with_symbol=True))}</td>\n"
            f"<td class='money'>{html.escape(desc)}</td></tr>\n"
        )

    return (
        '<div class="shadow">'
        "<table class='table'>\n<thead>\n<tr class='active'><th>"
        '<a href="billsdeposits:" oncontextmenu="return false;" target="_blank">Upcoming Transactions</a>'
        "</th>\n<th></th>\n"
        f"<th nowrap class='text-right sorttable_nosort'>{len(items)} "
        "<a id='BILLS_AND_DEPOSITS_label' onclick=\"toggleTable('BILLS_AND_DEPOSITS');\" "
        "href='#BILLS_AND_DEPOSITS' oncontextmenu='return false;'>[-]</a></th></tr>\n"
        "</thead></table>\n"
        "<table class='table' id='BILLS_AND_DEPOSITS'>\n"
        "<thead><tr><th>Account/Payee</th>\n<th class='text-right'>Amount</th>\n"
        "<th class='text-right'>Remaining</th></tr></thead>\n"
        + "".join(rows_html)
        + "</table>\n</div>"
    )


def _render_top7_categories_widget(
    conn,
    acct_currency: Dict[int, int],
    base_currency: Dict[str, Any],
    rate_resolver: _CurrencyRateResolver,
    foreign_links: set,
    today: date,
) -> str:
    """Render htmlWidgetTop7Categories (mmLast30Days: 1 Month Ago to Date) matching DashboardWidget.cpp."""
    cur = conn.cursor()
    if not _table_exists(cur, "CHECKINGACCOUNT_V1"):
        return ""

    range_title, b_str, e_str = _mmex_last_30_days_bounds(today)
    cur.execute("PRAGMA table_info(CHECKINGACCOUNT_V1)")
    cols = {str(r["name"]).upper() for r in cur.fetchall()}
    del_sql = "AND IFNULL(DELETEDTIME, '') = ''" if "DELETEDTIME" in cols else ""

    params: List[Any] = []
    date_sql = ""
    if b_str:
        date_sql += " AND substr(TRANSDATE, 1, 10) >= ?"
        params.append(b_str)
    if e_str:
        date_sql += " AND substr(TRANSDATE, 1, 10) <= ?"
        params.append(e_str)

    cur.execute(
        f"""
        SELECT TRANSID, ACCOUNTID, TOACCOUNTID, TRANSCODE, TRANSAMOUNT, STATUS, TRANSDATE, CATEGID
        FROM CHECKINGACCOUNT_V1
        WHERE TRANSCODE != 'Transfer'
          AND IFNULL(UPPER(STATUS), '') NOT IN ('V', 'D')
          {del_sql}
          {date_sql}
        """,
        params,
    )
    rows = cur.fetchall()
    split_map = _load_split_map(conn, "SPLITTRANSACTIONS_V1", "TRANSID")
    cat_names = _load_category_fullnames(conn)

    stat: Dict[int, float] = {}
    for r in rows:
        if _is_foreign_as_transfer(r, foreign_links):
            continue
        tid = int(r["TRANSID"])
        aid = int(r["ACCOUNTID"])
        cid = acct_currency.get(aid, -1)
        tx_date = str(r["TRANSDATE"] or "")[:10]
        rate = rate_resolver.get_rate(cid, tx_date)
        sign = -1.0 if str(r["TRANSCODE"] or "").strip() == "Withdrawal" else 1.0

        splits = split_map.get(tid)
        if splits:
            for scid, samt in splits:
                stat[scid] = stat.get(scid, 0.0) + samt * rate * sign
        else:
            cat_id = int(r["CATEGID"] or -1)
            amt = float(r["TRANSAMOUNT"] or 0.0)
            stat[cat_id] = stat.get(cat_id, 0.0) + amt * rate * sign

    negatives = [(cat_names.get(k, ""), v) for k, v in stat.items() if v < 0]
    if not negatives:
        return ""

    negatives.sort(key=lambda item: item[1])
    top7 = negatives[:7]

    body_rows = []
    for cname, total_val in top7:
        disp_name = cname if cname else "\u2026"
        body_rows.append(
            f"<tr><td>{html.escape(disp_name)}</td>"
            f"<td class='money' sorttable_customkey='{total_val:.6f}'>"
            f"{html.escape(format_currency(total_val, base_currency, with_symbol=True))}</td>\n</tr>\n"
        )

    return (
        '<div class="shadow">'
        "<table class='table'>"
        "<tr class='active'>"
        f"<th>Top Withdrawals: {html.escape(range_title)}</th>"
        "<th nowrap class='text-right sorttable_nosort'>"
        "<a id='TOP_CATEGORIES_label' onclick=\"toggleTable('TOP_CATEGORIES');\" "
        "href='#TOP_CATEGORIES' oncontextmenu='return false;'>[-]</a>"
        "</th></tr>"
        "<tr><td style='padding: 0px; padding-left: 0px; padding-right: 0px; width: 100%;' colspan='2'>"
        "<table class='sortable table' id='TOP_CATEGORIES'>"
        "<thead><tr><th>Category</th><th class='text-right'>Summary</th></tr></thead>"
        "<tbody>\n"
        + "".join(body_rows)
        + "</tbody></table></td></tr></table>"
        "</div>"
    )


def render_dashboard_html(conn) -> str:
    """Render the full MMEX Desktop-aligned Dashboard (Home Page) HTML document."""
    settings = load_db_settings(conn)
    today = date.today()
    today_iso = today.isoformat()

    base_currency_id = int(settings.get("base_currency_id") or -1)
    base_currency = settings.get("base_currency") or {}
    currencies = _load_currencies(conn)
    rate_resolver = _CurrencyRateResolver(conn, settings)
    foreign_links = _load_foreign_transfer_links(conn)

    html_scale = int(settings.get("html_scale") or 100)
    view_mode = (settings.get("view_accounts") or "All").strip().lower()
    ignore_future = bool(settings.get("ignore_future_transactions_homepage", True))
    show_reconciled = bool(settings.get("show_reconciled_in_home_page", True))
    toggles = settings.get("home_page_status") or {}

    cur = conn.cursor()
    acct_rows_by_type: Dict[str, List[Any]] = {}
    acct_currency: Dict[int, int] = {}
    if _table_exists(cur, "ACCOUNTLIST_V1"):
        cur.execute(
            """
            SELECT ACCOUNTID, ACCOUNTNAME, ACCOUNTTYPE, STATUS, FAVORITEACCT,
                   INITIALBAL, CURRENCYID, WEBSITE
            FROM ACCOUNTLIST_V1
            ORDER BY ACCOUNTNAME COLLATE NOCASE
            """
        )
        for r in cur.fetchall():
            acct_currency[int(r["ACCOUNTID"])] = int(r["CURRENCYID"] or -1)
            if str(r["STATUS"] or "Open").strip() != "Closed":
                atype = str(r["ACCOUNTTYPE"] or "")
                acct_rows_by_type.setdefault(atype, []).append(r)

    flows, valid_trx_rows = _compute_account_flows(conn, ignore_future, today_iso)
    nav_sections = _resolve_navigator_sections(settings.get("infotable") or {})

    # Build left-column blocks in NAVIGATOR_SETTINGS order (DashboardPanel.cpp:150-196)
    left_blocks: List[str] = []
    open_account_shadow = False
    account_buf: List[str] = []
    t_balance = 0.0
    t_account_balance = 0.0
    t_reconciled = 0.0
    stocks_total = 0.0
    asset_active = False

    def _flush_account_shadow() -> None:
        nonlocal open_account_shadow
        if open_account_shadow:
            if account_buf:
                left_blocks.append('<div class="shadow">' + "".join(account_buf) + "</div>")
            account_buf.clear()
            open_account_shadow = False

    for sec in nav_sections:
        if not sec.get("active", True):
            continue
        panel = sec.get("panel")
        atype = sec.get("account_type", "")

        if panel == "journal" and atype in _ACCOUNT_TYPE_TOGGLE_ID:
            open_account_shadow = True
            tbl_html, tab_bal, tab_rec = _render_account_table(
                acct_rows_by_type.get(atype, []),
                flows,
                currencies,
                base_currency,
                rate_resolver,
                sec.get("name") or _ACCOUNT_TYPE_DEFAULT_TITLE.get(atype, atype),
                _ACCOUNT_TYPE_TOGGLE_ID[atype],
                view_mode,
                show_reconciled,
            )
            if tbl_html:
                account_buf.append(tbl_html)
            t_account_balance += tab_bal
            t_reconciled += tab_rec
        elif panel == "stocks":
            _flush_account_shadow()
            stocks_html, stocks_total = _render_stocks_widget(
                conn, flows, currencies, base_currency, rate_resolver
            )
            if stocks_html:
                left_blocks.append(stocks_html)
            t_balance += stocks_total
            # Share accounts cash balance is added to tBalance in DashboardPanel.cpp:175
            _, sh_bal, _ = _render_account_table(
                acct_rows_by_type.get("Shares", []),
                flows,
                currencies,
                base_currency,
                rate_resolver,
                "Share Accounts",
                "SHARE_ACCOUNTS_INFO",
                view_mode,
                show_reconciled,
            )
            t_balance += sh_bal
        elif panel == "assets":
            _flush_account_shadow()
            asset_active = True
            assets_html = _render_assets_widget(
                conn, flows, base_currency, rate_resolver, today
            )
            if assets_html:
                left_blocks.append(assets_html)
            t_balance += _compute_total_assets_value(conn, rate_resolver, today)
            _, as_bal, _ = _render_account_table(
                acct_rows_by_type.get("Asset", []),
                flows,
                currencies,
                base_currency,
                rate_resolver,
                "Assets",
                "ASSETS",
                view_mode,
                show_reconciled,
            )
            t_balance += as_bal

    _flush_account_shadow()

    currency_html = _render_currency_rates_widget(conn, currencies, base_currency_id, rate_resolver)
    if currency_html:
        left_blocks.append(currency_html)

    # Grand Total bar (htmlWidgetGrandTotals)
    total_assets_val = _compute_total_assets_value(conn, rate_resolver, today)
    grand_rec_val = t_reconciled if show_reconciled else t_account_balance
    grand_rec_label = "Reconciled" if show_reconciled else "Accounts"
    grand_total_parts = [
        "<th>Total Net Worth</th>",
        f"<th>{grand_rec_label}: <span class='money'>{html.escape(format_currency(grand_rec_val, base_currency, with_symbol=True))}</span></th>",
    ]
    if asset_active:
        grand_total_parts.append(
            f"<th>Assets: <span class='money'>{html.escape(format_currency(total_assets_val, base_currency, with_symbol=True))}</span></th>"
        )
    grand_total_parts.extend([
        f"<th>Stock: <span class='money'>{html.escape(format_currency(stocks_total, base_currency, with_symbol=True))}</span></th>",
        f"<th>Balance: <span class='money'>{html.escape(format_currency(t_balance + t_account_balance, base_currency, with_symbol=True))}</span></th>",
    ])
    grand_total_html = "".join(grand_total_parts)

    # Income vs Expenses (htmlWidgetIncomeVsExpenses)
    ive_title, ive_b, ive_e = _resolve_incexp_range(settings, today)
    t_income = 0.0
    t_expenses = 0.0
    if _table_exists(cur, "CHECKINGACCOUNT_V1"):
        cur.execute("PRAGMA table_info(CHECKINGACCOUNT_V1)")
        cols = {str(r["name"]).upper() for r in cur.fetchall()}
        del_sql = "AND IFNULL(DELETEDTIME, '') = ''" if "DELETEDTIME" in cols else ""
        params_ive: List[Any] = []
        date_sql_ive = ""
        if ive_b:
            date_sql_ive += " AND substr(TRANSDATE, 1, 10) >= ?"
            params_ive.append(ive_b)
        if ive_e:
            date_sql_ive += " AND substr(TRANSDATE, 1, 10) <= ?"
            params_ive.append(ive_e)
        cur.execute(
            f"""
            SELECT TRANSID, ACCOUNTID, TOACCOUNTID, TRANSCODE, TRANSAMOUNT, STATUS, TRANSDATE
            FROM CHECKINGACCOUNT_V1
            WHERE TRANSCODE != 'Transfer'
              AND IFNULL(UPPER(STATUS), '') NOT IN ('V', 'D')
              {del_sql}
              {date_sql_ive}
            """,
            params_ive,
        )
        for r in cur.fetchall():
            if _is_foreign_as_transfer(r, foreign_links):
                continue
            aid = int(r["ACCOUNTID"])
            if aid not in acct_currency:
                continue
            cid = acct_currency[aid]
            rate = rate_resolver.get_rate(cid, str(r["TRANSDATE"] or "")[:10])
            amt = float(r["TRANSAMOUNT"] or 0.0) * rate
            if str(r["TRANSCODE"] or "").strip() == "Deposit":
                t_income += amt
            else:
                t_expenses += amt

    ive_payload = {
        "0": f"Income vs. Expenses: {ive_title}",
        "1": "Type",
        "2": "Amount",
        "3": "Income",
        "4": format_currency(t_income, base_currency, with_symbol=True),
        "5": "Expenses",
        "6": format_currency(t_expenses, base_currency, with_symbol=True),
        "7": "Difference:",
        "8": format_currency(t_income - t_expenses, base_currency, with_symbol=True),
        "9": "Income/Expenses",
        "10": f"{t_income:.2f}",
        "11": f"{t_expenses:.2f}",
    }

    # Transaction Statistics (htmlWidgetStatistics)
    follow_up_count = 0
    total_tx_count = 0
    for r in valid_trx_rows:
        st = str(r["STATUS"] or "").strip().upper()
        if st == "D":
            continue
        total_tx_count += 1
        if _is_foreign_as_transfer(r, foreign_links):
            continue
        if st == "F":
            follow_up_count += 1

    stats_payload: Dict[str, Any] = {"NAME": "Transaction Statistics"}
    if follow_up_count > 0:
        stats_payload["Follow Up On Transactions: "] = follow_up_count
    stats_payload["Total Transactions: "] = total_tx_count

    bills_html = _render_bills_and_deposits_widget(conn, currencies, base_currency, today)
    top7_html = _render_top7_categories_widget(
        conn, acct_currency, base_currency, rate_resolver, foreign_links, today
    )

    cur_scale = _currency_precision(base_currency)
    grp_sep = str(base_currency.get("GROUP_SEPARATOR") if base_currency.get("GROUP_SEPARATOR") is not None else ",")
    dec_pt = str(base_currency.get("DECIMAL_POINT") or ".")
    pfx_sym = str(base_currency.get("PFX_SYMBOL") or "")
    sfx_sym = str(base_currency.get("SFX_SYMBOL") or "")

    return f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8" />
    <meta http-equiv="Content-Type" content="text/html; charset=UTF-8" />
    <title>Home Page</title>
    <script src="/static/apexcharts.min.js"></script>
    <script src="/static/sorttable.js"></script>
    <link href="/static/master.css" rel="stylesheet" />
    <style>
        body {{
            font-size: {html_scale}%;
        }}
    </style>
</head>
<body>
    <table width="100%">
        <tr valign="top">
        <td colspan="2">
            <!--Grand total-->
            <table class="table" style="position: fixed; top: 0; z-index: 999; white-space: nowrap;">
                <thead>
                    <tr>
                        <th width="5%"></th>
                        {grand_total_html}
                        <th width="5%"></th>
                    </tr>
                </thead>
            </table>
        </td>
        </tr>
        <tr height="25px"></tr>
        <tr valign="top">
            <td width="50%">
                {"".join(left_blocks)}
            </td>
            <td>
                <!--Income vs Expenses -->
                <div class="shadow">
                <table class="table">
                    <thead>
                        <tr class="active">
                            <th id="ive_name">#</th>
                            <th></th>
                        </tr>
                    </thead>
                    <tbody>
                        <tr>
                            <td style="vertical-align:middle" width="70%">
                            <div class="col-xs-11" style="min-width: 256px">
                                <div id="reportChart" width="312" height="256"></div>
                            </div>
                            </td>
                            <td style="vertical-align:middle" width="30%">
                            <div class="col-xs-11">
                                <table class="table">
                                    <thead>
                                        <tr>
                                            <th id="ive_type">Type</th>
                                            <th id="ive_amount" class="text-right">Amount</th>
                                        </tr>
                                    </thead>
                                    <tbody>
                                        <tr>
                                            <td id="ive_income_l">Income</td>
                                            <td id="ive_income" class="money"></td>
                                        </tr>
                                        <tr>
                                            <td id="ive_expenses_l">Expenses</td>
                                            <td id="ive_expenses" class="money"></td>
                                        </tr>
                                    </tbody>
                                    <tfoot>
                                        <tr class="total">
                                            <td id="ive_difference_l">Difference:</td>
                                            <td id="ive_difference" class="money"></td>
                                        </tr>
                                    </tfoot>
                                </table>
                            <div class="col-xs-1"></div>
                            </div>
                            </td>
                        </tr>
                    </tbody>
                </table>
                </div>
                <script>
                    var ive_json = {json.dumps(ive_payload)};
                    document.getElementById('ive_name').textContent = ive_json['0'];
                    document.getElementById('ive_type').textContent = ive_json['1'];
                    document.getElementById('ive_amount').textContent = ive_json['2'];
                    document.getElementById('ive_income_l').textContent = ive_json['3'];
                    document.getElementById('ive_income').textContent = ive_json['4'];
                    document.getElementById('ive_expenses_l').textContent = ive_json['5'];
                    document.getElementById('ive_expenses').textContent = ive_json['6'];
                    document.getElementById('ive_difference_l').textContent = ive_json['7'];
                    document.getElementById('ive_difference').textContent = ive_json['8'];
                    var data = {{
                        chart: {{ type: 'bar', foreColor: '{COLOR_FORECOLOR}', toolbar: {{ show: false }} }},
                        dataLabels: {{ enabled: false }},
                        colors: ['{COLOR_CREDIT}', '{COLOR_DEBIT}'],
                        tooltip: {{
                            theme: "dark",
                            y: {{
                                formatter: function(value) {{
                                    var fixed = Number(value || 0).toFixed({cur_scale});
                                    var parts = fixed.split('.');
                                    parts[0] = parts[0].replace(/\\B(?=(\\d{{3}})+(?!\\d))/g, '{_js_str(grp_sep)}');
                                    var formatted = parts.length > 1 ? parts[0] + '{_js_str(dec_pt)}' + parts[1] : parts[0];
                                    return '{_js_str(pfx_sym)}' + formatted + '{_js_str(sfx_sym)}';
                                }}
                            }}
                        }},
                        xaxis: {{ labels: {{ show: false }}, categories: [ive_json['9']] }},
                        series: [
                            {{ data: [parseFloat(ive_json['10'])], name: ive_json['3'] }},
                            {{ data: [parseFloat(ive_json['11'])], name: ive_json['5'] }}
                        ]
                    }};
                    var chart = new ApexCharts(document.getElementById('reportChart'), data);
                    chart.render();
                </script>
                {bills_html}
                {top7_html}
                <!--Transaction Statistics -->
                <div class="shadow">
                <table class="table">
                <thead>
                    <tr class="active">
                        <th id="stat_name"></th>
                        <th></th>
                    </tr>
                </thead>
                <tbody id="stats">
                </tbody>
                </table>
                </div>
                <!--Transaction Statistics end-->
            </td>
        </tr>
    </table>
</body>
<script>
    function toggleTable(id) {{
        var elem = document.getElementById(id);
        var label = document.getElementById(id + "_label");
        if (!elem || !label) return;
        var hide = elem.style.display == "none";
        if (hide) {{
            elem.style.display = "";
            label.innerHTML = "[-]";
        }} else {{
            elem.style.display = "none";
            label.innerHTML = "[+]";
        }}
    }}
    function createTableRowContent(rowObject, data, cellType) {{
        var rowContent = document.createElement(cellType);
        var cell = document.createTextNode(data);
        rowContent.appendChild(cell);
        rowObject.appendChild(rowContent);
    }}
    function createTableData(rowObject, data) {{
        createTableRowContent(rowObject, data, 'td');
    }}
    var t = {json.dumps(toggles)};
    for (var k in t) {{
        if (!t[k] && document.getElementById(k)) {{
            toggleTable(k);
        }}
    }}
</script>
<script>
    var elements = document.getElementsByClassName("money");
    for (var i = 0; i < elements.length; i++) {{
        var element = elements[i];
        element.style.textAlign = 'right';
        if (element.innerHTML.indexOf("-") > -1) {{
            element.style.color = "#f75e5e";
        }}
        element.style.whiteSpace = "nowrap";
    }}
</script>
<script>
    var stats_json = {json.dumps(stats_payload)};
    var tbody = document.getElementById('stats');
    tbody.innerHTML = "";
    for (var obj in stats_json) {{
        if (obj != 'NAME') {{
            var row = document.createElement('tr');
            createTableData(row, obj);
            var cell = document.createElement("td");
            var cellText = document.createTextNode(stats_json[obj]);
            cell.style.textAlign = 'right';
            cell.appendChild(cellText);
            row.appendChild(cell);
            tbody.appendChild(row);
        }} else {{
            document.getElementById('stat_name').textContent = stats_json[obj];
        }}
    }}
</script>
<script>
    document.addEventListener('click', function(ev) {{
        var a = ev.target && ev.target.closest ? ev.target.closest('a[href]') : null;
        if (!a) return;
        var href = a.getAttribute('href') || '';
        if (/^(acct|stock|assets|billsdeposits):/i.test(href)) {{
            ev.preventDefault();
            if (window.parent && window.parent !== window) {{
                window.parent.postMessage({{ type: 'mmex-dashboard-nav', href: href }}, '*');
            }}
        }}
    }});
</script>
</html>
"""
