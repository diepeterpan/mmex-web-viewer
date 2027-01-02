import sqlite3
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.date_ranges import _split_label_name, evaluate_range_label, load_date_ranges
from app.db import open_mmb_readonly, reset_active_mmb_path
from app.html_builder import format_currency, render_report_document
from app.main import SESSIONS, app
from app.native_reports import (
    NATIVE_REPORT_HANDLERS,
    _CurrencyRateResolver,
    _expand_schedule_dates,
    _load_category_fullnames,
    render_native_report,
)
from app.report_engine import render_grm_report
from app.settings import extract_saved_report_defaults, format_mmex_date, load_db_settings
from script.create_sample_db import create_sample_db, create_sample_ini_db
from script.sync_mmex_native_reports import (
    parse_mmframe_reports,
    parse_report_base_params,
    parse_report_id_enum,
    parse_reporting_range_defaults,
)


@pytest.fixture()
def sample_mmb(tmp_path, monkeypatch):
    mmb_file = tmp_path / "test_sample.mmb"
    create_sample_db(str(mmb_file), "demo1234", compat=4, force=True)
    monkeypatch.setenv("MMB_PATH", str(mmb_file))
    SESSIONS.clear()
    return mmb_file


@pytest.fixture()
def auth_client(sample_mmb):
    client = TestClient(app)
    res = client.post("/api/login", json={"password": "demo1234"})
    assert res.status_code == 200
    return client


def test_version_file_loaded():
    version_path = Path(__file__).resolve().parent.parent / "VERSION"
    assert version_path.is_file()
    expected = version_path.read_text(encoding="utf-8").strip()
    assert app.version == expected
    client = TestClient(app)
    assert client.get("/api/status").json()["version"] == expected
    home = client.get("/")
    assert home.status_code == 200
    assert f'<span class="version-pill">v{expected}</span>' in home.text
    assert f'<div class="login-version">v{expected}</div>' in home.text


def test_auth_lifecycle_and_emb_extension(sample_mmb, tmp_path, monkeypatch):
    client = TestClient(app)
    assert client.get("/").status_code == 200
    assert client.get("/api/reports").status_code == 401
    assert client.get("/api/settings").status_code == 401
    assert client.post("/api/login", json={"password": "wrong"}).status_code == 401

    login_res = client.post("/api/login", json={"password": "demo1234"})
    assert login_res.status_code == 200
    assert "mmex_session" in login_res.cookies

    assert client.get("/api/reports").status_code == 200
    assert client.post("/api/logout").status_code == 200
    assert client.get("/api/reports").status_code == 401

    # Encrypted .emb file extension works identically
    emb_file = tmp_path / "finances.emb"
    create_sample_db(str(emb_file), "embpass", compat=4, force=True)
    monkeypatch.setenv("MMB_PATH", str(emb_file))
    SESSIONS.clear()
    assert client.post("/api/login", json={"password": "embpass"}).status_code == 200
    assert client.get("/api/reports").status_code == 200


def test_sqlcipher_v3_fallback(tmp_path, monkeypatch):
    mmb_v3 = tmp_path / "test_v3.mmb"
    create_sample_db(str(mmb_v3), "v3pass", compat=3, force=True)
    monkeypatch.setenv("MMB_PATH", str(mmb_v3))
    with open_mmb_readonly("v3pass") as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM ACCOUNTLIST_V1")
        assert cur.fetchone()[0] == 12


def test_db_settings_loading_and_fallbacks(sample_mmb):
    with open_mmb_readonly("demo1234") as conn:
        s = load_db_settings(conn)
        assert s["username"] == "Demo Household"
        assert s["date_format"] == "%d/%m/%Y"
        assert s["financial_year"] == {"month": 4, "day": 1}
        assert s["reporting_first_day"] == 1
        assert s["reporting_first_weekday"] == "Mon"
        assert s["reporting_first_weekday_idx"] == 0
        assert s["hidden_reports"] == ["My Usage"]
        assert s["base_currency"]["PFX_SYMBOL"] == "$"
        assert s["html_scale"] == 100
        assert any(item["INFONAME"] == "DATEFORMAT" for item in s["infotable_loop"])

    empty = sqlite3.connect(":memory:")
    empty.row_factory = sqlite3.Row
    s_empty = load_db_settings(empty)
    assert s_empty["financial_year"] == {"month": 7, "day": 1}
    assert s_empty["date_format"] == "%Y-%m-%d"
    assert s_empty["reporting_first_day"] == 1
    assert s_empty["reporting_first_weekday"] == "Mon"
    assert s_empty["hidden_reports"] == []
    assert s_empty["html_scale"] == 100

    bad = sqlite3.connect(":memory:")
    bad.row_factory = sqlite3.Row
    bad.executescript(
        """
        CREATE TABLE INFOTABLE_V1 (INFOID INT, INFONAME TEXT, INFOVALUE TEXT);
        CREATE TABLE SETTING_V1 (SETTINGID INT, SETTINGNAME TEXT, SETTINGVALUE TEXT);
        INSERT INTO INFOTABLE_V1 VALUES (1, 'FINANCIAL_YEAR_START_MONTH', '99');
        INSERT INTO INFOTABLE_V1 VALUES (2, 'FINANCIAL_YEAR_START_DAY', 'abc');
        INSERT INTO INFOTABLE_V1 VALUES (3, 'REPORTING_FIRST_WEEKDAY', 'Sunday');
        INSERT INTO INFOTABLE_V1 VALUES (4, 'HIDDEN_REPORTS', '{not-json');
        INSERT INTO SETTING_V1 VALUES (1, 'HTMLSCALE', '999');
        """
    )
    s_bad = load_db_settings(bad)
    assert s_bad["financial_year"] == {"month": 7, "day": 1}
    assert s_bad["reporting_first_weekday"] == "Sun"
    assert s_bad["reporting_first_weekday_idx"] == 6
    assert s_bad["hidden_reports"] == []
    assert s_bad["html_scale"] == 100

    assert format_mmex_date("2026-12-27", "%d/%m/%Y") == "27/12/2026"
    assert format_mmex_date("2026-12-27", "%b %d, %Y") == "Dec 27, 2026"
    # MMEX Desktop native %Mon and %w tokens (must NOT become 28-00on-2026)
    assert format_mmex_date("2026-12-28", "%d-%Mon-%Y") == "28-Dec-2026"
    assert format_mmex_date("2026-12-28", "%d %Mon %Y") == "28 Dec 2026"
    assert format_mmex_date("2026-12-28", "%d-%Mon-%y") == "28-Dec-26"
    assert format_mmex_date("2026-12-28", "%d %Mon'%y") == "28 Dec'26"
    assert format_mmex_date("2026-12-28", "%w %d %Mon'%y") == "Mon 28 Dec'26"
    assert format_mmex_date("not-a-date", "%d/%m/%Y") == "not-a-date"
    assert format_mmex_date("", "%d/%m/%Y") == ""

    # Per-report saved defaults (REPORT_FILTER_DEDICATED_<id>/ALL + REPORT_<id>)
    sample_info = {
        "REPORT_FILTER_ALL": '{"FILTER_ID": 1, "FILTER_DATE": "Current year"}',
        "REPORT_FILTER_DEDICATED_5": '{"FILTER_ID": 1, "FILTER_DATE": "Current month"}',
        "REPORT_FILTER_DEDICATED_6": '{"FILTER_ID": 2, "FILTER_DATE_BEGIN": "2026-01-01", "FILTER_DATE_END": "2026-06-30"}',
        "REPORT_13": '{"FORWARDMONTHS": 6, "CHART": 1}',
        "REPORT_99": "{bad-json",
    }
    assert extract_saved_report_defaults(sample_info, 5) == {"filter_mode": "range", "filter_date": "Current month"}
    assert extract_saved_report_defaults(sample_info, 6) == {
        "filter_mode": "picker",
        "begin_date": "2026-01-01",
        "end_date": "2026-06-30",
    }
    assert extract_saved_report_defaults(sample_info, 13) == {
        "filter_mode": "range",
        "filter_date": "Current year",
        "forward_months": 6,
        "chart": "hide",
    }
    assert extract_saved_report_defaults(sample_info, 99) == {"filter_mode": "range", "filter_date": "Current year"}


def test_date_ranges_db_defaults_and_custom_anchors(auth_client):
    res = auth_client.get("/api/date-ranges")
    assert res.status_code == 200
    data = res.json()
    assert data["source"] == "database"
    assert data["financial_year"] == {"month": 4, "day": 1}
    assert data["date_format"] == "%d/%m/%Y"
    names = {r["name"]: r for r in data["ranges"]}
    primary_names = [r["name"] for r in data["ranges"] if r["group"] == "primary"]
    assert primary_names[:11] == [
        "All",
        "All to week",
        "All to month",
        "All to quarter",
        "All to year",
        "Current year",
        "Current financial year",
        "Current quarter",
        "Current month",
        "Current week",
        "Today",
    ]
    assert primary_names[-1] == "Last 6 Months (DB Custom)"
    assert names["Current financial year"]["start_date"].endswith("-04-01")

    mem = sqlite3.connect(":memory:")
    mem.row_factory = sqlite3.Row
    default_data = load_date_ranges(mem)
    assert default_data["source"] == "default"
    assert default_data["financial_year"] == {"month": 7, "day": 1}
    assert len(default_data["ranges"]) == 28

    ref = date(2026, 5, 10)
    assert evaluate_range_label("M", today=ref, cal_day=15) == ("2026-04-15", "2026-05-14")
    assert evaluate_range_label("W", today=ref, first_weekday=6) == ("2026-05-10", "2026-05-16")
    assert evaluate_range_label("W", today=ref, first_weekday=0) == ("2026-05-04", "2026-05-10")
    assert evaluate_range_label("Y F", today=ref, fy_month=7, fy_day=1) == ("2025-07-01", "2026-06-30")
    assert evaluate_range_label("T .. A, -1 Y", today=ref) == ("2025-05-10", "")


def test_native_tree_manifest_conditions_and_reports(auth_client, sample_mmb):
    reps = auth_client.get("/api/reports").json()
    assert "standard" not in reps
    assert "builtin" not in reps
    assert reps["mmex_release"] == "v1.9.5"

    # Sample DB has investments (Stocks Report) + no budgets, and hides "My Usage"
    top_names = [n["name"] for n in reps["native_tree"]]
    assert top_names == [
        "Cash Flow",
        "Categories",
        "Forecast Report",
        "Income vs. Expenses",
        "Payees",
        "Summary of Accounts",
        "Stocks Report",
    ]
    inc_exp = next(n for n in reps["native_tree"] if n["id"] == "income-vs-expenses")
    assert inc_exp["clickable"] is True
    assert inc_exp["mmex_report_id"] == 8
    assert [c["name"] for c in inc_exp["children"]] == ["Monthly"]

    cf_daily = next(
        c for n in reps["native_tree"] if n["id"] == "cash-flow" for c in n["children"] if c["id"] == "cash-flow-daily"
    )
    assert cf_daily["mmex_report_id"] == 13
    assert cf_daily["saved_defaults"] == {"forward_months": 6, "chart": "show"}

    # Active REPORT_V1 only (7 seeded, 1 ACTIVE=0 -> 6); ungrouped keeps GROUPNAME == ""
    assert len(reps["custom"]) == 7
    by_name = {r["REPORTNAME"]: r for r in reps["custom"]}
    assert "Archived Inactive Report" not in by_name
    assert by_name["Quick Account Snapshot"]["GROUPNAME"] == ""
    assert by_name["Quick Account Snapshot"]["params"] == []
    assert by_name["Detailed Ledger & Section Subtotals"]["params"] == ["date_range"]
    assert by_name["Detailed Ledger & Section Subtotals"]["saved_defaults"] == {
        "filter_mode": "range",
        "filter_date": "Current month",
    }
    assert by_name["Multi-Account Cash Flow Statement"]["saved_defaults"] == {
        "filter_mode": "picker",
        "begin_date": "2026-07-01",
        "end_date": "2026-12-31",
    }

    # Every native handler renders 200 OK (and unknown id -> 404)
    for rid in NATIVE_REPORT_HANDLERS:
        res = auth_client.get(f"/api/reports/native/{rid}")
        assert res.status_code == 200, f"Native report {rid} failed"
    assert auth_client.get("/api/reports/native/does-not-exist").status_code == 404

    # Date filtering works on native reports
    today = date.today()
    qs = f"?begin_date={today.replace(day=1).isoformat()}&end_date={today.isoformat()}"
    inc_m = auth_client.get(f"/api/reports/native/income-vs-expenses-monthly{qs}")
    assert inc_m.status_code == 200
    assert today.strftime("%Y-%m") in inc_m.text
    assert "shadowTitle" in inc_m.text
    assert "ApexCharts" in inc_m.text


def test_accounts_endpoint_and_flow_report_params(auth_client):
    accts = auth_client.get("/api/accounts").json()["accounts"]
    assert len(accts) == 10
    assert any(a["name"] == "Main Checking" and a["favorite"] is True for a in accts)

    # Cash Flow Daily: forward_months=3, BILLSDEPOSITS_V1 projection, ApexCharts, Chart Show/Hide
    cf_show = auth_client.get("/api/reports/native/cash-flow-daily?account=all&forward_months=3&chart=show")
    assert cf_show.status_code == 200
    assert "Cash Flow - Daily (3 months)" in cf_show.text
    assert "Accounts: All Accounts" in cf_show.text
    assert "Cumulative Difference" in cf_show.text
    assert "mmex-chart" in cf_show.text and "ApexCharts" in cf_show.text

    cf_hide = auth_client.get("/api/reports/native/cash-flow-daily?account=1&forward_months=2&chart=hide")
    assert cf_hide.status_code == 200
    assert "Accounts: Main Checking" in cf_hide.text
    assert "mmex-chart" not in cf_hide.text

    cf_tx = auth_client.get("/api/reports/native/cash-flow-transactions?account=favorites&forward_months=3")
    assert cf_tx.status_code == 200
    assert "<th>Account</th>" in cf_tx.text
    assert "<th>Payee</th>" in cf_tx.text
    assert "<th>Category</th>" in cf_tx.text
    assert "Acme Corp" in cf_tx.text
    assert "Salary" in cf_tx.text
    assert "9,999.00" not in cf_tx.text  # Voided scheduled bill excluded

    cf_monthly = auth_client.get("/api/reports/native/cash-flow-monthly?account=all&forward_months=12")
    assert cf_monthly.status_code == 200
    today = date.today()
    assert f"{today.strftime('%Y-%m')}-01" in cf_monthly.text


def test_html_builder_formatting_and_shadow_title():
    cur = {"PFX_SYMBOL": "R ", "SFX_SYMBOL": "", "DECIMAL_POINT": ".", "GROUP_SEPARATOR": " ", "SCALE": 100}
    assert format_currency(5585421.4, cur) == "5 585 421.40"
    assert format_currency(-450.0, cur, with_symbol=True) == "R -450.00"

    doc = render_report_document(
        title="Cash Flow - Daily (12 months)",
        subtitle="Accounts: All Accounts",
        body_html="<div class='shadow'><p>Body</p></div>",
        settings={"username": "Demo", "date_format": "%d/%m/%Y", "base_currency": {"CURRENCY_SYMBOL": "ZAR"}, "html_scale": 100},
        chart_config={"chart": {"type": "line"}, "series": []},
        show_chart=True,
    )
    assert "shadowTitle" in doc and "shadowGraph" in doc and "Currency: ZAR" in doc
    assert "white-space: nowrap;" in doc
    assert ".shadow { overflow-x: auto; -webkit-overflow-scrolling: touch; }" in doc
    assert ".apexcharts-legend { overflow-y: auto !important; max-height: 420px !important; }" in doc

    from app.html_builder import build_mmex_chart
    tall_pie = build_mmex_chart("PIE", [10.0] * 15, labels=[f"C{i}" for i in range(15)])
    assert tall_pie["chart"]["height"] == 460
    assert tall_pie["legend"]["position"] == "right"


def test_native_conditional_budgets_and_stocks(tmp_path, monkeypatch):
    from sqlcipher3 import dbapi2 as sqlcipher

    mmb_path = tmp_path / "cond.mmb"
    create_sample_db(str(mmb_path), "condpass", compat=4, force=True)
    conn = sqlcipher.connect(str(mmb_path))
    conn.execute("PRAGMA key = 'condpass';")
    conn.executescript(
        """
        CREATE TABLE BUDGETYEAR_V1 (BUDGETYEARID INTEGER PRIMARY KEY, BUDGETYEARNAME TEXT);
        CREATE TABLE BUDGETTABLE_V1 (BUDGETENTRYID INTEGER PRIMARY KEY, BUDGETYEARID INT, CATEGID INT, PERIOD TEXT, AMOUNT NUMERIC);
        INSERT INTO BUDGETYEAR_V1 VALUES (1, '2026');
        INSERT INTO BUDGETTABLE_V1 VALUES (1, 1, 4, 'Monthly', 500.0);
        INSERT INTO ACCOUNTLIST_V1 (ACCOUNTID, ACCOUNTNAME, ACCOUNTTYPE, STATUS, INITIALBAL, FAVORITEACCT, CURRENCYID)
            VALUES (50, 'Brokerage', 'Investment', 'Open', 0, 'FALSE', 1);
        INSERT INTO STOCK_V1 (STOCKID, HELDAT, PURCHASEDATE, STOCKNAME, SYMBOL, NUMSHARES, PURCHASEPRICE, CURRENTPRICE, VALUE, COMMISSION)
            VALUES (10, 50, '2026-01-01', 'Brokerage Index', 'BRKX', 10, 100.0, 125.5, 1000.0, 0.0);
        """
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("MMB_PATH", str(mmb_path))
    SESSIONS.clear()
    client = TestClient(app)
    assert client.post("/api/login", json={"password": "condpass"}).status_code == 200
    reps = client.get("/api/reports").json()
    top_names = [n["name"] for n in reps["native_tree"]]
    assert "Budgets" in top_names
    assert "Stocks Report" in top_names
    assert "Brokerage Index" in client.get("/api/reports/native/stocks-summary").text
    assert "500.00" in client.get("/api/reports/native/budget-performance").text


def test_mmframe_source_parser_and_drift_detection():
    sample_cpp = """
    void mmFrame::DoUpdateReportNavigation(wxTreeItemId& parent_item)
    {
        if (hidden_reports.Index("Cash Flow") == wxNOT_FOUND)
        {
            wxTreeItemId cashFlow = m_nav_tree_ctrl->AppendItem(parent_item, _t("Cash Flow"), 1, 1);
            m_nav_tree_ctrl->SetItemData(cashFlow, new mmTreeItemData(mmTreeItemData::MENU_REPORT, "Cash Flow"));
            wxTreeItemId cfDaily = m_nav_tree_ctrl->AppendItem(cashFlow, _t("Daily"), 1, 1);
            m_nav_tree_ctrl->SetItemData(cfDaily, new mmTreeItemData("Daily", new mmReportCashFlowDaily()));
        }
        if (hidden_reports.Index("Future Report") == wxNOT_FOUND)
        {
            wxTreeItemId fut = m_nav_tree_ctrl->AppendItem(parent_item, _t("Future Report"), 1, 1);
            m_nav_tree_ctrl->SetItemData(fut, new mmTreeItemData("Future", new mmReportBrandNewFuture()));
        }
    }
    void mmFrame::DoUpdateGRMNavigation(wxTreeItemId& parent_item) {}
    """
    parsed = parse_mmframe_reports(sample_cpp)
    assert parsed["tree"][0]["name"] == "Cash Flow"
    assert parsed["tree"][0]["children"][0]["id"] == "cash-flow-daily"
    assert parsed["unmapped_classes"] == ["mmReportBrandNewFuture"]

    rb_cpp = (
        "case DailyCashFlow: m_parameters = M_FORWARD_MONTHS | M_ACCOUNT | M_CHART; break;\n"
        "case CategoryOverTimePerformance: m_parameters = M_MONTHS | M_ACCOUNT | M_CHART; break;\n"
        "case MonthlySummaryofAccounts: m_parameters = M_DATE_RANGE | M_ACCOUNT | M_CHART | M_GENERIC_SELECTION; break;"
    )
    parsed_rb = parse_report_base_params(rb_cpp)
    assert parsed_rb["DailyCashFlow"] == ["account", "forward_months", "chart"]
    assert parsed_rb["CategoryOverTimePerformance"] == ["account", "months_shift", "chart"]
    assert parsed_rb["MonthlySummaryofAccounts"] == ["account", "date_range", "view_mode", "chart"]

    pref_cpp = '''
    const std::vector<std::pair<wxString, wxString> > PrefModel::REPORTING_RANGE_DEFAULT =
    {
        { "A", _n("All") },
        { "", "" },
        { "-1 Y", _n("Previous year") },
    };
    '''
    assert parse_reporting_range_defaults(pref_cpp) == [["A", "All"], ["", ""], ["-1 Y", "Previous year"]]

    rb_h = "enum REPORT_ID { MyUsage = 0, MonthlySummaryofAccounts, DailyCashFlow = 13, NONE = -1 };"
    assert parse_report_id_enum(rb_h) == {"MyUsage": 0, "MonthlySummaryofAccounts": 1, "DailyCashFlow": 13, "NONE": -1}


def test_custom_reports_and_date_filtering(auth_client):
    for rid in range(1, 7):
        assert auth_client.get(f"/api/reports/custom/{rid}").status_code == 200

    today = date.today()
    month_start = today.replace(day=1).isoformat()
    month_end = today.isoformat()
    r5_month = auth_client.get(
        f"/api/reports/custom/5?begin_date={month_start}&end_date={month_end}"
    )
    assert r5_month.status_code == 200
    assert "Transactions: " in r5_month.text
    assert format_mmex_date(month_start, "%d/%m/%Y") in r5_month.text


def test_report_engine_infotable_currency_and_htmlscale():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE INFOTABLE_V1 (INFOID INT, INFONAME TEXT, INFOVALUE TEXT);
        CREATE TABLE CURRENCYFORMATS_V1 (CURRENCYID INT, CURRENCYNAME TEXT, PFX_SYMBOL TEXT, SFX_SYMBOL TEXT, CURRENCY_SYMBOL TEXT);
        CREATE TABLE SETTING_V1 (SETTINGID INT, SETTINGNAME TEXT, SETTINGVALUE TEXT);
        INSERT INTO INFOTABLE_V1 VALUES (1, 'USERNAME', 'Alice');
        INSERT INTO INFOTABLE_V1 VALUES (2, 'DATEFORMAT', '%d.%m.%Y');
        INSERT INTO INFOTABLE_V1 VALUES (3, 'BASECURRENCYID', '1');
        INSERT INTO CURRENCYFORMATS_V1 VALUES (1, 'Euro', '€', '', 'EUR');
        INSERT INTO SETTING_V1 VALUES (1, 'HTMLSCALE', '115');
        """
    )
    tpl = (
        "<html><head></head><body>"
        "User:<TMPL_VAR USERNAME>|Cur:<TMPL_VAR PFX_SYMBOL>|Begin:<TMPL_VAR BEGIN_DATE>|"
        "Loop:<TMPL_LOOP INFOTABLE>[<TMPL_VAR INFONAME>=<TMPL_VAR INFOVALUE>]</TMPL_LOOP>"
        "</body></html>"
    )
    out = render_grm_report(conn, "", "", tpl, begin_date="2026-05-01", end_date="2026-05-31")
    assert "User:Alice|Cur:€|Begin:01.05.2026|" in out
    assert "[USERNAME=Alice]" in out
    # Match MMEX Desktop ReportModel.cpp: custom reports without <TMPL_VAR HTMLSCALE> stay at 100%
    assert "zoom:" not in out
    assert "table th, table td { white-space: nowrap; }" not in out
    assert "overflow-x: auto;" in out
    assert "-webkit-overflow-scrolling: touch;" in out

    # Custom report opting in via <TMPL_VAR HTMLSCALE> scales once via its template (no double-scale zoom)
    conn.execute("UPDATE SETTING_V1 SET SETTINGVALUE = '250' WHERE SETTINGNAME = 'HTMLSCALE'")
    opt_in_tpl = (
        "<html><head><style>body { font-size: <TMPL_VAR HTMLSCALE>%; }</style></head>"
        "<body>Scale:<TMPL_VAR HTMLSCALE></body></html>"
    )
    opt_in_out = render_grm_report(conn, "", "", opt_in_tpl)
    assert "body { font-size: 250%; }" in opt_in_out
    assert "Scale:250" in opt_in_out
    assert "zoom:" not in opt_in_out

    # Native reports (html_builder) still apply HTMLSCALE via body font-size
    from app.html_builder import render_report_document

    native_doc = render_report_document(
        title="Native Scale Check",
        subtitle="",
        body_html="<p>ok</p>",
        settings={"username": "Alice", "date_format": "%Y-%m-%d", "html_scale": 250},
    )
    assert "body { font-size: 250%; margin: 8px; }" in native_doc


def test_static_mmex_default_green_icons(auth_client):
    home = auth_client.get("/")
    assert home.status_code == 200
    assert 'href="/static/mmex.svg"' in home.text
    assert 'src="/static/mmexlogo.png"' in home.text
    assert 'id="browse-db-btn"' in home.text
    assert 'id="upload-form"' in home.text
    assert 'id="date-preset-btn"' in home.text
    assert 'id="date-preset-menu"' in home.text
    assert 'id="ctrl-months-shift"' in home.text
    assert "shiftMonths(-12)" in home.text
    assert 'id="ctrl-view-mode"' in home.text
    assert "toggleSidebar()" in home.text
    assert "aside.collapsed" in home.text
    assert "mmex_sidebar_collapsed" in home.text
    assert "allow-scripts allow-same-origin" in home.text
    assert "'/api/reports/native/'" in home.text

    # Toolbar control order matches ReportPanel.cpp: Period/Date -> Accounts -> Future Months -> Chart -> View
    idx_period = home.text.index('id="ctrl-date-preset"')
    idx_shift = home.text.index('id="ctrl-months-shift"')
    idx_acct = home.text.index('id="ctrl-account"')
    idx_fm = home.text.index('id="ctrl-forward-months"')
    idx_chart = home.text.index('id="ctrl-chart"')
    idx_view = home.text.index('id="ctrl-view-mode"')
    assert idx_period < idx_shift < idx_acct < idx_fm < idx_chart < idx_view
    assert "More date ranges…" in home.text
    assert "General Report Manager" in home.text
    assert "/static/icons/PIE_CHART.svg" in home.text
    assert "/static/icons/NAV_GRM.svg" in home.text

    for asset in (
        "mmex.svg",
        "mmex.ico",
        "mmex.png",
        "mmexlogo.png",
        "master.css",
        "apexcharts.min.js",
        "jquery.min.js",
        "sorttable.js",
        "ChartNew.js",
        "assets_manifest.json",
        "icons/PIE_CHART.svg",
        "icons/NAV_GRM.svg",
        "icons/TRANSFILTER.svg",
    ):
        assert auth_client.get(f"/static/{asset}").status_code == 200

    master_css = auth_client.get("/static/master.css").text
    assert ".shadowTitle" in master_css and ".shadowGraph" in master_css


def test_report_engine_lua_error_non_fatal_and_null_coercion(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    sql = "SELECT 'Alice' AS NAME, NULL AS NOTES"
    lua = """
    function handle_record(rec)
        rec:set("NOTE_LEN", tostring(#rec:get("NOTES")))
        rec:set("MISSING_VAL", rec:get("DOES_NOT_EXIST"))
    end
    function complete(result)
        result:set("BEFORE_ERR", "Preserved")
        record:set("SHOULD_ERR", "Oops")
    end
    """
    tpl_with_err = (
        "<html><head></head><body>"
        "Cols:<TMPL_LOOP COLUMNS>[<TMPL_VAR COLUMN>]</TMPL_LOOP>|"
        "Before:<TMPL_VAR BEFORE_ERR>|"
        "<TMPL_LOOP CONTENTS><TMPL_VAR NAME>:<TMPL_VAR NOTE_LEN>:<TMPL_VAR MISSING_VAL></TMPL_LOOP>|"
        "Errors:<TMPL_LOOP ERRORS>[<TMPL_VAR ERROR>]</TMPL_LOOP>"
        "</body></html>"
    )
    tpl_no_err = "<html><head></head><body><TMPL_LOOP CONTENTS><span><TMPL_VAR NAME></span></TMPL_LOOP></body></html>"

    # 1. Default (REPORT_SHOW_LUA_ERRORS=false): mirrors MMEX desktop (swallows runtime errors, no top banner)
    monkeypatch.delenv("REPORT_SHOW_LUA_ERRORS", raising=False)
    out_default = render_grm_report(conn, sql, lua, tpl_with_err)
    assert "Cols:[NAME][NOTES]|" in out_default
    assert "Before:Preserved|" in out_default
    assert "Alice:0:|" in out_default
    assert "failed to call complete:" not in out_default
    assert "Errors:</body>" in out_default
    assert "mmex-lua-errors" not in out_default

    # Compile/syntax error still populates TMPL_LOOP ERRORS when disabled, without top banner
    bad_syntax_lua = "function handle_record(r) if then end end"
    out_compile = render_grm_report(conn, sql, bad_syntax_lua, tpl_with_err)
    assert "failed to doString:" in out_compile
    assert "mmex-lua-errors" not in out_compile

    # 2. Enabled (REPORT_SHOW_LUA_ERRORS=true): renders RED top banner & suppresses bottom TMPL_LOOP ERRORS
    monkeypatch.setenv("REPORT_SHOW_LUA_ERRORS", "true")
    out_enabled = render_grm_report(conn, sql, lua, tpl_with_err)
    assert 'id="mmex-lua-errors"' in out_enabled
    assert "#991b1b" in out_enabled and "#fef2f2" in out_enabled
    assert "failed to call complete:" in out_enabled
    assert "Errors:</body>" in out_enabled  # Not duplicated at bottom
    assert out_enabled.index('id="mmex-lua-errors"') < out_enabled.index("Cols:")

    out_enabled_no_loop = render_grm_report(conn, sql, lua, tpl_no_err)
    assert 'id="mmex-lua-errors"' in out_enabled_no_loop
    assert "<span>Alice</span>" in out_enabled_no_loop

    out_enabled_compile = render_grm_report(conn, sql, bad_syntax_lua, tpl_with_err)
    assert 'id="mmex-lua-errors"' in out_enabled_compile
    assert "failed to doString:" in out_enabled_compile
    assert "Errors:</body>" in out_enabled_compile


def test_lua_sandbox_blocks_dangerous_globals(sample_mmb, monkeypatch):
    with open_mmb_readonly("demo1234") as conn:
        for snippet in (
            'function handle_record(r) os.execute("echo nope") end',
            'function handle_record(r) io.open("/etc/passwd") end',
            'function handle_record(r) require("os") end',
        ):
            monkeypatch.setenv("REPORT_SHOW_LUA_ERRORS", "false")
            out_hidden = render_grm_report(conn, "SELECT 1 AS X", snippet, "<html><head></head><body>OK</body></html>")
            assert "mmex-lua-errors" not in out_hidden

            monkeypatch.setenv("REPORT_SHOW_LUA_ERRORS", "true")
            out_shown = render_grm_report(conn, "SELECT 1 AS X", snippet, "<html><head></head><body>OK</body></html>")
            assert "failed to call handle_record:" in out_shown
            assert 'id="mmex-lua-errors"' in out_shown


def test_database_browser_upload_select_and_delete(tmp_path, monkeypatch):
    reset_active_mmb_path()
    missing_path = tmp_path / "initial.mmb"
    monkeypatch.setenv("MMB_PATH", str(missing_path))
    monkeypatch.setenv("MMB_UPLOAD_ENABLE", "true")
    monkeypatch.setenv("MMB_MAX_UPLOAD_MB", "1")
    SESSIONS.clear()

    client = TestClient(app)

    # 1. Missing DB status
    st = client.get("/api/status").json()
    assert st["db_exists"] is False
    assert st["db_count"] == 0
    assert st["upload_enabled"] is True

    # 2. Invalid uploads (bad extension, empty file, oversized, traversal)
    assert client.post("/api/upload", files={"file": ("notes.txt", b"abc")}).status_code == 400
    assert client.post("/api/upload", files={"file": ("empty.mmb", b"")}).status_code == 400
    assert client.post("/api/upload", files={"file": ("../evil.mmb", b"123")}).status_code == 400
    assert client.post("/api/upload", files={"file": ("big.mmb", b"x" * (1024 * 1024 + 10))}).status_code == 413

    # 3. Upload valid encrypted .emb database and unlock it
    src_emb = tmp_path / "_src.emb"
    create_sample_db(str(src_emb), "uploadpw", compat=4, force=True)
    emb_bytes = src_emb.read_bytes()
    src_emb.unlink()

    up1 = client.post("/api/upload", files={"file": ("household.emb", emb_bytes)}, data={"overwrite": "false"})
    assert up1.status_code == 200
    assert up1.json()["db_exists"] is True
    assert up1.json()["db_filename"] == "household.emb"
    assert client.post("/api/login", json={"password": "uploadpw"}).status_code == 200

    # 4. Duplicate upload returns 409 unless overwrite=true
    dup = client.post("/api/upload", files={"file": ("household.emb", emb_bytes)}, data={"overwrite": "false"})
    assert dup.status_code == 409
    assert dup.json()["code"] == "file_exists"

    rep = client.post("/api/upload", files={"file": ("household.emb", emb_bytes)}, data={"overwrite": "true"})
    assert rep.status_code == 200
    # Sessions cleared on upload
    assert client.get("/api/reports").status_code == 401

    # 5. Upload second DB, browse, select, and delete
    src_mmb = tmp_path / "_src2.mmb"
    create_sample_db(str(src_mmb), "secondpw", compat=4, force=True)
    mmb_bytes = src_mmb.read_bytes()
    src_mmb.unlink()
    assert client.post("/api/upload", files={"file": ("work.mmb", mmb_bytes)}, data={"overwrite": "false"}).status_code == 200

    # Non-db file in folder should not appear in list
    (tmp_path / "readme.txt").write_text("ignore me")
    listing = client.get("/api/databases").json()
    assert [d["name"] for d in listing["databases"]] == ["household.emb", "work.mmb"]

    # Select household.emb via Open
    assert client.post("/api/databases/select", json={"filename": "missing.mmb"}).status_code == 404
    assert client.post("/api/databases/select", json={"filename": "../bad.mmb"}).status_code == 400
    sel = client.post("/api/databases/select", json={"filename": "household.emb"})
    assert sel.status_code == 200 and sel.json()["db_filename"] == "household.emb"
    assert client.post("/api/login", json={"password": "uploadpw"}).status_code == 200

    # Delete active household.emb -> falls back to work.mmb and clears session
    assert client.delete("/api/databases/nope.mmb").status_code == 404
    assert client.delete("/api/databases/bad..mmb").status_code == 400
    assert client.delete("/api/databases/bad.txt").status_code == 400
    d_res = client.delete("/api/databases/household.emb")
    assert d_res.status_code == 200
    assert d_res.json()["db_filename"] == "work.mmb"
    assert client.get("/api/reports").status_code == 401

    # 6. Disabled mode (MMB_UPLOAD_ENABLE=false): Upload & Delete return 403, Browse & Select still work
    monkeypatch.setenv("MMB_UPLOAD_ENABLE", "false")
    assert client.get("/api/status").json()["upload_enabled"] is False
    assert client.post("/api/upload", files={"file": ("blocked.mmb", mmb_bytes)}).status_code == 403
    assert client.delete("/api/databases/work.mmb").status_code == 403
    assert client.post("/api/databases/select", json={"filename": "work.mmb"}).status_code == 200
    assert client.post("/api/login", json={"password": "secondpw"}).status_code == 200


def test_mmex_daterange2_syntax_and_offsets():
    assert _split_label_name("-1 Y F; Previous financial year") == ("-1 Y F", "Previous financial year")
    assert _split_label_name("+1 Y F; Next financial year") == ("+1 Y F", "Next financial year")
    assert _split_label_name("+1 M; Next month") == ("+1 M", "Next month")
    assert _split_label_name("-1..0 Y; Last 2 years") == ("-1..0 Y", "Last 2 years")
    assert _split_label_name("-1 Y F") == ("-1 Y F", "-1 Y F")
    assert _split_label_name("-6 M .. M Last 6 Months") == ("-6 M .. M", "Last 6 Months")
    assert _split_label_name("   ") is None

    ref = date(2026, 12, 27)
    assert evaluate_range_label("-1 Y F", today=ref, fy_month=7, fy_day=1) == ("2025-07-01", "2026-06-30")
    assert evaluate_range_label("Y F", today=ref, fy_month=7, fy_day=1) == ("2026-07-01", "2027-06-30")
    assert evaluate_range_label("+1 Y F", today=ref, fy_month=7, fy_day=1) == ("2027-07-01", "2028-06-30")
    assert evaluate_range_label("-1 M", today=ref, cal_day=12) == ("2026-11-12", "2026-12-11")
    assert evaluate_range_label("M", today=ref, cal_day=12) == ("2026-12-12", "2027-01-11")
    assert evaluate_range_label("+1 M", today=ref, cal_day=12) == ("2027-01-12", "2027-02-11")
    assert evaluate_range_label("-1..0 Y", today=ref) == ("2025-01-01", "2026-12-31")


def test_mmexini_db3_auto_load_env_override_and_corrupt_fallback(tmp_path, monkeypatch):
    reset_active_mmb_path()
    mmb_file = tmp_path / "finances.mmb"
    create_sample_db(str(mmb_file), "demo1234", compat=4, force=True)
    create_sample_ini_db(str(tmp_path / "mmexini.db3"), force=True)
    monkeypatch.setenv("MMB_PATH", str(mmb_file))
    monkeypatch.delenv("MMEX_INI_PATH", raising=False)
    SESSIONS.clear()

    client = TestClient(app)
    assert client.post("/api/login", json={"password": "demo1234"}).status_code == 200

    # 1. Auto-loaded mmexini.db3 in same folder
    dr = client.get("/api/date-ranges").json()
    assert dr["source"] == "mmexini.db3"
    primary = [r["name"] for r in dr["ranges"] if r["group"] == "primary"]
    assert "Previous financial year" in primary
    assert "Next financial year" in primary
    assert "Previous month" in primary
    assert "Next month" in primary

    # 2. MMEX_INI_PATH env override takes precedence (custom HTMLSCALE + custom range)
    env_ini = tmp_path / "custom_ini" / "mmexini.db3"
    env_ini.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(env_ini))
    c.execute("CREATE TABLE SETTING_V1 (SETTINGID INT, SETTINGNAME TEXT, SETTINGVALUE TEXT)")
    c.execute("INSERT INTO SETTING_V1 VALUES (1, 'HTMLSCALE', '125')")
    c.execute("INSERT INTO SETTING_V1 VALUES (2, 'REPORTING_RANGE', '[\"-1..0 Y; Two Years\"]')")
    c.commit()
    c.close()
    monkeypatch.setenv("MMEX_INI_PATH", str(env_ini))

    assert client.get("/api/settings").json()["html_scale"] == 125
    dr_env = client.get("/api/date-ranges").json()
    assert dr_env["source"] == "mmexini.db3"
    assert [r["name"] for r in dr_env["ranges"]] == ["Two Years"]
    assert client.get("/api/status").json()["ini_file"]["deletable"] is False

    # 3. Corrupt mmexini.db3 falls back gracefully to DB / defaults
    env_ini.write_bytes(b"not a sqlite file at all")
    assert client.get("/api/settings").json()["html_scale"] == 100
    assert client.get("/api/date-ranges").json()["source"] == "database"


def test_settings_db_upload_and_delete(tmp_path, monkeypatch):
    reset_active_mmb_path()
    mmb_file = tmp_path / "finances.mmb"
    create_sample_db(str(mmb_file), "demo1234", compat=4, force=True)
    monkeypatch.setenv("MMB_PATH", str(mmb_file))
    monkeypatch.setenv("MMB_UPLOAD_ENABLE", "true")
    monkeypatch.delenv("MMEX_INI_PATH", raising=False)
    SESSIONS.clear()

    client = TestClient(app)
    assert client.get("/api/status").json()["ini_file"]["exists"] is False

    # Invalid uploads rejected
    assert client.post("/api/settings-db/upload", files={"file": ("bad.txt", b"123")}).status_code == 400
    assert client.post("/api/settings-db/upload", files={"file": ("empty.db3", b"")}).status_code == 400
    assert client.post("/api/settings-db/upload", files={"file": ("bad.db3", b"not sqlite")}).status_code == 400

    wrong_sqlite = tmp_path / "wrong.db3"
    wc = sqlite3.connect(str(wrong_sqlite))
    wc.execute("CREATE TABLE OTHER_TABLE (ID INT)")
    wc.commit()
    wc.close()
    assert client.post(
        "/api/settings-db/upload",
        files={"file": ("mmexini.db3", wrong_sqlite.read_bytes())},
    ).status_code == 400

    # Valid mmexini.db3 upload
    valid_ini = tmp_path / "_src_ini.db3"
    create_sample_ini_db(str(valid_ini), force=True)
    ini_bytes = valid_ini.read_bytes()
    valid_ini.unlink()

    up = client.post(
        "/api/settings-db/upload",
        files={"file": ("mmexini.db3", ini_bytes)},
        data={"overwrite": "false"},
    )
    assert up.status_code == 200
    assert up.json()["ini_file"]["exists"] is True
    assert up.json()["ini_file"]["deletable"] is True

    # Duplicate returns 409 unless overwrite=true
    dup = client.post(
        "/api/settings-db/upload",
        files={"file": ("mmexini.db3", ini_bytes)},
        data={"overwrite": "false"},
    )
    assert dup.status_code == 409
    assert dup.json()["code"] == "file_exists"

    rep = client.post(
        "/api/settings-db/upload",
        files={"file": ("mmexini.db3", ini_bytes)},
        data={"overwrite": "true"},
    )
    assert rep.status_code == 200

    # Disabled mode blocks upload & delete with 403
    monkeypatch.setenv("MMB_UPLOAD_ENABLE", "false")
    assert client.post("/api/settings-db/upload", files={"file": ("mmexini.db3", ini_bytes)}).status_code == 403
    assert client.delete("/api/settings-db").status_code == 403

    # Delete removes mmexini.db3; second delete returns 404
    monkeypatch.setenv("MMB_UPLOAD_ENABLE", "true")
    d1 = client.delete("/api/settings-db")
    assert d1.status_code == 200
    assert d1.json()["ini_file"]["exists"] is False
    assert client.delete("/api/settings-db").status_code == 404


def test_repeat_schedule_codes_and_cash_flow_edge_cases():
    # Code 0 (Once)
    assert _expand_schedule_dates(date(2026, 12, 1), 0, 1, date(2027, 12, 1)) == [date(2026, 12, 1)]
    # Code 11 (In X Days: 2 occurrences) & 12 (In X Months: 2 occurrences)
    assert _expand_schedule_dates(date(2026, 12, 1), 11, 10, date(2027, 1, 1)) == [date(2026, 12, 1), date(2026, 12, 11)]
    assert _expand_schedule_dates(date(2026, 12, 1), 12, 3, date(2027, 12, 1)) == [date(2026, 12, 1), date(2027, 3, 1)]
    # Code 13 (Every X Days) & 14 (Every X Months) with NUMOCCURRENCES = X
    assert _expand_schedule_dates(date(2026, 12, 1), 13, 15, date(2027, 1, 5)) == [
        date(2026, 12, 1),
        date(2026, 12, 16),
        date(2026, 12, 31),
    ]
    assert _expand_schedule_dates(date(2026, 12, 1), 14, 2, date(2027, 5, 1)) == [
        date(2026, 12, 1),
        date(2027, 2, 1),
        date(2027, 4, 1),
    ]
    # Code 15 (Monthly last day) & 115 (auto-exec) across Feb/Mar/Apr
    assert _expand_schedule_dates(date(2027, 1, 31), 115, -1, date(2027, 4, 30)) == [
        date(2027, 1, 31),
        date(2027, 2, 28),
        date(2027, 3, 31),
        date(2027, 4, 30),
    ]
    # Code 16 (Monthly last business day): 2026-05-31 (Sun)->2026-05-29 (Fri), 2026-10-31 (Sat)->2026-10-30 (Fri)
    assert _expand_schedule_dates(date(2026, 4, 30), 16, -1, date(2026, 6, 30)) == [
        date(2026, 4, 30),
        date(2026, 5, 29),
        date(2026, 6, 30),
    ]
    assert _expand_schedule_dates(date(2026, 9, 30), 16, -1, date(2026, 10, 31)) == [
        date(2026, 9, 30),
        date(2026, 10, 30),
    ]

    # Due-today scheduled bill + BUDGETSPLITTRANSACTIONS_V1 + STATUS='V' exclusion
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    today_iso = date.today().isoformat()
    conn.executescript(
        f"""
        CREATE TABLE INFOTABLE_V1 (INFOID INT, INFONAME TEXT, INFOVALUE TEXT);
        CREATE TABLE CURRENCYFORMATS_V1 (CURRENCYID INT, CURRENCYNAME TEXT, PFX_SYMBOL TEXT, SFX_SYMBOL TEXT, DECIMAL_POINT TEXT, GROUP_SEPARATOR TEXT, SCALE INT, BASECONVRATE REAL);
        CREATE TABLE ACCOUNTLIST_V1 (ACCOUNTID INT, ACCOUNTNAME TEXT, ACCOUNTTYPE TEXT, STATUS TEXT, INITIALBAL REAL, CURRENCYID INT, FAVORITEACCT TEXT);
        CREATE TABLE PAYEE_V1 (PAYEEID INT, PAYEENAME TEXT);
        CREATE TABLE CATEGORY_V1 (CATEGID INT, CATEGNAME TEXT, PARENTID INT);
        CREATE TABLE CHECKINGACCOUNT_V1 (TRANSID INT, ACCOUNTID INT, TOACCOUNTID INT, PAYEEID INT, TRANSCODE TEXT, TRANSAMOUNT REAL, TOTRANSAMOUNT REAL, STATUS TEXT, CATEGID INT, TRANSDATE TEXT, DELETEDTIME TEXT);
        CREATE TABLE BILLSDEPOSITS_V1 (BDID INT, ACCOUNTID INT, TOACCOUNTID INT, PAYEEID INT, TRANSCODE TEXT, TRANSAMOUNT REAL, TOTRANSAMOUNT REAL, STATUS TEXT, CATEGID INT, NEXTOCCURRENCEDATE TEXT, REPEATS INT, NUMOCCURRENCES INT);
        CREATE TABLE BUDGETSPLITTRANSACTIONS_V1 (SPLITTRANSID INT, TRANSID INT, CATEGID INT, SPLITTRANSAMOUNT REAL);
        INSERT INTO INFOTABLE_V1 VALUES (1, 'BASECURRENCYID', '1'), (2, 'DATEFORMAT', '%Y-%m-%d');
        INSERT INTO CURRENCYFORMATS_V1 VALUES (1, 'ZAR', 'R', '', '.', ' ', 100, 1.0);
        INSERT INTO ACCOUNTLIST_V1 VALUES (1, 'Main', 'Checking', 'Open', 1000.0, 1, 'TRUE');
        INSERT INTO PAYEE_V1 VALUES (1, 'Landlord');
        INSERT INTO CATEGORY_V1 VALUES (1, 'Housing', -1), (2, 'Rent', 1), (3, 'Water', 1);
        INSERT INTO BILLSDEPOSITS_V1 VALUES (1, 1, -1, 1, 'Withdrawal', 100.0, 100.0, '', -1, '{today_iso}', 0, 1);
        INSERT INTO BILLSDEPOSITS_V1 VALUES (2, 1, -1, 1, 'Withdrawal', 500.0, 500.0, 'V', 2, '{today_iso}', 3, -1);
        INSERT INTO BUDGETSPLITTRANSACTIONS_V1 VALUES (1, 1, 2, 80.0), (2, 1, 3, 20.0);
        """
    )
    tx_html = render_native_report(conn, "cash-flow-transactions", account="all", forward_months=1, chart="hide")
    assert "Housing:Rent" in tx_html
    assert "Housing:Water" in tx_html
    assert "900.00" in tx_html  # 1000 - 80 - 20 (voided 500 excluded)


def test_currency_conversion_splits_and_timestamp_dates():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE INFOTABLE_V1 (INFOID INT, INFONAME TEXT, INFOVALUE TEXT);
        CREATE TABLE CURRENCYFORMATS_V1 (CURRENCYID INT, CURRENCYNAME TEXT, PFX_SYMBOL TEXT, SFX_SYMBOL TEXT, DECIMAL_POINT TEXT, GROUP_SEPARATOR TEXT, SCALE INT, BASECONVRATE REAL);
        CREATE TABLE CURRENCYHISTORY_V1 (CURRHISTID INT, CURRENCYID INT, CURRDATE TEXT, CURRVALUE REAL);
        CREATE TABLE ACCOUNTLIST_V1 (ACCOUNTID INT, ACCOUNTNAME TEXT, ACCOUNTTYPE TEXT, STATUS TEXT, INITIALBAL REAL, CURRENCYID INT, FAVORITEACCT TEXT);
        CREATE TABLE PAYEE_V1 (PAYEEID INT, PAYEENAME TEXT);
        CREATE TABLE CATEGORY_V1 (CATEGID INT, CATEGNAME TEXT, PARENTID INT);
        CREATE TABLE CHECKINGACCOUNT_V1 (TRANSID INT, ACCOUNTID INT, TOACCOUNTID INT, PAYEEID INT, TRANSCODE TEXT, TRANSAMOUNT REAL, TOTRANSAMOUNT REAL, STATUS TEXT, CATEGID INT, TRANSDATE TEXT, DELETEDTIME TEXT);
        CREATE TABLE SPLITTRANSACTIONS_V1 (SPLITTRANSID INT, TRANSID INT, CATEGID INT, SPLITTRANSAMOUNT REAL);

        INSERT INTO INFOTABLE_V1 VALUES (1, 'BASECURRENCYID', '1'), (2, 'USECURRENCYHISTORY', '1');
        INSERT INTO CURRENCYFORMATS_V1 VALUES (1, 'ZAR', 'R', '', '.', ' ', 100, 1.0);
        INSERT INTO CURRENCYFORMATS_V1 VALUES (2, 'USD', '$', '', '.', ',', 100, 18.0);
        INSERT INTO CURRENCYHISTORY_V1 VALUES (1, 2, '2026-05-01', 18.5), (2, 2, '2026-05-11', 19.5);
        INSERT INTO ACCOUNTLIST_V1 VALUES (1, 'ZAR Checking', 'Checking', 'Open', 0.0, 1, 'TRUE');
        INSERT INTO ACCOUNTLIST_V1 VALUES (2, 'USD Savings', 'Checking', 'Open', 100.0, 2, 'FALSE');
        INSERT INTO PAYEE_V1 VALUES (1, 'Cloud');
        INSERT INTO CATEGORY_V1 VALUES (1, 'Bills', -1), (2, 'Hosting', 1), (3, 'Domain', 1);
        -- Timestamped transaction on end_date ('2026-05-11T18:45:00') + split in USD (rate=19.5)
        INSERT INTO CHECKINGACCOUNT_V1 VALUES (1, 2, -1, 1, 'Withdrawal', 10.0, 10.0, 'R', -1, '2026-05-11T18:45:00', '');
        INSERT INTO SPLITTRANSACTIONS_V1 VALUES (1, 1, 2, 7.0), (2, 1, 3, 3.0);
        """
    )

    settings = load_db_settings(conn)
    resolver = _CurrencyRateResolver(conn, settings)
    assert resolver.get_rate(1, "2026-05-06") == 1.0
    assert resolver.get_rate(2, "2026-05-01") == 18.5
    assert resolver.get_rate(2, "2026-05-06") == 18.5  # equidistant (5d vs 5d) -> prev_days <= next_days
    assert resolver.get_rate(2, "2026-05-07") == 19.5

    cats = _load_category_fullnames(conn)
    assert cats[2] == "Bills:Hosting"

    # Categories Summary includes 2026-05-11T18:45:00 split rows converted at 19.5 (-136.50 & -58.50 = -195.00)
    cat_html = render_native_report(conn, "categories-summary", begin_date="2026-05-01", end_date="2026-05-11", chart="show")
    assert "Bills:Hosting" in cat_html
    assert "Hosting" in cat_html and "-136.50" in cat_html
    assert "Domain" in cat_html and "-58.50" in cat_html
    assert "-195.00" in cat_html
    assert "From 2026-05-01 till 2026-05-11" in cat_html

    # Income vs Expenses & Summary of Accounts Total both convert USD -> ZAR (90 USD * 19.5 = 1,755.00)
    inex_html = render_native_report(conn, "income-vs-expenses", begin_date="2026-05-01", end_date="2026-05-11", chart="hide")
    assert "-195.00" in inex_html
    acct_html = render_native_report(conn, "summary-accounts-monthly", begin_date="2026-05-01", end_date="2026-05-11", chart="hide")
    assert "1 755.00" in acct_html

    # USECURRENCYHISTORY = 0 falls back to BASECONVRATE (18.0)
    conn.execute("UPDATE INFOTABLE_V1 SET INFOVALUE = '0' WHERE INFONAME = 'USECURRENCYHISTORY'")
    res_no_hist = _CurrencyRateResolver(conn, load_db_settings(conn))
    assert res_no_hist.get_rate(2, "2026-05-11") == 18.0


def test_mmex_v195_charts_headers_and_pivot_reports(auth_client):
    reps = auth_client.get("/api/reports").json()
    cat_node = next(n for n in reps["native_tree"] if n["id"] == "categories")
    cat_monthly_meta = next(c for c in cat_node["children"] if c["id"] == "categories-monthly")
    assert cat_monthly_meta["params"] == ["account", "months_shift", "chart"]
    assert "date_range" not in cat_monthly_meta["params"]

    sum_node = next(n for n in reps["native_tree"] if n["id"] == "summary-of-accounts")
    sum_monthly_meta = next(c for c in sum_node["children"] if c["id"] == "summary-accounts-monthly")
    assert "view_mode" in sum_monthly_meta["params"]

    # 1. Categories Monthly: 12-month pivot grid + BARLINE chart + month_shift
    cm0 = auth_client.get("/api/reports/native/categories-monthly?month_shift=0&chart=show").text
    assert "Category Income/Expenses" in cm0
    assert ">Overall</th>" in cm0
    assert "Incomes" in cm0 and "Expenses" in cm0 and "Total" in cm0
    assert '"name": "Difference", "type": "line"' in cm0
    assert '"name": "Income", "type": "column"' in cm0
    assert '"name": "Expenses", "type": "column"' in cm0
    assert "From " in cm0 and " till " in cm0

    cm_prev = auth_client.get("/api/reports/native/categories-monthly?month_shift=-12&chart=hide").text
    prev_yr = str(date.today().year - 1)
    assert prev_yr in cm_prev
    assert "ApexCharts" not in cm_prev

    # 2. Categories Summary / Goes / Comes: Pie charts with % legend & hierarchy
    cs = auth_client.get("/api/reports/native/categories-summary?chart=show").text
    assert ">Amount</th>" in cs and ">Total</th>" in cs
    assert "Over Time" in cs
    assert '"type": "pie"' in cs
    assert "seriesPercent" in cs
    assert "mmex-chart-1" in cs  # Expenses + Income dual pies

    # 3. Income vs Expenses (Summary BAR + Monthly 4-series BARLINE + Cumulative)
    ie_sum = auth_client.get("/api/reports/native/income-vs-expenses").text
    assert '"type": "bar"' in ie_sum
    ie_mon = auth_client.get("/api/reports/native/income-vs-expenses-monthly?chart=show").text
    assert ">Cumulative</th>" in ie_mon
    assert '"name": "Cumulative", "type": "line"' in ie_mon
    assert '"name": "Difference", "type": "line"' in ie_mon

    # 4. Payees: PIE chart + Incomes / Expenses / Net flow
    pay = auth_client.get("/api/reports/native/payees?chart=show").text
    assert '"type": "pie"' in pay
    assert ">Incomes</th>" in pay and ">Net flow</th>" in pay

    # 5. Summary of Accounts Monthly & Yearly: STACKEDBARLINE + view_mode
    sa_types = auth_client.get("/api/reports/native/summary-accounts-monthly?view_mode=account_types").text
    assert "Accounts Balance - Monthly Report" in sa_types
    assert ">Bank Accounts</th>" in sa_types
    assert '"stacked": true' in sa_types

    sa_accts = auth_client.get("/api/reports/native/summary-accounts-yearly?view_mode=accounts").text
    assert "Accounts Balance - Yearly Report" in sa_accts
    assert ">Main Checking</th>" in sa_accts

    # 6. Cash Flow omits From...till... & User specified start day (matching FlowReport.cpp)
    cf = auth_client.get("/api/reports/native/cash-flow-monthly").text
    assert "From " not in cf
    assert "User specified start day" not in cf
    assert "Accounts: All Accounts" in cf

    # 7. Forecast: chart-only LINE_DATETIME (no table), Deposit vs Withdrawal
    fc = auth_client.get("/api/reports/native/forecast").text
    assert "<h2>Forecast</h2>" in fc
    assert '"type": "datetime"' in fc
    assert '"name": "Deposit"' in fc and '"name": "Withdrawal"' in fc
    assert "<table" not in fc

    # 8. My Usage without mmexini.db3 renders Empty value | 0 PIE + note
    mu_empty = auth_client.get("/api/reports/native/my-usage?chart=show").text
    assert "MMEX Usage Frequency" in mu_empty
    assert '"type": "pie"' in mu_empty
    assert "Empty value" in mu_empty


def test_my_usage_from_ini_and_payees_no_other_grouping(tmp_path, monkeypatch):
    reset_active_mmb_path()
    mmb_file = tmp_path / "usage_test.mmb"
    create_sample_db(str(mmb_file), "demo1234", compat=4, force=True)
    create_sample_ini_db(str(tmp_path / "mmexini.db3"), force=True)
    monkeypatch.setenv("MMB_PATH", str(mmb_file))
    monkeypatch.delenv("MMEX_INI_PATH", raising=False)
    SESSIONS.clear()

    with open_mmb_readonly("demo1234") as conn:
        mu = render_native_report(conn, "my-usage", chart="show")
        assert "MMEX Usage Frequency" in mu
        assert '"type": "pie"' in mu
        assert "Reports / Categories - Monthly" in mu
        assert "Empty value" not in mu

        # Filter to today only -> excludes 1-month-old Account / Main Checking entry
        today_iso = date.today().isoformat()
        mu_today = render_native_report(conn, "my-usage", begin_date=today_iso, end_date=today_iso, chart="show")
        assert "Reports / Categories - Monthly" in mu_today
        assert "Account / Main Checking" not in mu_today

    # Payees with >20 payees renders ALL of them in PIE with no "Other" grouping
    mem = sqlite3.connect(":memory:")
    mem.row_factory = sqlite3.Row
    mem.executescript(
        """
        CREATE TABLE INFOTABLE_V1 (INFOID INT, INFONAME TEXT, INFOVALUE TEXT);
        CREATE TABLE CURRENCYFORMATS_V1 (CURRENCYID INT, CURRENCYNAME TEXT, PFX_SYMBOL TEXT, SFX_SYMBOL TEXT, DECIMAL_POINT TEXT, GROUP_SEPARATOR TEXT, SCALE INT, BASECONVRATE REAL);
        CREATE TABLE ACCOUNTLIST_V1 (ACCOUNTID INT, ACCOUNTNAME TEXT, ACCOUNTTYPE TEXT, STATUS TEXT, INITIALBAL REAL, CURRENCYID INT, FAVORITEACCT TEXT);
        CREATE TABLE PAYEE_V1 (PAYEEID INT, PAYEENAME TEXT);
        CREATE TABLE CHECKINGACCOUNT_V1 (TRANSID INT, ACCOUNTID INT, TOACCOUNTID INT, PAYEEID INT, TRANSCODE TEXT, TRANSAMOUNT REAL, TOTRANSAMOUNT REAL, STATUS TEXT, CATEGID INT, TRANSDATE TEXT, DELETEDTIME TEXT);
        INSERT INTO INFOTABLE_V1 VALUES (1, 'BASECURRENCYID', '1');
        INSERT INTO CURRENCYFORMATS_V1 VALUES (1, 'ZAR', 'R', '', '.', ' ', 100, 1.0);
        INSERT INTO ACCOUNTLIST_V1 VALUES (1, 'Main', 'Checking', 'Open', 0.0, 1, 'TRUE');
        """
    )
    for idx in range(1, 26):
        mem.execute("INSERT INTO PAYEE_V1 VALUES (?, ?)", (idx, f"Vendor {idx:02d}"))
        mem.execute(
            "INSERT INTO CHECKINGACCOUNT_V1 VALUES (?, 1, -1, ?, 'Withdrawal', ?, ?, 'R', 1, '2026-12-01', '')",
            (idx, idx, float(idx * 10), float(idx * 10)),
        )
    mem.commit()

    pay_html = render_native_report(mem, "payees", chart="show")
    assert '"Vendor 01"' in pay_html
    assert '"Vendor 25"' in pay_html
    assert '"Other"' not in pay_html
    assert ".apexcharts-legend { overflow-y: auto !important; max-height: 420px !important; }" in pay_html


def test_collapsible_categories_and_nested_drilldown_reports(auth_client, tmp_path):
    # 1. Categories Summary / Goes / Comes: Collapse All / Expand All + toggle/xtoggle + Totals
    cs = auth_client.get("/api/reports/native/categories-summary?chart=hide").text
    assert "Collapse All" in cs and "Expand All" in cs
    assert "collapseAllToggles()" in cs
    assert "class='toggle'" in cs and "class='xtoggle'" in cs
    assert "data-row-id=" in cs and "data-row-pid=" in cs
    assert "Total Expenses:" in cs and "Total Income:" in cs and "Grand Total:" in cs
    assert "/api/reports/native/transaction-details?category_id=" in cs

    # 2. Categories Monthly: only category name cell is hyperlinked; monthly money cells are plain
    import re as _re
    cm = auth_client.get("/api/reports/native/categories-monthly?chart=hide").text
    assert "<tr><td><a class='drill-link' href='/api/reports/native/transaction-details?category_id=" in cm
    assert "begin_date=" in cm and "end_date=" in cm
    assert not _re.search(r"<td class='money'[^>]*><a class='drill-link'", cm)

    # 3. Payees: payee links to transaction-details?payee_id=
    pay = auth_client.get("/api/reports/native/payees?chart=hide").text
    assert "/api/reports/native/transaction-details?payee_id=" in pay

    # 4. Transaction Details list mode: category, payee, back link, nested links, Grand Total
    td = auth_client.get("/api/reports/native/transaction-details?category_id=4").text
    assert td.startswith("<!DOCTYPE html>")
    assert "Transaction Details" in td
    assert "javascript:history.back()" in td
    assert "Grand Total:" in td
    assert "Groceries" in td
    assert "trans_id=" in td

    # Nested filter: include_subcategories=true on parent category Housing (id=6) includes Rent(7) & Utilities(8)
    td_sub = auth_client.get("/api/reports/native/transaction-details?category_id=6&include_subcategories=true").text
    assert "Housing:Rent" in td_sub and "Housing:Utilities" in td_sub

    # 5. Single-transaction detail card (?trans_id=...) + split breakdown + 404 on unknown
    import re
    m = re.search(r"trans_id=(\d+)", td)
    assert m is not None
    tid = m.group(1)
    card = auth_client.get(f"/api/reports/native/transaction-details?trans_id={tid}").text
    assert f"Transaction #{tid}" in card
    assert "javascript:history.back()" in card
    assert "Base Amount" in card
    assert auth_client.get("/api/reports/native/transaction-details?trans_id=99999999").status_code == 404

    # 6. Budget report links categories with include_subcategories=true
    from sqlcipher3 import dbapi2 as sqlcipher
    b_mmb = tmp_path / "budget_link.mmb"
    create_sample_db(str(b_mmb), "bpass", compat=4, force=True)
    bconn = sqlcipher.connect(str(b_mmb))
    bconn.row_factory = sqlcipher.Row
    bconn.execute("PRAGMA key = 'bpass';")
    bconn.execute("CREATE TABLE IF NOT EXISTS BUDGETYEAR_V1 (BUDGETYEARID INT, BUDGETYEARNAME TEXT)")
    bconn.execute("CREATE TABLE IF NOT EXISTS BUDGETTABLE_V1 (BUDGETENTRYID INT, BUDGETYEARID INT, CATEGID INT, PERIOD TEXT, AMOUNT REAL)")
    bconn.execute("INSERT INTO BUDGETYEAR_V1 VALUES (1, '2026')")
    bconn.execute("INSERT INTO BUDGETTABLE_V1 VALUES (1, 1, 6, 'Monthly', 500.0)")
    bconn.commit()
    b_html = render_native_report(bconn, "budget-performance")
    assert "/api/reports/native/transaction-details?category_id=6&amp;include_subcategories=true" in b_html
    bconn.close()


def test_mmex_v195_sort_group_colors_balance_clamp_and_chart_sizing(tmp_path):
    from app.html_builder import build_mmex_chart
    from app.native_reports import render_transaction_details

    # 1. Chart sizing mirrors htmlbuilder.cpp: 70% when <5 labels, 95% when >=5, height='auto'
    cfg_small = build_mmex_chart("STACKEDBARLINE", [{"name": "A", "type": "column", "data": [10]}], labels=["2026"])
    assert cfg_small["chart"]["width"] == "70%"
    assert cfg_small["chart"]["height"] == "auto"

    cfg_large = build_mmex_chart(
        "BARLINE",
        [{"name": "A", "type": "column", "data": [1, 2, 3, 4, 5]}],
        labels=["M1", "M2", "M3", "M4", "M5"],
    )
    assert cfg_large["chart"]["width"] == "95%"
    assert cfg_large["chart"]["height"] == "auto"

    # 2. In-memory DB testing:
    # - Transaction Details ascending sort + TRANSACTION_USE_DATE_TIME
    # - Single-item level-0 category still wrapped in tr.toggle + tr.xtoggle + #428bca hyperlink color
    # - Summary of Accounts Yearly clamps future end_date to today (1 bar/row), honors INITIALDATE,
    #   hides zero-only columns, formats 2026 / 2026 December, and includes Investment stock + Assets
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    today_d = date.today()
    today_iso = today_d.isoformat()
    next_year_iso = f"{today_d.year + 1}-01-11"

    conn.executescript(
        f"""
        CREATE TABLE INFOTABLE_V1 (INFOID INT, INFONAME TEXT, INFOVALUE TEXT);
        CREATE TABLE SETTING_V1 (SETTINGID INT, SETTINGNAME TEXT, SETTINGVALUE TEXT);
        CREATE TABLE CURRENCYFORMATS_V1 (CURRENCYID INT, CURRENCYNAME TEXT, PFX_SYMBOL TEXT, SFX_SYMBOL TEXT, DECIMAL_POINT TEXT, GROUP_SEPARATOR TEXT, SCALE INT, BASECONVRATE REAL);
        CREATE TABLE ACCOUNTLIST_V1 (ACCOUNTID INT, ACCOUNTNAME TEXT, ACCOUNTTYPE TEXT, STATUS TEXT, INITIALBAL REAL, INITIALDATE TEXT, CURRENCYID INT, FAVORITEACCT TEXT);
        CREATE TABLE PAYEE_V1 (PAYEEID INT, PAYEENAME TEXT);
        CREATE TABLE CATEGORY_V1 (CATEGID INT, CATEGNAME TEXT, PARENTID INT);
        CREATE TABLE CHECKINGACCOUNT_V1 (TRANSID INT, ACCOUNTID INT, TOACCOUNTID INT, PAYEEID INT, TRANSCODE TEXT, TRANSAMOUNT REAL, TOTRANSAMOUNT REAL, STATUS TEXT, CATEGID INT, TRANSDATE TEXT, TRANSACTIONNUMBER TEXT, NOTES TEXT, DELETEDTIME TEXT);
        CREATE TABLE STOCK_V1 (STOCKID INT, HELDAT INT, STOCKNAME TEXT, SYMBOL TEXT, NUMSHARES REAL, PURCHASEDATE TEXT, PURCHASEPRICE REAL, CURRENTPRICE REAL);
        CREATE TABLE STOCKHISTORY_V1 (HISTID INT, SYMBOL TEXT, DATE TEXT, VALUE REAL, UPDTYPE INT);
        CREATE TABLE ASSETS_V1 (ASSETID INT, STARTDATE TEXT, ASSETNAME TEXT, VALUE REAL, VALUECHANGE TEXT, VALUECHANGERATE REAL, CURRENCYID INT);

        INSERT INTO INFOTABLE_V1 VALUES (1, 'BASECURRENCYID', '1'), (2, 'DATEFORMAT', '%Y-%m-%d');
        INSERT INTO SETTING_V1 VALUES (1, 'TRANSACTION_USE_DATE_TIME', '1');
        INSERT INTO CURRENCYFORMATS_V1 VALUES (1, 'ZAR', 'R', '', '.', ' ', 100, 1.0);
        INSERT INTO ACCOUNTLIST_V1 VALUES (1, 'Main', 'Checking', 'Open', 1000.0, '{today_d.year}-01-01', 1, 'TRUE');
        INSERT INTO ACCOUNTLIST_V1 VALUES (2, 'Zero Empty', 'Term', 'Open', 0.0, '{today_d.year}-01-01', 1, 'FALSE');
        INSERT INTO ACCOUNTLIST_V1 VALUES (3, 'Brokerage', 'Investment', 'Open', 500.0, '{today_d.year}-01-01', 1, 'FALSE');
        INSERT INTO PAYEE_V1 VALUES (1, 'Employer'), (2, 'SoloShop');
        INSERT INTO CATEGORY_V1 VALUES (1, 'Salary', -1), (2, 'SoloCat', -1);
        INSERT INTO CHECKINGACCOUNT_V1 VALUES (10, 1, -1, 1, 'Deposit', 200.0, 200.0, 'R', 1, '{today_d.year}-01-05T14:00:00', '', 'Later same day', '');
        INSERT INTO CHECKINGACCOUNT_V1 VALUES (11, 1, -1, 1, 'Deposit', 100.0, 100.0, 'R', 1, '{today_d.year}-01-05T09:00:00', '', 'Earlier same day', '');
        INSERT INTO CHECKINGACCOUNT_V1 VALUES (12, 1, -1, 2, 'Withdrawal', 50.0, 50.0, 'R', 2, '{today_d.year}-02-10T10:00:00', '', 'Solo item', '');
        INSERT INTO STOCK_V1 VALUES (1, 3, 'Acme Corp', 'ACME', 10.0, '{today_d.year}-01-01', 20.0, 25.0);
        INSERT INTO STOCKHISTORY_V1 VALUES (1, 'ACME', '{today_d.year}-06-01', 30.0, 1);
        INSERT INTO ASSETS_V1 VALUES (1, '{today_d.year}-01-01', 'Car', 400.0, 'None', 0.0, 1);
        """
    )

    # Transaction Details ascending sort (09:00 #11 before 14:00 #10) + sorttable_customkey
    td_html = render_transaction_details(conn, category_id=1)
    assert td_html.index("trans_id=11") < td_html.index("trans_id=10")
    assert "sorttable_customkey='11'" in td_html
    assert f"sorttable_customkey='{today_d.year}-01-05'" in td_html

    # Single-item level-0 category SoloCat is still wrapped in tr.toggle + tr.xtoggle, and uses #428bca
    cat_html = render_native_report(conn, "categories-summary", chart="hide")
    assert "tr.toggle td a { cursor: pointer; color: #428bca;" in cat_html
    assert "color: #1e293b" not in cat_html
    assert "class='toggle' data-row-id='2.' data-row-pid='0.'" in cat_html
    assert "class='xtoggle' data-row-id='2.' data-row-pid='2.'" in cat_html

    # Summary of Accounts Yearly with end_date in next year clamps to today -> only 1 year row & 1 bar!
    sa_yearly = render_native_report(
        conn,
        "summary-accounts-yearly",
        begin_date=f"{today_d.year}-12-01",
        end_date=next_year_iso,
        chart="show",
    )
    assert f'"{today_d.year}"' in sa_yearly
    assert f'"{today_d.year + 1}"' not in sa_yearly
    assert f">{today_d.year}</td>" in sa_yearly
    assert ">Term Accounts</th>" not in sa_yearly  # zero-only column hidden
    assert ">Stock Portfolios</th>" in sa_yearly
    assert ">Assets</th>" in sa_yearly
    # Checking: 1000 + 200 + 100 - 50 = 1250; Investment: 500 + 10*30 = 800; Asset: 400 -> Total = 2 450.00
    assert "2 450.00" in sa_yearly
    assert '"width": "70%"' in sa_yearly

    # Summary of Accounts Monthly formats 'YYYY Month' with sorttable_customkey
    sa_monthly = render_native_report(
        conn,
        "summary-accounts-monthly",
        begin_date=today_iso,
        end_date=next_year_iso,
        chart="hide",
    )
    import calendar
    expected_label = f"{today_d.year} {calendar.month_name[today_d.month]}"
    assert expected_label in sa_monthly


def test_transaction_details_void_color_currency_and_header():
    from app.native_reports import render_transaction_details

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE INFOTABLE_V1 (INFOID INT, INFONAME TEXT, INFOVALUE TEXT);
        CREATE TABLE CURRENCYFORMATS_V1 (CURRENCYID INT, CURRENCYNAME TEXT, PFX_SYMBOL TEXT, SFX_SYMBOL TEXT, DECIMAL_POINT TEXT, GROUP_SEPARATOR TEXT, SCALE INT, BASECONVRATE REAL);
        CREATE TABLE ACCOUNTLIST_V1 (ACCOUNTID INT, ACCOUNTNAME TEXT, ACCOUNTTYPE TEXT, STATUS TEXT, INITIALBAL REAL, CURRENCYID INT, FAVORITEACCT TEXT);
        CREATE TABLE PAYEE_V1 (PAYEEID INT, PAYEENAME TEXT);
        CREATE TABLE CATEGORY_V1 (CATEGID INT, CATEGNAME TEXT, PARENTID INT);
        CREATE TABLE CHECKINGACCOUNT_V1 (
            TRANSID INT, ACCOUNTID INT, TOACCOUNTID INT, PAYEEID INT,
            TRANSCODE TEXT, TRANSAMOUNT REAL, TOTRANSAMOUNT REAL,
            STATUS TEXT, CATEGID INT, TRANSDATE TEXT,
            TRANSACTIONNUMBER TEXT, NOTES TEXT, COLOR INT, DELETEDTIME TEXT
        );

        INSERT INTO INFOTABLE_V1 VALUES
            (1, 'BASECURRENCYID', '1'),
            (2, 'DATEFORMAT', '%d/%m/%Y'),
            (3, 'REPORTING_FIRSTDAY', '12'),
            (4, 'USER_COLOR1', '255, 100, 50');
        INSERT INTO CURRENCYFORMATS_V1 VALUES (1, 'ZAR', 'R', '', '.', ' ', 100, 1.0);
        INSERT INTO ACCOUNTLIST_V1 VALUES (1, 'Demo Current', 'Checking', 'Open', 0.0, 1, 'TRUE');
        INSERT INTO PAYEE_V1 VALUES (1, 'Tax Authority');
        INSERT INTO CATEGORY_V1 VALUES (1, 'Taxes', -1);
        INSERT INTO CHECKINGACCOUNT_V1 VALUES
            (101, 1, -1, 1, 'Withdrawal', 999.0, 999.0, 'V', 1, '2026-03-28', 'RVD', 'Reserved', 1, ''),
            (102, 1, -1, 1, 'Withdrawal', 83.85, 83.85, 'R', 1, '2026-07-13', 'EFT', 'Desc O Budget', -1, '');
        """
    )

    td = render_transaction_details(conn, payee_id=1, begin_date="2026-03-01", end_date="2027-02-28")
    # Void transaction included with R0.00 and Color block (#9608) in USER_COLOR1
    assert "trans_id=101" in td
    assert "R0.00" in td
    assert "color: rgb(255, 100, 50)" in td and "&#9608;" in td
    # Normal transaction formatted with currency symbol
    assert "R-83.85" in td
    # Grand Total excludes void 999.00 and equals R-83.85
    assert "<strong>R-83.85</strong>" in td
    # Header omits 'User specified start day' while keeping subtitle and Color column
    assert "User specified start day" not in td
    assert "Payee: Tax Authority" in td
    assert ">Color</th>" in td

    # Payees summary report still treats Void as 0.00
    pay = render_native_report(conn, "payees", begin_date="2026-03-01", end_date="2027-02-28", chart="hide")
    assert "-83.85" in pay
    assert "999" not in pay


def test_bank_account_viewer_columns_filters_sorting_coloring_and_modal(tmp_path, monkeypatch):
    import json
    from sqlcipher3 import dbapi2 as sqlcipher
    from app.db import reset_active_mmb_path

    # 1. Synced MMEX icons exist
    static_dir = Path(__file__).resolve().parent.parent / "app" / "static" / "icons"
    for icon in ("SAVINGS_NORMAL.svg", "RECONCILED.svg", "VOID_STAT.svg", "CLEAR.svg", "TRANSFILTER_ACTIVE.svg"):
        assert (static_dir / icon).is_file()

    # 2. Build encrypted MMB with Checking + Credit Card + Savings/Term + splits + tags + custom fields + colors
    reset_active_mmb_path()
    mmb_path = tmp_path / "acct_viewer.mmb"
    create_sample_db(str(mmb_path), "pass123", compat=4, force=True)
    conn = sqlcipher.connect(str(mmb_path))
    conn.execute("PRAGMA key = 'pass123';")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS TAG_V1 (TAGID INT PRIMARY KEY, TAGNAME TEXT, ACTIVE INT);
        CREATE TABLE IF NOT EXISTS TAGLINK_V1 (TAGLINKID INT PRIMARY KEY, REFTYPE TEXT, REFID INT, TAGID INT);
        CREATE TABLE IF NOT EXISTS FIELD_V1 (FIELDID INT PRIMARY KEY, REFTYPE TEXT, DESCRIPTION TEXT, TYPE TEXT, PROPERTIES TEXT);
        CREATE TABLE IF NOT EXISTS FIELDVALUE_V1 (FIELDVALUEID INT PRIMARY KEY, FIELDID INT, REFID INT, CONTENT TEXT);
        CREATE TABLE IF NOT EXISTS ATTACHMENT_V1 (ATTACHMENTID INT PRIMARY KEY, REFTYPE TEXT, REFID INT, DESCRIPTION TEXT, FILENAME TEXT);
        DELETE FROM TAG_V1;
        DELETE FROM TAGLINK_V1;
        DELETE FROM FIELD_V1;
        DELETE FROM FIELDVALUE_V1;
        INSERT OR REPLACE INTO INFOTABLE_V1 (INFOID, INFONAME, INFOVALUE) VALUES (99, 'USER_COLOR1', '255, 200, 100');
        INSERT INTO TAG_V1 VALUES (1, 'Tax', 1);
        INSERT INTO FIELD_V1 VALUES (1, 'Transaction', 'InvoiceRef', 'String', '{}');
        """
    )
    # Add a Void transaction, a Color=1 transaction, and a future transaction on Main Checking (id=1)
    conn.execute(
        "INSERT INTO CHECKINGACCOUNT_V1 (TRANSID, ACCOUNTID, TOACCOUNTID, PAYEEID, TRANSCODE, TRANSAMOUNT, TOTRANSAMOUNT, STATUS, CATEGID, TRANSDATE, TRANSACTIONNUMBER, NOTES, COLOR, DELETEDTIME) "
        "VALUES (901, 1, -1, 1, 'Withdrawal', 500.0, 500.0, 'V', 4, '2026-06-01', 'VOID-1', 'Voided', 0, '')"
    )
    conn.execute(
        "INSERT INTO CHECKINGACCOUNT_V1 (TRANSID, ACCOUNTID, TOACCOUNTID, PAYEEID, TRANSCODE, TRANSAMOUNT, TOTRANSAMOUNT, STATUS, CATEGID, TRANSDATE, TRANSACTIONNUMBER, NOTES, COLOR, DELETEDTIME) "
        "VALUES (902, 1, -1, 1, 'Withdrawal', 75.0, 75.0, '', 4, '2026-06-02', 'INV-902', 'Colored note', 1, '')"
    )
    conn.execute(
        "INSERT INTO CHECKINGACCOUNT_V1 (TRANSID, ACCOUNTID, TOACCOUNTID, PAYEEID, TRANSCODE, TRANSAMOUNT, TOTRANSAMOUNT, STATUS, CATEGID, TRANSDATE, TRANSACTIONNUMBER, NOTES, COLOR, DELETEDTIME) "
        "VALUES (903, 1, -1, 1, 'Deposit', 25.0, 25.0, '', 2, '2099-01-01', 'FUT-1', 'Future entry', 0, '')"
    )
    conn.execute("INSERT INTO TAGLINK_V1 VALUES (1, 'Transaction', 902, 1)")
    conn.execute("INSERT INTO FIELDVALUE_V1 VALUES (1, 1, 902, 'INV-XYZ')")
    conn.execute("INSERT INTO ATTACHMENT_V1 VALUES (1, 'Transaction', 902, 'Receipt', 'rec.pdf')")
    conn.commit()
    conn.close()

    # Companion mmexini.db3 with custom LIST_TRANS1 (hide ID=1, show Notes=14, sort by Date DESC) & DO_SPECIAL_COLOR_RECONCILED=1
    ini_path = tmp_path / "mmexini.db3"
    create_sample_ini_db(str(ini_path), force=True)
    import sqlite3 as _sq
    ic = _sq.connect(str(ini_path))
    list_pref = json.dumps({
        "version": 1,
        "col_id_vo": [0, 2, 4, 6, 7, 8, 10, 11, 12, 14, 16],
        "col_width_id": [28, 70, 95, 70, 80, 120, 160, 55, 160, 140, 105, 105, 115, 100, 240, 120, 130],
        "col_hidden_id": [1, 9, 21, 22],
        "sort_col_id": [2, 1],
        "sort_asc": [False, False],
    })
    ic.execute("INSERT INTO SETTING_V1 (SETTINGNAME, SETTINGVALUE) VALUES ('LIST_TRANS1', ?)", (list_pref,))
    ic.execute("INSERT INTO SETTING_V1 (SETTINGNAME, SETTINGVALUE) VALUES ('DO_SPECIAL_COLOR_RECONCILED', '1')")
    ic.commit()
    ic.close()

    monkeypatch.setenv("MMB_PATH", str(mmb_path))
    monkeypatch.setenv("MMEX_INI_PATH", str(ini_path))
    SESSIONS.clear()

    client = TestClient(app)
    assert client.post("/api/login", json={"password": "pass123"}).status_code == 200

    # 3. /api/bank-accounts returns Checking accounts only + lookups + CHECKING_RANGE
    ba = client.get("/api/bank-accounts").json()
    assert ba["section"]["name"] == "Bank Accounts"
    acct_names = [a["name"] for a in ba["accounts"]]
    assert "Main Checking" in acct_names
    assert "Everyday Rewards & Cashback" not in acct_names  # Credit Card excluded from Bank Accounts
    assert len(ba["lookups"]["checking_ranges"]["ranges"]) > 5

    main_id = next(a["id"] for a in ba["accounts"] if a["name"] == "Main Checking")

    # 4. /api/accounts/{id}/transactions respects LIST_TRANS1, DESC sort, coloring, Void=0.00, and custom fields
    res = client.get(f"/api/accounts/{main_id}/transactions").json()
    col_keys = [c["key"] for c in res["columns"]]
    assert "id" not in col_keys
    assert "udfc01" in col_keys
    assert res["sort"]["col1"] == 2 and res["sort"]["asc1"] is False
    assert res["rows"][0]["id"] == 903  # 2099-01-01 first on Date DESC

    row_902 = next(r for r in res["rows"] if r["id"] == 902)
    assert row_902["style"]["bg_color"] == "rgb(255, 200, 100)"
    assert row_902["style"]["fg_color"] == "#000000"  # luminance > 149000
    assert row_902["style"]["bold"] is True  # unreconciled & DO_SPECIAL_COLOR_RECONCILED=1
    assert row_902["udfc01"] == "INV-XYZ"

    row_901 = next(r for r in res["rows"] if r["id"] == 901)
    assert row_901["status"] == "V"
    assert row_901["withdrawal"] == "* 500.00" and row_901["deposit"] == ""  # Void shows * amount with 0 flow

    # 5. Filters & Search & Bank-All view
    f_search = client.get(f"/api/accounts/{main_id}/transactions?search=INV-902").json()
    assert [r["id"] for r in f_search["rows"]] == [902]

    f_tag = client.get(f"/api/accounts/{main_id}/transactions?tag_id=1&color_id=1").json()
    assert [r["id"] for r in f_tag["rows"]] == [902]

    bank_all = client.get("/api/accounts/bank-all/transactions").json()
    assert bank_all["account"]["is_account"] is False
    assert any(c["key"] == "account" for c in bank_all["columns"])

    # 6. Read-only Transaction Detail Modal API
    det = client.get("/api/transactions/902").json()
    assert det["id"] == 902
    assert det["tags"] == ["Tax"]
    assert det["attachments"] == ["Receipt"]
    assert det["custom_fields"] == [{"name": "InvoiceRef", "value": "INV-XYZ"}]
    assert client.get("/api/transactions/999999").status_code == 404


def test_account_viewer_saved_filter_restoration_and_escape_html(tmp_path, monkeypatch):
    import json
    from sqlcipher3 import dbapi2 as sqlcipher
    from app.db import reset_active_mmb_path

    # 1. Verify escapeHtml is defined in index.html so renderAccountGrid/openTrxModal never throw ReferenceError
    idx_html = (Path(__file__).resolve().parent.parent / "app" / "templates" / "index.html").read_text(encoding="utf-8")
    assert "function escapeHtml(" in idx_html

    # 2. Build MMB with CHECK_FILTER_DEDICATED_<id>, CHECK_FILTER_ALL, STATEMENTDATE, and CHECK_FILTER_ID_ADV_<id>
    reset_active_mmb_path()
    mmb_path = tmp_path / "filter_restore.mmb"
    create_sample_db(str(mmb_path), "pass123", compat=4, force=True)
    conn = sqlcipher.connect(str(mmb_path))
    conn.execute("PRAGMA key = 'pass123';")
    conn.execute("UPDATE ACCOUNTLIST_V1 SET STATEMENTDATE = '2026-04-15' WHERE ACCOUNTID = 1")
    conn.execute(
        "INSERT INTO INFOTABLE_V1 (INFOID, INFONAME, INFOVALUE) VALUES (200, 'CHECK_FILTER_DEDICATED_1', ?)",
        (json.dumps({"FILTER_ID": 1, "FILTER_NAME": "Date Range", "FILTER_DATE": "From statement", "FILTER_DATE_BEGIN": "", "FILTER_DATE_END": ""}),),
    )
    conn.execute(
        "INSERT INTO INFOTABLE_V1 (INFOID, INFONAME, INFOVALUE) VALUES (201, 'CHECK_FILTER_ALL', ?)",
        (json.dumps({"FILTER_ID": 2, "FILTER_NAME": "Date Picker", "FILTER_DATE": "", "FILTER_DATE_BEGIN": "2026-01-01", "FILTER_DATE_END": "2026-03-31"}),),
    )
    conn.execute(
        "INSERT INTO INFOTABLE_V1 (INFOID, INFONAME, INFOVALUE) VALUES (202, 'CHECK_FILTER_ID_ADV_1', ?)",
        (json.dumps({
            "STATUS": "Reconciled",
            "TYPE": "W",
            "PAYEE": "Fresh Market",
            "CATEGORY": "Food:Groceries",
            "SUBCATEGORYINCLUDE": True,
            "AMOUNT_MIN": 10.0,
            "AMOUNT_MAX": 500.0,
            "NUMBER": "CHK-1",
            "NOTES": "Weekly",
            "TAGS": [1],
            "COLOR": 2,
        }),),
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("MMB_PATH", str(mmb_path))
    monkeypatch.delenv("MMEX_INI_PATH", raising=False)
    SESSIONS.clear()

    client = TestClient(app)
    assert client.post("/api/login", json={"password": "pass123"}).status_code == 200

    # With USE_PER_ACCOUNT_FILTER=True (default), account 1 uses CHECK_FILTER_DEDICATED_1 (FILTER_ID=1 -> range + STATEMENTDATE)
    ba = client.get("/api/bank-accounts").json()
    acct1 = next(a for a in ba["accounts"] if a["id"] == 1)
    sd1 = acct1["saved_defaults"]
    assert sd1["filter_mode"] == "range"
    assert sd1["filter_date"] == "From statement"
    assert sd1["begin_date"] == "2026-04-15"
    assert sd1["end_date"] == ""
    adv = sd1["advanced_filters"]
    assert adv["status"] == "R"
    assert adv["trans_code"] == "Withdrawal"
    assert adv["include_subcategories"] is True
    assert adv["amount_min"] == "10.0"
    assert adv["amount_max"] == "500.0"
    assert adv["number"] == "CHK-1"
    assert adv["notes"] == "Weekly"
    assert adv["tag_id"] == "1"
    assert adv["color_id"] == "2"

    # Section bank-all falls back to CHECK_FILTER_ALL (FILTER_ID=2 -> picker)
    sec_sd = ba["section"]["saved_defaults"]
    assert sec_sd["filter_mode"] == "picker"
    assert sec_sd["begin_date"] == "2026-01-01"
    assert sec_sd["end_date"] == "2026-03-31"

    # With USE_PER_ACCOUNT_FILTER=0 in SETTING_V1, account 1 uses CHECK_FILTER_ALL instead of CHECK_FILTER_DEDICATED_1
    conn2 = sqlcipher.connect(str(mmb_path))
    conn2.execute("PRAGMA key = 'pass123';")
    conn2.execute("CREATE TABLE IF NOT EXISTS SETTING_V1 (SETTINGID INT, SETTINGNAME TEXT, SETTINGVALUE TEXT)")
    conn2.execute("INSERT INTO SETTING_V1 (SETTINGNAME, SETTINGVALUE) VALUES ('USE_PER_ACCOUNT_FILTER', '0')")
    conn2.commit()
    conn2.close()

    ba2 = client.get("/api/bank-accounts").json()
    acct1_shared = next(a for a in ba2["accounts"] if a["id"] == 1)
    assert acct1_shared["saved_defaults"]["filter_mode"] == "picker"
    assert acct1_shared["saved_defaults"]["begin_date"] == "2026-01-01"

    # 3. Virtual scrolling (page_size=0 returns all rows) + MMEX mmImage.cpp list colors
    all_tx = client.get("/api/accounts/1/transactions?page_size=0").json()
    assert all_tx["pagination"]["page_size"] == 0
    assert len(all_tx["rows"]) == all_tx["pagination"]["total_count"]
    assert any(r["style"]["bg_color"] == "#F0F5EB" for r in all_tx["rows"])

    bank_all_tx = client.get("/api/accounts/bank-all/transactions?page_size=0").json()
    assert any(r["style"]["bg_color"] == "#E0E7F0" for r in bank_all_tx["rows"])

    paged_tx = client.get("/api/accounts/1/transactions?page=1&page_size=2").json()
    assert len(paged_tx["rows"]) <= 2

    # 4. UI parity checks: empty white bullet, Highlight selection, virtual scroller, bottom auto-scroll, vertical modal
    assert "status-bullet-empty" in idx_html
    assert "HighlightText" in idx_html and "Highlight" in idx_html
    assert "renderVirtualRows" in idx_html and "acct-spacer-row" in idx_html
    assert "sort.asc1 ? gridWrap.scrollHeight : 0" in idx_html
    assert '<div class="trx-group-title">Transaction Details</div><div class="trx-fieldset">' in idx_html
    assert "trx-date-input" in idx_html
    assert idx_html.index('id="acct-sort-badge"') < idx_html.index('id="acct-search-input"') < idx_html.index('id="acct-view-trx-btn"')

    # 5. Balance column populated on Date sort (TRANSACTION_TREAT_DATE_AS_SN defaults True), hidden on Payee sort
    bal_date = client.get("/api/accounts/1/transactions?sort_col=2&sort_asc=true&sort_col2=6&sort_asc2=true&page_size=0").json()
    assert bal_date["sort"]["balance_valid"] is True
    assert bal_date["rows"][0]["balance"] != ""

    bal_payee = client.get("/api/accounts/1/transactions?sort_col=6&sort_asc=true&page_size=0").json()
    assert bal_payee["sort"]["balance_valid"] is False
    assert bal_payee["rows"][0]["balance"] == ""

    # 6. Transaction Details modal alignment (weekday, plain amount, advanced, compact layout & field order)
    det_check = client.get("/api/transactions/1").json()
    assert det_check["weekday"] != ""
    assert det_check["amount_plain"] != ""
    assert det_check["advanced"] is False
    assert "trx-modal-compact" in idx_html
    assert "trx-notes-colour-row" in idx_html and "trx-colour-swatch" in idx_html
    assert "trx-modal-foot-center" in idx_html
    assert "border-collapse: separate; border-spacing: 0;" in idx_html
    fn_start = idx_html.index("function buildTrxDetailsGroupHtml")
    fn_body = idx_html[fn_start:fn_start + 4500]
    assert (
        fn_body.index("_trxFormRow('Date'")
        < fn_body.index("_trxFormRow('Type'")
        < fn_body.index("_trxFormRow('Amount'")
        < fn_body.index("_trxFormRow(isTransfer ? 'From' : 'Account'")
        < fn_body.index("_trxFormRow('Category'")
        < fn_body.index("_trxFormRow('Tags'")
        < fn_body.index("_trxFormRow('Status'")
        < fn_body.index("_trxFormRow('Number'")
        < fn_body.index("trx-notes-colour-row")
        < fn_body.index("trx-notes-box")
    )


def test_credit_card_cash_term_account_sections_and_navigator_settings(auth_client, tmp_path, monkeypatch):
    """Account Viewer supports Bank, Credit Card, Cash & Term sections, icons, group views, Credit bar, and NAVIGATOR_SETTINGS."""
    import json
    from sqlcipher3 import dbapi2 as sqlcipher
    from app.db import reset_active_mmb_path

    # 1. Sample DB has all 8 built-in account types -> all 8 sections in MMEX default order
    ba = auth_client.get("/api/bank-accounts").json()
    sections = ba["sections"]
    assert [s["id"] for s in sections] == [
        "bank-all",
        "credit-card-all",
        "cash-all",
        "loan-all",
        "term-all",
        "investment-all",
        "assets-all",
    ]
    assert [s["name"] for s in sections] == [
        "Bank Accounts",
        "Credit Card Accounts",
        "Cash Accounts",
        "Loan Accounts",
        "Term Accounts",
        "Stock Portfolios",
        "Assets",
    ]
    assert [s["icon"] for s in sections] == [
        "/static/icons/SAVINGS_NORMAL.svg",
        "/static/icons/CC_NORMAL.svg",
        "/static/icons/CASH_NORMAL.svg",
        "/static/icons/LOAN_ACC_NORMAL.svg",
        "/static/icons/TERM_NORMAL.svg",
        "/static/icons/STOCKS_NORMAL.svg",
        "/static/icons/ASSET_NORMAL.svg",
    ]
    assert [s["group_id"] for s in sections] == [-5, -6, -4, -7, -8, -9, -10]

    # Backward-compatible keys still present
    assert ba["section"]["id"] == "bank-all"
    assert len(ba["accounts"]) >= 1

    # 2. Credit Card individual account uses LIST_TRANS3 + credit_limit + available_credit + credit_usage_pct
    cc_acct = sections[1]["accounts"][0]
    assert cc_acct["icon"] == "/static/icons/CC_NORMAL.svg"
    cc_tx = auth_client.get(f"/api/accounts/{cc_acct['id']}/transactions?page_size=0").json()
    assert cc_tx["account"]["has_credit"] is True
    assert cc_tx["summary"]["credit_limit"] is not None
    assert cc_tx["summary"]["available_credit"] is not None
    assert isinstance(cc_tx["summary"]["credit_usage_pct"], float)
    assert any(c["key"] == "credit" for c in cc_tx["columns"])

    # 3. Combined group views for credit-card-all, cash-all, term-all
    for target_id, expected_title in [
        ("credit-card-all", "Credit Card Accounts"),
        ("cash-all", "Cash Accounts"),
        ("term-all", "Term Accounts"),
    ]:
        grp = auth_client.get(f"/api/accounts/{target_id}/transactions?page_size=0").json()
        assert grp["account"]["id"] == target_id
        assert grp["account"]["name"] == expected_title
        assert grp["account"]["is_account"] is False
        assert len(grp["rows"]) >= 1

    # 4. UI checks for generic sections loop and Credit Card usage bar
    idx_html = auth_client.get("/").text
    assert "<title>MMEX Web Viewer</title>" in idx_html
    assert "<strong>MMEX Web Viewer</strong>" in idx_html
    assert ">☰ Menu</button>" in idx_html
    assert ">☰ Reports</button>" not in idx_html
    assert "bankData.sections" in idx_html
    assert 'id="global-veil"' in idx_html
    assert 'id="content-veil"' in idx_html
    assert "showGlobalVeil('Unlocking database...')" in idx_html
    assert "showContentVeil('Loading report...', 150)" in idx_html
    assert "showContentVeil('Loading transactions...', 150)" in idx_html
    assert "updateToolbarVisibility([])" in idx_html
    assert "Select a Menu Item" in idx_html
    assert "Expand Menu in the sidebar to select account or report" in idx_html
    assert "acct-credit-meter" in idx_html
    assert "Available Credit:" in idx_html

    # 5. Isolated DB: empty sections hidden + NAVIGATOR_SETTINGS custom order/rename/active + CHECK_FILTER_DEDICATED_-6/-4/-8
    reset_active_mmb_path()
    tmp_db = tmp_path / "test_multi_acct_sections.mmb"
    create_sample_db(str(tmp_db), "secret99", compat=4, force=True)
    conn = sqlcipher.connect(str(tmp_db))
    conn.execute("PRAGMA key = 'secret99'")
    conn.execute("DELETE FROM CHECKINGACCOUNT_V1")
    conn.execute("DELETE FROM ACCOUNTLIST_V1")
    conn.executemany(
        "INSERT INTO ACCOUNTLIST_V1 (ACCOUNTID, ACCOUNTNAME, ACCOUNTTYPE, STATUS, INITIALBAL, FAVORITEACCT, CURRENCYID, CREDITLIMIT) VALUES (?, ?, ?, ?, ?, 'FALSE', 1, ?)",
        [
            (10, "Visa Platinum", "Credit Card", "Open", -1000.0, 4000.0),
            (11, "Closed Card", "Credit Card", "Closed", 0.0, 1000.0),
            (12, "Wallet Cash", "Cash", "Open", 120.0, 0.0),
            (13, "Fixed Deposit", "Term", "Open", 5000.0, 0.0),
        ],
    )
    conn.execute(
        "INSERT INTO CHECKINGACCOUNT_V1 (TRANSID, ACCOUNTID, TOACCOUNTID, PAYEEID, TRANSCODE, TRANSAMOUNT, STATUS, CATEGID, TRANSDATE, TOTRANSAMOUNT) VALUES (?, ?, -1, -1, ?, ?, 'R', -1, '2026-12-01', ?)",
        (100, 10, "Withdrawal", 250.0, 250.0),
    )
    conn.execute(
        "INSERT INTO INFOTABLE_V1 (INFOID, INFONAME, INFOVALUE) VALUES (500, ?, ?)",
        ("CHECK_FILTER_DEDICATED_-6", json.dumps({"FILTER_ID": 2, "FILTER_DATE_BEGIN": "2026-12-01", "FILTER_DATE_END": "2026-12-31"})),
    )
    conn.execute(
        "INSERT INTO INFOTABLE_V1 (INFOID, INFONAME, INFOVALUE) VALUES (501, ?, ?)",
        ("CHECK_FILTER_DEDICATED_-4", json.dumps({"FILTER_ID": 1, "FILTER_DATE": "Current Month"})),
    )
    conn.execute(
        "INSERT INTO INFOTABLE_V1 (INFOID, INFONAME, INFOVALUE) VALUES (502, ?, ?)",
        ("CHECK_FILTER_DEDICATED_-8", json.dumps({"FILTER_ID": 1, "FILTER_DATE": "All"})),
    )
    conn.execute("DELETE FROM ASSETS_V1")
    conn.commit()
    conn.close()

    monkeypatch.setenv("MMB_PATH", str(tmp_db))
    reset_active_mmb_path()
    assert auth_client.post("/api/login", json={"password": "secret99"}).status_code == 200

    ba2 = auth_client.get("/api/bank-accounts").json()
    # Checking has 0 accounts -> hidden automatically!
    assert [s["id"] for s in ba2["sections"]] == ["credit-card-all", "cash-all", "term-all"]
    cc_sec = ba2["sections"][0]
    assert cc_sec["saved_defaults"]["filter_mode"] == "picker"
    assert cc_sec["saved_defaults"]["begin_date"] == "2026-12-01"
    assert ba2["sections"][1]["saved_defaults"]["filter_date"] == "Current Month"
    assert ba2["sections"][2]["saved_defaults"]["filter_date"] == "All"
    # Closed Credit Card uses ACCOUNT_CLOSED.svg
    closed_cc = next(a for a in cc_sec["accounts"] if a["id"] == 11)
    assert closed_cc["icon"] == "/static/icons/ACCOUNT_CLOSED.svg"

    # Credit Card 10: initial -1000 - 250 withdrawal = -1250 balance, limit 4000 -> available 2750, usage 31.2%
    cc10 = auth_client.get("/api/accounts/10/transactions?page_size=0").json()
    assert cc10["summary"]["credit_usage_pct"] == 31.2

    # Apply NAVIGATOR_SETTINGS: put Term first, rename Credit Card, hide Cash (active=False)
    conn2 = sqlcipher.connect(str(tmp_db))
    conn2.execute("PRAGMA key = 'secret99'")
    nav_cfg = {
        "data": [
            {"id": 4, "name": "Term Deposits", "seq_no": 1, "active": True},
            {"id": 2, "name": "Cards", "seq_no": 2, "active": True},
            {"id": 0, "name": "Cash Accounts", "seq_no": 3, "active": False},
        ]
    }
    conn2.execute("INSERT INTO INFOTABLE_V1 (INFOID, INFONAME, INFOVALUE) VALUES (503, 'NAVIGATOR_SETTINGS', ?)", (json.dumps(nav_cfg),))
    conn2.commit()
    conn2.close()

    ba3 = auth_client.get("/api/bank-accounts").json()
    assert [s["id"] for s in ba3["sections"]] == ["term-all", "credit-card-all"]
    assert [s["name"] for s in ba3["sections"]] == ["Term Deposits", "Cards"]
    term_grp = auth_client.get("/api/accounts/term-all/transactions?page_size=0").json()
    assert term_grp["account"]["name"] == "Term Deposits"


def test_scheduled_transactions_viewer_list_and_modal(auth_client, tmp_path, monkeypatch):
    """Read-only Scheduled Transactions viewer mirrors SchedList, _Repeat decoding, icons, colors, and side-by-side SchedDialog."""
    import json
    from datetime import date, timedelta
    from sqlcipher3 import dbapi2 as sqlcipher
    from app.db import reset_active_mmb_path

    # 1. Sample DB exposes scheduled metadata in /api/bank-accounts & UI markup
    ba = auth_client.get("/api/bank-accounts").json()
    sched_meta = ba["scheduled"]
    assert sched_meta["id"] == "scheduled"
    assert sched_meta["name"] == "Scheduled Transactions"
    assert sched_meta["icon"] == "/static/icons/RECURRING.svg"
    assert sched_meta["active"] is True
    assert sched_meta["count"] >= 1

    idx_html = auth_client.get("/").text
    assert 'id="sched-view"' in idx_html
    assert "trx-modal-sched" in idx_html
    assert "trx-sched-grid" in idx_html
    assert "Scheduled Transaction Details" in idx_html
    assert "Request user to enter payment" in idx_html
    assert "Grant automatic execute" in idx_html
    assert "selectScheduledView" in idx_html
    assert "function createChevronSpacer()" in idx_html
    assert "details.tree-root > summary.active" in idx_html
    assert "background: #f1f5f9;" not in idx_html.split("/* Collapsible MMEX Desktop Navigation Tree */")[1].split("main {")[0]

    # 2. Isolated DB testing overdue (FOLLOW_UP), Suggested (RUN), Automated (RUN_AUTO), repeats, splits, custom fields, USER_COLOR
    reset_active_mmb_path()
    tmp_db = tmp_path / "test_sched.mmb"
    create_sample_db(str(tmp_db), "schedpw", compat=4, force=True)
    today = date.today()
    past_due = (today - timedelta(days=3)).isoformat()
    future_5 = (today + timedelta(days=5)).isoformat()
    future_10 = (today + timedelta(days=10)).isoformat()

    conn = sqlcipher.connect(str(tmp_db))
    conn.execute("PRAGMA key = 'schedpw'")
    conn.execute("DELETE FROM BILLSDEPOSITS_V1")
    conn.execute("DELETE FROM BUDGETSPLITTRANSACTIONS_V1")
    conn.execute("DELETE FROM TAG_V1")
    conn.execute("DELETE FROM TAGLINK_V1")
    conn.execute("DELETE FROM FIELD_V1")
    conn.execute("DELETE FROM FIELDVALUE_V1")
    conn.execute("INSERT OR REPLACE INTO INFOTABLE_V1 (INFONAME, INFOVALUE) VALUES ('USER_COLOR2', 'rgb(200, 230, 201)')")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS TAGLINK_V1 (
            TAGLINKID INTEGER PRIMARY KEY, REFTYPE TEXT, REFID INTEGER, TAGID INTEGER
        );
        CREATE TABLE IF NOT EXISTS TAG_V1 (
            TAGID INTEGER PRIMARY KEY, TAGNAME TEXT, ACTIVE INTEGER DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS FIELD_V1 (
            FIELDID INTEGER PRIMARY KEY, REFTYPE TEXT, DESCRIPTION TEXT, TYPE TEXT, PROPERTIES TEXT
        );
        CREATE TABLE IF NOT EXISTS FIELDVALUE_V1 (
            FIELDVALUEID INTEGER PRIMARY KEY, FIELDID INTEGER, REFID INTEGER, CONTENT TEXT
        );
        """
    )
    conn.execute("INSERT INTO TAG_V1 (TAGID, TAGNAME, ACTIVE) VALUES (1, 'Bill', 1)")
    conn.execute("INSERT INTO TAGLINK_V1 (TAGLINKID, REFTYPE, REFID, TAGID) VALUES (1, 'RecurringTransaction', 1, 1)")
    conn.execute("INSERT INTO FIELD_V1 (FIELDID, REFTYPE, DESCRIPTION, TYPE, PROPERTIES) VALUES (1, 'RecurringTransaction', 'ContractNo', 'String', '{}')")
    conn.execute("INSERT INTO FIELDVALUE_V1 (FIELDVALUEID, FIELDID, REFID, CONTENT) VALUES (1, 1, 1, 'C-900')")
    conn.executemany(
        """
        INSERT INTO BILLSDEPOSITS_V1 (
            BDID, ACCOUNTID, TOACCOUNTID, PAYEEID, TRANSCODE, TRANSAMOUNT, STATUS,
            TRANSACTIONNUMBER, NOTES, CATEGID, TRANSDATE, FOLLOWUPID, TOTRANSAMOUNT,
            REPEATS, NUMOCCURRENCES, NEXTOCCURRENCEDATE, COLOR
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, -1, ?, ?, ?, ?, ?)
        """,
        [
            # 1: Overdue (due 3 days ago), Automated (200 + 3 = Monthly Automated), unlimited (-1), splits, USER_COLOR2
            (1, 1, -1, 3, "Withdrawal", 150.0, "", "INV-1", "Overdue utility", -1, past_due, 150.0, 203, -1, past_due, 2),
            # 2: Upcoming 5 days, Suggested (100 + 13 = Every 14 Days Suggested)
            (2, 1, -1, 4, "Withdrawal", 80.0, "R", "", "Biweekly service", 8, future_5, 80.0, 113, 14, future_5, 0),
            # 3: Upcoming 10 days, Manual Transfer (0 + 5 = Quarterly Manual), 4 payments left
            (3, 1, 2, -1, "Transfer", 500.0, "", "XFER", "Quarterly savings", 9, future_10, 500.0, 5, 4, future_10, 0),
        ],
    )
    conn.execute(
        "INSERT INTO BUDGETSPLITTRANSACTIONS_V1 (SPLITTRANSID, TRANSID, CATEGID, SPLITTRANSAMOUNT, NOTES) VALUES (1, 1, 4, 150.0, 'Split portion')"
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("MMB_PATH", str(tmp_db))
    reset_active_mmb_path()
    assert auth_client.post("/api/login", json={"password": "schedpw"}).status_code == 200

    res = auth_client.get("/api/scheduled-transactions")
    assert res.status_code == 200
    data = res.json()
    assert data["total_count"] == 3
    rows = data["rows"]
    assert rows[0]["id"] == 1
    assert rows[0]["icon"] == "/static/icons/FOLLOW_UP.svg"
    assert rows[0]["remaining"] == "*3 days overdue"
    assert rows[0]["frequency"] == "Monthly"
    assert rows[0]["repeats"] == "∞"
    assert rows[0]["auto"] == "Automated"
    assert rows[0]["category"] == "Split Category"
    assert rows[0]["style"]["bg_color"] == "rgb(200, 230, 201)"

    assert rows[1]["id"] == 2
    assert rows[1]["icon"] == "/static/icons/RUN.svg"
    assert rows[1]["frequency"] == "Every 14 Days"
    assert rows[1]["auto"] == "Suggested"
    assert rows[1]["remaining"] == "5 days"

    assert rows[2]["id"] == 3
    assert rows[2]["icon"] == ""
    assert rows[2]["payee"] == "> High-Yield Savings"
    assert rows[2]["frequency"] == "Quarterly"
    assert rows[2]["repeats"] == "4"
    assert rows[2]["auto"] == "Manual"

    # Sort descending by ID
    res_desc = auth_client.get("/api/scheduled-transactions?sort_col=1&sort_asc=false").json()
    assert [r["id"] for r in res_desc["rows"]] == [3, 2, 1]

    # Detail modal payload for BDID=1 (side-by-side schedule + transaction + splits + tags + custom fields)
    det1 = auth_client.get("/api/scheduled-transactions/1").json()
    assert det1["schedule"]["frequency_label"] == "Monthly"
    assert det1["schedule"]["auto_execute_silent"] is True
    assert det1["schedule"]["request_user_ack"] is False
    assert det1["tags"] == ["Bill"]
    assert det1["custom_fields"] == [{"name": "ContractNo", "value": "C-900"}]
    assert len(det1["splits"]) == 1

    det2 = auth_client.get("/api/scheduled-transactions/2").json()
    assert det2["schedule"]["frequency_label"] == "Every (n) Days"
    assert det2["schedule"]["repeat_num_label"] == "Days"
    assert det2["schedule"]["repeat_num_value"] == "14"
    assert det2["schedule"]["request_user_ack"] is True
    assert auth_client.get("/api/scheduled-transactions/999999").status_code == 404

    # NAVIGATOR_SETTINGS id=10 rename & active=false hiding
    conn2 = sqlcipher.connect(str(tmp_db))
    conn2.execute("PRAGMA key = 'schedpw'")
    conn2.execute(
        "INSERT INTO INFOTABLE_V1 (INFONAME, INFOVALUE) VALUES ('NAVIGATOR_SETTINGS', ?)",
        (json.dumps({"data": [{"id": 10, "name": "Bills & Deposits", "active": False}]}),),
    )
    conn2.commit()
    conn2.close()

    ba_hidden = auth_client.get("/api/bank-accounts").json()
    assert ba_hidden["scheduled"]["name"] == "Bills & Deposits"
    assert ba_hidden["scheduled"]["active"] is False


def test_screenshot_capture_script_and_docs_screenshots():
    """Verify capture_screenshots helper imports cleanly and docs/screenshots PNGs exist."""
    import script.capture_screenshots as cap

    assert callable(cap.capture_screenshots)
    shots_dir = Path(__file__).resolve().parent.parent / "docs" / "screenshots"
    expected = [
        "01-unlock-browser.png",
        "02-bank-transactions.png",
        "03-credit-card-usage.png",
        "04-transaction-details-modal.png",
        "05-scheduled-transactions-modal.png",
        "06-native-report-chart.png",
        "07-custom-grm-report.png",
        "08-ipad-responsive.png",
        "09-dashboard.png",
        "10-multiuser-admin.png",
        "11-custom-grm-charts.png",
    ]
    for fname in expected:
        p = shots_dir / fname
        assert p.is_file() and p.stat().st_size > 10_000, f"Missing or empty screenshot: {p}"


def test_webdav_sync_security_allowlist_and_freefilesync_flow(tmp_path, monkeypatch):
    """Embedded WsgiDAV server: disabled by default, fail-closed without creds, Digest/Basic auth, allowlist, FreeFileSync atomic cycle, and rate limit."""
    import base64
    from fastapi.testclient import TestClient
    from app.main import app, mount_webdav_if_enabled
    from app.webdav import load_webdav_config

    dav_dir = tmp_path / "webdav_data"
    dav_dir.mkdir()
    try:
        # 1. Disabled by default
        monkeypatch.delenv("WEBDAV_ENABLE", raising=False)
        mount_webdav_if_enabled(app)
        with TestClient(app) as c:
            assert c.get("/api/status").json()["webdav_enabled"] is False
            assert c.request("OPTIONS", "/webdav/").status_code == 404

        # 2. Fail-closed when WEBDAV_ENABLE=true without credentials
        monkeypatch.setenv("WEBDAV_ENABLE", "true")
        monkeypatch.delenv("WEBDAV_USER", raising=False)
        monkeypatch.delenv("WEBDAV_PASSWORD", raising=False)
        monkeypatch.delenv("WEBDAV_PASSWORD_FILE", raising=False)
        with pytest.raises(ValueError):
            load_webdav_config()
        mount_webdav_if_enabled(app, storage_dir=dav_dir)
        with TestClient(app) as c:
            assert c.request("OPTIONS", "/webdav/").status_code == 503

        # 3. WEBDAV_PASSWORD_FILE support + FreeFileSync atomic cycle (PUT .ffs_tmp -> MOVE .mmb -> DELETE .ffs_lock)
        pw_file = tmp_path / "webdav_pw.txt"
        pw_file.write_text("s3cr3t-pass\n", encoding="utf-8")
        monkeypatch.setenv("WEBDAV_USER", "mmexsync")
        monkeypatch.setenv("WEBDAV_PASSWORD_FILE", str(pw_file))
        monkeypatch.setenv("WEBDAV_MAX_FAILED_ATTEMPTS", "2")
        monkeypatch.setenv("WEBDAV_LOCKOUT_SECONDS", "30")
        mount_webdav_if_enabled(app, storage_dir=dav_dir)

        good_auth = "Basic " + base64.b64encode(b"mmexsync:s3cr3t-pass").decode("ascii")
        bad_auth = "Basic " + base64.b64encode(b"mmexsync:wrong").decode("ascii")

        with TestClient(app) as c:
            st = c.get("/api/status").json()
            assert st["webdav_enabled"] is True
            assert st["webdav_path"] == "/webdav"

            # Unauthenticated challenge (401) must NOT trigger rate limit even if repeated
            for _ in range(3):
                r_chal = c.request("OPTIONS", "/webdav/")
                assert r_chal.status_code == 401
                assert "www-authenticate" in {k.lower(): v for k, v in r_chal.headers.items()}

            # Valid OPTIONS & PROPFIND
            assert c.request("OPTIONS", "/webdav/", headers={"Authorization": good_auth}).status_code in (200, 204)
            assert c.request(
                "PROPFIND",
                "/webdav/",
                headers={"Authorization": good_auth, "Depth": "1"},
            ).status_code == 207

            # Disallowed files and subdirectories are blocked (403)
            assert c.put("/webdav/evil.sh", content=b"#!/bin/sh", headers={"Authorization": good_auth}).status_code == 403
            assert c.request("MKCOL", "/webdav/subdir", headers={"Authorization": good_auth}).status_code == 403

            # Allowed FreeFileSync cycle: PUT .ffs_tmp -> MOVE to .mmb -> GET -> DELETE .ffs_lock
            assert c.put("/webdav/sync.ffs_lock", content=b"lock", headers={"Authorization": good_auth}).status_code in (200, 201, 204)
            assert c.put("/webdav/synced.mmb.ffs_tmp", content=b"SQLite format 3\x00demo", headers={"Authorization": good_auth}).status_code in (200, 201, 204)
            # Disallowed MOVE destination is blocked
            assert c.request(
                "MOVE",
                "/webdav/synced.mmb.ffs_tmp",
                headers={"Authorization": good_auth, "Destination": "http://testserver/webdav/evil.txt"},
            ).status_code == 403
            # Allowed MOVE destination succeeds
            assert c.request(
                "MOVE",
                "/webdav/synced.mmb.ffs_tmp",
                headers={"Authorization": good_auth, "Destination": "http://testserver/webdav/synced.mmb"},
            ).status_code in (201, 204)
            assert (dav_dir / "synced.mmb").read_bytes() == b"SQLite format 3\x00demo"
            assert c.get("/webdav/synced.mmb", headers={"Authorization": good_auth}).status_code == 200
            assert c.delete("/webdav/sync.ffs_lock", headers={"Authorization": good_auth}).status_code in (200, 204)

            # Allowed mmexini.db3 & sync.ffs_db
            assert c.put("/webdav/mmexini.db3", content=b"ini-bytes", headers={"Authorization": good_auth}).status_code in (200, 201, 204)
            assert c.put("/webdav/sync.ffs_db", content=b"ffs-db", headers={"Authorization": good_auth}).status_code in (200, 201, 204)

            # X-OC-Mtime header preserved on PUT (for rclone owncloud/nextcloud vendor)
            r_mtime = c.put(
                "/webdav/mtime_test.mmb",
                content=b"SQLite format 3\x00mtime",
                headers={"Authorization": good_auth, "X-OC-Mtime": "1700000000"},
            )
            assert r_mtime.status_code in (200, 201, 204)
            assert int((dav_dir / "mtime_test.mmb").stat().st_mtime) == 1700000000

            # Invalid X-OC-Mtime is ignored safely; PROPPATCH on disallowed file is blocked
            assert c.put(
                "/webdav/mtime_bad.mmb",
                content=b"SQLite format 3\x00bad",
                headers={"Authorization": good_auth, "X-OC-Mtime": "not-a-timestamp"},
            ).status_code in (200, 201, 204)
            assert c.request("PROPPATCH", "/webdav/evil.sh", content=b"", headers={"Authorization": good_auth}).status_code == 403

            # Brute-force protection: 2 wrong-password attempts trigger 429 Too Many Requests
            assert c.get("/webdav/synced.mmb", headers={"Authorization": bad_auth}).status_code == 401
            assert c.get("/webdav/synced.mmb", headers={"Authorization": bad_auth}).status_code == 401
            r_lock = c.get("/webdav/synced.mmb", headers={"Authorization": good_auth})
            assert r_lock.status_code == 429
            assert "retry-after" in {k.lower(): v for k, v in r_lock.headers.items()}
    finally:
        monkeypatch.delenv("WEBDAV_ENABLE", raising=False)
        mount_webdav_if_enabled(app)


def test_multiuser_admin_bootstrap_reset_and_role_isolation(tmp_path, monkeypatch):
    """Multi-user mode: first-run Admin setup, ADMIN_RESET_PASSWORD recovery, OIDC user CRUD, and Admin 403 on financial routes."""
    from fastapi.testclient import TestClient
    from app.auth_store import init_auth_db
    from app.main import app

    data_dir = tmp_path / "multi_data"
    data_dir.mkdir()
    monkeypatch.setenv("OIDC_ENABLED", "true")
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.delenv("ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("ADMIN_RESET_PASSWORD", raising=False)

    with TestClient(app) as c:
        idx_html = c.get("/").text
        assert 'id="setup-password-confirm"' in idx_html
        assert "Passwords do not match." in idx_html
        assert 'id="admin-new-pw-confirm"' in idx_html
        assert "New passwords do not match." in idx_html
        st0 = c.get("/api/auth/status").json()
        assert st0["oidc_mode"] is True
        assert st0["initialized"] is False
        assert st0["authenticated"] is False

        # First-run setup creates Admin and signs in
        r_setup = c.post("/api/auth/setup", json={"username": "rootadmin", "password": "AdminPass123"})
        assert r_setup.status_code == 200
        # Second setup attempt is blocked
        assert c.post("/api/auth/setup", json={"username": "other", "password": "OtherPass123"}).status_code == 400

        # Admin cannot access financial / database routes (strict 403)
        assert c.get("/api/databases").status_code == 403
        assert c.get("/api/reports").status_code == 403
        assert c.get("/api/bank-accounts").status_code == 403
        assert c.post("/api/login", json={"password": "demo1234"}).status_code == 403

        # Admin creates OIDC user alice, toggles, and deletes (keep files vs delete files)
        r_u1 = c.post("/api/admin/users", json={"username": "alice"})
        assert r_u1.status_code == 200
        alice_id = r_u1.json()["id"]
        alice_dir = data_dir / "users" / r_u1.json()["folder_slug"]
        assert alice_dir.is_dir()
        (alice_dir / "test.txt").write_text("keep", encoding="utf-8")

        assert c.post(f"/api/admin/users/{alice_id}/toggle", json={"enabled": False}).json()["enabled"] is False
        assert c.delete(f"/api/admin/users/{alice_id}?delete_files=false").status_code == 200
        assert alice_dir.is_dir()

        r_u2 = c.post("/api/admin/users", json={"username": "bob"})
        bob_id = r_u2.json()["id"]
        bob_dir = data_dir / "users" / r_u2.json()["folder_slug"]
        assert bob_dir.is_dir()
        assert c.delete(f"/api/admin/users/{bob_id}?delete_files=true").status_code == 200
        assert not bob_dir.exists()

        # ADMIN_RESET_PASSWORD resets Admin password and revokes existing Admin sessions
        monkeypatch.setenv("ADMIN_RESET_PASSWORD", "NewRecoveryPass99")
        init_auth_db()
        # Old cookie session is now revoked -> 401
        assert c.get("/api/admin/users").status_code == 401
        # Old password fails, new recovery password works
        assert c.post("/api/auth/login", json={"username": "rootadmin", "password": "AdminPass123"}).status_code == 401
        assert c.post("/api/auth/login", json={"username": "rootadmin", "password": "NewRecoveryPass99"}).status_code == 200
        assert c.get("/api/admin/users").status_code == 200


def test_oidc_pkce_jwks_callback_and_per_user_isolation(tmp_path, monkeypatch):
    """OIDC PKCE S256 + JWKS callback: rejects unknown users, isolates Alice & Bob folders/sessions, blocks /api/admin/*."""
    import json
    from urllib.parse import parse_qs, urlparse
    import httpx
    import jwt as pyjwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from fastapi.testclient import TestClient
    from app.auth_store import create_oidc_user, init_auth_db
    from app.main import app
    from app.oidc import OIDCConfig, OIDCService

    data_dir = tmp_path / "oidc_data"
    data_dir.mkdir()
    monkeypatch.setenv("OIDC_ENABLED", "true")
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "AdminPass123")
    monkeypatch.setenv("OIDC_ISSUER_URL", "https://idp.test")
    monkeypatch.setenv("OIDC_CLIENT_ID", "mmex-client")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "mmex-secret")
    init_auth_db()

    create_oidc_user("alice")
    create_oidc_user("bob")

    # Generate RSA keypair for mock IdP JWKS + id_token signing
    priv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_jwk = json.loads(pyjwt.algorithms.RSAAlgorithm.to_jwk(priv_key.public_key()))
    pub_jwk["kid"] = "test-kid-1"
    pub_jwk["use"] = "sig"
    pub_jwk["alg"] = "RS256"

    next_sub_user = {"username": "eve"}
    captured_nonce = {"nonce": ""}

    def mock_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": "https://idp.test",
                "authorization_endpoint": "https://idp.test/authorize",
                "token_endpoint": "https://idp.test/token",
                "jwks_uri": "https://idp.test/jwks",
            })
        if request.url.path == "/jwks":
            return httpx.Response(200, json={"keys": [pub_jwk]})
        if request.url.path == "/token":
            import time as _t
            now = int(_t.time())
            id_tok = pyjwt.encode(
                {
                    "iss": "https://idp.test",
                    "aud": "mmex-client",
                    "sub": f"sub-{next_sub_user['username']}",
                    "preferred_username": next_sub_user["username"],
                    "nonce": captured_nonce["nonce"],
                    "iat": now,
                    "exp": now + 300,
                },
                priv_key,
                algorithm="RS256",
                headers={"kid": "test-kid-1"},
            )
            return httpx.Response(200, json={"id_token": id_tok, "access_token": "tok"})
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(mock_handler))
    app.state.oidc_service = OIDCService(OIDCConfig.from_env(), http_client=mock_http)

    # Create distinct MMBs for Alice and Bob
    alice_mmb_src = tmp_path / "alice_src.mmb"
    bob_mmb_src = tmp_path / "bob_src.mmb"
    create_sample_db(str(alice_mmb_src), "alicepw", compat=4, force=True)
    create_sample_db(str(bob_mmb_src), "bobpw", compat=4, force=True)

    try:
        # 1. Unknown OIDC user 'eve' must be rejected (no auto-provisioning)
        with TestClient(app) as c_eve:
            r_login = c_eve.get("/api/auth/oidc/login", follow_redirects=False)
            assert r_login.status_code == 302
            qs = parse_qs(urlparse(r_login.headers["location"]).query)
            captured_nonce["nonce"] = qs["nonce"][0]
            r_cb = c_eve.get(f"/api/auth/oidc/callback?code=c1&state={qs['state'][0]}", follow_redirects=False)
            assert r_cb.status_code == 302
            assert "not+authorized" in r_cb.headers["location"]
            assert c_eve.get("/api/auth/status").json()["authenticated"] is False

        # 2. Pre-created Alice signs in, uploads alice.mmb, unlocks it, and cannot hit /api/admin/*
        with TestClient(app) as c_alice, TestClient(app) as c_bob:
            next_sub_user["username"] = "alice"
            r_login = c_alice.get("/api/auth/oidc/login", follow_redirects=False)
            qs = parse_qs(urlparse(r_login.headers["location"]).query)
            captured_nonce["nonce"] = qs["nonce"][0]
            assert c_alice.get(f"/api/auth/oidc/callback?code=c2&state={qs['state'][0]}", follow_redirects=False).status_code == 302
            assert c_alice.get("/api/admin/users").status_code == 403

            with open(alice_mmb_src, "rb") as f:
                assert c_alice.post("/api/upload", files={"file": ("alice.mmb", f, "application/octet-stream")}).status_code == 200
            assert c_alice.post("/api/login", json={"password": "alicepw"}).status_code == 200

            # Bob signs in separately and uploads bob.mmb
            next_sub_user["username"] = "bob"
            r_login_b = c_bob.get("/api/auth/oidc/login", follow_redirects=False)
            qsb = parse_qs(urlparse(r_login_b.headers["location"]).query)
            captured_nonce["nonce"] = qsb["nonce"][0]
            assert c_bob.get(f"/api/auth/oidc/callback?code=c3&state={qsb['state'][0]}", follow_redirects=False).status_code == 302
            with open(bob_mmb_src, "rb") as f:
                assert c_bob.post("/api/upload", files={"file": ("bob.mmb", f, "application/octet-stream")}).status_code == 200

            # Strict isolation: Alice only sees alice.mmb, Bob only sees bob.mmb
            assert [d["name"] for d in c_alice.get("/api/databases").json()["databases"]] == ["alice.mmb"]
            assert [d["name"] for d in c_bob.get("/api/databases").json()["databases"]] == ["bob.mmb"]
            assert c_alice.post("/api/databases/select", json={"filename": "bob.mmb"}).status_code == 404
            assert c_alice.delete("/api/databases/bob.mmb").status_code == 404
            assert c_alice.get("/api/accounts").status_code == 200
    finally:
        if hasattr(app.state, "oidc_service"):
            delattr(app.state, "oidc_service")


def test_multiuser_chrooted_webdav_and_app_passwords(tmp_path, monkeypatch):
    """Per-user chrooted WebDAV: OIDC users authenticate via App Passwords, see only their folder, and Admin is rejected."""
    import base64
    from fastapi.testclient import TestClient
    from app.auth_store import create_oidc_user, init_auth_db
    from app.main import app, mount_webdav_if_enabled

    data_dir = tmp_path / "wd_multi"
    data_dir.mkdir()
    monkeypatch.setenv("OIDC_ENABLED", "true")
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "AdminPass123")
    monkeypatch.setenv("WEBDAV_ENABLE", "true")
    init_auth_db()

    alice = create_oidc_user("alice")
    bob = create_oidc_user("bob")
    (data_dir / "users" / bob.folder_slug / "bob_secret.mmb").write_bytes(b"bob-only")

    mount_webdav_if_enabled(app)
    try:
        with TestClient(app) as c:
            # Admin generates WebDAV App Password for Alice
            assert c.post("/api/auth/login", json={"username": "admin", "password": "AdminPass123"}).status_code == 200
            wd_cred = c.post(f"/api/admin/users/{alice.id}/webdav-password").json()
            alice_pw = wd_cred["password"]

            alice_auth = "Basic " + base64.b64encode(f"alice:{alice_pw}".encode()).decode("ascii")
            admin_auth = "Basic " + base64.b64encode(b"admin:AdminPass123").decode("ascii")

            # Admin cannot use WebDAV
            assert c.request("OPTIONS", "/webdav/", headers={"Authorization": admin_auth}).status_code == 401

            # Alice uploads & moves inside her chrooted /webdav/ -> lands in /data/users/alice/
            assert c.put(
                "/webdav/alice_fin.mmb.ffs_tmp",
                content=b"SQLite format 3\x00alice",
                headers={"Authorization": alice_auth, "X-OC-Mtime": "1700000123"},
            ).status_code in (200, 201, 204)
            assert c.request(
                "MOVE",
                "/webdav/alice_fin.mmb.ffs_tmp",
                headers={"Authorization": alice_auth, "Destination": "http://testserver/webdav/alice_fin.mmb"},
            ).status_code in (201, 204)
            assert (data_dir / "users" / alice.folder_slug / "alice_fin.mmb").is_file()

            # Alice PROPFIND shows alice_fin.mmb and NEVER bob_secret.mmb
            pf = c.request("PROPFIND", "/webdav/", headers={"Authorization": alice_auth, "Depth": "1"})
            assert pf.status_code == 207
            assert "alice_fin.mmb" in pf.text
            assert "bob_secret.mmb" not in pf.text
            assert c.get("/webdav/bob_secret.mmb", headers={"Authorization": alice_auth}).status_code == 404

            # Revoking Alice's App Password immediately blocks WebDAV
            assert c.delete(f"/api/admin/users/{alice.id}/webdav-password").status_code == 200
            assert c.get("/webdav/alice_fin.mmb", headers={"Authorization": alice_auth}).status_code == 401
    finally:
        monkeypatch.delenv("WEBDAV_ENABLE", raising=False)
        monkeypatch.delenv("OIDC_ENABLED", raising=False)
        mount_webdav_if_enabled(app)


def test_oidc_user_sees_unlock_screen_in_browser(tmp_path, monkeypatch):
    """Playwright browser test: signed-in OIDC user with synced .emb sees visible #login-view and can unlock."""
    import os
    import os
    import shutil
    import socket
    import subprocess
    import sys
    import sys
    import time
    import urllib.request
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright
    from app.auth_store import create_auth_session, create_oidc_user, get_user_storage_dir, init_auth_db

    # Static check that refreshLoginStatus restores #login-view
    idx_html = (Path(__file__).resolve().parent.parent / "app" / "templates" / "index.html").read_text(encoding="utf-8")
    assert "document.getElementById('login-view').style.display = 'block';" in idx_html

    data_dir = tmp_path / "pw_oidc_data"
    data_dir.mkdir()
    monkeypatch.setenv("OIDC_ENABLED", "true")
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "AdminPass123")
    init_auth_db()

    user = create_oidc_user("demo_oidc")
    user_dir = get_user_storage_dir(user.folder_slug)
    create_sample_db(str(user_dir / "MyFinances.emb"), "embsecret", compat=4, force=True)
    tok = create_auth_session(user.id, ttl_hours=1)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])

    root_dir = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    env["OIDC_ENABLED"] = "true"
    env["DATA_DIR"] = str(data_dir)
    env["ADMIN_USERNAME"] = "admin"
    env["ADMIN_PASSWORD"] = "AdminPass123"
    env["WEBDAV_ENABLE"] = "false"

    uvicorn_bin = root_dir / ".venv" / "bin" / "uvicorn"
    cmd = [
        str(uvicorn_bin if uvicorn_bin.is_file() else sys.executable),
        *([] if uvicorn_bin.is_file() else ["-m", "uvicorn"]),
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--log-level",
        "warning",
    ]
    proc = subprocess.Popen(cmd, cwd=str(root_dir), env=env)
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{base_url}/api/auth/status", timeout=2) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.2)

        exec_path = next((shutil.which(b) for b in ("google-chrome", "chromium", "chromium-browser") if shutil.which(b)), None)
        with sync_playwright() as pw:
            launch_kwargs = {"headless": True}
            if exec_path:
                launch_kwargs["executable_path"] = exec_path
            browser = pw.chromium.launch(**launch_kwargs)
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            ctx.add_cookies([{"name": "mmex_auth_session", "value": tok, "url": base_url}])
            page = ctx.new_page()
            page.goto(base_url, wait_until="networkidle")

            # Unlock screen must be visible with the user's .emb filename
            page.wait_for_selector("#login-view", state="visible", timeout=10000)
            assert "MyFinances.emb" in page.inner_text("#db-status-pill")
            page.wait_for_selector("#signout-btn", state="visible")

            # Unlocking opens the main app view
            page.fill("#db-password", "embsecret")
            page.click("#unlock-form button[type='submit']")
            page.wait_for_selector("#app-view", state="visible", timeout=10000)
            page.wait_for_selector("#sidebar", state="visible", timeout=10000)
            ctx.close()
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_remaining_account_types_api(tmp_path, monkeypatch):
    """Verify Loan, Stock Portfolios, Share Accounts, and Assets APIs & edge cases."""
    from script.create_sample_db import create_sample_db
    import sqlcipher3.dbapi2 as sqlcipher

    db_file = tmp_path / "all_types.mmb"
    create_sample_db(str(db_file), "demo1234", force=True)
    monkeypatch.setenv("MMB_PATH", str(db_file))
    monkeypatch.setenv("OIDC_ENABLED", "false")
    SESSIONS.clear()

    client = TestClient(app)
    assert client.post("/api/login", json={"password": "demo1234"}).status_code == 200

    # 1. All 8 built-in sections + icons + Cash Ledger child
    ba = client.get("/api/bank-accounts")
    assert ba.status_code == 200
    sections = ba.json()["sections"]
    names = [s["name"] for s in sections]
    assert names == [
        "Bank Accounts",
        "Credit Card Accounts",
        "Cash Accounts",
        "Loan Accounts",
        "Term Accounts",
        "Stock Portfolios",
        "Assets",
    ]
    by_id = {s["id"]: s for s in sections}
    assert by_id["loan-all"]["icon"] == "/static/icons/LOAN_ACC_NORMAL.svg"
    assert by_id["investment-all"]["icon"] == "/static/icons/STOCKS_NORMAL.svg"
    assert by_id["assets-all"]["icon"] == "/static/icons/ASSET_NORMAL.svg"
    inv_acct = by_id["investment-all"]["accounts"][0]
    assert inv_acct["name"] == "Global Equity Portfolio"
    assert any(ch["name"] == "Cash Ledger" and ch["panel"] == "journal" for ch in inv_acct["children"])
    assert any(ch["name"] == "Employee Share Plan" and ch["panel"] == "journal" for ch in inv_acct["children"])

    # 2. Loan & Shares reuse JournalPanel endpoints
    loan_tx = client.get("/api/accounts/loan-all/transactions")
    assert loan_tx.status_code == 200
    assert any("mortgage" in r["notes"].lower() for r in loan_tx.json()["rows"])

    shares_tx = client.get("/api/accounts/shares-all/transactions")
    assert shares_tx.status_code == 200
    assert any("employee share" in r["notes"].lower() for r in shares_tx.json()["rows"])

    # 3. Stock Portfolios (/api/stocks & /api/stocks/{id})
    st_all = client.get("/api/stocks?account_id=10&show_non_zero=false")
    assert st_all.status_code == 200
    st_data = st_all.json()
    assert st_data["title"] == "Global Equity Portfolio"
    assert len(st_data["rows"]) == 4
    aapl = next(r for r in st_data["rows"] if r["symbol"] == "AAPL")
    acme = next(r for r in st_data["rows"] if r["symbol"] == "ACME")
    assert aapl["icon_url"] == "/static/icons/PROFIT.svg"
    assert acme["icon_url"] == "/static/icons/LOSS.svg"
    assert acme["is_loss"] is True
    assert st_data["header"]["has_cash"] is True

    st_nz = client.get("/api/stocks?account_id=10&show_non_zero=true&search=Apple")
    assert st_nz.status_code == 200
    assert [r["symbol"] for r in st_nz.json()["rows"]] == ["AAPL"]

    st_det = client.get(f"/api/stocks/{aapl['id']}")
    assert st_det.status_code == 200
    det_json = st_det.json()
    assert det_json["symbol"] == "AAPL"
    assert len(det_json["trades"]) == 2
    assert {t["trade_type"] for t in det_json["trades"]} == {"Buy", "Sell"}
    assert client.get("/api/stocks/99999").status_code == 404

    # 4. Assets (/api/assets & /api/assets/{id})
    as_all = client.get("/api/assets")
    assert as_all.status_code == 200
    as_data = as_all.json()
    assert len(as_data["rows"]) == 3
    assert set(as_data["asset_types"]) >= {"All", "Property", "Automobile", "Jewellery"}

    as_auto = client.get("/api/assets?asset_type=Automobile&search=Sedan")
    assert as_auto.status_code == 200
    assert len(as_auto.json()["rows"]) == 1
    assert as_auto.json()["rows"][0]["name"] == "Family Sedan"

    prop = next(r for r in as_data["rows"] if r["name"] == "Primary Residence")
    as_det = client.get(f"/api/assets/{prop['id']}")
    assert as_det.status_code == 200
    assert len(as_det.json()["transactions"]) == 1
    assert client.get("/api/assets/99999").status_code == 404

    # 5. HIDE_SHARE_ACCOUNTS=false reveals top-level Share Accounts; empty ASSETS_V1 hides Assets
    conn = sqlcipher.connect(str(db_file))
    conn.execute("PRAGMA key = 'demo1234';")
    conn.execute("INSERT OR REPLACE INTO SETTING_V1 (SETTINGID, SETTINGNAME, SETTINGVALUE) VALUES (999, 'HIDE_SHARE_ACCOUNTS', 'FALSE')")
    conn.execute("DELETE FROM ASSETS_V1")
    conn.execute("DELETE FROM ACCOUNTLIST_V1 WHERE ACCOUNTTYPE = 'Asset'")
    conn.commit()
    conn.close()

    ba2 = client.get("/api/bank-accounts").json()
    sec_ids2 = [s["id"] for s in ba2["sections"]]
    assert "shares-all" in sec_ids2
    assert "assets-all" not in sec_ids2


def test_remaining_account_types_ui_playwright(tmp_path):
    """End-to-end Playwright check for Loan, Stock Portfolios, Cash Ledger, Shares, and Assets."""
    import os
    import os
    import shutil
    import socket
    import subprocess
    import sys
    import sys
    import time
    import urllib.request
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright
    from script.create_sample_db import create_sample_db

    db_file = tmp_path / "ui_types.mmb"
    create_sample_db(str(db_file), "demo1234", force=True)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])

    root_dir = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    env["MMB_PATH"] = str(db_file)
    env["OIDC_ENABLED"] = "false"

    uvicorn_bin = root_dir / ".venv" / "bin" / "uvicorn"
    cmd = [
        str(uvicorn_bin if uvicorn_bin.is_file() else sys.executable),
        *([] if uvicorn_bin.is_file() else ["-m", "uvicorn"]),
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--log-level",
        "warning",
    ]
    proc = subprocess.Popen(cmd, cwd=str(root_dir), env=env)
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{base_url}/api/status", timeout=2) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.2)

        exec_path = next((shutil.which(b) for b in ("google-chrome", "chromium", "chromium-browser") if shutil.which(b)), None)
        with sync_playwright() as pw:
            launch_kwargs = {"headless": True}
            if exec_path:
                launch_kwargs["executable_path"] = exec_path
            browser = pw.chromium.launch(**launch_kwargs)
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(base_url, wait_until="networkidle")
            page.fill("#db-password", "demo1234")
            page.click("#unlock-form button[type='submit']")
            page.wait_for_selector("#app-view", state="visible", timeout=10000)

            # Open Stock Portfolios section -> StockPanel
            page.locator("#sidebar .summary-link", has_text="Stock Portfolios").click()
            page.wait_for_selector("#stock-view", state="visible", timeout=10000)
            page.wait_for_selector("#stock-tbody tr", timeout=10000)
            assert "Apple Inc." in page.inner_text("#stock-tbody")
            page.select_option("#stock-filter-mode", "nonzero")
            page.wait_for_timeout(300)
            assert "Legacy Corp" not in page.inner_text("#stock-tbody")
            page.locator("#stock-tbody tr", has_text="Apple Inc.").click()
            page.click("#stock-view-btn")
            page.wait_for_selector("#trx-view-modal.open", timeout=5000)
            assert "Trade History" in page.inner_text("#trx-modal-body")
            page.click("#trx-view-modal button:has-text('Cancel')")

            # Expand Stock Portfolios -> Global Equity Portfolio -> Cash Ledger
            page.locator("#sidebar summary", has_text="Stock Portfolios").click(position={"x": 10, "y": 12})
            page.locator("#sidebar summary", has_text="Global Equity Portfolio").click(position={"x": 10, "y": 12})
            page.locator("#sidebar .nav-item", has_text="Cash Ledger").click()
            page.wait_for_selector("#account-view", state="visible", timeout=10000)

            # Open Assets section -> AssetPanel
            page.locator("#sidebar .summary-link", has_text="Assets").click()
            page.wait_for_selector("#asset-view", state="visible", timeout=10000)
            page.wait_for_selector("#asset-tbody tr", timeout=10000)
            assert "Primary Residence" in page.inner_text("#asset-tbody")
            page.locator("#asset-tbody tr", has_text="Primary Residence").click()
            page.click("#asset-view-btn")
            page.wait_for_selector("#trx-view-modal.open", timeout=5000)
            assert "Asset Transactions" in page.inner_text("#trx-modal-body")
            page.click("#trx-view-modal button:has-text('Cancel')")

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_mmex_desktop_docker_helper_scripts(tmp_path):
    """Verify isolated Docker + Xvfb MMEX Desktop helper files and CLI help/error paths."""
    import subprocess

    root_dir = Path(__file__).resolve().parent.parent
    dockerfile = root_dir / "docker" / "Dockerfile.mmex-desktop"
    entrypoint = root_dir / "docker" / "mmex_desktop_entrypoint.sh"
    manager = root_dir / "script" / "mmex_desktop.sh"

    assert dockerfile.is_file()
    assert entrypoint.is_file()
    assert manager.is_file()
    df_text = dockerfile.read_text(encoding="utf-8")
    assert "ubuntu:24.04" in df_text
    assert "xvfb" in df_text
    assert "novnc" in df_text

    help_res = subprocess.run([str(manager), "help"], capture_output=True, text=True, check=False)
    assert help_res.returncode == 0
    assert "build" in help_res.stdout and "capture" in help_res.stdout and "compare" in help_res.stdout and "vnc" in help_res.stdout

    bad_res = subprocess.run([str(manager), "unknown-cmd"], capture_output=True, text=True, check=False)
    assert bad_res.returncode != 0

    from script.capture_compare import write_comparison_html
    idx_file = write_comparison_html(tmp_path, [("Scheduled Transactions", "01-scheduled-transactions.png")])
    assert idx_file.is_file()
    assert "Scheduled Transactions" in idx_file.read_text(encoding="utf-8")


def test_desktop_audit_p0_fixes_and_modal_enhancements(auth_client):
    """Verify P0-1..P0-5 audit fixes and Stock/Asset/Share modal enhancements against sample DB."""
    # P0-1: Scheduled Transactions Date Paid (TRANSDATE) vs Date Due (NEXTOCCURRENCEDATE) + default sort
    sched = auth_client.get("/api/scheduled-transactions").json()
    first_row = sched["rows"][0]
    assert first_row["payee"] == "City Power & Light"
    assert "*2 days delay" in first_row["remaining"]
    sched_det = auth_client.get(f"/api/scheduled-transactions/{first_row['id']}").json()
    assert sched_det["date"] == first_row["payment_date"]
    assert sched_det["schedule"]["due_date"] == first_row["due_date"]
    assert sched_det["date"] != sched_det["schedule"]["due_date"]

    # P0-2: Account group balances include INITIALBAL, Loan transfer perspective, Bank intra-group transfer amounts
    cash_grp = auth_client.get("/api/accounts/cash-all/transactions").json()
    assert cash_grp["summary"]["balance"] == "$597.50"

    loan_grp = auth_client.get("/api/accounts/loan-all/transactions").json()
    assert loan_grp["summary"]["balance"] == "$-183,750.00"
    assert loan_grp["rows"][0]["account"] == "Home Mortgage"
    assert loan_grp["rows"][0]["payee"] == "< Main Checking"

    bank_grp = auth_client.get("/api/accounts/bank-all/transactions").json()
    assert bank_grp["account"]["show_summary"] is False
    col_keys = [c["key"] for c in bank_grp["columns"]]
    assert "sn" in col_keys and "id" in col_keys and "tags" in col_keys
    xfer_rows = [r for r in bank_grp["rows"] if r.get("number") == "XFER"]
    assert len(xfer_rows) >= 1
    assert xfer_rows[0]["withdrawal"] == "$500.00"
    assert xfer_rows[0]["deposit"] == "$500.00"
    void_rows = [r for r in bank_grp["rows"] if r.get("status") == "V"]
    assert len(void_rows) >= 1
    assert void_rows[0]["style"]["bold"] is True
    assert void_rows[0]["deposit"].startswith("* ")

    # P0-3: Credit Card usage progress bar CSS & unclamped >100% label
    cc_rows = auth_client.get("/api/bank-accounts").json()["sections"]
    cc_sec = next(s for s in cc_rows if s["account_type"] == "Credit Card")
    everyday_id = next(a["id"] for a in cc_sec["accounts"] if "Everyday" in a["name"])
    everyday_data = auth_client.get(f"/api/accounts/{everyday_id}/transactions").json()
    assert everyday_data["account"]["show_summary"] is True
    assert everyday_data["summary"]["credit_usage_pct"] > 100.0
    idx_html = auth_client.get("/").text
    assert ".acct-credit-fill { display: block;" in idx_html
    assert "const labelPct = Math.max(0, rawPct);" in idx_html
    assert "1970-01-01" in idx_html
    idx_html = auth_client.get("/").text
    assert ".acct-credit-fill { display: block;" in idx_html
    assert "const labelPct = Math.max(0, rawPct);" in idx_html

    # P0-4: Categories & Income vs. Expenses include Investment account transactions (BUY-AAPL / DIV-01)
    goes_html = auth_client.get("/api/reports/native/categories-goes?chart=hide").text
    assert "Transfer" in goes_html
    comes_html = auth_client.get("/api/reports/native/categories-comes?chart=hide").text
    assert "740.00" in comes_html  # $500 ESP + $240 DIV-01

    # P0-5: Summary of Accounts Yearly has no 2025 $250k Asset spike and includes Closed Old Checking ($999)
    sa_yearly = auth_client.get("/api/reports/native/summary-accounts-yearly?chart=hide").text
    assert "292,068" not in sa_yearly
    assert "-134,321.00" in sa_yearly

    # Modal enhancements: Stock History, Asset Compounding Period, Share Transaction stock_link
    stocks = auth_client.get("/api/stocks").json()["rows"]
    aapl_id = next(r["id"] for r in stocks if r["symbol"] == "AAPL")
    aapl_det = auth_client.get(f"/api/stocks/{aapl_id}").json()
    assert len(aapl_det["history"]) >= 1

    assets = auth_client.get("/api/assets").json()["rows"]
    asset_det = auth_client.get(f"/api/assets/{assets[0]['id']}").json()
    assert asset_det["compounding_period"] == "Day"
    assert asset_det["value_change_rate"] == "4.500"

    inv_sec = next(s for s in cc_rows if s["account_type"] == "Investment")
    inv_id = inv_sec["accounts"][0]["id"]
    cash_ledger = auth_client.get(f"/api/accounts/{inv_id}/transactions").json()["rows"]
    buy_row = next(r for r in cash_ledger if r.get("number") == "BUY-AAPL")
    buy_det = auth_client.get(f"/api/transactions/{buy_row['id']}").json()
    assert buy_det["stock_link"] is not None
    assert buy_det["stock_link"]["symbol"] == "AAPL"
    assert buy_det["stock_link"]["share_lot"] == "LOT-A1"

    # Phase 6B: Stocks Summary 10-column grouped report + Cash Flow defaults (6/120/24)
    stocks_sum = auth_client.get("/api/reports/native/stocks-summary").text
    assert "Global Equity Portfolio" in stocks_sum
    for col_h in ("Purchase Date", "Quantity", "Total Cost", "Realized Gain/Loss", "Unrealized Gain/Loss", "Current Value"):
        assert col_h in stocks_sum
    assert "Total:" in stocks_sum and "Grand Total:" in stocks_sum

    reports_tree = auth_client.get("/api/reports").json()["native_tree"]
    cf_node = next(n for n in reports_tree if n["id"] == "cash-flow")
    cf_by_id = {ch["id"]: ch["saved_defaults"].get("forward_months") for ch in cf_node["children"]}
    assert cf_by_id["cash-flow-daily"] == 6
    assert cf_by_id["cash-flow-monthly"] == 120
    assert cf_by_id["cash-flow-transactions"] == 24

    # Phase 6C: Sample DB custom reports free of Malformed tag & UTF-8 mojibake
    custom_list = auth_client.get("/api/reports").json()["custom"]
    mi_id = next(r["REPORTID"] for r in custom_list if r["REPORTNAME"] == "Monthly Income vs. Expenses")
    qs_id = next(r["REPORTID"] for r in custom_list if r["REPORTNAME"] == "Quick Account Snapshot")
    assert "Monthly Income vs. Expenses" in auth_client.get(f"/api/reports/custom/{mi_id}").text
    assert "<meta charset=\"utf-8\">" in auth_client.get(f"/api/reports/custom/{qs_id}").text

    # Phase 7: Stocks/Assets plain numbers & per-type icons, Categories netting, Summary of Accounts legend & range
    stocks_grp = auth_client.get("/api/stocks").json()
    assert stocks_grp["header"]["has_cash"] is False
    assert not stocks_grp["rows"][0]["value"].startswith("$")
    assert not aapl_det["purchase_price"].startswith("$")
    assert aapl_det["current_value"].startswith("$")

    assets_data = auth_client.get("/api/assets").json()["rows"]
    icons_by_type = {r["type"]: r["icon_url"] for r in assets_data}
    assert icons_by_type["Property"] == "/static/icons/PROPERTY.svg"
    assert icons_by_type["Automobile"] == "/static/icons/CAR.svg"
    assert icons_by_type["Jewellery"] == "/static/icons/JEWELLERY.svg"
    assert not asset_det["initial_value"].startswith("$")

    goes_net = auth_client.get("/api/reports/native/categories-goes?chart=hide").text
    assert "-2,115.00" in goes_net
    comes_net = auth_client.get("/api/reports/native/categories-comes?chart=hide").text
    assert "Transfer" not in comes_net

    sa_yearly_lbls = auth_client.get("/api/reports/native/summary-accounts-yearly?chart=show").text
    assert "Bank Accounts" in sa_yearly_lbls and "Loan Accounts" in sa_yearly_lbls and "Assets" in sa_yearly_lbls
    sa_monthly = auth_client.get("/api/reports/native/summary-accounts-monthly?chart=hide").text
    assert "2025 January" in sa_monthly
    assert "$2,775.00" in stocks_sum and "$4,555.00" in stocks_sum
    assert stocks_sum.index("Apple Inc.") < stocks_sum.index("Acme Industrials") < stocks_sum.index("Legacy Corp")
    assert "2999-12-31" in auth_client.get("/").text


def test_dashboard_endpoint_and_settings(auth_client, sample_mmb):
    """Verify MMEX-aligned Dashboard rendering, navigator settings, and DB-driven options."""
    # 1. Unauthenticated /api/dashboard must fail closed
    unauth = TestClient(app)
    assert unauth.get("/api/dashboard").status_code == 401

    # 2. /api/bank-accounts includes Dashboard navigator metadata
    bank_payload = auth_client.get("/api/bank-accounts").json()
    dash_meta = bank_payload["dashboard"]
    assert dash_meta["id"] == "dashboard"
    assert dash_meta["name"] == "Dashboard"
    assert dash_meta["icon"] == "/static/icons/NAV_HOME.svg"
    assert dash_meta["active"] is True

    # 3. Default Dashboard HTML contains all core widgets & MMEX layout
    dash_resp = auth_client.get("/api/dashboard")
    assert dash_resp.status_code == 200
    dash_html = dash_resp.text
    assert "Total Net Worth" in dash_html
    assert "Reconciled:" in dash_html
    assert "Stock:" in dash_html
    assert "Balance:" in dash_html
    assert "Bank Accounts" in dash_html
    assert "acct:" in dash_html
    assert "stock:" in dash_html
    assert "Income vs. Expenses: Current Month" in dash_html
    assert "ApexCharts" in dash_html
    assert "Transaction Statistics" in dash_html
    assert "Total Transactions:" in dash_html
    # Only 1 currency used by open accounts in sample_mmb -> hidden per htmlWidgetCurrency
    assert "Currency Exchange Rates" not in dash_html

    # 4. Frontend wires Dashboard landing page & postMessage link routing + header brand links
    idx_html = auth_client.get("/").text
    assert "selectDashboardView" in idx_html
    assert "mmex-dashboard-nav" in idx_html
    assert "NAV_HOME.svg" in idx_html
    assert "Supports MMEX v1.9.5" in idx_html
    assert "https://moneymanagerex.org/" in idx_html
    assert "https://github.com/diepeterpan/mmex-web-viewer" in idx_html
    assert "`Reports${relLabel}`" not in idx_html

    # 5. DB-driven Dashboard customization (range=16 Last N Days, show_reconciled=0, toggles, NAVIGATOR_SETTINGS)
    from sqlcipher3 import dbapi2 as sqlcipher

    c = sqlcipher.connect(str(sample_mmb))
    c.execute("PRAGMA key = 'demo1234';")
    c.execute(
        "INSERT OR REPLACE INTO INFOTABLE_V1 (INFONAME, INFOVALUE) VALUES ('HOMEPAGE_INCEXP_RANGE', '16')"
    )
    c.execute(
        "INSERT OR REPLACE INTO INFOTABLE_V1 (INFONAME, INFOVALUE) VALUES ('HOMEPAGE_INCEXP_DAYS', '7')"
    )
    c.execute(
        "INSERT OR REPLACE INTO INFOTABLE_V1 (INFONAME, INFOVALUE) VALUES ('HOME_PAGE_STATUS', '{\"ACCOUNTS_INFO\": false}')"
    )
    c.execute(
        "INSERT OR REPLACE INTO SETTING_V1 (SETTINGNAME, SETTINGVALUE) VALUES ('SHOW_RECONCILED_IN_HOME_PAGE', '0')"
    )
    c.execute(
        "INSERT OR REPLACE INTO SETTING_V1 (SETTINGNAME, SETTINGVALUE) VALUES ('IGNORE_FUTURE_TRANSACTIONS_HOMEPAGE', '0')"
    )
    c.execute(
        "INSERT OR REPLACE INTO INFOTABLE_V1 (INFONAME, INFOVALUE) VALUES ('NAVIGATOR_SETTINGS', '{\"data\":[{\"id\":8,\"name\":\"Home Overview\",\"seq_no\":0,\"active\":false}]}')"
    )
    c.commit()
    c.close()

    # Check updated /api/bank-accounts navigator override
    bank_ov = auth_client.get("/api/bank-accounts").json()["dashboard"]
    assert bank_ov["name"] == "Home Overview"
    assert bank_ov["active"] is False

    # Check updated /api/dashboard settings
    dash_ov = auth_client.get("/api/dashboard").text
    assert "Income vs. Expenses: Last 7 Days" in dash_ov
    assert "Accounts: <span class='money'>" in dash_ov
    assert "<th class='text-right'>Reconciled</th>" not in dash_ov
    assert '{"ACCOUNTS_INFO": false}' in dash_ov

    # 6. Upcoming Transactions: TRANSDATE -> pay_days (class='danger' + delay), NEXTOCCURRENCEDATE -> due_days (overdue)
    from datetime import date, timedelta
    past_3 = (date.today() - timedelta(days=3)).isoformat()
    past_1 = (date.today() - timedelta(days=1)).isoformat()
    future_5 = (date.today() + timedelta(days=5)).isoformat()
    c2 = sqlcipher.connect(str(sample_mmb))
    c2.execute("PRAGMA key = 'demo1234';")
    c2.execute(
        "UPDATE BILLSDEPOSITS_V1 SET TRANSDATE = ?, NEXTOCCURRENCEDATE = ? WHERE BDID = (SELECT MIN(BDID) FROM BILLSDEPOSITS_V1)",
        (past_3, past_1),
    )
    c2.execute(
        "UPDATE BILLSDEPOSITS_V1 SET TRANSDATE = ?, NEXTOCCURRENCEDATE = ? WHERE BDID = (SELECT MAX(BDID) FROM BILLSDEPOSITS_V1)",
        (past_1, future_5),
    )
    c2.commit()
    c2.close()
    dash_sched = auth_client.get("/api/dashboard").text
    assert "<tr class='danger'>" in dash_sched
    assert "*1 day overdue" in dash_sched
    assert "*1 day delay" in dash_sched

    # 7. Exact mmDateRange.cpp alignment: Top Withdrawals ("1 Month Ago to Date") excludes old txns,
    # REPORTING_FIRSTDAY shifts Current Month, and IGNORE_FUTURE_TRANSACTIONS clamps end_date to today.
    from app.dashboard import _mmex_last_30_days_bounds, _resolve_incexp_range

    title_30, b_30, e_30 = _mmex_last_30_days_bounds(date(2026, 12, 29))
    assert title_30 == "1 Month Ago to Date"
    assert b_30 == "2026-11-30" and e_30 == "2026-12-29"

    # REPORTING_FIRSTDAY = 12 on 2026-12-29 -> 2026-12-12 .. 2027-01-11 (or .. 2026-12-29 if ignore_future)
    t_cm, b_cm, e_cm = _resolve_incexp_range(
        {"homepage_incexp_range": 0, "reporting_first_day": 12, "ignore_future_transactions": False},
        date(2026, 12, 29),
    )
    assert t_cm == "Current Month" and b_cm == "2026-12-12" and e_cm == "2027-01-11"

    t_cm2, b_cm2, e_cm2 = _resolve_incexp_range(
        {"homepage_incexp_range": 0, "reporting_first_day": 12, "ignore_future_transactions": True},
        date(2026, 12, 29),
    )
    assert t_cm2 == "Current Month" and b_cm2 == "2026-12-12" and e_cm2 == "2026-12-29"

    # Financial year starting Mar 1 on 2026-12-29 -> 2026-03-01 .. 2027-02-28
    t_fy, b_fy, e_fy = _resolve_incexp_range(
        {"homepage_incexp_range": 11, "financial_year": {"month": 3, "day": 1}, "ignore_future_transactions": False},
        date(2026, 12, 29),
    )
    assert t_fy == "Current Financial Year" and b_fy == "2026-03-01" and e_fy == "2027-02-28"

    # Verify Top Withdrawals excludes transactions older than 1 month (regression for '-30 D .. T' All-Time bug)
    c3 = sqlcipher.connect(str(sample_mmb))
    c3.execute("PRAGMA key = 'demo1234';")
    c3.execute(
        "INSERT INTO CATEGORY_V1 (CATEGID, CATEGNAME, ACTIVE, PARENTID) VALUES (9999, 'AncientHugeCat', 1, -1)"
    )
    c3.execute(
        "INSERT INTO CHECKINGACCOUNT_V1 (ACCOUNTID, TOACCOUNTID, PAYEEID, TRANSCODE, TRANSAMOUNT, STATUS, TRANSACTIONNUMBER, NOTES, CATEGID, TRANSDATE, FOLLOWUPID, TOTRANSAMOUNT) "
        "VALUES (1, -1, 1, 'Withdrawal', 999999.0, 'R', '', '', 9999, '2020-01-15', -1, 999999.0)"
    )
    c3.commit()
    c3.close()
    dash_top = auth_client.get("/api/dashboard").text
    assert "Top Withdrawals: 1 Month Ago to Date" in dash_top
    assert "AncientHugeCat" not in dash_top


def test_encrypted_and_unencrypted_databases(tmp_path, monkeypatch):
    """Verify both encrypted (SQLCipher) and unencrypted (plain SQLite3) .mmb databases end-to-end."""
    import sqlite3
    from app.db import is_mmb_encrypted, open_mmb_readonly, set_active_mmb_path

    # 1. Create an encrypted sample DB and an unencrypted plain SQLite3 .mmb DB
    enc_mmb = tmp_path / "encrypted.mmb"
    create_sample_db(str(enc_mmb), "secret99", compat=4, force=True)

    from sqlcipher3 import dbapi2 as sqlcipher

    plain_mmb = tmp_path / "plain_unencrypted.mmb"
    sc = sqlcipher.connect(str(enc_mmb))
    sc.execute("PRAGMA key = 'secret99';")
    sc.execute(f"ATTACH DATABASE '{plain_mmb}' AS plaintext KEY '';")
    sc.execute("SELECT sqlcipher_export('plaintext');")
    sc.execute("DETACH DATABASE plaintext;")
    sc.close()

    assert is_mmb_encrypted(enc_mmb) is True
    assert is_mmb_encrypted(plain_mmb) is False

    # 2. Direct open_mmb_readonly() check for both
    with open_mmb_readonly("", mmb_path=str(plain_mmb)) as c:
        assert c.execute("SELECT COUNT(*) FROM ACCOUNTLIST_V1").fetchone()[0] > 0
    with pytest.raises(ValueError, match="not encrypted"):
        with open_mmb_readonly("wrongpw", mmb_path=str(plain_mmb)):
            pass
    with pytest.raises(ValueError):
        with open_mmb_readonly("", mmb_path=str(enc_mmb)):
            pass

    # 3. API lifecycle with encrypted vs unencrypted DBs
    monkeypatch.setenv("MMB_PATH", str(plain_mmb))
    set_active_mmb_path(str(plain_mmb))
    client = TestClient(app)

    st = client.get("/api/status").json()
    assert st["db_exists"] is True
    assert st["db_filename"] == "plain_unencrypted.mmb"
    assert st["db_encrypted"] is False

    dbs = client.get("/api/databases").json()["databases"]
    by_name = {d["name"]: d for d in dbs}
    assert by_name["plain_unencrypted.mmb"]["encrypted"] is False
    assert by_name["encrypted.mmb"]["encrypted"] is True

    # Reject non-empty password on unencrypted DB
    assert client.post("/api/login", json={"password": "any"}).status_code == 401
    # Accept empty password on unencrypted DB
    assert client.post("/api/login", json={"password": ""}).status_code == 200
    assert client.get("/api/dashboard").status_code == 200
    assert "Bank Accounts" in client.get("/api/dashboard").text
    assert client.get("/api/bank-accounts").status_code == 200
    assert client.get("/api/reports").status_code == 200
    assert client.post("/api/logout").status_code == 200

    # Switch to encrypted DB: empty password fails, valid password succeeds
    sel = client.post("/api/databases/select", json={"filename": "encrypted.mmb"})
    assert sel.status_code == 200
    assert sel.json()["db_encrypted"] is True
    assert client.post("/api/login", json={"password": ""}).status_code == 401
    assert client.post("/api/login", json={"password": "secret99"}).status_code == 200
    assert client.get("/api/dashboard").status_code == 200

    # 4. Playwright UI check: unencrypted hides #db-password, shows warning & Open Database;
    #    encrypted shows #db-password & Unlock.
    import os
    import shutil
    import socket
    import subprocess
    import sys
    import time
    import urllib.request
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright

    exec_path = next(
        (shutil.which(b) for b in ("google-chrome", "chromium", "chromium-browser") if shutil.which(b)),
        None,
    )
    if exec_path:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])
        env = os.environ.copy()
        env["MMB_PATH"] = str(plain_mmb)
        env["WEBDAV_ENABLE"] = "false"
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
            cwd=str(Path(__file__).resolve().parent.parent),
            env=env,
        )
        base_url = f"http://127.0.0.1:{port}"
        try:
            for _ in range(50):
                try:
                    if urllib.request.urlopen(f"{base_url}/api/status", timeout=1).status == 200:
                        break
                except Exception:
                    time.sleep(0.15)
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, executable_path=exec_path)
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.goto(base_url, wait_until="networkidle")
                page.wait_for_selector("#unlock-form", state="visible")
                assert not page.is_visible("#db-password")
                assert page.is_visible("#db-unenc-warn")
                assert page.inner_text("#unlock-submit-btn").strip() == "Open Database"
                page.click("#unlock-submit-btn")
                page.wait_for_selector("#app-view", state="visible")
                assert page.inner_text("#logout-btn").strip() == "Close"
                page.click("#logout-btn")
                page.wait_for_selector("#login-view", state="visible")

                # Switch to encrypted.mmb in UI and verify password input returns
                page.click("#browse-db-btn")
                page.locator(".db-row", has_text="encrypted.mmb").first.locator("button:has-text('Select')").click()
                page.wait_for_selector("#db-password", state="visible")
                assert not page.is_visible("#db-unenc-warn")
                assert page.inner_text("#unlock-submit-btn").strip() == "Unlock"
                page.fill("#db-password", "secret99")
                page.click("#unlock-submit-btn")
                page.wait_for_selector("#app-view", state="visible")
                assert page.inner_text("#logout-btn").strip() == "Lock"
                browser.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_preferences_modal_read_write_and_formats(tmp_path, monkeypatch):
    """Verify 8-tab MMEX Options API + UI write-back to INFOTABLE_V1 and auto-created mmexini.db3."""
    import os
    import shutil
    import socket
    import sqlite3
    import subprocess
    import sys
    import urllib.request
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright
    from sqlcipher3 import dbapi2 as sqlcipher
    from app.db import set_active_mmb_path

    # 1. Create encrypted DB without mmexini.db3 initially
    enc_mmb = tmp_path / "prefs_enc.mmb"
    create_sample_db(str(enc_mmb), "prefpass", compat=4, force=True)

    # Also create an unencrypted DB to verify write-back on both
    plain_mmb = tmp_path / "prefs_plain.mmb"
    sc = sqlcipher.connect(str(enc_mmb))
    sc.execute("PRAGMA key = 'prefpass';")
    sc.execute(f"ATTACH DATABASE '{plain_mmb}' AS plaintext KEY '';")
    sc.execute("SELECT sqlcipher_export('plaintext');")
    sc.execute("DETACH DATABASE plaintext;")
    sc.close()

    monkeypatch.setenv("MMB_PATH", str(enc_mmb))
    monkeypatch.delenv("MMEX_INI_PATH", raising=False)
    set_active_mmb_path(str(enc_mmb))
    client = TestClient(app)
    assert client.get("/api/preferences").status_code == 401
    assert client.post("/api/login", json={"password": "prefpass"}).status_code == 200

    prefs = client.get("/api/preferences").json()
    assert prefs["editable"] is True
    assert prefs["ini_exists"] is False
    assert "general" in prefs["values"] and "other" in prefs["values"]

    # 2. [Apply] on Dashboard tab -> auto-creates mmexini.db3 with TRUE/FALSE strings
    dash_vals = dict(prefs["values"]["dashboard"])
    dash_vals["homepage_incexp_range"] = 16
    dash_vals["homepage_incexp_days"] = 21
    dash_vals["show_reconciled_in_home_page"] = False
    r_apply = client.put("/api/preferences", json={"page": "dashboard", "values": {"dashboard": dash_vals}})
    assert r_apply.status_code == 200
    ini_path = tmp_path / "mmexini.db3"
    assert ini_path.is_file()

    ic = sqlite3.connect(str(ini_path))
    row = ic.execute("SELECT SETTINGVALUE FROM SETTING_V1 WHERE SETTINGNAME = 'SHOW_RECONCILED_IN_HOME_PAGE'").fetchone()
    assert row and row[0] == "FALSE"
    ic.close()

    # 3. [OK] all tabs with Transaction Colors ("R,G,B") & General username
    all_vals = r_apply.json()["preferences"]["values"]
    all_vals["general"]["username"] = "Updated Household"
    all_vals["transactions"]["user_colors"][0] = "#112233"
    r_ok = client.put("/api/preferences", json={"page": None, "values": all_vals})
    assert r_ok.status_code == 200

    sc2 = sqlcipher.connect(str(enc_mmb))
    sc2.execute("PRAGMA key = 'prefpass';")
    u_row = sc2.execute("SELECT INFOVALUE FROM INFOTABLE_V1 WHERE INFONAME = 'USERNAME'").fetchone()
    c_row = sc2.execute("SELECT INFOVALUE FROM INFOTABLE_V1 WHERE INFONAME = 'USER_COLOR1'").fetchone()
    sc2.close()
    assert u_row[0] == "Updated Household"
    assert c_row[0] == "17,34,51"

    # 4. Navigator save endpoint
    nav_items = prefs["navigator"]
    nav_items[0]["name"] = "My Home"
    r_nav = client.put("/api/preferences/navigator", json={"items": nav_items})
    assert r_nav.status_code == 200
    assert r_nav.json()["navigator"][0]["name"] == "My Home"

    # 5. SETTINGS_EDIT_ENABLE=false forces read-only (403 on PUT)
    monkeypatch.setenv("SETTINGS_EDIT_ENABLE", "false")
    ro_prefs = client.get("/api/preferences").json()
    assert ro_prefs["editable"] is False
    assert client.put("/api/preferences", json={"page": "dashboard", "values": {"dashboard": dash_vals}}).status_code == 403
    monkeypatch.setenv("SETTINGS_EDIT_ENABLE", "true")

    # 6. Unencrypted DB preferences write-back
    monkeypatch.setenv("MMB_PATH", str(plain_mmb))
    set_active_mmb_path(str(plain_mmb))
    p_client = TestClient(app)
    assert p_client.post("/api/login", json={"password": ""}).status_code == 200
    p_vals = p_client.get("/api/preferences").json()["values"]
    p_vals["general"]["username"] = "Plain Household"
    assert p_client.put("/api/preferences", json={"page": "general", "values": {"general": p_vals["general"]}}).status_code == 200
    pc = sqlite3.connect(str(plain_mmb))
    assert pc.execute("SELECT INFOVALUE FROM INFOTABLE_V1 WHERE INFONAME = 'USERNAME'").fetchone()[0] == "Plain Household"
    pc.close()

    # 7. Playwright UI test: open Gear modal, visit all 8 tabs, Apply & OK
    exec_path = next(
        (shutil.which(b) for b in ("google-chrome", "chromium", "chromium-browser") if shutil.which(b)),
        None,
    )
    if exec_path:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])
        env = os.environ.copy()
        env["MMB_PATH"] = str(enc_mmb)
        env["WEBDAV_ENABLE"] = "false"
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
            cwd=str(Path(__file__).resolve().parent.parent),
            env=env,
        )
        base_url = f"http://127.0.0.1:{port}"
        try:
            for _ in range(50):
                try:
                    if urllib.request.urlopen(f"{base_url}/api/status", timeout=1).status == 200:
                        break
                except Exception:
                    import time as _time
                    _time.sleep(0.15)
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, executable_path=exec_path)
                page = browser.new_page(viewport={"width": 1280, "height": 840})
                page.goto(base_url, wait_until="networkidle")
                page.fill("#db-password", "prefpass")
                page.click("#unlock-submit-btn")
                page.wait_for_selector("#settings-btn", state="visible")
                page.click("#settings-btn")
                page.wait_for_selector("#pref-modal.open", state="visible")
                for tab in ("view", "dashboard", "transactions", "attachments", "network", "pocketbase", "other", "general"):
                    page.click(f"#pref-nav .pref-nav-btn[data-tab='{tab}']")
                    assert page.is_visible(f"#pref-tab-{tab}.active")
                page.fill("#pref-gen-username", "Browser Household")
                page.click("#pref-apply-btn")
                page.wait_for_selector("#pref-msg-banner", state="visible")
                assert not page.is_visible("#pref-veil")
                assert "General page has been saved." in page.inner_text("#pref-msg-banner")
                page.click("#pref-ok-btn")
                page.wait_for_selector("#pref-modal.open", state="hidden")
                assert not page.is_visible("#pref-veil")
                assert "Browser Household" in page.inner_text("#db-username")
                browser.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_imported_grm_fixed_vs_variable_trends(auth_client):
    """Verify MMEX-exported .grm import (Fixed vs Variable Trends) and its SQL/chart dataset rendering."""
    reports = auth_client.get("/api/reports").json()["custom"]
    target = next((r for r in reports if r["REPORTNAME"] == "Fixed vs Variable Trends"), None)
    assert target is not None
    assert target["GROUPNAME"] == "Spending Analysis"

    html_out = auth_client.get(f"/api/reports/custom/{target['REPORTID']}").text
    assert "Fixed vs Variable Trends" in html_out
    assert "#D5F7D6" in html_out  # Fixed categories
    assert "#F7D6D5" in html_out  # Variable categories
    assert "Internet & Fibre" in html_out
    assert "Electricity" in html_out
    assert "Rates & Levies" in html_out  # From split transaction
    assert "Excluded Fixed" not in html_out  # categid 35 excluded by SQL


def test_custom_report_container_wrapping_and_table_nowrap_env(auth_client, tmp_path, monkeypatch):
    """Verify .container wraps charts like Desktop, test toggle is removed, and REPORT_TABLE_NOWRAP env var controls nowrap."""
    home = auth_client.get("/").text
    assert 'id="grm-table-wrap-toggle"' not in home
    assert "[TEST ONLY]" not in home

    reports = auth_client.get("/api/reports").json()["custom"]
    target = next((r for r in reports if r["REPORTNAME"] == "Fixed vs Variable Trends"), None)
    assert target is not None

    # Default (Option 2 / REPORT_TABLE_NOWRAP=false): no container width: max-content AND no table white-space: nowrap
    opt2_html = auth_client.get(f"/api/reports/custom/{target['REPORTID']}").text
    assert "width: max-content" not in opt2_html
    assert "html, body { overflow-x: auto; -webkit-overflow-scrolling: touch; }" in opt2_html
    assert "table th, table td { white-space: nowrap; }" not in opt2_html

    # Env override (REPORT_TABLE_NOWRAP=true): still no container width: max-content, adds table white-space: nowrap
    monkeypatch.setenv("REPORT_TABLE_NOWRAP", "true")
    opt1_html = auth_client.get(f"/api/reports/custom/{target['REPORTID']}").text
    assert "width: max-content" not in opt1_html
    assert "html, body { overflow-x: auto; -webkit-overflow-scrolling: touch; }" in opt1_html
    assert "table th, table td { white-space: nowrap; }" in opt1_html
    monkeypatch.delenv("REPORT_TABLE_NOWRAP", raising=False)

    # Ring-fence check: native reports remain completely untouched
    native_html = auth_client.get("/api/reports/native/categories-summary").text
    assert ".container-fluid { width: 100%; }" in native_html
    assert "table th, table td { white-space: nowrap; }" in native_html

    # Playwright visual/geometry verification: charts wrap into rows cleanly
    import os
    import shutil
    import socket
    import subprocess
    import sys
    import urllib.request
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright
    from script.create_sample_db import create_sample_db

    exec_path = next(
        (shutil.which(b) for b in ("google-chrome", "chromium", "chromium-browser") if shutil.which(b)),
        None,
    )
    if exec_path:
        test_mmb = tmp_path / "wrap_test.mmb"
        create_sample_db(test_mmb, "demo1234")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])
        env = os.environ.copy()
        env["MMB_PATH"] = str(test_mmb)
        env["WEBDAV_ENABLE"] = "false"
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
            cwd=str(Path(__file__).resolve().parent.parent),
            env=env,
        )
        base_url = f"http://127.0.0.1:{port}"
        try:
            for _ in range(50):
                try:
                    if urllib.request.urlopen(f"{base_url}/api/status", timeout=1).status == 200:
                        break
                except Exception:
                    import time as _time
                    _time.sleep(0.15)
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, executable_path=exec_path)
                page = browser.new_page(viewport={"width": 1440, "height": 900})
                page.goto(base_url, wait_until="networkidle")

                # Unlock and open Fixed vs Variable Trends
                page.fill("#db-password", "demo1234")
                page.click("#unlock-submit-btn")
                page.wait_for_selector("button.nav-item", state="attached")
                page.evaluate("""() => {
                  document.querySelectorAll('details').forEach(d => d.open = true);
                }""")
                page.locator("button.nav-item", has_text="Fixed vs Variable Trends").click()
                page.wait_for_function("() => document.getElementById('report-frame').src.includes('/api/reports/custom/')")

                # Wait for Google Charts to style #chart0..#chart2 (or verify container width directly)
                fl = page.frame_locator("#report-frame")
                fl.locator("#chart0").wait_for(state="attached", timeout=10000)
                container_box = fl.locator(".container").bounding_box()
                assert container_box is not None
                # Must stay constrained to iframe width (~1140px), NOT expand to max-content (~3360px)
                assert container_box["width"] < 1400, f"Container blew out horizontally: {container_box}"
                charts_drawn = False
                try:
                    fl.locator("#chart2 svg").first.wait_for(state="visible", timeout=8000)
                    charts_drawn = True
                except PlaywrightTimeoutError:
                    # Fallback if external gstatic.com is unreachable in offline environments
                    charts_drawn = False
                if charts_drawn:
                    # At 1440px with 300px sidebar (iframe ~1140px < 2*560px+padding), chart1 wraps vertically
                    b0 = fl.locator("#chart0").bounding_box()
                    b1 = fl.locator("#chart1").bounding_box()
                    assert b0 and b1
                    assert b1["y"] > b0["y"] + 250, f"Expected chart1 to wrap at 1440px: {b0} vs {b1}"

                    # At 1540px (iframe ~1240px > 2*560px+padding, like Desktop), 2 charts fit per row and chart2 wraps
                    page.set_viewport_size({"width": 1540, "height": 900})
                    b0_w = fl.locator("#chart0").bounding_box()
                    b1_w = fl.locator("#chart1").bounding_box()
                    b2_w = fl.locator("#chart2").bounding_box()
                    assert b0_w and b1_w and b2_w
                    assert abs(b0_w["y"] - b1_w["y"]) < 20, f"Expected chart0 & chart1 on row 1 at 1540px: {b0_w} vs {b1_w}"
                    assert b2_w["y"] > b0_w["y"] + 250, f"Expected chart2 to wrap to row 2 at 1540px: {b0_w} vs {b2_w}"

                browser.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_static_snapshot_button_and_helper_injection(auth_client):
    """Verify snapshot button placement, static JS asset, and script injection across native & custom reports."""
    home = auth_client.get("/").text
    assert 'id="snapshot-report-btn"' in home
    assert home.index('id="date-source"') < home.index('id="snapshot-report-btn"')

    js_res = auth_client.get("/static/report_snapshot.js")
    assert js_res.status_code == 200
    assert "mmex-snapshot-request" in js_res.text

    native_html = auth_client.get("/api/reports/native/income-vs-expenses-monthly").text
    assert '<script src="/static/report_snapshot.js"></script>' in native_html

    custom_html = auth_client.get("/api/reports/custom/1").text
    assert '<script src="/static/report_snapshot.js"></script>' in custom_html

    frag_html = auth_client.get("/api/reports/custom/4").text
    assert '<script src="/static/report_snapshot.js"></script>' in frag_html


def test_static_snapshot_playwright_end_to_end(tmp_path):
    """End-to-end Playwright verification of 1x PNG chart snapshots, static freezing, Save HTML, and XSS sanitization."""
    import base64
    import os
    import shutil
    import socket
    import struct
    import subprocess
    import sys
    import urllib.request
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright
    from sqlcipher3 import dbapi2 as sqlcipher
    from script.create_sample_db import create_sample_db

    exec_path = next(
        (shutil.which(b) for b in ("google-chrome", "chromium", "chromium-browser") if shutil.which(b)),
        None,
    )
    if not exec_path:
        pytest.skip("Chromium/Chrome not installed")

    test_mmb = tmp_path / "snap_test.mmb"
    create_sample_db(str(test_mmb), "demo1234", force=True)

    # Add a custom <canvas> chart + XSS probe report into REPORT_V1
    sc = sqlcipher.connect(str(test_mmb))
    sc.execute("PRAGMA key = 'demo1234';")
    sc.execute(
        """
        INSERT INTO REPORT_V1 (REPORTID, REPORTNAME, GROUPNAME, ACTIVE, SQLCONTENT, LUACONTENT, TEMPLATECONTENT, DESCRIPTION)
        VALUES (
            99,
            'Canvas & Sanitization Probe',
            'Spending Analysis',
            1,
            'SELECT 1 AS VAL;',
            '',
            '<!DOCTYPE html><html><head><meta charset="utf-8"><title>Canvas Probe</title></head><body>' ||
            '<h2>Canvas Probe</h2>' ||
            '<canvas id="probe-canvas" width="320" height="180" style="width:320px;height:180px;"></canvas>' ||
            '<img id="xss-img" src="x" onerror="window.__mmexXssTriggered=true">' ||
            '<script>var c=document.getElementById("probe-canvas").getContext("2d");c.fillStyle="#2e7d32";c.fillRect(10,10,120,80);</script>' ||
            '</body></html>',
            'Tests canvas->PNG and XSS sanitization'
        )
        """
    )
    sc.commit()
    sc.close()

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])

    env = os.environ.copy()
    env["MMB_PATH"] = str(test_mmb)
    env["WEBDAV_ENABLE"] = "false"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(Path(__file__).resolve().parent.parent),
        env=env,
    )
    base_url = f"http://127.0.0.1:{port}"

    def _png_dimensions(data_url: str):
        assert data_url.startswith("data:image/png;base64,")
        raw = base64.b64decode(data_url.split(",", 1)[1])
        assert raw[:8] == b"\x89PNG\r\n\x1a\n"
        w, h = struct.unpack(">II", raw[16:24])
        return w, h

    try:
        for _ in range(50):
            try:
                if urllib.request.urlopen(f"{base_url}/api/status", timeout=1).status == 200:
                    break
            except Exception:
                import time as _time
                _time.sleep(0.15)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, executable_path=exec_path)
            context = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True)
            page = context.new_page()
            page.goto(base_url, wait_until="networkidle")

            # Unlock database
            page.fill("#db-password", "demo1234")
            page.click("#unlock-submit-btn")
            page.wait_for_selector("button.nav-item", state="attached")
            page.evaluate("() => { document.querySelectorAll('details').forEach(d => d.open = true); }")

            # 1. Native ApexCharts report: Income vs. Expenses -> Monthly
            page.locator('button.nav-item[data-search="income vs. expenses monthly"]').click()
            page.wait_for_function("() => document.getElementById('report-frame').src.includes('/api/reports/native/income-vs-expenses-monthly')")
            fl = page.frame_locator("#report-frame")
            fl.locator(".apexcharts-canvas svg.apexcharts-svg").first.wait_for(state="visible", timeout=10000)
            page.wait_for_function("() => !document.getElementById('snapshot-report-btn').disabled")

            orig_box = fl.locator(".apexcharts-canvas").first.bounding_box()
            assert orig_box is not None and orig_box["width"] > 200 and orig_box["height"] > 150

            with page.expect_popup() as pop_info:
                page.click("#snapshot-report-btn")
            popup = pop_info.value
            popup.wait_for_url("blob:**", timeout=10000)
            popup.wait_for_selector(".mmex-chart-img", state="visible", timeout=10000)

            assert popup.locator(".mmex-static-bar").is_visible()
            assert popup.locator("#mmex-print-btn").is_visible()
            assert popup.locator("#mmex-save-btn").is_visible()
            assert popup.locator("a.drill-link").count() == 0
            assert popup.locator(".toggle-bar").count() == 0
            assert popup.locator("script").count() == 1

            img_src = popup.locator(".mmex-chart-img").first.get_attribute("src")
            png_w, png_h = _png_dimensions(img_src)
            assert abs(png_w - round(orig_box["width"])) <= 1
            assert abs(png_h - round(orig_box["height"])) <= 1

            # Verify Save HTML download produces a script-free, bar-free standalone HTML file
            with popup.expect_download() as dl_info:
                popup.click("#mmex-save-btn")
            dl = dl_info.value
            dl_path = tmp_path / dl.suggested_filename
            dl.save_as(str(dl_path))
            saved_html = dl_path.read_text(encoding="utf-8")
            assert "<script" not in saved_html.lower()
            assert 'id="mmex-print-btn"' not in saved_html
            assert '<div class="mmex-static-bar">' not in saved_html
            assert "data:image/png;base64," in saved_html
            popup.close()

            # 2. Native Categories -> Where the Money Goes (Pie + collapsible tree + drill links)
            page.locator("details.tree-group", has_text="Categories").locator("button.nav-item", has_text="Where the Money Goes").click()
            page.wait_for_function("() => document.getElementById('report-frame').src.includes('/api/reports/native/categories-goes')")
            fl.locator(".apexcharts-canvas svg.apexcharts-svg").first.wait_for(state="visible", timeout=10000)
            page.wait_for_function("() => !document.getElementById('snapshot-report-btn').disabled")

            with page.expect_popup() as pop_pie_info:
                page.click("#snapshot-report-btn")
            pop_pie = pop_pie_info.value
            pop_pie.wait_for_url("blob:**", timeout=10000)
            pop_pie.wait_for_selector(".mmex-chart-img", state="visible", timeout=10000)
            assert pop_pie.locator(".toggle-bar").count() == 0
            assert pop_pie.locator("a.drill-link").count() == 0
            assert pop_pie.locator("tr.toggle td a").count() == 0
            assert pop_pie.locator("tr.xtoggle").first.is_hidden()
            pop_pie.close()

            # 3. Parameterless Custom Report: Fixed vs Variable Trends (toolbar visible, date-source hidden)
            page.locator("button.nav-item", has_text="Fixed vs Variable Trends").click()
            page.wait_for_function("() => document.getElementById('report-frame').src.includes('/api/reports/custom/')")
            page.wait_for_function("() => !document.getElementById('snapshot-report-btn').disabled")
            assert page.locator("#report-toolbar").is_visible()
            assert page.locator("#snapshot-report-btn").is_visible()
            assert not page.locator("#date-source").is_visible()

            charts_drawn = False
            try:
                fl.locator("#chart0 svg").first.wait_for(state="visible", timeout=6000)
                charts_drawn = True
            except PlaywrightTimeoutError:
                charts_drawn = False

            if charts_drawn:
                with page.expect_popup() as pop_fv_info:
                    page.click("#snapshot-report-btn")
                pop_fv = pop_fv_info.value
                pop_fv.wait_for_url("blob:**", timeout=10000)
                pop_fv.wait_for_selector(".mmex-chart-img", state="visible", timeout=10000)
                fv_src = pop_fv.locator(".mmex-chart-img").first.get_attribute("src")
                fw, fh = _png_dimensions(fv_src)
                assert fw == 550 and fh == 300
                pop_fv.close()

            # 4. Custom <canvas> + XSS sanitization probe
            page.locator("button.nav-item", has_text="Canvas & Sanitization Probe").click()
            page.wait_for_function("() => !document.getElementById('snapshot-report-btn').disabled")
            fl.locator("#probe-canvas").wait_for(state="visible", timeout=10000)
            with page.expect_popup() as pop_cv_info:
                page.click("#snapshot-report-btn")
            pop_cv = pop_cv_info.value
            pop_cv.wait_for_url("blob:**", timeout=10000)
            pop_cv.wait_for_selector(".mmex-chart-img", state="visible", timeout=10000)
            cv_src = pop_cv.locator(".mmex-chart-img").first.get_attribute("src")
            cw, ch = _png_dimensions(cv_src)
            assert cw == 320 and ch == 180
            assert pop_cv.locator("#xss-img").get_attribute("onerror") is None
            assert pop_cv.evaluate("() => window.__mmexXssTriggered === true") is False
            pop_cv.close()

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_dashboard_and_asset_valuation_mmex_parity(tmp_path, monkeypatch):
    """Verify MMEX v1.9.5 AssetModel, AssetDialog rate conversion, and Dashboard parity fixes."""
    from datetime import date, timedelta
    from sqlcipher3 import dbapi2 as sqlcipher
    from app.assets import compute_all_assets_balance, compute_asset_value_at_date, convert_asset_rate
    from app.db import set_active_mmb_path
    from app.native_reports import _CurrencyRateResolver
    from app.settings import load_db_settings
    from script.create_sample_db import create_sample_db

    # 1. Exact reproduction of reported Dashboard figures (Automobile 5719d @ -7.5%, Property 4520d @ +4.5%)
    db_file = tmp_path / "asset_parity.mmb"
    create_sample_db(str(db_file), "demo1234", force=True)

    today = date.today()
    auto_start = (today - timedelta(days=5719)).isoformat()
    prop_start = (today - timedelta(days=4520)).isoformat()
    future_date = (today + timedelta(days=10)).isoformat()
    past_date = (today - timedelta(days=30)).isoformat()

    sc = sqlcipher.connect(str(db_file))
    sc.execute("PRAGMA key = 'demo1234';")
    sc.execute("DELETE FROM ASSETS_V1")
    sc.execute("DELETE FROM TRANSLINK_V1 WHERE LINKTYPE = 'Asset'")
    sc.execute("DELETE FROM ACCOUNTLIST_V1 WHERE ACCOUNTTYPE IN ('Asset', 'Shares')")
    sc.execute(
        """
        INSERT INTO CURRENCYFORMATS_V1 (
            CURRENCYID, CURRENCYNAME, PFX_SYMBOL, SFX_SYMBOL, DECIMAL_POINT,
            GROUP_SEPARATOR, UNIT_NAME, CENT_NAME, SCALE, BASECONVRATE,
            CURRENCY_SYMBOL, CURRENCY_TYPE
        ) VALUES (2, 'Euro', '€', '', '.', ',', 'Euro', 'Cent', 100, 2.0, 'EUR', 'Fiat')
        """
    )
    sc.execute("INSERT INTO ACCOUNTLIST_V1 (ACCOUNTID, ACCOUNTNAME, ACCOUNTTYPE, STATUS, INITIALBAL, INITIALDATE, FAVORITEACCT, CURRENCYID, CREDITLIMIT) VALUES (20, 'Automobile', 'Asset', 'Open', 0.0, '2010-01-01', 'FALSE', 1, 0.0)")
    sc.execute("INSERT INTO ACCOUNTLIST_V1 (ACCOUNTID, ACCOUNTNAME, ACCOUNTTYPE, STATUS, INITIALBAL, INITIALDATE, FAVORITEACCT, CURRENCYID, CREDITLIMIT) VALUES (21, 'Property', 'Asset', 'Open', 0.0, '2010-01-01', 'FALSE', 1, 0.0)")
    # Unlinked assets (CURRENCYID=2 on Property must NOT be multiplied per AssetModel.cpp)
    sc.execute(
        "INSERT INTO ASSETS_V1 (ASSETID, STARTDATE, ASSETNAME, ASSETSTATUS, CURRENCYID, VALUECHANGEMODE, VALUE, VALUECHANGE, NOTES, VALUECHANGERATE, ASSETTYPE) "
        "VALUES (1, ?, 'My Car', 'Open', 1, 'Linear', 149995.0, 'Depreciates', '', 7.5, 'Automobile')",
        (auto_start,),
    )
    sc.execute(
        "INSERT INTO ASSETS_V1 (ASSETID, STARTDATE, ASSETNAME, ASSETSTATUS, CURRENCYID, VALUECHANGEMODE, VALUE, VALUECHANGE, NOTES, VALUECHANGERATE, ASSETTYPE) "
        "VALUES (2, ?, 'My House', 'Open', 2, 'Percentage', 750000.0, 'Appreciates', '', 4.5, 'Property')",
        (prop_start,),
    )
    sc.commit()
    sc.close()

    monkeypatch.setenv("MMB_PATH", str(db_file))
    set_active_mmb_path(str(db_file))
    client = TestClient(app)
    assert client.post("/api/login", json={"password": "demo1234"}).status_code == 200

    dash_html = client.get("/api/dashboard").text
    assert "$46,314.96" in dash_html
    assert "$1,309,412.03" in dash_html
    assert "$1,355,726.98" in dash_html

    assets_api = client.get("/api/assets").json()
    assert assets_api["header"]["total_str"] == "$1,355,726.98"

    import math as _m_yr
    yr_end_offset = (date(today.year, 12, 31) - today).days
    expected_yr_assets = (
        149995.0 * _m_yr.exp(-7.5 / 36500.0 * (5719 + yr_end_offset))
        + 750000.0 * _m_yr.exp(4.5 / 36500.0 * (4520 + yr_end_offset))
    )
    summary_html = client.get("/api/reports/native/summary-accounts-yearly").text
    assert f"{expected_yr_assets:,.2f}" in summary_html

    # 2. Check convert_asset_rate() & Asset Details display rate conversion for Week/Month/Year
    daily_rate = 7.5
    yearly_rate = convert_asset_rate("Appreciates", daily_rate, from_period="Day", to_period="Year")
    roundtrip = convert_asset_rate("Appreciates", yearly_rate, from_period="Year", to_period="Day")
    assert abs(roundtrip - daily_rate) < 1e-6

    sc = sqlcipher.connect(str(db_file))
    sc.execute("PRAGMA key = 'demo1234';")
    sc.execute("INSERT OR REPLACE INTO INFOTABLE_V1 (INFOID, INFONAME, INFOVALUE) VALUES (900, 'ASSET_COMPOUNDING', 'Year')")
    sc.commit()
    sc.close()

    det = client.get("/api/assets/2").json()
    assert det["compounding_period"] == "Year"
    expected_yr = convert_asset_rate("Appreciates", 4.5, from_period="Day", to_period="Year")
    assert det["value_change_rate"] == f"{expected_yr:.3f}"

    # 3. Test edge cases directly: target_date < STARTDATE, future-only TRANSLINK_V1, Void linked txns, self-transfer revaluation,
    #    Stocks widget matched ASSETS_V1 compounding, Asset cash balance ignoring ignore_future, Reconciled totals, and Status='D' count
    sc = sqlcipher.connect(str(db_file))
    sc.execute("PRAGMA key = 'demo1234';")
    # Asset 3: linked to future-only transaction -> must return (0, 0) today, not VALUE
    sc.execute(
        "INSERT INTO ASSETS_V1 (ASSETID, STARTDATE, ASSETNAME, ASSETSTATUS, CURRENCYID, VALUECHANGEMODE, VALUE, VALUECHANGE, NOTES, VALUECHANGERATE, ASSETTYPE) "
        "VALUES (3, ?, 'Future Linked', 'Open', 1, 'Percentage', 9999.0, 'None', '', 0.0, 'Other')",
        (past_date,),
    )
    sc.execute(
        "INSERT INTO CHECKINGACCOUNT_V1 (TRANSID, ACCOUNTID, TOACCOUNTID, PAYEEID, TRANSCODE, TRANSAMOUNT, STATUS, NOTES, CATEGID, TRANSDATE, TOTRANSAMOUNT, COLOR) "
        "VALUES (9501, 1, -1, 1, 'Withdrawal', 500.0, 'R', '', 1, ?, 500.0, -1)",
        (future_date,),
    )
    sc.execute("INSERT INTO TRANSLINK_V1 (TRANSLINKID, CHECKINGACCOUNTID, LINKTYPE, LINKRECORDID) VALUES (901, 9501, 'Asset', 3)")

    # Asset 4: Void linked transaction (included per Desktop AssetModel.cpp) + Self-transfer revaluation
    sc.execute(
        "INSERT INTO ASSETS_V1 (ASSETID, STARTDATE, ASSETNAME, ASSETSTATUS, CURRENCYID, VALUECHANGEMODE, VALUE, VALUECHANGE, NOTES, VALUECHANGERATE, ASSETTYPE) "
        "VALUES (4, ?, 'Void & Reval', 'Open', 1, 'Percentage', 0.0, 'None', '', 0.0, 'Other')",
        (past_date,),
    )
    sc.execute(
        "INSERT INTO CHECKINGACCOUNT_V1 (TRANSID, ACCOUNTID, TOACCOUNTID, PAYEEID, TRANSCODE, TRANSAMOUNT, STATUS, NOTES, CATEGID, TRANSDATE, TOTRANSAMOUNT, COLOR) "
        "VALUES (9502, 1, -1, 1, 'Withdrawal', 1000.0, 'V', '', 1, ?, 1000.0, -1)",
        (past_date,),
    )
    sc.execute("INSERT INTO TRANSLINK_V1 (TRANSLINKID, CHECKINGACCOUNTID, LINKTYPE, LINKRECORDID) VALUES (902, 9502, 'Asset', 4)")

    # Future reconciled transaction on Asset account 20 (Automobile): Cash Balance must include it, Reconciled Net Worth uses ignore_future_homepage
    sc.execute(
        "INSERT INTO CHECKINGACCOUNT_V1 (TRANSID, ACCOUNTID, TOACCOUNTID, PAYEEID, TRANSCODE, TRANSAMOUNT, STATUS, NOTES, CATEGID, TRANSDATE, TOTRANSAMOUNT, COLOR) "
        "VALUES (9503, 20, -1, 1, 'Deposit', 250.0, 'R', '', 1, ?, 250.0, -1)",
        (future_date,),
    )
    # Reconciled past transaction on Asset account 20: included in Total Net Worth Reconciled
    sc.execute(
        "INSERT INTO CHECKINGACCOUNT_V1 (TRANSID, ACCOUNTID, TOACCOUNTID, PAYEEID, TRANSCODE, TRANSAMOUNT, STATUS, NOTES, CATEGID, TRANSDATE, TOTRANSAMOUNT, COLOR) "
        "VALUES (9504, 20, -1, 1, 'Deposit', 100.0, 'R', '', 1, ?, 100.0, -1)",
        (past_date,),
    )

    # Investment account matched to appreciating asset (Global Equity Portfolio)
    sc.execute(
        "INSERT INTO ASSETS_V1 (ASSETID, STARTDATE, ASSETNAME, ASSETSTATUS, CURRENCYID, VALUECHANGEMODE, VALUE, VALUECHANGE, NOTES, VALUECHANGERATE, ASSETTYPE) "
        "VALUES (5, ?, 'Global Equity Portfolio', 'Open', 1, 'Percentage', 1000.0, 'Appreciates', '', 10.0, 'Other')",
        ((today - timedelta(days=365)).isoformat(),),
    )

    # Count total non-deleted rows (including STATUS = 'D')
    total_non_deleted = sc.execute("SELECT COUNT(*) FROM CHECKINGACCOUNT_V1 WHERE IFNULL(DELETEDTIME, '') = '' AND substr(TRANSDATE, 1, 10) <= ?", (today.isoformat(),)).fetchone()[0]
    sc.row_factory = None
    sc.commit()

    # Check direct helper edge cases
    sc.row_factory = sqlcipher.Row
    settings = load_db_settings(sc)
    resolver = _CurrencyRateResolver(sc, settings)
    ar1 = sc.execute("SELECT * FROM ASSETS_V1 WHERE ASSETID = 1").fetchone()
    assert compute_asset_value_at_date(sc, ar1, date.fromisoformat(auto_start) - timedelta(days=1), resolver) == (0.0, 0.0)
    ar3 = sc.execute("SELECT * FROM ASSETS_V1 WHERE ASSETID = 3").fetchone()
    assert compute_asset_value_at_date(sc, ar3, today, resolver) == (0.0, 0.0)
    ar4 = sc.execute("SELECT * FROM ASSETS_V1 WHERE ASSETID = 4").fetchone()
    assert compute_asset_value_at_date(sc, ar4, today, resolver) == (1000.0, 1000.0)
    sc.close()

    dash2 = client.get("/api/dashboard").text
    # Asset 20 Cash Balance includes future +250 + past +100 = $350.00
    assert "$350.00" in dash2
    # Total Transactions includes STATUS='D'
    assert f'"Total Transactions: ": {total_non_deleted}' in dash2
    # Stocks widget uses compounded value of Global Equity Portfolio (+1105.17 -> $4,985.17 total, not $4,880.00)
    import math as _m
    comp_inv_asset = 1000.0 * _m.exp(10.0 / 100.0)
    assert f"{3880.0 + comp_inv_asset:,.2f}" in dash2


def test_account_detail_api_and_ui_playwright(tmp_path, monkeypatch):
    """Verify AccountDialog read-only replica API, sidebar context menu, header info button, and modal UI."""
    import os
    import shutil
    import socket
    import subprocess
    import sys
    import urllib.request
    from playwright.sync_api import sync_playwright
    from sqlcipher3 import dbapi2 as sqlcipher
    from app.db import set_active_mmb_path
    from script.create_sample_db import create_sample_db

    db_file = tmp_path / "acct_dlg.mmb"
    create_sample_db(str(db_file), "demo1234", force=True)

    sc = sqlcipher.connect(str(db_file))
    sc.execute("PRAGMA key = 'demo1234';")
    sc.execute(
        """
        UPDATE ACCOUNTLIST_V1
        SET NOTES = 'Primary household checking',
            HELDAT = 'First National Bank',
            WEBSITE = 'https://bank.example.com',
            CONTACTINFO = 'support@bank.example.com',
            ACCESSINFO = 'user-secret-pin',
            STATEMENTLOCKED = 1,
            STATEMENTDATE = '2026-12-15',
            MINIMUMBALANCE = 500.00
        WHERE ACCOUNTID = 1
        """
    )
    sc.execute(
        """
        UPDATE ACCOUNTLIST_V1
        SET INTERESTRATE = 18.75,
            PAYMENTDUEDATE = '2026-12-28',
            MINIMUMPAYMENT = 125.50
        WHERE ACCOUNTID = 3
        """
    )
    sc.execute(
        """
        CREATE TABLE IF NOT EXISTS ATTACHMENT_V1 (
            ATTACHMENTID integer primary key,
            REFTYPE TEXT NOT NULL,
            REFID integer NOT NULL,
            DESCRIPTION TEXT,
            FILENAME TEXT NOT NULL
        )
        """
    )
    sc.execute(
        "INSERT INTO ATTACHMENT_V1 (ATTACHMENTID, REFTYPE, REFID, DESCRIPTION, FILENAME) "
        "VALUES (1, 'BankAccount', 1, 'Welcome Letter', 'bank_welcome.pdf')"
    )
    sc.commit()
    sc.close()

    monkeypatch.setenv("MMB_PATH", str(db_file))
    set_active_mmb_path(str(db_file))

    unauth = TestClient(app)
    assert unauth.get("/api/accounts/1/detail").status_code == 401

    client = TestClient(app)
    assert client.post("/api/login", json={"password": "demo1234"}).status_code == 200
    assert client.get("/api/accounts/999999/detail").status_code == 404

    ba = client.get("/api/bank-accounts").json()
    bank_sec = next(s for s in ba["sections"] if s["id"] == "bank-all")
    chk_entry = next(a for a in bank_sec["accounts"] if a["id"] == 1)
    assert chk_entry["website"] == "https://bank.example.com"

    chk_det = client.get("/api/accounts/1/detail").json()
    assert chk_det["name"] == "Main Checking"
    assert chk_det["account_type"] == "Checking"
    assert chk_det["number_label"] == "Account Number:"
    assert chk_det["account_num"] == "CHK-1001"
    assert chk_det["opening_date"] == "01/01/2024"
    assert chk_det["statement_locked"] is True
    assert chk_det["statement_date"] == "15/12/2026"
    assert chk_det["minimum_balance"] == "$500.00"
    assert chk_det["has_access_info"] is True
    assert chk_det["access_info"] == "user-secret-pin"
    assert chk_det["attachments"] == [{"filename": "bank_welcome.pdf", "description": "Welcome Letter"}]

    cc_det = client.get("/api/accounts/3/detail").json()
    assert cc_det["account_type"] == "Credit Card"
    assert cc_det["number_label"] == "Card Number:"
    assert cc_det["credit_limit"] == "$5,000.00"
    assert cc_det["interest_rate"] == "18.75"
    assert cc_det["payment_due_date"] == "28/12/2026"
    assert cc_det["minimum_payment"] == "$125.50"

    exec_path = next(
        (shutil.which(b) for b in ("google-chrome", "chromium", "chromium-browser") if shutil.which(b)),
        None,
    )
    if not exec_path:
        return

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])

    env = os.environ.copy()
    env["MMB_PATH"] = str(db_file)
    env["WEBDAV_ENABLE"] = "false"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(Path(__file__).resolve().parent.parent),
        env=env,
    )
    base_url = f"http://127.0.0.1:{port}"

    try:
        for _ in range(50):
            try:
                if urllib.request.urlopen(f"{base_url}/api/status", timeout=1).status == 200:
                    break
            except Exception:
                import time as _time
                _time.sleep(0.15)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, executable_path=exec_path)
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(base_url, wait_until="networkidle")

            page.fill("#db-password", "demo1234")
            page.click("#unlock-submit-btn")
            page.wait_for_selector("button.nav-item", state="attached")
            page.evaluate("() => { document.querySelectorAll('details').forEach(d => d.open = true); }")

            # 1. Right-click Main Checking -> Context menu -> View Account…
            page.locator('#sidebar button.nav-item[data-acct-id="1"]').click(button="right")
            page.wait_for_selector("#acct-context-menu.open", state="visible")
            assert not page.is_disabled("#acct-ctx-web-btn")
            page.click("#acct-ctx-view-btn")
            page.wait_for_selector("#acct-detail-modal.open", state="visible")

            assert "View Account — Main Checking" in page.inner_text("#acct-detail-title")
            assert page.locator("#acct-detail-modal .acct-dlg-tab-btn").count() == 4
            assert "Primary household checking" in page.locator("#acct-detail-modal textarea").input_value()

            # Switch to Other tab: Account Number:, masked Access Info -> Show/Hide
            page.locator('#acct-detail-modal .acct-dlg-tab-btn[data-tab="other"]').click()
            assert "Account Number:" in page.inner_text('#acct-detail-modal .acct-dlg-tab-pane[data-tab="other"]')
            assert page.locator("#acct-dlg-access-val").input_value() == "********************"
            page.click("#acct-dlg-access-btn")
            assert page.locator("#acct-dlg-access-val").input_value() == "user-secret-pin"
            page.click("#acct-dlg-access-btn")
            assert page.locator("#acct-dlg-access-val").input_value() == "********************"

            # Attachments badge & list toggle
            assert page.inner_text("#acct-detail-att-count").strip() == "1"
            page.click("#acct-detail-att-btn")
            assert "bank_welcome.pdf" in page.inner_text("#acct-dlg-att-list")
            page.click("#acct-detail-modal button:has-text('Close')")
            page.wait_for_selector("#acct-detail-modal.open", state="hidden")

            # 2. Right-click Credit Card (no website) -> Launch Website disabled -> Card Number: & Credit tab
            page.locator('#sidebar button.nav-item[data-acct-id="3"]').click(button="right")
            page.wait_for_selector("#acct-context-menu.open", state="visible")
            assert page.is_disabled("#acct-ctx-web-btn")
            page.click("#acct-ctx-view-btn")
            page.wait_for_selector("#acct-detail-modal.open", state="visible")
            page.locator('#acct-detail-modal .acct-dlg-tab-btn[data-tab="other"]').click()
            assert "Card Number:" in page.inner_text('#acct-detail-modal .acct-dlg-tab-pane[data-tab="other"]')
            page.locator('#acct-detail-modal .acct-dlg-tab-btn[data-tab="credit"]').click()
            assert page.locator('#acct-detail-modal .acct-dlg-tab-pane[data-tab="credit"] input').first.input_value() == "$5,000.00"
            page.keyboard.press("Escape")
            page.wait_for_selector("#acct-detail-modal.open", state="hidden")

            # 3. Header info button (ⓘ): hidden on group view, visible on single account & stock portfolio
            page.locator("#sidebar .summary-link", has_text="Bank Accounts").click()
            page.wait_for_selector("#account-view", state="visible")
            assert not page.is_visible("#acct-info-btn")

            page.locator('#sidebar button.nav-item[data-acct-id="1"]').click()
            page.wait_for_selector("#acct-info-btn", state="visible")
            page.click("#acct-info-btn")
            page.wait_for_selector("#acct-detail-modal.open", state="visible")
            page.click("#acct-detail-modal button:has-text('Close')")

            page.locator("#sidebar .summary-link", has_text="Global Equity Portfolio").click()
            page.wait_for_selector("#stock-info-btn", state="visible")
            page.click("#stock-info-btn")
            page.wait_for_selector("#acct-detail-modal.open", state="visible")
            assert "Global Equity Portfolio" in page.inner_text("#acct-detail-title")
            page.click("#acct-detail-modal button:has-text('Close')")

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_custom_report_state_postmessage_bridge(tmp_path):
    """Verify mmex-custom-state-get/set/clear postMessage bridge for sandboxed custom reports."""
    import os
    import shutil
    import socket
    import subprocess
    import sys
    import urllib.request
    from playwright.sync_api import sync_playwright
    from sqlcipher3 import dbapi2 as sqlcipher
    from script.create_sample_db import create_sample_db

    exec_path = next(
        (shutil.which(b) for b in ("google-chrome", "chromium", "chromium-browser") if shutil.which(b)),
        None,
    )
    if not exec_path:
        pytest.skip("Chromium/Chrome not installed")

    db_file = tmp_path / "custom_state.mmb"
    create_sample_db(str(db_file), "demo1234", force=True)

    sc = sqlcipher.connect(str(db_file))
    sc.execute("PRAGMA key = 'demo1234';")
    sc.execute(
        """
        INSERT INTO REPORT_V1 (REPORTID, REPORTNAME, GROUPNAME, ACTIVE, SQLCONTENT, LUACONTENT, TEMPLATECONTENT, DESCRIPTION)
        VALUES (
            98,
            'State Bridge Probe',
            'Spending Analysis',
            1,
            'SELECT 1 AS VAL;',
            '',
            '<!DOCTYPE html><html><head><meta charset="utf-8"><title>State Probe</title></head><body>' ||
            '<div id="state-out">init</div>' ||
            '<button id="btn-save" onclick="window.parent.postMessage({type:''mmex-custom-state-set'',state:{collapsed:true,sort:''desc''}},''*'')">Save</button>' ||
            '<button id="btn-big" onclick="window.parent.postMessage({type:''mmex-custom-state-set'',state:{pad:''x''.repeat(9000)}},''*'')">Big</button>' ||
            '<button id="btn-get" onclick="window.parent.postMessage({type:''mmex-custom-state-get''},''*'')">Get</button>' ||
            '<button id="btn-clr" onclick="window.parent.postMessage({type:''mmex-custom-state-clear''},''*'')">Clear</button>' ||
            '<script>window.addEventListener("message",function(e){if(e.data&&e.data.type==="mmex-custom-state-data"){document.getElementById("state-out").textContent=JSON.stringify(e.data.state);}});window.addEventListener("pagehide",function(){window.parent.postMessage({type:"mmex-custom-state-set",state:{fromUnload:true}},"*");});window.parent.postMessage({type:"mmex-custom-state-get"},"*");</script>' ||
            '</body></html>',
            'Tests custom state bridge'
        )
        """
    )
    sc.commit()
    sc.close()

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])

    env = os.environ.copy()
    env["MMB_PATH"] = str(db_file)
    env["WEBDAV_ENABLE"] = "false"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(Path(__file__).resolve().parent.parent),
        env=env,
    )
    base_url = f"http://127.0.0.1:{port}"

    try:
        for _ in range(50):
            try:
                if urllib.request.urlopen(f"{base_url}/api/status", timeout=1).status == 200:
                    break
            except Exception:
                import time as _time
                _time.sleep(0.15)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, executable_path=exec_path)
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(base_url, wait_until="networkidle")

            page.fill("#db-password", "demo1234")
            page.click("#unlock-submit-btn")
            page.wait_for_selector("button.nav-item", state="attached")
            page.evaluate("() => { document.querySelectorAll('details').forEach(d => d.open = true); }")

            # Open custom report State Bridge Probe
            page.locator("button.nav-item", has_text="State Bridge Probe").click()
            fl = page.frame_locator("#report-frame")
            fl.locator("#btn-get").wait_for(state="visible", timeout=10000)

            # Initially null
            fl.locator("#btn-get").click()
            assert fl.locator("#state-out").inner_text() == "null"

            # Save valid state (< 8192 bytes) and read it back
            fl.locator("#btn-save").click()
            fl.locator("#btn-get").click()
            assert '"collapsed":true' in fl.locator("#state-out").inner_text()

            # Reloading the report must auto-restore saved state via inline boot-time mmex-custom-state-get (before onload)
            page.locator("button.nav-item", has_text="State Bridge Probe").click()
            fl.locator("#state-out").wait_for(state="visible", timeout=10000)
            page.wait_for_function("() => { const f = document.getElementById('report-frame'); return f && f.src.includes('/api/reports/custom/98'); }")
            fl.locator("#state-out", has_text='"collapsed":true').wait_for(state="visible", timeout=5000)

            # Oversized state (> 8192 bytes) is ignored; previous state stays intact
            fl.locator("#btn-big").click()
            fl.locator("#btn-get").click()
            assert '"collapsed":true' in fl.locator("#state-out").inner_text()

            # Clear state removes it
            fl.locator("#btn-clr").click()
            fl.locator("#btn-get").click()
            assert fl.locator("#state-out").inner_text() == "null"

            # Switching to another custom report must NOT allow Report A's pagehide/unload write to overwrite Report B
            page.locator("button.nav-item", has_text="Spending by Category").click()
            page.wait_for_function("() => document.getElementById('report-frame').src.includes('/api/reports/custom/1')")
            fl.locator("h2", has_text="Spending by Category").wait_for(state="visible", timeout=10000)
            keys_after_switch = page.evaluate("() => Object.keys(localStorage).filter(k => k.startsWith('mmex_custom_state:'))")
            assert keys_after_switch == []

            # Native report cannot write mmex_custom_state
            page.locator('button.nav-item[data-search="payees"]').click()
            page.wait_for_function("() => document.getElementById('report-frame').src.includes('/api/reports/native/payees')")
            fl.locator("body").wait_for(state="visible", timeout=10000)
            fl.locator("body").evaluate("() => window.parent.postMessage({type:'mmex-custom-state-set',state:{hack:1}},'*')")
            keys = page.evaluate("() => Object.keys(localStorage).filter(k => k.startsWith('mmex_custom_state:'))")
            assert keys == []

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_custom_report_icons_and_deleted_transactions_api(tmp_path, monkeypatch):
    import json
    import re
    from pathlib import Path
    from sqlcipher3 import dbapi2 as sqlcipher
    from app.settings import MMEX_NAVTREE_ICON_MAP, format_mmex_utc_datetime, parse_grm_icon_mapping

    # 1. Every MMEX NavTreeIconImages SVG asset (0..32) exists locally
    static_dir = Path(__file__).resolve().parent.parent / "app" / "static"
    for idx in range(33):
        rel = MMEX_NAVTREE_ICON_MAP[idx].lstrip("/")
        assert rel.startswith("static/")
        assert (static_dir / rel[len("static/"):]).is_file(), f"Missing icon for idx {idx}: {rel}"

    # 2. parse_grm_icon_mapping handles localized roots, CI: fallback, invalid JSON
    parsed = parse_grm_icon_mapping({
        "GRM_REPORT_IMAGE_STATUS": json.dumps({
            "Berichte": "10",
            "Berichte/My Group": "27",
            "Berichte/My Group/Rep A": "30",
            "Berichte/My Group/Rep Custom": "CI:my_logo.png",
            "Berichte/Ungrouped": "16",
            "Berichte/Bad": "not-an-int",
        })
    })
    assert parsed == {
        "My Group": "/static/icons/ACC_TREES.svg",
        "My Group/Rep A": "/static/icons/ACC_PAYPAL.svg",
        "Ungrouped": "/static/icons/TRASH.svg",
    }
    assert parse_grm_icon_mapping({"GRM_REPORT_IMAGE_STATUS": "{bad"}) == {}

    # 3. format_mmex_utc_datetime includes both formatted date and HH:MM:SS
    dt_disp = format_mmex_utc_datetime("2026-12-30T09:15:30", "%d/%m/%Y")
    assert "/12/2026 " in dt_disp or "/12/2026" in dt_disp
    assert re.search(r"\d{2}:\d{2}:\d{2}$", dt_disp)

    # 4. API tests against fresh sample DB
    db_file = tmp_path / "sample.mmb"
    create_sample_db(str(db_file), "demo1234")
    monkeypatch.setenv("MMB_PATH", str(db_file))
    monkeypatch.delenv("MMEX_INI_PATH", raising=False)
    SESSIONS.clear()

    client = TestClient(app)
    assert client.post("/api/login", json={"password": "demo1234"}).status_code == 200

    rep_res = client.get("/api/reports")
    assert rep_res.status_code == 200
    rep_data = rep_res.json()
    assert rep_data["custom_group_icons"].get("Spending Analysis") == "/static/icons/PIE_CHART.svg"
    assert rep_data["custom_group_icons"].get("Financial Statements") == "/static/icons/ACC_COINS.svg"
    by_name = {r["REPORTNAME"]: r for r in rep_data["custom"]}
    assert by_name["Fixed vs Variable Trends"]["icon"] == "/static/icons/ACC_MONEY.svg"
    assert by_name["Spending by Category"]["icon"] is None

    bank_res = client.get("/api/bank-accounts")
    assert bank_res.status_code == 200
    del_meta = bank_res.json()["deleted"]
    assert del_meta["active"] is True
    assert del_meta["count"] == 3
    assert del_meta["icon"] == "/static/icons/TRASH.svg"

    # Grid API: columns, Deleted On formatting, transfer payee, sorting, search, amount filter
    grid_res = client.get("/api/accounts/deleted/transactions")
    assert grid_res.status_code == 200
    grid = grid_res.json()
    assert grid["account"]["is_deleted"] is True
    assert grid["account"]["show_summary"] is False
    assert grid["account"]["setting_name"] == "DELETED"
    col_keys = [c["key"] for c in grid["columns"]]
    assert "account" in col_keys
    assert "deleted_time" in col_keys
    assert "updated_time" in col_keys
    assert "balance" not in col_keys
    assert "credit" not in col_keys
    assert len(grid["rows"]) == 3

    # Regular account view also shows Last Updated by default when not hidden
    acct1_cols = [c["key"] for c in client.get("/api/accounts/1/transactions").json()["columns"]]
    assert "updated_time" in acct1_cols

    by_num = {r["number"]: r for r in grid["rows"]}
    assert re.search(r"\d{2}:\d{2}:\d{2}$", by_num["DEL-101"]["deleted_time"])
    assert re.search(r"\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}$", by_num["DEL-101"]["updated_time"])
    assert by_num["DEL-101"]["withdrawal"].startswith("$")
    assert by_num["DEL-102"]["deposit"].startswith("$")
    assert by_num["DEL-103"]["payee"].startswith("> ")
    assert by_num["DEL-103"]["withdrawal"].startswith("$")
    assert by_num["DEL-103"]["deposit"].startswith("$")

    # Sort by Deleted On descending & Last Updated descending
    s_res = client.get("/api/accounts/deleted/transactions", params={"sort_col": 15, "sort_asc": "false"})
    assert s_res.status_code == 200
    assert s_res.json()["rows"][0]["number"] == "DEL-103"

    u_res = client.get("/api/accounts/deleted/transactions", params={"sort_col": 21, "sort_asc": "false"})
    assert u_res.status_code == 200
    assert u_res.json()["rows"][0]["number"] == "DEL-103"

    # Amount filter + Quick search
    a_res = client.get("/api/accounts/deleted/transactions", params={"amount_min": 200})
    assert [r["number"] for r in a_res.json()["rows"]] == ["DEL-103"]
    q_res = client.get("/api/accounts/deleted/transactions", params={"search": "duplicate coffee"})
    assert [r["number"] for r in q_res.json()["rows"]] == ["DEL-101"]

    # Read-only detail endpoint works for deleted transactions
    det_res = client.get("/api/transactions/9601")
    assert det_res.status_code == 200
    assert det_res.json()["number"] == "DEL-101"

    # LIST_DELETED omitting col_hidden_id (MMEX Desktop 0 hidden columns) keeps Last Updated visible;
    # explicit col_hidden_id=[21] hides it.
    conn = sqlcipher.connect(str(db_file))
    conn.execute("PRAGMA key = 'demo1234';")
    conn.execute("INSERT OR REPLACE INTO SETTING_V1 (SETTINGNAME, SETTINGVALUE) VALUES ('LIST_DELETED', ?)", (json.dumps({"sort_col_id": [2, 1], "sort_asc": [True, True]}),))
    conn.commit()
    conn.close()
    assert "updated_time" in [c["key"] for c in client.get("/api/accounts/deleted/transactions").json()["columns"]]

    conn = sqlcipher.connect(str(db_file))
    conn.execute("PRAGMA key = 'demo1234';")
    conn.execute("INSERT OR REPLACE INTO SETTING_V1 (SETTINGNAME, SETTINGVALUE) VALUES ('LIST_DELETED', ?)", (json.dumps({"col_hidden_id": [21], "sort_col_id": [2, 1], "sort_asc": [True, True]}),))
    conn.commit()
    conn.close()
    assert "updated_time" not in [c["key"] for c in client.get("/api/accounts/deleted/transactions").json()["columns"]]

    # HIDE_DELETED_TRANSACTIONS=TRUE hides Deleted Transactions from sidebar
    conn = sqlcipher.connect(str(db_file))
    conn.execute("PRAGMA key = 'demo1234';")
    conn.execute("INSERT OR REPLACE INTO SETTING_V1 (SETTINGNAME, SETTINGVALUE) VALUES ('HIDE_DELETED_TRANSACTIONS', 'TRUE')")
    conn.commit()
    conn.close()
    assert client.get("/api/bank-accounts").json()["deleted"]["active"] is False

    # Re-enable HIDE_DELETED_TRANSACTIONS=FALSE, but clear DELETEDTIME -> hidden when count == 0
    conn = sqlcipher.connect(str(db_file))
    conn.execute("PRAGMA key = 'demo1234';")
    conn.execute("UPDATE SETTING_V1 SET SETTINGVALUE = 'FALSE' WHERE SETTINGNAME = 'HIDE_DELETED_TRANSACTIONS'")
    conn.execute("UPDATE CHECKINGACCOUNT_V1 SET DELETEDTIME = '' WHERE TRANSID >= 9601")
    conn.commit()
    conn.close()
    del_zero = client.get("/api/bank-accounts").json()["deleted"]
    assert del_zero["count"] == 0
    assert del_zero["active"] is False


def test_custom_report_icons_and_deleted_transactions_ui_playwright(tmp_path):
    import os
    import shutil
    import socket
    import subprocess
    import sys
    import urllib.request
    from playwright.sync_api import sync_playwright

    exec_path = next(
        (shutil.which(b) for b in ("google-chrome", "chromium", "chromium-browser") if shutil.which(b)),
        None,
    )
    if not exec_path:
        pytest.skip("Chromium/Chrome not installed")

    db_file = tmp_path / "sample_ui_del.mmb"
    create_sample_db(str(db_file), "demo1234", force=True)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    env = os.environ.copy()
    env["MMB_PATH"] = str(db_file)
    env.pop("MMEX_INI_PATH", None)
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        env=env,
    )
    base_url = f"http://127.0.0.1:{port}"

    try:
        for _ in range(50):
            try:
                if urllib.request.urlopen(f"{base_url}/api/status", timeout=1).status == 200:
                    break
            except Exception:
                import time as _time
                _time.sleep(0.15)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, executable_path=exec_path)
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(base_url, wait_until="networkidle")

            page.fill("#db-password", "demo1234")
            page.click("#unlock-submit-btn")
            page.wait_for_selector("#nav-deleted-btn", state="attached")
            page.evaluate("() => { document.querySelectorAll('details').forEach(d => d.open = true); }")

            # Custom report group & report icons
            grp_icon = page.locator('details.tree-group > summary', has_text="Spending Analysis").locator("img.tree-icon").get_attribute("src")
            assert grp_icon and grp_icon.endswith("/static/icons/PIE_CHART.svg")

            rep_icon = page.locator('button.nav-item', has_text="Fixed vs Variable Trends").locator("img.tree-icon").get_attribute("src")
            assert rep_icon and rep_icon.endswith("/static/icons/ACC_MONEY.svg")

            default_rep_icon = page.locator('button.nav-item', has_text="Spending by Category").locator("img.tree-icon").get_attribute("src")
            assert default_rep_icon and default_rep_icon.endswith("/static/icons/NAV_GRM.svg")

            # Deleted Transactions at bottom of sidebar with TRASH.svg + count pill 3
            del_btn = page.locator("#nav-deleted-btn")
            assert del_btn.locator("img.tree-icon").get_attribute("src").endswith("/static/icons/TRASH.svg")
            assert del_btn.locator(".count-pill").inner_text() == "3"

            del_btn.click()
            page.wait_for_selector("#account-view", state="visible")
            page.locator("#acct-view-title", has_text="Deleted Transactions").wait_for(state="visible", timeout=5000)
            assert page.locator("#acct-view-title").inner_text() == "Deleted Transactions"
            assert page.locator("#acct-view-balances").is_hidden()
            assert page.locator("#acct-info-btn").is_hidden()
            assert page.locator("#acct-thead th", has_text="Deleted On").is_visible()
            assert page.locator("#acct-thead th", has_text="Last Updated").is_visible()

            row = page.locator("#acct-tbody tr.acct-data-row", has_text="DEL-101")
            row.wait_for(state="visible", timeout=5000)
            row.dblclick()

            page.wait_for_selector("#trx-view-modal.open", state="visible")
            assert page.locator("#trx-modal-title").inner_text() == "View Transaction"
            assert page.locator("#trx-modal-body").inner_text().find("Deleted On") == -1

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_stocks_chart_budgets_cashflow_and_report_options_parity(tmp_path, monkeypatch):
    from sqlcipher3 import dbapi2 as sqlcipher
    from script.sync_mmex_native_reports import parse_report_base_params

    # 1. Sync parser extracts M_BUDGET and M_STOCK_NAMES
    parsed_params = parse_report_base_params(
        """
        case StocksReportPerformance: m_parameters = M_DATE_RANGE | M_STOCK_NAMES; break;
        case BudgetPerformance: m_parameters = M_BUDGET | M_ACCOUNT; break;
        case BudgetCategorySummary: m_parameters = M_BUDGET | M_CHART; break;
        """
    )
    assert parsed_params["StocksReportPerformance"] == ["date_range", "stock_name"]
    assert parsed_params["BudgetPerformance"] == ["budget", "account"]
    assert parsed_params["BudgetCategorySummary"] == ["budget", "chart"]

    # 2. Sample DB with Budgets + Stocks + History
    db_file = tmp_path / "parity.mmb"
    create_sample_db(str(db_file), "demo1234", force=True)
    conn = sqlcipher.connect(str(db_file))
    conn.execute("PRAGMA key = 'demo1234';")
    conn.executescript(
        """
        CREATE TABLE BUDGETYEAR_V1 (BUDGETYEARID INTEGER PRIMARY KEY, BUDGETYEARNAME TEXT);
        CREATE TABLE BUDGETTABLE_V1 (BUDGETENTRYID INTEGER PRIMARY KEY, BUDGETYEARID INT, CATEGID INT, PERIOD TEXT, AMOUNT NUMERIC);
        INSERT INTO BUDGETYEAR_V1 VALUES (1, '2026'), (2, '2026-07');
        INSERT INTO BUDGETTABLE_V1 VALUES (1, 1, 1, 'Monthly', 5000.0), (2, 1, 4, 'Monthly', -800.0), (3, 2, 4, 'Monthly', -850.0);
        DELETE FROM INFOTABLE_V1 WHERE INFONAME = 'REPORT_13';
        """
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("MMB_PATH", str(db_file))
    monkeypatch.delenv("MMEX_INI_PATH", raising=False)
    SESSIONS.clear()

    client = TestClient(app)
    assert client.post("/api/login", json={"password": "demo1234"}).status_code == 200

    # /api/accounts returns account_types, stock_names (deduped by symbol), and budgets
    acct_res = client.get("/api/accounts")
    assert acct_res.status_code == 200
    adata = acct_res.json()
    type_vals = [t["type"] for t in adata["account_types"]]
    assert "Checking" in type_vals
    assert "Credit Card" in type_vals
    assert "Apple Inc." in adata["stock_names"]
    assert "Acme Industrials" in adata["stock_names"]
    assert len(adata["budgets"]) == 2

    # /api/reports tree has MMEX defaults (Cash Flow Daily=12, Monthly=120, Transactions=24; Categories Summary & Budget Cat Summary chart=hide)
    rep_tree = client.get("/api/reports").json()["native_tree"]
    by_id = {n["id"]: n for n in rep_tree}
    cf_children = {c["id"]: c for c in by_id["cash-flow"]["children"]}
    assert cf_children["cash-flow-daily"]["saved_defaults"]["forward_months"] == 12
    assert cf_children["cash-flow-monthly"]["saved_defaults"]["forward_months"] == 120
    assert cf_children["cash-flow-transactions"]["saved_defaults"]["forward_months"] == 24

    cat_children = {c["id"]: c for c in by_id["categories"]["children"]}
    assert cat_children["categories-summary"]["saved_defaults"]["chart"] == "hide"

    bud_children = {c["id"]: c for c in by_id["budgets"]["children"]}
    assert bud_children["budget-performance"]["params"] == ["budget", "account"]
    assert bud_children["budget-category-summary"]["params"] == ["budget", "chart"]
    assert bud_children["budget-category-summary"]["saved_defaults"]["chart"] == "hide"

    assert by_id["stocks-report"]["params"] == ["date_range", "stock_name"]

    # Stocks Report (parent) renders LINE_DATETIME chart, no <table>, switches stock_name
    st_aapl = client.get("/api/reports/native/stocks-report", params={"stock_name": "Apple Inc."}).text
    assert "Stocks Performance Charts" in st_aapl
    assert "AAPL / Apple Inc." in st_aapl
    assert "mmex-chart" in st_aapl
    assert "<table" not in st_aapl.lower()

    st_acme = client.get("/api/reports/native/stocks-report", params={"stock_name": "Acme Industrials"}).text
    assert "ACME / Acme Industrials" in st_acme
    assert "<table" not in st_acme.lower()

    # Stocks Report -> Summary still renders the 10-col table
    st_sum = client.get("/api/reports/native/stocks-summary").text
    assert "Summary of Stocks" in st_sum
    assert "<table" in st_sum.lower()

    # Account Type filtering works on native reports
    inex_chk = client.get("/api/reports/native/income-vs-expenses", params={"account": "type:Checking"}).text
    assert "Accounts: Bank Accounts" in inex_chk

    # Budget Performance renders 12-month Est./Act. + % table (no chart)
    bp_html = client.get("/api/reports/native/budget-performance", params={"budget_id": 1}).text
    assert "Budget Performance for 2026" in bp_html
    assert "Est.<br>Act." in bp_html
    assert "mmex-chart" not in bp_html

    # Budget Category Summary renders Estimated/Actual + chart when chart=show, hides chart by default
    bcs_default = client.get("/api/reports/native/budget-category-summary", params={"budget_id": 2}).text
    assert "Budget Category Summary for 2026-07" in bcs_default
    assert "Estimated" in bcs_default and "Actual" in bcs_default
    assert "mmex-chart" not in bcs_default

    bcs_chart = client.get("/api/reports/native/budget-category-summary", params={"budget_id": 2, "chart": "show"}).text
    assert "mmex-chart" in bcs_chart


def test_stocks_report_and_toolbar_defaults_ui_playwright(tmp_path):
    import os
    import shutil
    import socket
    import subprocess
    import sys
    import urllib.request
    from playwright.sync_api import sync_playwright

    exec_path = next(
        (shutil.which(b) for b in ("google-chrome", "chromium", "chromium-browser") if shutil.which(b)),
        None,
    )
    if not exec_path:
        pytest.skip("Chromium/Chrome not installed")

    db_file = tmp_path / "parity_ui.mmb"
    create_sample_db(str(db_file), "demo1234", force=True)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    env = os.environ.copy()
    env["MMB_PATH"] = str(db_file)
    env.pop("MMEX_INI_PATH", None)
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        env=env,
    )
    base_url = f"http://127.0.0.1:{port}"

    try:
        for _ in range(50):
            try:
                if urllib.request.urlopen(f"{base_url}/api/status", timeout=1).status == 200:
                    break
            except Exception:
                import time as _time
                _time.sleep(0.15)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, executable_path=exec_path)
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(base_url, wait_until="networkidle")

            page.fill("#db-password", "demo1234")
            page.click("#unlock-submit-btn")
            page.wait_for_selector("button.nav-item", state="attached")
            page.evaluate("() => { document.querySelectorAll('details').forEach(d => d.open = true); }")

            # Click Stocks Report parent node -> shows Stock name dropdown and LINE_DATETIME chart (no table)
            page.locator("summary .summary-link", has_text="Stocks Report").click()
            page.locator("#ctrl-stock-name").wait_for(state="visible", timeout=5000)
            assert page.locator("#ctrl-chart").is_hidden()
            fl = page.frame_locator("#report-frame")
            fl.locator("h1", has_text="Acme Industrials").wait_for(state="visible", timeout=10000)
            fl.locator("#mmex-chart svg").first.wait_for(state="visible", timeout=5000)
            assert fl.locator("table").count() == 0

            # Switch stock to Apple Inc.
            page.select_option("#stock-name-filter", "Apple Inc.")
            fl.locator("h1", has_text="Apple Inc.").wait_for(state="visible", timeout=10000)

            # Categories -> Summary defaults Chart: Hide
            page.locator('button.nav-item[data-search="categories summary"]').click()
            page.locator("#ctrl-chart").wait_for(state="visible", timeout=5000)
            assert page.locator("#chart-toggle").input_value() == "hide"

            # Cash Flow -> Transactions defaults Future Months: 24
            page.locator('button.nav-item[data-search="cash flow transactions"]').click()
            page.locator("#ctrl-forward-months").wait_for(state="visible", timeout=5000)
            assert page.locator("#forward-months").input_value() == "24"

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_foreign_as_transfer_32701_32702_parity(tmp_path, monkeypatch):
    """Verify full MMEX v1.9.5 CHECKING_TYPE (32701 / 32702) parity across Dashboard, Native Reports, and Ledger."""
    from datetime import date
    from fastapi.testclient import TestClient
    from sqlcipher3 import dbapi2 as sqlcipher
    from app.main import SESSIONS, app
    from script.create_sample_db import create_sample_db

    db_file = tmp_path / "foreign_32702.mmb"
    create_sample_db(str(db_file), "demo1234", force=True)

    today = date.today()
    t_iso = today.isoformat()
    ym = t_iso[:7]

    sc = sqlcipher.connect(str(db_file))
    sc.execute("PRAGMA key = 'demo1234';")
    sc.execute("DELETE FROM SPLITTRANSACTIONS_V1")
    sc.execute("DELETE FROM TRANSLINK_V1")
    sc.execute("DELETE FROM BILLSDEPOSITS_V1")
    sc.execute("DELETE FROM CHECKINGACCOUNT_V1")
    sc.execute("DELETE FROM STOCK_V1")
    sc.execute("CREATE TABLE IF NOT EXISTS BUDGETYEAR_V1 (BUDGETYEARID INTEGER PRIMARY KEY, BUDGETYEARNAME TEXT)")
    sc.execute("CREATE TABLE IF NOT EXISTS BUDGETTABLE_V1 (BUDGETENTRYID INTEGER PRIMARY KEY, BUDGETYEARID INT, CATEGID INT, PERIOD TEXT, AMOUNT NUMERIC)")
    sc.execute("DELETE FROM BUDGETTABLE_V1")
    sc.execute("DELETE FROM BUDGETYEAR_V1")
    sc.execute("UPDATE ACCOUNTLIST_V1 SET INITIALBAL = 0.0, INITIALDATE = '2024-01-01'")
    sc.execute("UPDATE ACCOUNTLIST_V1 SET INITIALBAL = 10000.0 WHERE ACCOUNTID = 1")
    sc.execute("UPDATE ACCOUNTLIST_V1 SET INITIALBAL = 5000.0 WHERE ACCOUNTID = 10")
    sc.execute("INSERT OR IGNORE INTO PAYEE_V1 (PAYEEID, PAYEENAME, CATEGID, ACTIVE) VALUES (101, 'Sanlam', 4, 1)")
    sc.execute("INSERT OR IGNORE INTO PAYEE_V1 (PAYEEID, PAYEENAME, CATEGID, ACTIVE) VALUES (102, 'Glacier', 2, 1)")
    sc.execute("INSERT INTO BUDGETYEAR_V1 (BUDGETYEARID, BUDGETYEARNAME) VALUES (1, ?)", (str(today.year),))
    sc.execute("INSERT INTO BUDGETTABLE_V1 (BUDGETENTRYID, BUDGETYEARID, CATEGID, PERIOD, AMOUNT) VALUES (1, 1, 4, 'Monthly', -500.0)")

    # 1) Normal Deposit +1000 (Salary, Acme Corp)
    # 2) Normal Withdrawal -200 (Groceries, Fresh Market)
    # 3) 32702 Withdrawal -3000 on Investment acct 10 (Sanlam, STATUS='F', no TRANSLINK_V1)
    # 4) 32702 Deposit +500 on Checking acct 1 (Glacier, STATUS='', no TRANSLINK_V1)
    # 5) 32701 Withdrawal -150 on Investment acct 10 (Fresh Market, STATUS='F')
    # 6) -1 Withdrawal -50 with TRANSLINK_V1 row -> must NOT be excluded
    # 7) TOACCOUNTID == ACCOUNTID Withdrawal -75 on acct 1 -> excluded by is_foreignAsTransfer
    # 8) 32702 Withdrawal -400 with SPLITTRANSACTIONS_V1 -> excluded from Categories & Budgets
    sc.executemany(
        """
        INSERT INTO CHECKINGACCOUNT_V1 (
            TRANSID, ACCOUNTID, TOACCOUNTID, PAYEEID, TRANSCODE, TRANSAMOUNT,
            STATUS, TRANSACTIONNUMBER, NOTES, CATEGID, TRANSDATE, FOLLOWUPID,
            TOTRANSAMOUNT, COLOR, DELETEDTIME
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, -1, ?, 0, '')
        """,
        [
            (1, 1, -1, 1, "Deposit", 1000.0, "R", "N1", "Salary", 2, t_iso, 1000.0),
            (2, 1, -1, 3, "Withdrawal", 200.0, "R", "N2", "Food", 4, t_iso, 200.0),
            (3, 10, 32702, 101, "Withdrawal", 3000.0, "F", "N3", "Stock transfer out", 4, t_iso, 3000.0),
            (4, 1, 32702, 102, "Deposit", 500.0, "", "N4", "Foreign transfer in", 2, t_iso, 500.0),
            (5, 10, 32701, 3, "Withdrawal", 150.0, "F", "N5", "Fee as expense", 4, t_iso, 150.0),
            (6, 1, -1, 3, "Withdrawal", 50.0, "R", "N6", "Linked -1 expense", 4, t_iso, 50.0),
            (7, 1, 1, 3, "Withdrawal", 75.0, "R", "N7", "Self toid expense", 4, t_iso, 75.0),
            (8, 1, 32702, 101, "Withdrawal", 400.0, "R", "N8", "Split 32702", 4, t_iso, 400.0),
        ],
    )
    sc.execute("INSERT INTO TRANSLINK_V1 (TRANSLINKID, CHECKINGACCOUNTID, LINKTYPE, LINKRECORDID) VALUES (1, 6, 'Asset', 1)")
    sc.execute("INSERT INTO SPLITTRANSACTIONS_V1 (SPLITTRANSID, TRANSID, CATEGID, SPLITTRANSAMOUNT, NOTES) VALUES (1, 8, 4, 400.0, 'Split part')")
    sc.commit()
    sc.close()

    # Expected Income = 1000.00; Expected Expenses = 200 + 150 + 50 = 400.00; Diff = 600.00
    # Expected Checking (acct 1) balance = 10000 + 1000 - 200 + 500 - 50 - 75 - 400 = 10,775.00
    # Expected Investment (acct 10) cash balance = 5000 - 3000 - 150 = 1,850.00
    monkeypatch.setenv("MMB_PATH", str(db_file))
    monkeypatch.delenv("MMEX_INI_PATH", raising=False)
    SESSIONS.clear()
    client = TestClient(app)
    res = client.post("/api/login", json={"password": "demo1234"})
    assert res.status_code == 200

    # 1. Dashboard checks
    dash_html = client.get("/api/dashboard").text
    assert '"4": "$1,000.00"' in dash_html
    assert '"6": "$400.00"' in dash_html
    assert '"8": "$600.00"' in dash_html
    assert '"Follow Up On Transactions: ": 1' in dash_html
    assert '"Total Transactions: ": 8' in dash_html
    assert "$10,775.00" in dash_html
    assert "$1,850.00" in dash_html
    assert "Sanlam" not in dash_html
    assert "$-400.00" in dash_html or "-$400.00" in dash_html

    # 2. Native Reports checks
    inex_sum = client.get("/api/reports/native/income-vs-expenses").text
    assert "1,000.00" in inex_sum and "400.00" in inex_sum and "600.00" in inex_sum

    inex_mo = client.get("/api/reports/native/income-vs-expenses-monthly").text
    assert ym in inex_mo and "1,000.00" in inex_mo and "600.00" in inex_mo

    cat_sum = client.get("/api/reports/native/categories-summary").text
    assert "1,000.00" in cat_sum and "-400.00" in cat_sum and "600.00" in cat_sum

    cat_mo = client.get("/api/reports/native/categories-monthly").text
    assert "1,000.00" in cat_mo and "-400.00" in cat_mo

    payees_html = client.get("/api/reports/native/payees").text
    assert "Sanlam" not in payees_html
    assert "Glacier" not in payees_html
    assert "1,000.00" in payees_html and "-400.00" in payees_html

    forecast_html = client.get("/api/reports/native/forecast").text
    assert "[1000.0]" in forecast_html and "[400.0]" in forecast_html

    budget_cat = client.get("/api/reports/native/budget-category-summary").text
    assert "-400.00" in budget_cat

    budget_perf = client.get("/api/reports/native/budget-performance").text
    assert "-400.00" in budget_perf

    # Cash Flow starting balance excludes 32702 (+500 and -400 on acct 1 excluded, acct 10 is Investment)
    flow_html = client.get("/api/reports/native/cash-flow-monthly").text
    assert "10,750.00" in flow_html

    # Summary of Accounts Monthly still includes 32702 in Checking (10,775.00) and Investment cash (1,850.00)
    sa_mo = client.get("/api/reports/native/summary-accounts-monthly?view_mode=accounts").text
    assert "10,775.00" in sa_mo
    assert "1,850.00" in sa_mo

    # Transaction Details list & single card
    det_list = client.get("/api/reports/native/transaction-details?account=1").text
    assert "&lt; Glacier" in det_list
    assert "&lt; Deposit" in det_list
    assert "&gt; Sanlam" in det_list
    assert "&lt; Withdrawal" in det_list

    det_single = client.get("/api/reports/native/transaction-details?trans_id=3").text
    assert "&gt; Sanlam" in det_single
    assert "&lt; Withdrawal" in det_single

    # 3. Account Ledger UI cues & status filtering
    acct1_rows = client.get("/api/accounts/1/transactions").json()["rows"]
    row4 = next(r for r in acct1_rows if r["id"] == 4)
    assert row4["payee"] == "< Glacier"
    assert row4["status"] == "< "
    assert row4["status_raw"] == ""
    assert acct1_rows[-1]["balance"] == "10,775.00"

    acct1_unrec = client.get("/api/accounts/1/transactions?status=NONE").json()["rows"]
    assert [r["id"] for r in acct1_unrec] == [4]

    acct10_rows = client.get("/api/accounts/10/transactions").json()["rows"]
    row3 = next(r for r in acct10_rows if r["id"] == 3)
    row5 = next(r for r in acct10_rows if r["id"] == 5)
    assert row3["payee"] == "> Sanlam"
    assert row3["status"] == "< F"
    assert row3["status_raw"] == "F"
    assert row5["payee"] == "Fresh Market"
    assert row5["status"] == "< F"
    assert row5["status_raw"] == "F"
    assert acct10_rows[-1]["balance"] == "1,850.00"









