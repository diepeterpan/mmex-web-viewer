import sqlite3
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.date_ranges import evaluate_range_label, load_date_ranges
from app.db import open_mmb_readonly
from app.main import SESSIONS, app
from app.report_engine import render_grm_report
from app.settings import format_mmex_date, load_db_settings
from script.create_sample_db import create_sample_db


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
    assert app.version == version_path.read_text(encoding="utf-8").strip()


def test_auth_lifecycle(sample_mmb):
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


def test_sqlcipher_v3_fallback(tmp_path, monkeypatch):
    mmb_v3 = tmp_path / "test_v3.mmb"
    create_sample_db(str(mmb_v3), "v3pass", compat=3, force=True)
    monkeypatch.setenv("MMB_PATH", str(mmb_v3))
    with open_mmb_readonly("v3pass") as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM ACCOUNTLIST_V1")
        assert cur.fetchone()[0] == 4


def test_db_settings_loading_and_fallbacks(sample_mmb):
    # 1. Populated MMEX database settings
    with open_mmb_readonly("demo1234") as conn:
        s = load_db_settings(conn)
        assert s["username"] == "Demo Household"
        assert s["date_format"] == "%d/%m/%Y"
        assert s["financial_year"] == {"month": 4, "day": 1}
        assert s["reporting_first_day"] == 1
        assert s["reporting_first_weekday"] == "Mon"
        assert s["reporting_first_weekday_idx"] == 0
        assert s["hidden_reports"] == ["SVG Fruit Collection"]
        assert s["base_currency"]["PFX_SYMBOL"] == "$"
        assert s["html_scale"] == 100
        assert any(item["INFONAME"] == "DATEFORMAT" for item in s["infotable_loop"])

    # 2. Empty DB defaults (matches MMEX PrefModel.cpp: FY month=7, ISO date, Mon, scale=100)
    empty = sqlite3.connect(":memory:")
    empty.row_factory = sqlite3.Row
    s_empty = load_db_settings(empty)
    assert s_empty["financial_year"] == {"month": 7, "day": 1}
    assert s_empty["date_format"] == "%Y-%m-%d"
    assert s_empty["reporting_first_day"] == 1
    assert s_empty["reporting_first_weekday"] == "Mon"
    assert s_empty["hidden_reports"] == []
    assert s_empty["html_scale"] == 100

    # 3. Malformed / out-of-range settings fallback safely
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

    # 4. format_mmex_date helper
    assert format_mmex_date("2026-12-27", "%d/%m/%Y") == "27/12/2026"
    assert format_mmex_date("2026-12-27", "%b %d, %Y") == "Dec 27, 2026"
    assert format_mmex_date("not-a-date", "%d/%m/%Y") == "not-a-date"
    assert format_mmex_date("", "%d/%m/%Y") == ""


def test_date_ranges_db_defaults_and_custom_anchors(auth_client):
    res = auth_client.get("/api/date-ranges")
    assert res.status_code == 200
    data = res.json()
    assert data["source"] == "database"
    assert data["financial_year"] == {"month": 4, "day": 1}
    assert data["date_format"] == "%d/%m/%Y"
    assert data["reporting_first_day"] == 1
    assert data["reporting_first_weekday"] == "Mon"
    names = {r["name"]: r for r in data["ranges"]}
    assert "Last 6 Months (DB Custom)" in names
    assert names["Current financial year"]["start_date"].endswith("-04-01")

    # Default 28-preset fallback (FY defaults to July 1)
    mem = sqlite3.connect(":memory:")
    mem.row_factory = sqlite3.Row
    default_data = load_date_ranges(mem)
    assert default_data["source"] == "default"
    assert default_data["financial_year"] == {"month": 7, "day": 1}
    assert len(default_data["ranges"]) == 28

    # Custom REPORTING_FIRSTDAY=15 & REPORTING_FIRST_WEEKDAY=Sun (6)
    ref = date(2026, 5, 10)  # Sunday
    assert evaluate_range_label("M", today=ref, cal_day=15) == ("2026-04-15", "2026-05-14")
    assert evaluate_range_label("W", today=ref, first_weekday=6) == ("2026-05-10", "2026-05-16")
    assert evaluate_range_label("W", today=ref, first_weekday=0) == ("2026-05-04", "2026-05-10")
    assert evaluate_range_label("Y F", today=ref, fy_month=7, fy_day=1) == ("2025-07-01", "2026-06-30")
    assert evaluate_range_label("T .. A, -1 Y", today=ref) == ("2025-05-10", "")


def test_api_settings_and_reports_filtering(auth_client):
    s = auth_client.get("/api/settings").json()
    assert s["username"] == "Demo Household"
    assert s["date_format"] == "%d/%m/%Y"
    assert s["base_currency"]["PFX_SYMBOL"] == "$"

    reps = auth_client.get("/api/reports").json()
    assert "builtin" not in reps
    assert reps["standard_release"] == "v2.0.3"
    # 41 synced reports minus 1 hidden via INFOTABLE_V1.HIDDEN_REPORTS ("SVG Fruit Collection")
    assert len(reps["standard"]) == 40
    assert all(r["name"] != "SVG Fruit Collection" for r in reps["standard"])

    # Active REPORT_V1 only (7 seeded, 1 has ACTIVE=0 -> 6 returned); ungrouped keeps GROUPNAME == ""
    assert len(reps["custom"]) == 6
    names = {r["REPORTNAME"]: r["GROUPNAME"] for r in reps["custom"]}
    assert "Archived Inactive Report" not in names
    assert names["Quick Account Snapshot"] == ""

    for rid in range(1, 7):
        r = auth_client.get(f"/api/reports/custom/{rid}")
        assert r.status_code == 200

    r5 = auth_client.get("/api/reports/custom/5")
    assert "Subtotal — Deposits" in r5.text
    assert "GRAND TOTAL (Net Flow):" in r5.text
    assert "Transactions: 37" in r5.text

    today = date.today()
    month_start = today.replace(day=1).isoformat()
    month_end = today.isoformat()
    r5_month = auth_client.get(
        f"/api/reports/custom/5?begin_date={month_start}&end_date={month_end}"
    )
    assert r5_month.status_code == 200
    assert "Transactions: 6" in r5_month.text
    # BEGIN_DATE / END_DATE formatted with INFOTABLE_V1 DATEFORMAT (%d/%m/%Y)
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
    assert "zoom: 115%;" in out


def test_standard_reports_and_missing_table_graceful_error(auth_client):
    ab = auth_client.get("/api/reports/standard/Account__AccountBalances")
    assert ab.status_code == 200
    assert "Main Checking" in ab.text

    er = auth_client.get("/api/reports/standard/Income_Expenses__ExpenseAndRevenueByMonth")
    assert er.status_code == 200
    assert "Expense And Revenue By Month" in er.text

    # Asset__AssetsSummary queries ASSETS_V1 (not in minimal sample DB) -> clean HTML error
    asset_res = auth_client.get("/api/reports/standard/Asset__AssetsSummary")
    assert asset_res.status_code == 200
    assert "could not be rendered" in asset_res.text


def test_static_mmex_assets_icons_tree_and_memory_rewriting(auth_client):
    home = auth_client.get("/")
    assert home.status_code == 200
    assert 'href="/static/mmex.svg"' in home.text
    assert 'href="/static/mmex.ico"' in home.text
    assert 'href="/static/mmex.png"' in home.text
    assert 'src="/static/mmexlogo.png"' in home.text
    assert "General Report Manager" in home.text
    assert "/static/icons/PIE_CHART.svg" in home.text
    assert "/static/icons/NAV_GRM.svg" in home.text
    assert "details.tree-root" in home.text

    for asset in (
        "mmex.svg",
        "mmex.ico",
        "mmex.png",
        "mmexlogo.png",
        "master.css",
        "sorttable.js",
        "ChartNew.js",
        "icons/PIE_CHART.svg",
        "icons/NAV_GRM.svg",
        "icons/SAVINGS_NORMAL.svg",
        "icons/ASSET_NORMAL.svg",
        "icons/BUDGET.svg",
        "icons/CATEGORY.svg",
        "icons/CURR.svg",
        "icons/PAYEE.svg",
        "icons/STOCKS_NORMAL.svg",
        "icons/ALLTRANSACTIONS.svg",
        "icons/OTHERS.svg",
    ):
        res = auth_client.get(f"/static/{asset}")
        assert res.status_code == 200, f"Failed to load /static/{asset}"

    ab = auth_client.get("/api/reports/standard/Account__AccountBalances")
    assert ab.status_code == 200
    assert "memory:" not in ab.text
    assert "/static/master.css" in ab.text
    assert "/static/ChartNew.js" in ab.text
    assert "/static/sorttable.js" in ab.text


def test_lua_sandbox_blocks_dangerous_globals(sample_mmb):
    with open_mmb_readonly("demo1234") as conn:
        for snippet in (
            'function handle_record(r) os.execute("echo nope") end',
            'function handle_record(r) io.open("/etc/passwd") end',
            'function handle_record(r) require("os") end',
        ):
            with pytest.raises(Exception):
                render_grm_report(conn, "SELECT 1 AS X", snippet, "")
