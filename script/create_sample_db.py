#!/usr/bin/env python3
"""Generate an encrypted, MMEX-compliant sample database.mmb for development and testing."""

import argparse
import json
import os
import sqlite3
import sys
import zipfile
from datetime import date, timedelta
from pathlib import Path
from sqlcipher3 import dbapi2 as sqlcipher


def _months_ago(base: date, months: int, day: int) -> str:
    year = base.year
    month = base.month - months
    while month <= 0:
        month += 12
        year -= 1
    while month > 12:
        month -= 12
        year += 1
    clamped_day = min(day, 28)
    return date(year, month, clamped_day).isoformat()


SCHEMA_SQL = """
CREATE TABLE CURRENCYFORMATS_V1 (
    CURRENCYID integer primary key,
    CURRENCYNAME TEXT COLLATE NOCASE NOT NULL UNIQUE,
    PFX_SYMBOL TEXT,
    SFX_SYMBOL TEXT,
    DECIMAL_POINT TEXT,
    GROUP_SEPARATOR TEXT,
    UNIT_NAME TEXT COLLATE NOCASE,
    CENT_NAME TEXT COLLATE NOCASE,
    SCALE integer,
    BASECONVRATE numeric,
    CURRENCY_SYMBOL TEXT COLLATE NOCASE NOT NULL UNIQUE,
    CURRENCY_TYPE TEXT NOT NULL
);

CREATE TABLE CURRENCYHISTORY_V1 (
    CURRHISTID INTEGER PRIMARY KEY,
    CURRENCYID INTEGER NOT NULL,
    CURRDATE TEXT NOT NULL,
    CURRVALUE NUMERIC NOT NULL,
    CURRUPDTYPE INTEGER,
    UNIQUE(CURRENCYID, CURRDATE)
);

CREATE TABLE ACCOUNTLIST_V1 (
    ACCOUNTID integer primary key,
    ACCOUNTNAME TEXT COLLATE NOCASE NOT NULL UNIQUE,
    ACCOUNTTYPE TEXT NOT NULL,
    ACCOUNTNUM TEXT,
    STATUS TEXT NOT NULL,
    NOTES TEXT,
    HELDAT TEXT,
    WEBSITE TEXT,
    CONTACTINFO TEXT,
    ACCESSINFO TEXT,
    INITIALBAL numeric,
    INITIALDATE TEXT,
    FAVORITEACCT TEXT NOT NULL,
    CURRENCYID integer NOT NULL,
    STATEMENTLOCKED integer,
    STATEMENTDATE TEXT,
    MINIMUMBALANCE numeric,
    CREDITLIMIT numeric,
    INTERESTRATE numeric,
    PAYMENTDUEDATE text,
    MINIMUMPAYMENT numeric
);

CREATE TABLE CATEGORY_V1 (
    CATEGID INTEGER PRIMARY KEY,
    CATEGNAME TEXT NOT NULL COLLATE NOCASE,
    ACTIVE INTEGER,
    PARENTID INTEGER,
    UNIQUE(CATEGNAME, PARENTID)
);

CREATE TABLE PAYEE_V1 (
    PAYEEID integer primary key,
    PAYEENAME TEXT COLLATE NOCASE NOT NULL UNIQUE,
    CATEGID integer,
    NUMBER TEXT,
    WEBSITE TEXT,
    NOTES TEXT,
    ACTIVE integer,
    PATTERN TEXT
);

CREATE TABLE CHECKINGACCOUNT_V1 (
    TRANSID integer primary key,
    ACCOUNTID integer NOT NULL,
    TOACCOUNTID integer,
    PAYEEID integer NOT NULL,
    TRANSCODE TEXT NOT NULL,
    TRANSAMOUNT numeric NOT NULL,
    STATUS TEXT,
    TRANSACTIONNUMBER TEXT,
    NOTES TEXT,
    CATEGID integer,
    TRANSDATE TEXT,
    LASTUPDATEDTIME TEXT,
    DELETEDTIME TEXT,
    FOLLOWUPID integer,
    TOTRANSAMOUNT numeric,
    COLOR integer DEFAULT -1
);

CREATE TABLE REPORT_V1 (
    REPORTID integer not null primary key,
    REPORTNAME TEXT COLLATE NOCASE NOT NULL UNIQUE,
    GROUPNAME TEXT COLLATE NOCASE,
    ACTIVE integer,
    SQLCONTENT TEXT,
    LUACONTENT TEXT,
    TEMPLATECONTENT TEXT,
    DESCRIPTION TEXT
);

CREATE TABLE INFOTABLE_V1 (
    INFOID integer not null primary key,
    INFONAME TEXT COLLATE NOCASE NOT NULL UNIQUE,
    INFOVALUE TEXT NOT NULL
);

CREATE TABLE SETTING_V1 (
    SETTINGID integer not null primary key,
    SETTINGNAME TEXT COLLATE NOCASE NOT NULL UNIQUE,
    SETTINGVALUE TEXT
);

CREATE TABLE BILLSDEPOSITS_V1 (
    BDID integer primary key,
    ACCOUNTID integer NOT NULL,
    TOACCOUNTID integer,
    PAYEEID integer NOT NULL,
    TRANSCODE TEXT NOT NULL,
    TRANSAMOUNT numeric NOT NULL,
    STATUS TEXT,
    TRANSACTIONNUMBER TEXT,
    NOTES TEXT,
    CATEGID integer,
    TRANSDATE TEXT,
    FOLLOWUPID integer,
    TOTRANSAMOUNT numeric,
    REPEATS integer,
    NEXTOCCURRENCEDATE TEXT,
    NUMOCCURRENCES integer,
    COLOR integer DEFAULT -1
);

CREATE TABLE SPLITTRANSACTIONS_V1 (
    SPLITTRANSID integer primary key,
    TRANSID integer NOT NULL,
    CATEGID integer,
    SPLITTRANSAMOUNT numeric,
    NOTES TEXT
);

CREATE TABLE BUDGETSPLITTRANSACTIONS_V1 (
    SPLITTRANSID integer primary key,
    TRANSID integer NOT NULL,
    CATEGID integer,
    SPLITTRANSAMOUNT numeric,
    NOTES TEXT
);

CREATE TABLE TAG_V1 (
    TAGID integer primary key,
    TAGNAME TEXT COLLATE NOCASE NOT NULL UNIQUE,
    ACTIVE integer DEFAULT 1
);

CREATE TABLE TAGLINK_V1 (
    TAGLINKID integer primary key,
    REFTYPE TEXT NOT NULL,
    REFID integer NOT NULL,
    TAGID integer NOT NULL
);

CREATE TABLE FIELD_V1 (
    FIELDID integer primary key,
    REFTYPE TEXT NOT NULL,
    DESCRIPTION TEXT COLLATE NOCASE,
    TYPE TEXT NOT NULL,
    PROPERTIES TEXT NOT NULL
);

CREATE TABLE FIELDVALUE_V1 (
    FIELDVALUEID integer primary key,
    FIELDID integer NOT NULL,
    REFID integer NOT NULL,
    CONTENT TEXT
);

CREATE TABLE CUSTOMFIELDDATA_V1 (
    FIELDATADID integer not null primary key,
    FIELDID integer not null,
    REFID integer not null,
    CONTENT TEXT
);

CREATE TABLE STOCK_V1 (
    STOCKID integer primary key,
    HELDAT integer,
    PURCHASEDATE TEXT NOT NULL,
    STOCKNAME TEXT COLLATE NOCASE NOT NULL,
    SYMBOL TEXT,
    NUMSHARES numeric,
    PURCHASEPRICE numeric NOT NULL,
    NOTES TEXT,
    CURRENTPRICE numeric NOT NULL,
    VALUE numeric,
    COMMISSION numeric
);

CREATE TABLE STOCKHISTORY_V1 (
    HISTID integer primary key,
    SYMBOL TEXT NOT NULL,
    DATE TEXT NOT NULL,
    VALUE numeric NOT NULL,
    UPDTYPE integer,
    UNIQUE(SYMBOL, DATE)
);

CREATE TABLE SHAREINFO_V1 (
    SHAREINFOID integer NOT NULL primary key,
    CHECKINGACCOUNTID integer NOT NULL,
    SHARENUMBER numeric,
    SHAREPRICE numeric,
    SHARECOMMISSION numeric,
    SHARELOT TEXT
);

CREATE TABLE TRANSLINK_V1 (
    TRANSLINKID integer NOT NULL primary key,
    CHECKINGACCOUNTID integer NOT NULL,
    LINKTYPE TEXT NOT NULL,
    LINKRECORDID integer NOT NULL
);

CREATE TABLE ASSETS_V1 (
    ASSETID integer primary key,
    STARTDATE TEXT NOT NULL,
    ASSETNAME TEXT COLLATE NOCASE NOT NULL,
    ASSETSTATUS TEXT,
    CURRENCYID integer,
    VALUECHANGEMODE TEXT,
    VALUE numeric,
    VALUECHANGE TEXT,
    NOTES TEXT,
    VALUECHANGERATE numeric,
    ASSETTYPE TEXT
);
"""


def import_grm_file(conn, grm_path: Path, group_name: str = "") -> int:
    """Import an MMEX-exported .grm/.zip report mirroring GeneralReportManager::importReport() & openZipFile()."""
    sql_content = ""
    lua_content = ""
    htt_content = ""
    txt_parts: list[str] = []

    with zipfile.ZipFile(grm_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name_lower = info.filename.lower()
            text = zf.read(info).decode("utf-8", errors="replace")
            if name_lower.endswith(".sql"):
                sql_content = text
            elif name_lower.endswith(".lua"):
                lua_content = text
            elif name_lower.endswith((".txt", ".html")):
                txt_parts.append(text)
            elif name_lower.endswith(".htt"):
                htt_content += text

    report_name = Path(grm_path).stem
    description = "".join(txt_parts).strip() or "New Report"
    cur = conn.cursor()
    cur.execute("SELECT REPORTID FROM REPORT_V1 WHERE REPORTNAME = ? LIMIT 1", (report_name,))
    row = cur.fetchone()
    if row is not None:
        rid = int(row[0])
        cur.execute(
            """
            UPDATE REPORT_V1
            SET GROUPNAME = ?, ACTIVE = 1, SQLCONTENT = ?, LUACONTENT = ?,
                TEMPLATECONTENT = ?, DESCRIPTION = ?
            WHERE REPORTID = ?
            """,
            (group_name, sql_content, lua_content, htt_content, description, rid),
        )
        return rid

    cur.execute(
        """
        INSERT INTO REPORT_V1 (
            REPORTNAME, GROUPNAME, ACTIVE, SQLCONTENT, LUACONTENT, TEMPLATECONTENT, DESCRIPTION
        ) VALUES (?, ?, 1, ?, ?, ?, ?)
        """,
        (report_name, group_name, sql_content, lua_content, htt_content, description),
    )
    return int(cur.lastrowid)


def create_sample_db(output_path: str, password: str, compat: int = 4, force: bool = False) -> None:
    if os.path.exists(output_path):
        if not force:
            raise FileExistsError(
                f"'{output_path}' already exists. Pass --force (or use script/reset_sample_db.sh) to overwrite it."
            )
        os.remove(output_path)

    parent_dir = os.path.dirname(os.path.abspath(output_path))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    escaped_pw = password.replace("'", "''")
    conn = sqlcipher.connect(output_path)
    try:
        cur = conn.cursor()
        cur.execute(f"PRAGMA key = '{escaped_pw}';")
        if compat == 3:
            cur.execute("PRAGMA cipher_compatibility = 3;")

        cur.executescript(SCHEMA_SQL)
        cur.execute("PRAGMA user_version = 21;")

        # Currency
        cur.execute(
            """
            INSERT INTO CURRENCYFORMATS_V1 (
                CURRENCYID, CURRENCYNAME, PFX_SYMBOL, SFX_SYMBOL, DECIMAL_POINT,
                GROUP_SEPARATOR, UNIT_NAME, CENT_NAME, SCALE, BASECONVRATE,
                CURRENCY_SYMBOL, CURRENCY_TYPE
            ) VALUES (1, 'US Dollar', '$', '', '.', ',', 'Dollar', 'Cent', 100, 1.0, '$', 'Fiat')
            """
        )

        # Accounts (Bank, Credit Card, Cash, Term + 1 Closed)
        accounts = [
            (1, "Main Checking", "Checking", "CHK-1001", "Open", 2500.00, "TRUE", 1, 0.0),
            (2, "High-Yield Savings", "Checking", "SAV-2001", "Open", 10000.00, "TRUE", 1, 0.0),
            (3, "Everyday Rewards & Cashback", "Credit Card", "CC-3001", "Open", -350.00, "FALSE", 1, 5000.00),
            (4, "Old Checking", "Checking", "CHK-0001", "Closed", 999.00, "FALSE", 1, 0.0),
            (5, "Petty Cash", "Cash", "CASH-01", "Open", 250.00, "FALSE", 1, 0.0),
            (6, "12-Month Fixed Term", "Term", "TERM-01", "Open", 15000.00, "FALSE", 1, 0.0),
            (7, "Travel Platinum Card", "Credit Card", "CC-7001", "Open", -820.00, "TRUE", 1, 12000.00),
            (8, "Travel Wallet", "Cash", "CASH-02", "Open", 400.00, "FALSE", 1, 0.0),
            (9, "Home Mortgage", "Loan", "LOAN-9001", "Open", -185000.00, "FALSE", 1, 0.0),
            (10, "Global Equity Portfolio", "Investment", "INV-1001", "Open", 1200.00, "TRUE", 1, 0.0),
            (11, "Employee Share Plan", "Shares", "SHR-1101", "Open", 3500.00, "FALSE", 1, 0.0),
            (12, "Vehicle Asset Ledger", "Asset", "AST-1201", "Open", 18000.00, "FALSE", 1, 0.0),
        ]
        cur.executemany(
            """
            INSERT INTO ACCOUNTLIST_V1 (
                ACCOUNTID, ACCOUNTNAME, ACCOUNTTYPE, ACCOUNTNUM, STATUS,
                INITIALBAL, INITIALDATE, FAVORITEACCT, CURRENCYID, CREDITLIMIT
            ) VALUES (?, ?, ?, ?, ?, ?, '2024-01-01', ?, ?, ?)
            """,
            accounts,
        )

        # Categories (top-level PARENTID=-1 + subcategories)
        categories = [
            (1, "Income", 1, -1),
            (2, "Salary", 1, 1),
            (3, "Food", 1, -1),
            (4, "Groceries", 1, 3),
            (5, "Dining", 1, 3),
            (6, "Housing", 1, -1),
            (7, "Rent", 1, 6),
            (8, "Utilities", 1, 6),
            (9, "Transfer", 1, -1),
            (16, "Fixed", 1, -1),
            (17, "Variable", 1, -1),
            (20, "Internet & Fibre", 1, 16),
            (21, "Insurance", 1, 16),
            (22, "Rates & Levies", 1, 16),
            (23, "Electricity", 1, 17),
            (24, "Fuel", 1, 17),
            (25, "Dining Out", 1, 17),
            (35, "Excluded Fixed", 1, 16),
        ]
        cur.executemany(
            "INSERT INTO CATEGORY_V1 (CATEGID, CATEGNAME, ACTIVE, PARENTID) VALUES (?, ?, ?, ?)",
            categories,
        )

        # Payees
        payees = [
            (1, "Acme Corp", 2, 1),
            (2, "Metro Apartments", 7, 1),
            (3, "Fresh Market", 4, 1),
            (4, "City Power & Light", 8, 1),
            (5, "Corner Bistro", 5, 1),
            (6, "Internal Transfer", 9, 1),
        ]
        cur.executemany(
            "INSERT INTO PAYEE_V1 (PAYEEID, PAYEENAME, CATEGID, ACTIVE) VALUES (?, ?, ?, ?)",
            payees,
        )

        # 12 months of transactions + voided + >12 months + splits + tags + colors + statuses + future
        today = date.today()
        txns = []
        tid = 1
        salary_tids = []
        rent_tids = []
        dining_tids = []
        for m in range(11, -1, -1):
            # Salary deposit into Main Checking
            salary_tids.append(tid)
            txns.append((tid, 1, -1, 1, "Deposit", 4200.00, "R", "Monthly salary", 2, _months_ago(today, m, 1), 4200.00, "", 2))
            tid += 1
            # Rent withdrawal from Main Checking
            rent_tids.append(tid)
            txns.append((tid, 1, -1, 2, "Withdrawal", 1450.00, "R", "Monthly rent", 7, _months_ago(today, m, 3), 1450.00, f"RENT-{m+1:02d}", 3))
            tid += 1
            # Utilities withdrawal from Main Checking
            txns.append((tid, 1, -1, 4, "Withdrawal", 165.40 + m * 5, "R" if m > 0 else "F", "Electric & water", 8, _months_ago(today, m, 8), 165.40 + m * 5, "UTIL", 4 if m == 0 else -1))
            tid += 1
            # Groceries on Everyday Rewards Credit Card
            txns.append((tid, 3, -1, 3, "Withdrawal", 310.25 + m * 12, "R" if m > 0 else "", "Weekly groceries", 4, _months_ago(today, m, 12), 310.25 + m * 12, "POS", -1))
            tid += 1
            # Dining on Credit Card
            dining_tids.append(tid)
            txns.append((tid, 3, -1, 5, "Withdrawal", 88.50 + m * 4, "R" if m > 1 else "", "Dinner out", 5, _months_ago(today, m, 18), 88.50 + m * 4, "", 5 if m == 0 else -1))
            tid += 1
            # Transfer from Main Checking -> High-Yield Savings
            txns.append((tid, 1, 2, 6, "Transfer", 500.00, "R", "Monthly savings", 9, _months_ago(today, m, 20), 500.00, "XFER", -1))
            tid += 1
            # Quarterly Term interest & Travel Platinum activity
            if m % 3 == 0:
                txns.append((tid, 6, -1, 1, "Deposit", 62.50, "R", "Term interest credit", 2, _months_ago(today, m, 1), 62.50, "INT", 2))
                tid += 1
            if m % 2 == 0:
                txns.append((tid, 7, -1, 5, "Withdrawal", 145.00 + m * 5, "R", "Travel dining & lounge", 5, _months_ago(today, m, 14), 145.00 + m * 5, "TRV", 6))
                tid += 1

        # Voided & Duplicate transactions (void excluded by built-in reports)
        txns.append((tid, 1, -1, 1, "Deposit", 9999.00, "V", "Voided duplicate", 2, _months_ago(today, 0, 5), 9999.00, "VOID", 1))
        tid += 1
        txns.append((tid, 1, -1, 3, "Withdrawal", 42.00, "D", "Duplicate grocery swipe", 4, _months_ago(today, 0, 6), 42.00, "DUP", -1))
        tid += 1

        # >12 months old transaction (must be excluded by 12-month cash-flow)
        txns.append((tid, 1, -1, 1, "Deposit", 1200.00, "R", "Old bonus", 2, _months_ago(today, 15, 10), 1200.00, "BON", -1))
        tid += 1

        # ISO-timestamped split transaction (1 month ago) to exercise substr(TRANSDATE,1,10) & SPLITTRANSACTIONS_V1
        split_tid = tid
        txns.append((split_tid, 1, -1, 3, "Withdrawal", 95.00, "R", "Split groceries & utilities", -1, f"{_months_ago(today, 1, 12)}T14:30:00", 95.00, "SPL-01", 7))
        tid += 1
        # Cash & Travel Wallet transactions + future-dated Checking transaction
        txns.append((tid, 5, -1, 5, "Withdrawal", 18.50, "R", "Coffee & snacks", 5, f"{_months_ago(today, 0, 5)}T09:15:00", 18.50, "", -1))
        tid += 1
        txns.append((tid, 8, -1, 3, "Withdrawal", 34.00, "", "Airport snacks", 4, _months_ago(today, 0, 7), 34.00, "", -1))
        tid += 1
        txns.append((tid, 1, -1, 4, "Withdrawal", 175.00, "", "Scheduled upcoming utility", 8, _months_ago(today, -1, 5), 175.00, "FUT", -1))

        cur.executemany(
            """
            INSERT INTO CHECKINGACCOUNT_V1 (
                TRANSID, ACCOUNTID, TOACCOUNTID, PAYEEID, TRANSCODE,
                TRANSAMOUNT, STATUS, NOTES, CATEGID, TRANSDATE, TOTRANSAMOUNT,
                TRANSACTIONNUMBER, COLOR
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            txns,
        )

        cur.executemany(
            "INSERT INTO SPLITTRANSACTIONS_V1 (SPLITTRANSID, TRANSID, CATEGID, SPLITTRANSAMOUNT, NOTES) VALUES (?, ?, ?, ?, ?)",
            [
                (1, split_tid, 4, 65.00, "Groceries portion"),
                (2, split_tid, 8, 30.00, "Utilities portion"),
            ],
        )

        cur.executemany(
            "INSERT INTO TAG_V1 (TAGID, TAGNAME, ACTIVE) VALUES (?, ?, 1)",
            [
                (1, "Essential"),
                (2, "Tax"),
                (3, "Reimbursable"),
                (4, "Recurring"),
            ],
        )
        cur.executemany(
            "INSERT INTO TAGLINK_V1 (TAGLINKID, REFTYPE, REFID, TAGID) VALUES (?, ?, ?, ?)",
            [
                (1, "Transaction", split_tid, 1),
                (2, "Transaction", split_tid, 3),
                (3, "Transaction", salary_tids[-1], 2),
                (4, "Transaction", rent_tids[-1], 1),
                (5, "Transaction", dining_tids[-1], 3),
                (6, "RecurringTransaction", 1, 4),
                (7, "RecurringTransaction", 2, 1),
            ],
        )
        cur.executemany(
            "INSERT INTO FIELD_V1 (FIELDID, REFTYPE, DESCRIPTION, TYPE, PROPERTIES) VALUES (?, ?, ?, 'String', '{}')",
            [
                (1, "Transaction", "ReceiptRef"),
                (2, "RecurringTransaction", "ContractNo"),
            ],
        )
        cur.executemany(
            "INSERT INTO FIELDVALUE_V1 (FIELDVALUEID, FIELDID, REFID, CONTENT) VALUES (?, ?, ?, ?)",
            [
                (1, 1, split_tid, "RCPT-2026-089"),
                (2, 1, rent_tids[-1], "LEASE-1001"),
                (3, 2, 2, "APT-2026-LEASE"),
            ],
        )

        # Sample Fixed (parentid=16) & Variable (parentid=17) transactions + CUSTOMFIELDDATA_V1
        # for the exported "Fixed vs Variable Trends.grm" report (months 2..7 ago).
        fv_tid = 5000
        fv_cf_id = 1
        fv_split_id = 100
        fv_txns = []
        fv_splits = []
        fv_custom_fields = []
        for m_off in range(7, 1, -1):
            d_str = _months_ago(today, m_off, 15)
            ym_label = d_str[:7]
            fv_txns.append((fv_tid, 1, -1, 4, "Withdrawal", 79.00, "R", "Fibre internet", 20, d_str, 79.00, f"FX-{m_off}A", -1, ""))
            fv_custom_fields.append((fv_cf_id, 1, fv_tid, ym_label))
            fv_tid += 1
            fv_cf_id += 1

            fv_txns.append((fv_tid, 1, -1, 2, "Withdrawal", 145.00 + (m_off % 2) * 10.0, "R", "Home insurance", 21, d_str, 145.00 + (m_off % 2) * 10.0, f"FX-{m_off}B", -1, ""))
            fv_custom_fields.append((fv_cf_id, 1, fv_tid, ym_label))
            fv_tid += 1
            fv_cf_id += 1

            elec_amt = 110.00 + m_off * 12.0
            fv_txns.append((fv_tid, 1, -1, 4, "Withdrawal", elec_amt, "R", "Monthly electricity", 23, d_str, elec_amt, f"VR-{m_off}A", -1, ""))
            fv_custom_fields.append((fv_cf_id, 1, fv_tid, ym_label))
            fv_tid += 1
            fv_cf_id += 1

            fuel_amt = 85.00 + (m_off % 3) * 15.0
            fv_txns.append((fv_tid, 1, -1, 5, "Withdrawal", fuel_amt, "R", "Fuel fill-up", 24, d_str, fuel_amt, f"VR-{m_off}B", -1, ""))
            fv_custom_fields.append((fv_cf_id, 1, fv_tid, ym_label))
            fv_tid += 1
            fv_cf_id += 1

            fv_txns.append((fv_tid, 1, -1, 3, "Withdrawal", 130.00, "R", "Rates & dining split", -1, d_str, 130.00, f"SP-{m_off}", -1, ""))
            fv_splits.append((fv_split_id, fv_tid, 22, 90.00, "Rates portion"))
            fv_splits.append((fv_split_id + 1, fv_tid, 25, 40.00, "Dining portion"))
            fv_custom_fields.append((fv_cf_id, 1, fv_tid, ym_label))
            fv_tid += 1
            fv_split_id += 2
            fv_cf_id += 1

        d_ref = _months_ago(today, 3, 20)
        fv_txns.append((fv_tid, 1, -1, 2, "Deposit", 25.00, "R", "Insurance rebate", 21, d_ref, 25.00, "REB-01", -1, ""))
        fv_custom_fields.append((fv_cf_id, 1, fv_tid, d_ref[:7]))
        fv_tid += 1
        fv_cf_id += 1

        fv_txns.append((fv_tid, 1, -1, 4, "Withdrawal", 50.00, "R", "Excluded category item", 35, d_ref, 50.00, "EXC-01", -1, ""))
        fv_custom_fields.append((fv_cf_id, 1, fv_tid, d_ref[:7]))

        cur.executemany(
            """
            INSERT INTO CHECKINGACCOUNT_V1 (
                TRANSID, ACCOUNTID, TOACCOUNTID, PAYEEID, TRANSCODE,
                TRANSAMOUNT, STATUS, NOTES, CATEGID, TRANSDATE, TOTRANSAMOUNT,
                TRANSACTIONNUMBER, COLOR, DELETEDTIME
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            fv_txns,
        )
        cur.executemany(
            "INSERT INTO SPLITTRANSACTIONS_V1 (SPLITTRANSID, TRANSID, CATEGID, SPLITTRANSAMOUNT, NOTES) VALUES (?, ?, ?, ?, ?)",
            fv_splits,
        )
        cur.executemany(
            "INSERT INTO CUSTOMFIELDDATA_V1 (FIELDATADID, FIELDID, REFID, CONTENT) VALUES (?, ?, ?, ?)",
            fv_custom_fields,
        )

        # Sample Loan, Investment (Stock + Cash Ledger + Trades), Shares, and Assets data
        cur.executemany(
            """
            INSERT INTO CHECKINGACCOUNT_V1 (
                TRANSID, ACCOUNTID, TOACCOUNTID, PAYEEID, TRANSCODE, TRANSAMOUNT,
                STATUS, TRANSACTIONNUMBER, NOTES, CATEGID, TRANSDATE, FOLLOWUPID,
                TOTRANSAMOUNT, COLOR
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, -1, ?, 0)
            """,
            [
                (9001, 1, 9, 6, "Transfer", 1250.00, "R", "MTG-01", "Monthly mortgage principal", 9, (today - timedelta(days=10)).isoformat(), 1250.00),
                (9002, 10, -1, 1, "Deposit", 240.00, "R", "DIV-01", "Quarterly stock dividend", 1, (today - timedelta(days=8)).isoformat(), 240.00),
                (9003, 10, 32701, 6, "Withdrawal", 3010.00, "R", "BUY-AAPL", "Buy 20 AAPL @ 150", 9, (today - timedelta(days=60)).isoformat(), 3010.00),
                (9004, 10, -1, 6, "Deposit", 895.00, "R", "SELL-AAPL", "Sell 5 AAPL @ 180", 9, (today - timedelta(days=15)).isoformat(), 895.00),
                (9005, 11, -1, 1, "Deposit", 500.00, "R", "ESP-01", "Employee share purchase", 1, (today - timedelta(days=12)).isoformat(), 500.00),
                (9006, 1, 32702, 6, "Withdrawal", 5000.00, "R", "AST-UPG", "Home solar upgrade", 6, (today - timedelta(days=45)).isoformat(), 5000.00),
            ],
        )

        # Sample Deleted Transactions (with UTC DELETEDTIME & LASTUPDATEDTIME) for Deleted Transactions viewer
        cur.executemany(
            """
            INSERT INTO CHECKINGACCOUNT_V1 (
                TRANSID, ACCOUNTID, TOACCOUNTID, PAYEEID, TRANSCODE, TRANSAMOUNT,
                STATUS, TRANSACTIONNUMBER, NOTES, CATEGID, TRANSDATE, FOLLOWUPID,
                TOTRANSAMOUNT, COLOR, LASTUPDATEDTIME, DELETEDTIME
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, -1, ?, ?, ?, ?)
            """,
            [
                (9601, 1, -1, 2, "Withdrawal", 42.50, "", "DEL-101", "Accidental duplicate coffee entry", 1, (today - timedelta(days=3)).isoformat(), 42.50, 1, (today - timedelta(days=3)).isoformat() + "T10:15:30", (today - timedelta(days=2)).isoformat() + "T09:15:30"),
                (9602, 2, -1, 1, "Deposit", 180.00, "R", "DEL-102", "Reversed rebate entry", 2, (today - timedelta(days=5)).isoformat(), 180.00, 0, (today - timedelta(days=2)).isoformat() + "T11:20:00", (today - timedelta(days=1)).isoformat() + "T14:40:05"),
                (9603, 1, 2, 6, "Transfer", 250.00, "", "DEL-103", "Cancelled internal transfer", 9, (today - timedelta(days=4)).isoformat(), 250.00, 0, (today - timedelta(days=1)).isoformat() + "T16:45:12", today.isoformat() + "T08:05:00"),
            ],
        )

        cur.executemany(
            """
            INSERT INTO STOCK_V1 (
                STOCKID, HELDAT, PURCHASEDATE, STOCKNAME, SYMBOL, NUMSHARES,
                PURCHASEPRICE, NOTES, CURRENTPRICE, VALUE, COMMISSION
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (1, 10, (today - timedelta(days=60)).isoformat(), "Apple Inc.", "AAPL", 15.0, 150.0, "Core tech holding", 185.0, 2260.0, 10.0),
                (2, 10, (today - timedelta(days=90)).isoformat(), "Acme Industrials", "ACME", 40.0, 52.0, "Cyclical value play", 44.5, 2095.0, 15.0),
                (3, 10, (today - timedelta(days=180)).isoformat(), "Legacy Corp", "OLDCO", 0.0, 25.0, "Closed zero-share position", 28.0, 0.0, 5.0),
                (4, 10, (today - timedelta(days=30)).isoformat(), "Employee Share Plan", "ESP", 0.0, 400.0, "Linked employee share plan account", 400.0, 0.0, 0.0),
            ],
        )
        stock_hist_rows = []
        hist_id = 1
        for sym, prices in (
            ("AAPL", [148.0, 151.5, 155.0, 153.2, 159.8, 164.0, 168.5, 171.0, 175.4, 179.2, 182.5, 185.0]),
            ("ACME", [52.0, 51.2, 50.5, 49.0, 48.5, 47.2, 46.8, 46.0, 45.5, 45.1, 44.8, 44.5]),
        ):
            for idx_p, p_val in enumerate(prices):
                d_iso = (today - timedelta(days=(len(prices) - 1 - idx_p) * 14 + 2)).isoformat()
                stock_hist_rows.append((hist_id, sym, d_iso, p_val))
                hist_id += 1
        cur.executemany(
            "INSERT INTO STOCKHISTORY_V1 (HISTID, SYMBOL, DATE, VALUE, UPDTYPE) VALUES (?, ?, ?, ?, 1)",
            stock_hist_rows,
        )
        cur.executemany(
            "INSERT INTO SHAREINFO_V1 (SHAREINFOID, CHECKINGACCOUNTID, SHARENUMBER, SHAREPRICE, SHARECOMMISSION, SHARELOT) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, 9003, 20.0, 150.0, 10.0, "LOT-A1"),
                (2, 9004, -5.0, 180.0, 5.0, "LOT-A1"),
            ],
        )
        cur.executemany(
            "INSERT INTO TRANSLINK_V1 (TRANSLINKID, CHECKINGACCOUNTID, LINKTYPE, LINKRECORDID) VALUES (?, ?, ?, ?)",
            [
                (1, 9003, "Stock", 1),
                (2, 9004, "Stock", 1),
                (3, 9006, "Asset", 1),
            ],
        )
        cur.executemany(
            """
            INSERT INTO ASSETS_V1 (
                ASSETID, STARTDATE, ASSETNAME, ASSETSTATUS, CURRENCYID,
                VALUECHANGEMODE, VALUE, VALUECHANGE, NOTES, VALUECHANGERATE, ASSETTYPE
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (1, (today - timedelta(days=365)).isoformat(), "Primary Residence", "Open", 1, "Percentage", 250000.0, "Appreciates", "Includes solar upgrade", 4.5, "Property"),
                (2, (today - timedelta(days=365)).isoformat(), "Family Sedan", "Open", 1, "Percentage", 24000.0, "Depreciates", "Annual vehicle depreciation", 12.0, "Automobile"),
                (3, (today - timedelta(days=120)).isoformat(), "Gold Watch", "Open", 1, "Percentage", 3200.0, "None", "Heirloom timepiece", 0.0, "Jewellery"),
            ],
        )

        # 4 Custom REPORT_V1 reports covering all GRM & template engine code paths
        reports = [
            (
                1,
                "Spending by Category",
                "Spending Analysis",
                1,
                """
                SELECT
                    COALESCE(c.CATEGNAME, 'Uncategorized') AS CATEGORY,
                    COUNT(*) AS TX_COUNT,
                    ROUND(SUM(t.TRANSAMOUNT), 2) AS TOTAL
                FROM CHECKINGACCOUNT_V1 t
                LEFT JOIN CATEGORY_V1 c ON t.CATEGID = c.CATEGID
                WHERE t.TRANSCODE = 'Withdrawal' AND t.STATUS != 'V'
                GROUP BY c.CATEGID
                ORDER BY TOTAL DESC;
                """.strip(),
                """
                local grand_total = 0
                local rows_seen = 0
                function handle_record(record)
                    local amt = tonumber(record:get("TOTAL")) or 0
                    grand_total = grand_total + amt
                    rows_seen = rows_seen + 1
                    record:set("FORMATTED_TOTAL", string.format("$%.2f", amt))
                end
                function complete(result)
                    result:set("GRAND_TOTAL", string.format("$%.2f", grand_total))
                    result:set("HAS_DATA", rows_seen > 0 and 1 or 0)
                    result:set("GENERATED_AT", os.date("%Y-%m-%d"))
                end
                """.strip(),
                """
                <!DOCTYPE html>
                <html>
                <head><meta charset="utf-8"><title>Spending by Category</title>
                <style>th,td{padding:8px 12px;border-bottom:1px solid #e2e8f0;text-align:left;}
                .num{text-align:right;}</style></head>
                <body>
                  <h2>Spending by Category</h2>
                  <p>Generated: <TMPL_VAR NAME="GENERATED_AT"></p>
                  <TMPL_IF NAME="HAS_DATA">
                  <table>
                    <thead><tr><th>Category</th><th class="num">Txns</th><th class="num">Total</th></tr></thead>
                    <tbody>
                      <TMPL_LOOP NAME="CONTENTS">
                      <tr>
                        <td><TMPL_VAR NAME="CATEGORY" ESCAPE="HTML"></td>
                        <td class="num"><TMPL_VAR NAME="TX_COUNT"></td>
                        <td class="num"><TMPL_VAR NAME="FORMATTED_TOTAL"></td>
                      </tr>
                      </TMPL_LOOP>
                    </tbody>
                  </table>
                  <p style="margin-top:12px;"><strong>Grand Total: <TMPL_VAR NAME="GRAND_TOTAL"></strong></p>
                  <TMPL_ELSE>
                  <p>No spending records found.</p>
                  </TMPL_IF>
                </body>
                </html>
                """.strip(),
                "Uses official MMEX record:get/record:set/result:set, os.date, TMPL_IF/ELSE, TMPL_LOOP, and ESCAPE=HTML.",
            ),
            (
                2,
                "Monthly Income vs. Expenses",
                "Cash Flow",
                1,
                """
                SELECT
                    strftime('%Y-%m', TRANSDATE) AS MONTH,
                    ROUND(SUM(CASE WHEN TRANSCODE = 'Deposit' THEN TRANSAMOUNT ELSE 0 END), 2) AS INCOME,
                    ROUND(SUM(CASE WHEN TRANSCODE = 'Withdrawal' THEN TRANSAMOUNT ELSE 0 END), 2) AS EXPENSES
                FROM CHECKINGACCOUNT_V1
                WHERE STATUS != 'V' AND TRANSDATE >= date('now', '-6 months')
                GROUP BY MONTH
                ORDER BY MONTH DESC;
                """.strip(),
                """
                local net_sum = 0
                function handle_record(rec)
                    local inc = tonumber(rec.INCOME) or 0
                    local exp = tonumber(rec.EXPENSES) or 0
                    local net = inc - exp
                    net_sum = net_sum + net
                    rec.NET = string.format("%.2f", net)
                    rec.NET_COLOR = net >= 0 and "green" or "#c0392b"
                end
                function complete(res)
                    res.TOTAL_NET = string.format("%.2f", net_sum)
                    res.IS_EMPTY = 0
                end
                """.strip(),
                """
                <!DOCTYPE html>
                <html>
                <head><meta charset="utf-8"><title>Monthly Cash Flow</title>
                <style>th,td{padding:8px 12px;border-bottom:1px solid #e2e8f0;text-align:left;}
                .num{text-align:right;}</style></head>
                <body>
                  <h2>Monthly Income vs. Expenses (6 Months)</h2>
                  <TMPL_UNLESS NAME="IS_EMPTY">
                  <table>
                    <thead><tr><th>Month</th><th class="num">Income</th><th class="num">Expenses</th><th class="num">Net</th></tr></thead>
                    <tbody>
                      <TMPL_LOOP CONTENTS>
                      <tr>
                        <td><!-- TMPL_VAR NAME="MONTH" --></td>
                        <td class="num"><TMPL_VAR NAME="INCOME"></td>
                        <td class="num"><TMPL_VAR NAME="EXPENSES"></td>
                        <td class="num" style="color:<TMPL_VAR NAME="NET_COLOR">"><TMPL_VAR NAME="NET"></td>
                      </tr>
                      </TMPL_LOOP>
                    </tbody>
                  </table>
                  <p style="margin-top:12px;"><strong>Cumulative Net: $<TMPL_VAR NAME="TOTAL_NET" DEFAULT="0.00"></strong></p>
                  <TMPL_ELSE>
                  <p>No cash flow data.</p>
                  </TMPL_UNLESS>
                </body>
                </html>
                """.strip(),
                "Uses direct Lua table access, TMPL_UNLESS/ELSE, DEFAULT, and comment-style TMPL_VAR tags.",
            ),
            (
                3,
                "Top Payees (SQL-Only)",
                "Spending Analysis",
                1,
                """
                SELECT
                    p.PAYEENAME AS PAYEE,
                    COUNT(*) AS TX_COUNT,
                    ROUND(SUM(t.TRANSAMOUNT), 2) AS TOTAL
                FROM CHECKINGACCOUNT_V1 t
                JOIN PAYEE_V1 p ON t.PAYEEID = p.PAYEEID
                WHERE t.TRANSCODE = 'Withdrawal' AND t.STATUS != 'V'
                GROUP BY p.PAYEEID
                ORDER BY TOTAL DESC;
                """.strip(),
                "",
                """
                <!DOCTYPE html>
                <html>
                <head><meta charset="utf-8"><title>Top Payees</title>
                <style>th,td{padding:8px 12px;border-bottom:1px solid #e2e8f0;text-align:left;}
                .num{text-align:right;}</style></head>
                <body>
                  <h2>Top Payees (SQL-Only)</h2>
                  <table>
                    <thead><tr><th>Payee</th><th class="num">Txns</th><th class="num">Total</th></tr></thead>
                    <tbody>
                      <TMPL_LOOP NAME="CONTENTS">
                      <tr>
                        <td data-q="<TMPL_VAR NAME="PAYEE" ESCAPE="URL">"><TMPL_VAR NAME="PAYEE" ESCAPE="HTML"></td>
                        <td class="num"><TMPL_VAR NAME="TX_COUNT"></td>
                        <td class="num">$<TMPL_VAR NAME="TOTAL"></td>
                      </tr>
                      </TMPL_LOOP>
                    </tbody>
                  </table>
                </body>
                </html>
                """.strip(),
                "SQL-only report (empty LUACONTENT) with ESCAPE=URL and ESCAPE=HTML.",
            ),
            (
                4,
                "Quick Account Snapshot",
                None,
                1,
                """
                SELECT ACCOUNTNAME, ACCOUNTTYPE, STATUS
                FROM ACCOUNTLIST_V1
                ORDER BY STATUS DESC, ACCOUNTNAME ASC;
                """.strip(),
                "",
                """
                <meta charset="utf-8">
                <h2>Quick Account Snapshot (All Accounts)</h2>
                <ul>
                  <TMPL_LOOP NAME="CONTENTS">
                  <li><strong><TMPL_VAR NAME="ACCOUNTNAME" ESCAPE="HTML"></strong> (<TMPL_VAR NAME="ACCOUNTTYPE">) — <TMPL_VAR NAME="STATUS"></li>
                  </TMPL_LOOP>
                </ul>
                """.strip(),
                "Ungrouped report (GROUPNAME=NULL) and HTML fragment without <head>.",
            ),
            (
                5,
                "Detailed Ledger & Section Subtotals",
                "Financial Statements",
                1,
                """
                SELECT * FROM (
                    SELECT
                        1 AS SORT_GROUP,
                        0 AS IS_SUBTOTAL,
                        'Deposits' AS SECTION,
                        strftime('%d %b %Y', t.TRANSDATE) AS FORMATTED_DATE,
                        t.TRANSDATE AS RAW_DATE,
                        a.ACCOUNTNAME AS ACCOUNT,
                        COALESCE(p.PAYEENAME, '') AS PAYEE,
                        COALESCE(c.CATEGNAME, '') AS CATEGORY,
                        ROUND(t.TRANSAMOUNT, 2) AS AMOUNT
                    FROM CHECKINGACCOUNT_V1 t
                    JOIN ACCOUNTLIST_V1 a ON t.ACCOUNTID = a.ACCOUNTID
                    LEFT JOIN PAYEE_V1 p ON t.PAYEEID = p.PAYEEID
                    LEFT JOIN CATEGORY_V1 c ON t.CATEGID = c.CATEGID
                    WHERE t.TRANSCODE = 'Deposit' AND t.STATUS != 'V'
                      AND t.TRANSDATE BETWEEN '&begin_date' AND '&end_date'

                    UNION ALL

                    SELECT
                        1 AS SORT_GROUP,
                        1 AS IS_SUBTOTAL,
                        'Deposits' AS SECTION,
                        '' AS FORMATTED_DATE,
                        '9999-12-31' AS RAW_DATE,
                        'Subtotal — Deposits' AS ACCOUNT,
                        '' AS PAYEE,
                        '' AS CATEGORY,
                        ROUND(COALESCE(SUM(t.TRANSAMOUNT), 0), 2) AS AMOUNT
                    FROM CHECKINGACCOUNT_V1 t
                    WHERE t.TRANSCODE = 'Deposit' AND t.STATUS != 'V'
                      AND t.TRANSDATE BETWEEN '&begin_date' AND '&end_date'

                    UNION ALL

                    SELECT
                        2 AS SORT_GROUP,
                        0 AS IS_SUBTOTAL,
                        'Withdrawals' AS SECTION,
                        strftime('%d %b %Y', t.TRANSDATE) AS FORMATTED_DATE,
                        t.TRANSDATE AS RAW_DATE,
                        a.ACCOUNTNAME AS ACCOUNT,
                        COALESCE(p.PAYEENAME, '') AS PAYEE,
                        COALESCE(c.CATEGNAME, '') AS CATEGORY,
                        ROUND(-t.TRANSAMOUNT, 2) AS AMOUNT
                    FROM CHECKINGACCOUNT_V1 t
                    JOIN ACCOUNTLIST_V1 a ON t.ACCOUNTID = a.ACCOUNTID
                    LEFT JOIN PAYEE_V1 p ON t.PAYEEID = p.PAYEEID
                    LEFT JOIN CATEGORY_V1 c ON t.CATEGID = c.CATEGID
                    WHERE t.TRANSCODE = 'Withdrawal' AND t.STATUS != 'V'
                      AND t.TRANSDATE BETWEEN '&begin_date' AND '&end_date'

                    UNION ALL

                    SELECT
                        2 AS SORT_GROUP,
                        1 AS IS_SUBTOTAL,
                        'Withdrawals' AS SECTION,
                        '' AS FORMATTED_DATE,
                        '9999-12-31' AS RAW_DATE,
                        'Subtotal — Withdrawals' AS ACCOUNT,
                        '' AS PAYEE,
                        '' AS CATEGORY,
                        ROUND(COALESCE(-SUM(t.TRANSAMOUNT), 0), 2) AS AMOUNT
                    FROM CHECKINGACCOUNT_V1 t
                    WHERE t.TRANSCODE = 'Withdrawal' AND t.STATUS != 'V'
                      AND t.TRANSDATE BETWEEN '&begin_date' AND '&end_date'

                    UNION ALL

                    SELECT
                        3 AS SORT_GROUP,
                        0 AS IS_SUBTOTAL,
                        'Transfers' AS SECTION,
                        strftime('%d %b %Y', t.TRANSDATE) AS FORMATTED_DATE,
                        t.TRANSDATE AS RAW_DATE,
                        a.ACCOUNTNAME || ' -> ' || COALESCE(ta.ACCOUNTNAME, '') AS ACCOUNT,
                        COALESCE(p.PAYEENAME, '') AS PAYEE,
                        COALESCE(c.CATEGNAME, '') AS CATEGORY,
                        ROUND(t.TRANSAMOUNT, 2) AS AMOUNT
                    FROM CHECKINGACCOUNT_V1 t
                    JOIN ACCOUNTLIST_V1 a ON t.ACCOUNTID = a.ACCOUNTID
                    LEFT JOIN ACCOUNTLIST_V1 ta ON t.TOACCOUNTID = ta.ACCOUNTID
                    LEFT JOIN PAYEE_V1 p ON t.PAYEEID = p.PAYEEID
                    LEFT JOIN CATEGORY_V1 c ON t.CATEGID = c.CATEGID
                    WHERE t.TRANSCODE = 'Transfer' AND t.STATUS != 'V'
                      AND t.TRANSDATE BETWEEN '&begin_date' AND '&end_date'

                    UNION ALL

                    SELECT
                        3 AS SORT_GROUP,
                        1 AS IS_SUBTOTAL,
                        'Transfers' AS SECTION,
                        '' AS FORMATTED_DATE,
                        '9999-12-31' AS RAW_DATE,
                        'Subtotal — Transfers (Volume)' AS ACCOUNT,
                        '' AS PAYEE,
                        '' AS CATEGORY,
                        ROUND(COALESCE(SUM(t.TRANSAMOUNT), 0), 2) AS AMOUNT
                    FROM CHECKINGACCOUNT_V1 t
                    WHERE t.TRANSCODE = 'Transfer' AND t.STATUS != 'V'
                      AND t.TRANSDATE BETWEEN '&begin_date' AND '&end_date'
                )
                ORDER BY SORT_GROUP ASC, IS_SUBTOTAL ASC, RAW_DATE DESC;
                """.strip(),
                """
                local deposit_sum = 0
                local withdrawal_sum = 0
                local transfer_sum = 0
                local tx_count = 0

                function handle_record(record)
                    local is_sub = tonumber(record:get("IS_SUBTOTAL")) or 0
                    local amt = tonumber(record:get("AMOUNT")) or 0
                    local sec = record:get("SECTION") or ""
                    record:set("FORMATTED_AMOUNT", string.format("$%.2f", amt))
                    if is_sub == 1 then
                        record:set("ROW_CLASS", "subtotal-row")
                        if sec == "Deposits" then deposit_sum = amt
                        elseif sec == "Withdrawals" then withdrawal_sum = amt
                        elseif sec == "Transfers" then transfer_sum = amt
                        end
                    else
                        tx_count = tx_count + 1
                        record:set("ROW_CLASS", amt >= 0 and "pos" or "neg")
                    end
                end

                function complete(result)
                    local grand_net = deposit_sum + withdrawal_sum
                    result:set("TOTAL_DEPOSITS", string.format("$%.2f", deposit_sum))
                    result:set("TOTAL_WITHDRAWALS", string.format("$%.2f", withdrawal_sum))
                    result:set("TOTAL_TRANSFERS", string.format("$%.2f", transfer_sum))
                    result:set("GRAND_TOTAL", string.format("$%.2f", grand_net))
                    result:set("TX_COUNT", tx_count)
                end
                """.strip(),
                """
                <!DOCTYPE html>
                <html>
                <head><meta charset="utf-8"><title>Detailed Ledger &amp; Section Subtotals</title>
                <style>
                  th,td{padding:7px 10px;border-bottom:1px solid #e2e8f0;text-align:left;font-size:13px;}
                  .num{text-align:right;white-space:nowrap;}
                  .subtotal-row td{font-weight:700;background:#f1f5f9;border-top:2px solid #94a3b8;}
                  .pos{color:#15803d;} .neg{color:#b91c1c;}
                  .grand-box{margin-top:16px;padding:12px;background:#0f172a;color:#fff;border-radius:8px;display:flex;flex-wrap:wrap;gap:16px;}
                </style></head>
                <body>
                  <h2>Detailed Ledger &amp; Section Subtotals</h2>
                  <p style="color:#64748b;font-size:13px;margin-bottom:10px;">
                    Period: <TMPL_VAR NAME="BEGIN_DATE" DEFAULT="All"> to <TMPL_VAR NAME="END_DATE" DEFAULT="All"> • Transactions: <TMPL_VAR NAME="TX_COUNT">
                  </p>
                  <table>
                    <thead><tr><th>Section</th><th>Date</th><th>Account</th><th>Payee</th><th>Category</th><th class="num">Amount</th></tr></thead>
                    <tbody>
                      <TMPL_LOOP NAME="CONTENTS">
                      <tr class="<TMPL_VAR NAME="ROW_CLASS">">
                        <td><TMPL_VAR NAME="SECTION"></td>
                        <td><TMPL_VAR NAME="FORMATTED_DATE"></td>
                        <td><TMPL_VAR NAME="ACCOUNT" ESCAPE="HTML"></td>
                        <td><TMPL_VAR NAME="PAYEE" ESCAPE="HTML"></td>
                        <td><TMPL_VAR NAME="CATEGORY" ESCAPE="HTML"></td>
                        <td class="num"><TMPL_VAR NAME="FORMATTED_AMOUNT"></td>
                      </tr>
                      </TMPL_LOOP>
                    </tbody>
                  </table>
                  <div class="grand-box">
                    <div>Deposits: <strong><TMPL_VAR NAME="TOTAL_DEPOSITS"></strong></div>
                    <div>Withdrawals: <strong><TMPL_VAR NAME="TOTAL_WITHDRAWALS"></strong></div>
                    <div>Transfers: <strong><TMPL_VAR NAME="TOTAL_TRANSFERS"></strong></div>
                    <div>GRAND TOTAL (Net Flow): <strong><TMPL_VAR NAME="GRAND_TOTAL"></strong></div>
                  </div>
                </body>
                </html>
                """.strip(),
                "Complex UNION ALL ledger with date formatting, SQL section sums, &begin_date/&end_date, and Lua GRAND TOTAL.",
            ),
            (
                6,
                "Multi-Account Cash Flow Statement",
                "Financial Statements",
                1,
                """
                SELECT * FROM (
                    SELECT
                        a.ACCOUNTID AS SORT_ACCT,
                        0 AS IS_ACCT_TOTAL,
                        a.ACCOUNTNAME AS ACCOUNT,
                        strftime('%Y-%m (%b %d)', t.TRANSDATE) AS FORMATTED_DATE,
                        t.TRANSDATE AS RAW_DATE,
                        t.TRANSCODE AS TRANSCODE,
                        COALESCE(p.PAYEENAME, '') AS PAYEE,
                        ROUND(CASE
                            WHEN t.TRANSCODE = 'Deposit' THEN t.TRANSAMOUNT
                            WHEN t.TRANSCODE = 'Withdrawal' THEN -t.TRANSAMOUNT
                            WHEN t.TRANSCODE = 'Transfer' AND t.ACCOUNTID = a.ACCOUNTID THEN -t.TRANSAMOUNT
                            WHEN t.TRANSCODE = 'Transfer' AND t.TOACCOUNTID = a.ACCOUNTID THEN t.TOTRANSAMOUNT
                            ELSE 0
                        END, 2) AS SIGNED_AMOUNT
                    FROM ACCOUNTLIST_V1 a
                    JOIN CHECKINGACCOUNT_V1 t
                      ON (t.ACCOUNTID = a.ACCOUNTID OR t.TOACCOUNTID = a.ACCOUNTID)
                    LEFT JOIN PAYEE_V1 p ON t.PAYEEID = p.PAYEEID
                    WHERE a.STATUS = 'Open' AND t.STATUS != 'V'
                      AND t.TRANSDATE BETWEEN '&begin_date' AND '&end_date'

                    UNION ALL

                    SELECT
                        a.ACCOUNTID AS SORT_ACCT,
                        1 AS IS_ACCT_TOTAL,
                        a.ACCOUNTNAME || ' — Account Period Sum' AS ACCOUNT,
                        '' AS FORMATTED_DATE,
                        '9999-12-31' AS RAW_DATE,
                        'SQL SUM' AS TRANSCODE,
                        '' AS PAYEE,
                        ROUND(COALESCE(SUM(CASE
                            WHEN t.TRANSCODE = 'Deposit' THEN t.TRANSAMOUNT
                            WHEN t.TRANSCODE = 'Withdrawal' THEN -t.TRANSAMOUNT
                            WHEN t.TRANSCODE = 'Transfer' AND t.ACCOUNTID = a.ACCOUNTID THEN -t.TRANSAMOUNT
                            WHEN t.TRANSCODE = 'Transfer' AND t.TOACCOUNTID = a.ACCOUNTID THEN t.TOTRANSAMOUNT
                            ELSE 0
                        END), 0), 2) AS SIGNED_AMOUNT
                    FROM ACCOUNTLIST_V1 a
                    LEFT JOIN CHECKINGACCOUNT_V1 t
                      ON (t.ACCOUNTID = a.ACCOUNTID OR t.TOACCOUNTID = a.ACCOUNTID)
                      AND t.STATUS != 'V'
                      AND t.TRANSDATE BETWEEN '&begin_date' AND '&end_date'
                    WHERE a.STATUS = 'Open'
                    GROUP BY a.ACCOUNTID
                )
                ORDER BY SORT_ACCT ASC, IS_ACCT_TOTAL ASC, RAW_DATE DESC;
                """.strip(),
                """
                local grand_total = 0
                local acct_totals = 0
                local tx_rows = 0

                function handle_record(record)
                    local is_tot = tonumber(record:get("IS_ACCT_TOTAL")) or 0
                    local amt = tonumber(record:get("SIGNED_AMOUNT")) or 0
                    record:set("FORMATTED_AMT", string.format("$%.2f", amt))
                    if is_tot == 1 then
                        acct_totals = acct_totals + 1
                        grand_total = grand_total + amt
                        record:set("ROW_STYLE", "font-weight:bold;background:#eff6ff;")
                    else
                        tx_rows = tx_rows + 1
                        record:set("ROW_STYLE", amt >= 0 and "color:#15803d;" or "color:#b91c1c;")
                    end
                end

                function complete(result)
                    result:set("GRAND_TOTAL", string.format("$%.2f", grand_total))
                    result:set("ACCT_COUNT", acct_totals)
                    result:set("TX_ROWS", tx_rows)
                end
                """.strip(),
                """
                <!DOCTYPE html>
                <html>
                <head><meta charset="utf-8"><title>Multi-Account Cash Flow Statement</title>
                <style>th,td{padding:7px 10px;border-bottom:1px solid #e2e8f0;text-align:left;font-size:13px;}
                .num{text-align:right;white-space:nowrap;}</style></head>
                <body>
                  <h2>Multi-Account Cash Flow Statement</h2>
                  <p style="color:#64748b;font-size:13px;margin-bottom:10px;">
                    Period: <TMPL_VAR NAME="BEGIN_DATE" DEFAULT="All"> to <TMPL_VAR NAME="END_DATE" DEFAULT="All"> • Accounts: <TMPL_VAR NAME="ACCT_COUNT"> • Rows: <TMPL_VAR NAME="TX_ROWS">
                  </p>
                  <table>
                    <thead><tr><th>Account</th><th>Date</th><th>Type</th><th>Payee</th><th class="num">Signed Amount</th></tr></thead>
                    <tbody>
                      <TMPL_LOOP NAME="CONTENTS">
                      <tr style="<TMPL_VAR NAME="ROW_STYLE">">
                        <td><TMPL_VAR NAME="ACCOUNT" ESCAPE="HTML"></td>
                        <td><TMPL_VAR NAME="FORMATTED_DATE"></td>
                        <td><TMPL_VAR NAME="TRANSCODE"></td>
                        <td><TMPL_VAR NAME="PAYEE" ESCAPE="HTML"></td>
                        <td class="num"><TMPL_VAR NAME="FORMATTED_AMT"></td>
                      </tr>
                      </TMPL_LOOP>
                    </tbody>
                  </table>
                  <h3 style="margin-top:14px;">Combined GRAND TOTAL Across Accounts: <TMPL_VAR NAME="GRAND_TOTAL"></h3>
                </body>
                </html>
                """.strip(),
                "Multi-account UNION ALL statement with formatted dates, SQL per-account sums, &begin_date/&end_date, and Lua GRAND TOTAL.",
            ),
            (
                7,
                "Archived Inactive Report",
                "Financial Statements",
                0,
                "SELECT 1 AS X;",
                "",
                "<p>Should not appear in General Report Manager when ACTIVE=0.</p>",
                "Inactive report to verify ACTIVE=1 filtering matching MMEX DoUpdateGRMNavigation.",
            ),
        ]
        cur.executemany(
            """
            INSERT INTO REPORT_V1 (
                REPORTID, REPORTNAME, GROUPNAME, ACTIVE,
                SQLCONTENT, LUACONTENT, TEMPLATECONTENT, DESCRIPTION
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            reports,
        )

        # Import official MMEX-exported .grm package(s) mirroring GeneralReportManager::importReport()
        grm_file = Path(__file__).resolve().parent / "sample_reports" / "Fixed vs Variable Trends.grm"
        if grm_file.is_file():
            import_grm_file(conn, grm_file, group_name="Spending Analysis")

        # INFOTABLE_V1: User-customizable MMEX database settings
        cur.executemany(
            "INSERT INTO INFOTABLE_V1 (INFOID, INFONAME, INFOVALUE) VALUES (?, ?, ?)",
            [
                (1, "FINANCIAL_YEAR_START_DAY", "1"),
                (2, "FINANCIAL_YEAR_START_MONTH", "4"),
                (3, "DATEFORMAT", "%d/%m/%Y"),
                (4, "USERNAME", "Demo Household"),
                (5, "BASECURRENCYID", "1"),
                (6, "REPORTING_FIRSTDAY", "1"),
                (7, "REPORTING_FIRST_WEEKDAY", "Mon"),
                (8, "HIDDEN_REPORTS", json.dumps(["My Usage"])),
                (9, "REPORT_13", json.dumps({"FORWARDMONTHS": 6, "CHART": 0})),
                (10, "REPORT_FILTER_DEDICATED_5", json.dumps({"FILTER_ID": 1, "FILTER_DATE": "Current month"})),
                (11, "REPORT_FILTER_DEDICATED_6", json.dumps({"FILTER_ID": 2, "FILTER_DATE_BEGIN": "2026-07-01", "FILTER_DATE_END": "2026-12-31"})),
                (12, "USER_COLOR1", "rgb(254, 226, 226)"),
                (13, "USER_COLOR2", "rgb(220, 252, 231)"),
                (14, "USER_COLOR3", "rgb(254, 243, 199)"),
                (15, "USER_COLOR4", "rgb(224, 242, 254)"),
                (16, "USER_COLOR5", "rgb(243, 232, 255)"),
                (17, "USER_COLOR6", "rgb(252, 231, 243)"),
                (18, "USER_COLOR7", "rgb(209, 250, 229)"),
                (19, "GRM_REPORT_IMAGE_STATUS", json.dumps({
                    "Reports/Spending Analysis": "4",
                    "Reports/Spending Analysis/Fixed vs Variable Trends": "19",
                    "Reports/Financial Statements": "22",
                })),
            ],
        )

        # SETTING_V1: REPORTING_RANGE JSON array (official MMEX "; " syntax + DB-loaded custom range)
        reporting_ranges = [
            "A; All",
            "A .. W; All to week",
            "A .. M; All to month",
            "A .. Q; All to quarter",
            "A .. Y; All to year",
            "Y; Current year",
            "Y F; Current financial year",
            "Q; Current quarter",
            "M; Current month",
            "W; Current week",
            "T; Today",
            "-6 M .. M; Last 6 Months (DB Custom)",
            "",
            "Y .. W; From current year to week",
            "Y .. M; From current year to month",
            "M .. W; From current month to week",
            "-1 Y; Previous year",
            "-1 M; Previous month",
            "-1 W; Previous week",
            "-1 Y .. A; From previous year",
            "-1 Y .. M; From previous year to month",
            "-1 M .. A; From previous month",
            "-1 M .. W; From previous month to week",
            "-1 W .. A; From previous week",
            "-1 W .. W; From previous to current week",
            "T .. A, -1 Y; From 1 year ago",
            "T .. A, -1 Q; From 1 quarter ago",
            "T .. A, -1 M; From 1 month ago",
            "T .. A, -1 W; From 1 week ago",
            "-2 Y; Year before last",
        ]
        cur.execute(
            "INSERT INTO SETTING_V1 (SETTINGID, SETTINGNAME, SETTINGVALUE) VALUES (?, ?, ?)",
            (1, "REPORTING_RANGE", json.dumps(reporting_ranges)),
        )

        # BILLSDEPOSITS_V1: Scheduled recurring transactions for Cash Flow forward projections & Scheduled viewer
        overdue_due = (today - timedelta(days=2)).isoformat()
        next_month = _months_ago(today, -1, 1)
        next_rent = _months_ago(today, -1, 3)
        next_util = _months_ago(today, -1, 8)
        next_last_day = _months_ago(today, -1, 28)
        next_bimonthly = _months_ago(today, -2, 15)
        cur.executemany(
            """
            INSERT INTO BILLSDEPOSITS_V1 (
                BDID, ACCOUNTID, TOACCOUNTID, PAYEEID, TRANSCODE, TRANSAMOUNT,
                STATUS, NOTES, CATEGID, TRANSDATE, TOTRANSAMOUNT, REPEATS,
                NEXTOCCURRENCEDATE, NUMOCCURRENCES, COLOR
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (1, 1, -1, 1, "Deposit", 4200.00, "R", "Recurring salary", 2, next_month, 4200.00, 203, next_month, -1, 2),
                (2, 1, -1, 2, "Withdrawal", 1450.00, "R", "Recurring rent", 7, next_rent, 1450.00, 103, next_rent, -1, 3),
                (3, 1, -1, 4, "Withdrawal", 170.00, "", "Recurring utilities", 8, overdue_due, 170.00, 103, next_util, -1, 1),
                (4, 1, -1, 4, "Withdrawal", 60.00, "", "Month-end last business day", 8, next_last_day, 60.00, 16, next_last_day, -1, -1),
                (5, 1, -1, 3, "Withdrawal", 120.00, "", "Every 2 months service", 6, next_bimonthly, 120.00, 14, next_bimonthly, 2, -1),
                (6, 1, -1, 1, "Deposit", 500.00, "", "In 2 months bonus", 2, next_month, 500.00, 12, next_month, 2, -1),
                (7, 1, -1, 2, "Withdrawal", 9999.00, "V", "Voided scheduled bill", 7, next_rent, 9999.00, 3, next_rent, -1, -1),
            ],
        )

        conn.commit()
    finally:
        conn.close()

    print(f"Created encrypted MMEX sample database: {output_path}")
    print(f"Password: {password} (SQLCipher v{compat})")


def create_sample_ini_db(output: str, force: bool = False) -> None:
    """Create a companion unencrypted mmexini.db3 matching desktop MMEX SETTING_V1."""
    output_path = Path(output)
    if output_path.exists():
        if not force:
            raise FileExistsError(f"{output_path} already exists (pass --force to overwrite).")
        output_path.unlink()

    output_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(output_path))
    try:
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE SETTING_V1 (
                SETTINGID INTEGER NOT NULL PRIMARY KEY,
                SETTINGNAME TEXT NOT NULL UNIQUE COLLATE NOCASE,
                SETTINGVALUE TEXT
            )
            """
        )
        ini_ranges = [
            "A; All",
            "A .. W; All to week",
            "A .. M; All to month",
            "A .. Q; All to quarter",
            "A .. Y; All to year",
            "Y; Current year",
            "-1 Y F; Previous financial year",
            "Y F; Current financial year",
            "+1 Y F; Next financial year",
            "Q; Current quarter",
            "-1 M; Previous month",
            "M; Current month",
            "+1 M; Next month",
            "",
            "Y .. W; From current year to week",
            "Y .. M; From current year to month",
            "M .. W; From current month to week",
            "-1 Y; Previous year",
            "-1 W; Previous week",
            "-1 Y .. A; From previous year",
            "-1 Y .. M; From previous year to month",
            "-1 M .. A; From previous month",
            "-1 M .. W; From previous month to week",
            "-1 W .. A; From previous week",
            "-1 W .. W; From previous to current week",
            "T .. A, -1 Y; From 1 year ago",
            "T .. A, -1 Q; From 1 quarter ago",
            "T .. A, -1 M; From 1 month ago",
            "T .. A, -1 W; From 1 week ago",
            "-2 Y; Year before last",
        ]
        cur.executemany(
            "INSERT INTO SETTING_V1 (SETTINGID, SETTINGNAME, SETTINGVALUE) VALUES (?, ?, ?)",
            [
                (1, "HTMLSCALE", "100"),
                (2, "REPORTING_RANGE", json.dumps(ini_ranges)),
            ],
        )

        cur.execute(
            """
            CREATE TABLE USAGE_V1 (
                USAGEID INTEGER NOT NULL PRIMARY KEY,
                USAGEDATE TEXT NOT NULL,
                JSONCONTENT TEXT NOT NULL
            )
            """
        )
        today_str = date.today().isoformat()
        usage_doc_1 = json.dumps({
            "usage": [
                {"module": "Reports", "name": "Categories - Monthly", "seconds": 12.5},
                {"module": "Reports", "name": "Payees", "seconds": 8.0},
                {"module": "Reports", "name": "Cash Flow - Monthly", "seconds": 15.0},
                {"module": "Reports", "name": "Categories - Monthly", "seconds": 5.2},
            ]
        })
        usage_doc_2 = json.dumps({
            "usage": [
                {"module": "Account", "name": "Main Checking", "seconds": 45.0},
                {"module": "Reports", "name": "Income vs. Expenses - Monthly", "seconds": 9.1},
            ]
        })
        cur.executemany(
            "INSERT INTO USAGE_V1 (USAGEID, USAGEDATE, JSONCONTENT) VALUES (?, ?, ?)",
            [
                (1, today_str, usage_doc_1),
                (2, _months_ago(date.today(), 1, 15), usage_doc_2),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    print(f"Created companion MMEX settings database: {output_path}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate an encrypted sample MMEX .mmb database.")
    parser.add_argument("--output", default="database.mmb", help="Output .mmb path (default: database.mmb)")
    parser.add_argument("--password", default="demo1234", help="SQLCipher password (default: demo1234)")
    parser.add_argument("--compat", type=int, choices=[3, 4], default=4, help="SQLCipher version (default: 4)")
    parser.add_argument("--no-ini", action="store_true", help="Skip generating companion mmexini.db3")
    parser.add_argument("--force", action="store_true", help="Overwrite existing output file")
    args = parser.parse_args()

    try:
        create_sample_db(args.output, args.password, compat=args.compat, force=args.force)
        if not args.no_ini:
            ini_path = Path(args.output).resolve().parent / "mmexini.db3"
            create_sample_ini_db(str(ini_path), force=args.force)
    except FileExistsError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
