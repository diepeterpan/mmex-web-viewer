import os
import sqlite3
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.date_ranges import load_date_ranges
from app.db import open_mmb_readonly
from app.main import SESSIONS, app
from app.report_engine import render_grm_report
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


def test_date_ranges_db_and_default_fallback(auth_client):
    res = auth_client.get("/api/date-ranges")
    assert res.status_code == 200
    data = res.json()
    assert data["source"] == "database"
    assert data["financial_year"] == {"month": 4, "day": 1}
    names = {r["name"]: r for r in data["ranges"]}
    assert "Last 6 Months (DB Custom)" in names
    assert names["Current financial year"]["start_date"].endswith("-04-01")

    mem = sqlite3.connect(":memory:")
    mem.row_factory = sqlite3.Row
    default_data = load_date_ranges(mem)
    assert default_data["source"] == "default"
    assert len(default_data["ranges"]) == 28


def test_reports_listing_and_custom_reports(auth_client):
    reps = auth_client.get("/api/reports").json()
    assert "builtin" not in reps
    assert reps["standard_release"] == "v2.0.3"
    assert len(reps["standard"]) == 41
    assert len(reps["custom"]) == 6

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


def test_static_mmex_assets_and_memory_rewriting(auth_client):
    home = auth_client.get("/")
    assert home.status_code == 200
    assert 'href="/static/mmex.svg"' in home.text
    assert 'href="/static/mmex.ico"' in home.text
    assert 'href="/static/mmex.png"' in home.text
    assert 'src="/static/mmexlogo.png"' in home.text

    for asset in (
        "mmex.svg",
        "mmex.ico",
        "mmex.png",
        "mmexlogo.png",
        "master.css",
        "sorttable.js",
        "ChartNew.js",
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
