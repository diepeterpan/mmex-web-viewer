import json
import math
import re
from collections import defaultdict
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from app.assets import compute_asset_value_at_date, convert_asset_rate
from app.date_ranges import load_checking_date_ranges
from app.html_builder import format_currency
from app.native_reports import (
    _CurrencyRateResolver,
    _collect_category_subtree,
    _load_category_fullnames,
    is_foreign_transaction,
    is_foreign_transfer_display,
)
from app.settings import (
    format_mmex_date,
    format_mmex_utc_datetime,
    load_asset_list_prefs,
    load_db_settings,
    load_journal_list_prefs,
    load_sched_list_prefs,
    load_stock_list_prefs,
)


_STATUS_ICONS = {
    "": "/static/icons/UNRECONCILED.svg",
    "R": "/static/icons/RECONCILED.svg",
    "V": "/static/icons/VOID_STAT.svg",
    "F": "/static/icons/FOLLOW_UP.svg",
    "D": "/static/icons/DUPLICATE_STAT.svg",
}

_STATUS_LABELS = {
    "": "Unreconciled",
    "R": "Reconciled",
    "V": "Void",
    "F": "Follow up",
    "D": "Duplicate",
}


def _table_exists(cur, table_name: str) -> bool:
    cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (table_name,),
    )
    return cur.fetchone() is not None


def _parse_rgb(color_str: str) -> Optional[Tuple[int, int, int]]:
    s = (color_str or "").strip()
    if re.fullmatch(r"#[0-9a-fA-F]{6}", s):
        return int(s[1:3], 16), int(s[3:5], 16), int(s[5:7], 16)
    m = re.fullmatch(r"rgb\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)", s, re.IGNORECASE)
    if m:
        return int(m.group(1)), int(m.group(2)), int(m.group(3))
    return None


def best_font_color(bg_color: str) -> str:
    """Mirror mmUserColor::bestFontColor() luminance threshold."""
    rgb = _parse_rgb(bg_color)
    if not rgb:
        return "#1e293b"
    r, g, b = rgb
    k = r * 299 + g * 587 + b * 114
    return "#000000" if k > 149000 else "#ffffff"


def _parse_adv_filter(
    raw_adv: Optional[str],
    payee_id_by_name: Dict[str, int],
    cat_id_by_fullname: Dict[str, int],
) -> Dict[str, Any]:
    """Parse MMEX CHECK_FILTER_ID_ADV_<id> JSON into web Filter modal fields."""
    if not raw_adv:
        return {}
    try:
        doc = json.loads(raw_adv)
    except (json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(doc, dict) or not doc:
        return {}

    adv: Dict[str, Any] = {}
    status_map = {
        "none": "NONE",
        "unreconciled": "NONE",
        "reconciled": "R",
        "void": "V",
        "follow up": "F",
        "followup": "F",
        "duplicate": "D",
        "all except reconciled": "NONE,V,F,D",
    }
    raw_status = str(doc.get("STATUS") or "").strip().lower()
    if raw_status in status_map:
        adv["status"] = status_map[raw_status]

    raw_type = str(doc.get("TYPE") or "").upper()
    if raw_type:
        types: List[str] = []
        if "W" in raw_type:
            types.append("Withdrawal")
        if "D" in raw_type:
            types.append("Deposit")
        if "T" in raw_type or "F" in raw_type:
            types.append("Transfer")
        if types:
            adv["trans_code"] = ",".join(types)

    raw_payee = str(doc.get("PAYEE") or "").strip().lower()
    if raw_payee and raw_payee in payee_id_by_name:
        adv["payee_id"] = str(payee_id_by_name[raw_payee])

    raw_cat = str(doc.get("CATEGORY") or "").strip().lower()
    if raw_cat and raw_cat in cat_id_by_fullname:
        adv["category_id"] = str(cat_id_by_fullname[raw_cat])
    if "SUBCATEGORYINCLUDE" in doc:
        adv["include_subcategories"] = bool(doc.get("SUBCATEGORYINCLUDE"))

    if doc.get("AMOUNT_MIN") is not None:
        adv["amount_min"] = str(doc["AMOUNT_MIN"])
    if doc.get("AMOUNT_MAX") is not None:
        adv["amount_max"] = str(doc["AMOUNT_MAX"])
    if doc.get("NUMBER"):
        adv["number"] = str(doc["NUMBER"])
    if doc.get("NOTES"):
        adv["notes"] = str(doc["NOTES"])

    raw_tags = doc.get("TAGS")
    if isinstance(raw_tags, list):
        for item in raw_tags:
            if isinstance(item, int) and item > 0:
                adv["tag_id"] = str(item)
                break

    if doc.get("COLOR") is not None:
        try:
            adv["color_id"] = str(int(doc["COLOR"]))
        except (ValueError, TypeError):
            pass

    return adv


def _extract_check_filter_defaults(
    infotable: Dict[str, str],
    account_group_id: int,
    use_per_account_filter: bool = True,
    checking_ranges: Optional[Dict[str, Any]] = None,
    payee_id_by_name: Optional[Dict[str, int]] = None,
    cat_id_by_fullname: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    """Mirror JournalPanel.cpp loadFilterSettings() & JournalPanel.h FILTER_ID (1=range, 2=picker)."""
    info_upper = {k.upper(): v for k, v in (infotable or {}).items()}
    if use_per_account_filter:
        raw = info_upper.get(f"CHECK_FILTER_DEDICATED_{account_group_id}") or info_upper.get("CHECK_FILTER_ALL")
    else:
        raw = info_upper.get("CHECK_FILTER_ALL")

    res: Dict[str, Any] = {}
    if raw:
        try:
            doc = json.loads(raw)
            if isinstance(doc, dict):
                fid = doc.get("FILTER_ID")
                if fid == 2:
                    res["filter_mode"] = "picker"
                    b = str(doc.get("FILTER_DATE_BEGIN") or "").strip()
                    e = str(doc.get("FILTER_DATE_END") or "").strip()
                    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", b):
                        res["begin_date"] = b
                    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", e):
                        res["end_date"] = e
                else:
                    fdate = str(doc.get("FILTER_DATE") or "").strip()
                    if fdate:
                        res["filter_mode"] = "range"
                        res["filter_date"] = fdate
                        if checking_ranges:
                            for rng in checking_ranges.get("ranges", []):
                                if (rng.get("name") or "").strip().lower() == fdate.lower():
                                    res["begin_date"] = rng.get("start_date", "")
                                    res["end_date"] = rng.get("end_date", "")
                                    break
        except (json.JSONDecodeError, TypeError):
            pass

    adv = _parse_adv_filter(
        info_upper.get(f"CHECK_FILTER_ID_ADV_{account_group_id}"),
        payee_id_by_name or {},
        cat_id_by_fullname or {},
    )
    if adv:
        res["advanced_filters"] = adv
    return res


_ACCOUNT_SECTIONS: List[Dict[str, Any]] = [
    {
        "type_id": 1,  # mmNavigatorItem::TYPE_ID_CHECKING
        "group_id": -5,
        "id": "bank-all",
        "account_type": "Checking",
        "name": "Bank Accounts",
        "icon": "/static/icons/SAVINGS_NORMAL.svg",
        "panel": "journal",
    },
    {
        "type_id": 2,  # mmNavigatorItem::TYPE_ID_CREDIT_CARD
        "group_id": -6,
        "id": "credit-card-all",
        "account_type": "Credit Card",
        "name": "Credit Card Accounts",
        "icon": "/static/icons/CC_NORMAL.svg",
        "panel": "journal",
    },
    {
        "type_id": 0,  # mmNavigatorItem::TYPE_ID_CASH
        "group_id": -4,
        "id": "cash-all",
        "account_type": "Cash",
        "name": "Cash Accounts",
        "icon": "/static/icons/CASH_NORMAL.svg",
        "panel": "journal",
    },
    {
        "type_id": 3,  # mmNavigatorItem::TYPE_ID_LOAN
        "group_id": -7,
        "id": "loan-all",
        "account_type": "Loan",
        "name": "Loan Accounts",
        "icon": "/static/icons/LOAN_ACC_NORMAL.svg",
        "panel": "journal",
    },
    {
        "type_id": 4,  # mmNavigatorItem::TYPE_ID_TERM
        "group_id": -8,
        "id": "term-all",
        "account_type": "Term",
        "name": "Term Accounts",
        "icon": "/static/icons/TERM_NORMAL.svg",
        "panel": "journal",
    },
    {
        "type_id": 5,  # mmNavigatorItem::TYPE_ID_INVESTMENT
        "group_id": -9,
        "id": "investment-all",
        "account_type": "Investment",
        "name": "Stock Portfolios",
        "icon": "/static/icons/STOCKS_NORMAL.svg",
        "panel": "stocks",
    },
    {
        "type_id": 7,  # mmNavigatorItem::TYPE_ID_SHARES
        "group_id": -11,
        "id": "shares-all",
        "account_type": "Shares",
        "name": "Share Accounts",
        "icon": "/static/icons/STOCKS_NORMAL.svg",
        "panel": "journal",
    },
    {
        "type_id": 6,  # mmNavigatorItem::TYPE_ID_ASSET
        "group_id": -10,
        "id": "assets-all",
        "account_type": "Asset",
        "name": "Assets",
        "icon": "/static/icons/ASSET_NORMAL.svg",
        "panel": "assets",
    },
]

_SECTION_BY_TARGET: Dict[str, Dict[str, Any]] = {s["id"]: s for s in _ACCOUNT_SECTIONS}
_SECTION_BY_TYPE: Dict[str, Dict[str, Any]] = {s["account_type"]: s for s in _ACCOUNT_SECTIONS}


def _resolve_navigator_sections(infotable: Dict[str, str]) -> List[Dict[str, Any]]:
    """Apply optional INFOTABLE_V1.NAVIGATOR_SETTINGS order, name, and active flags."""
    info_upper = {k.upper(): v for k, v in (infotable or {}).items()}
    raw_nav = info_upper.get("NAVIGATOR_SETTINGS")
    overrides: Dict[int, Dict[str, Any]] = {}
    if raw_nav:
        try:
            doc = json.loads(raw_nav)
            items = doc.get("data") if isinstance(doc, dict) else None
            if isinstance(items, list):
                for entry in items:
                    if not isinstance(entry, dict):
                        continue
                    eid = entry.get("id")
                    if isinstance(eid, int):
                        overrides[eid] = entry
        except (json.JSONDecodeError, TypeError):
            pass

    resolved: List[Dict[str, Any]] = []
    for idx, base in enumerate(_ACCOUNT_SECTIONS):
        item = dict(base)
        item["default_idx"] = idx
        item["seq_no"] = idx
        item["active"] = True
        ov = overrides.get(base["type_id"])
        if ov:
            ov_name = str(ov.get("name") or "").strip()
            if ov_name:
                item["name"] = ov_name
            if isinstance(ov.get("seq_no"), int):
                item["seq_no"] = ov["seq_no"]
            if isinstance(ov.get("active"), bool):
                item["active"] = ov["active"]
        resolved.append(item)

    resolved.sort(key=lambda x: (x["seq_no"], x["default_idx"]))
    return resolved


def get_bank_accounts_payload(conn) -> Dict[str, Any]:
    """Return Account Viewer sections (Bank, Credit Card, Cash, Term), icons, and filter lookups."""
    settings = load_db_settings(conn)
    cur = conn.cursor()
    view_mode = (settings.get("view_accounts") or "All").strip().lower()
    use_per_acct = bool(settings.get("use_per_account_filter", True))
    hide_share_accounts = bool(settings.get("hide_share_accounts", False))
    show_cash_ledger = bool(settings.get("show_navigator_cash_ledger", True))
    infotable = settings.get("infotable") or {}

    payees: List[Dict[str, Any]] = []
    payee_id_by_name: Dict[str, int] = {}
    if _table_exists(cur, "PAYEE_V1"):
        cur.execute("SELECT PAYEEID, PAYEENAME FROM PAYEE_V1 ORDER BY PAYEENAME COLLATE NOCASE")
        for r in cur.fetchall():
            pid = int(r["PAYEEID"])
            pname = str(r["PAYEENAME"] or "")
            payees.append({"id": pid, "name": pname})
            if pname:
                payee_id_by_name[pname.strip().lower()] = pid

    cat_fullnames = _load_category_fullnames(conn)
    categories = sorted(
        [{"id": cid, "name": cname} for cid, cname in cat_fullnames.items()],
        key=lambda x: x["name"].lower(),
    )
    cat_id_by_fullname = {cname.strip().lower(): cid for cid, cname in cat_fullnames.items()}

    tags: List[Dict[str, Any]] = []
    if _table_exists(cur, "TAG_V1"):
        cur.execute("SELECT TAGID, TAGNAME FROM TAG_V1 WHERE IFNULL(ACTIVE, 1) = 1 ORDER BY TAGNAME COLLATE NOCASE")
        tags = [{"id": int(r["TAGID"]), "name": str(r["TAGNAME"] or "")} for r in cur.fetchall()]

    checking_ranges = load_checking_date_ranges(conn)

    accounts_by_type: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    share_accounts_by_name: Dict[str, Dict[str, Any]] = {}
    supported_types = tuple(_SECTION_BY_TYPE.keys())
    if _table_exists(cur, "ACCOUNTLIST_V1"):
        ph = ",".join("?" for _ in supported_types)
        cur.execute(
            f"""
            SELECT ACCOUNTID, ACCOUNTNAME, ACCOUNTTYPE, STATUS, CURRENCYID, CREDITLIMIT, FAVORITEACCT, STATEMENTDATE, WEBSITE
            FROM ACCOUNTLIST_V1
            WHERE ACCOUNTTYPE IN ({ph})
            ORDER BY ACCOUNTNAME COLLATE NOCASE
            """,
            supported_types,
        )
        for r in cur.fetchall():
            atype = str(r["ACCOUNTTYPE"] or "")
            sec_meta = _SECTION_BY_TYPE.get(atype)
            if not sec_meta:
                continue
            status = str(r["STATUS"] or "Open")
            fav = str(r["FAVORITEACCT"] or "").strip().upper() == "TRUE"
            if view_mode == "open" and status != "Open":
                continue
            if view_mode == "closed" and status != "Closed":
                continue
            if view_mode == "favorites" and not fav:
                continue
            aid = int(r["ACCOUNTID"])
            aname = str(r["ACCOUNTNAME"] or "")
            stmt_date = str(r["STATEMENTDATE"] or "")[:10]
            acct_ranges = load_checking_date_ranges(conn, stmt_date) if stmt_date else checking_ranges
            acct_icon = "/static/icons/ACCOUNT_CLOSED.svg" if status == "Closed" else sec_meta["icon"]
            acct_defaults = _extract_check_filter_defaults(
                infotable,
                aid,
                use_per_account_filter=use_per_acct,
                checking_ranges=acct_ranges,
                payee_id_by_name=payee_id_by_name,
                cat_id_by_fullname=cat_id_by_fullname,
            )
            acct_entry = {
                "id": aid,
                "name": aname,
                "account_type": atype,
                "panel": "stocks" if atype == "Investment" else "journal",
                "status": status,
                "icon": acct_icon,
                "currency_id": int(r["CURRENCYID"] or -1),
                "credit_limit": float(r["CREDITLIMIT"] or 0),
                "favorite": fav,
                "statement_date": stmt_date,
                "website": str(r["WEBSITE"] or "").strip(),
                "saved_defaults": acct_defaults,
                "children": [],
            }
            if atype == "Shares" and aname:
                share_accounts_by_name[aname.strip().lower()] = acct_entry
                if hide_share_accounts:
                    continue
            accounts_by_type[atype].append(acct_entry)

    # Attach Cash Ledger + legacy linked Share account children to Investment accounts
    if show_cash_ledger and accounts_by_type.get("Investment"):
        stocks_by_acct: Dict[int, List[str]] = defaultdict(list)
        if _table_exists(cur, "STOCK_V1"):
            cur.execute("SELECT DISTINCT HELDAT, STOCKNAME FROM STOCK_V1 ORDER BY STOCKNAME COLLATE NOCASE")
            for sr in cur.fetchall():
                if sr["HELDAT"] is not None and sr["STOCKNAME"]:
                    stocks_by_acct[int(sr["HELDAT"])].append(str(sr["STOCKNAME"]))
        for inv_acct in accounts_by_type["Investment"]:
            children: List[Dict[str, Any]] = [
                {
                    "id": inv_acct["id"],
                    "target": str(inv_acct["id"]),
                    "name": "Cash Ledger",
                    "panel": "journal",
                    "icon": inv_acct["icon"],
                    "website": inv_acct["website"],
                    "saved_defaults": inv_acct["saved_defaults"],
                }
            ]
            seen_names = set()
            for sname in stocks_by_acct.get(inv_acct["id"], []):
                key = sname.strip().lower()
                if key in seen_names:
                    continue
                seen_names.add(key)
                sh_acct = share_accounts_by_name.get(key)
                if sh_acct:
                    children.append(
                        {
                            "id": sh_acct["id"],
                            "target": str(sh_acct["id"]),
                            "name": sname,
                            "panel": "journal",
                            "icon": inv_acct["icon"],
                            "website": sh_acct["website"],
                            "saved_defaults": sh_acct["saved_defaults"],
                        }
                    )
            inv_acct["children"] = children

    assets_count = 0
    if _table_exists(cur, "ASSETS_V1"):
        cur.execute("SELECT COUNT(*) FROM ASSETS_V1")
        assets_count = int(cur.fetchone()[0] or 0)

    nav_sections = _resolve_navigator_sections(infotable)
    visible_sections: List[Dict[str, Any]] = []
    bank_section_fallback: Optional[Dict[str, Any]] = None

    for sec in nav_sections:
        sec_accounts = accounts_by_type.get(sec["account_type"], [])
        sec_obj = {
            "id": sec["id"],
            "account_type": sec["account_type"],
            "group_id": sec["group_id"],
            "name": sec["name"],
            "icon": sec["icon"],
            "panel": sec.get("panel", "journal"),
            "saved_defaults": _extract_check_filter_defaults(
                infotable,
                sec["group_id"],
                use_per_account_filter=use_per_acct,
                checking_ranges=checking_ranges,
                payee_id_by_name=payee_id_by_name,
                cat_id_by_fullname=cat_id_by_fullname,
            ),
            "accounts": sec_accounts,
        }
        if sec["id"] == "bank-all":
            bank_section_fallback = {
                "id": sec_obj["id"],
                "name": sec_obj["name"],
                "icon": sec_obj["icon"],
                "saved_defaults": sec_obj["saved_defaults"],
            }
        # Mirror mmFrame.cpp:1141-1150 + show Assets when ASSETS_V1 has rows or Asset accounts exist
        if sec["id"] == "shares-all" and hide_share_accounts:
            continue
        has_content = bool(sec_accounts) or (sec["id"] == "assets-all" and assets_count > 0)
        if sec["active"] and has_content:
            visible_sections.append(sec_obj)

    # Resolve NAV_ENTRY_DASHBOARD (id=8), NAV_ENTRY_SCHEDULED_TRANSACTIONS (id=10), & NAV_ENTRY_DELETED_TRANSACTIONS (id=16)
    info_upper = {k.upper(): v for k, v in (infotable or {}).items()}
    dash_name = "Dashboard"
    dash_active = True
    dash_seq_no = 0
    sched_name = "Scheduled Transactions"
    sched_active = True
    deleted_name = "Deleted Transactions"
    deleted_nav_active = True
    deleted_seq_no = 16
    raw_nav = info_upper.get("NAVIGATOR_SETTINGS")
    if raw_nav:
        try:
            doc = json.loads(raw_nav)
            items = doc.get("data") if isinstance(doc, dict) else None
            if isinstance(items, list):
                for entry in items:
                    if not isinstance(entry, dict):
                        continue
                    eid = entry.get("id")
                    if eid == 8:
                        ov_name = str(entry.get("name") or "").strip()
                        if ov_name:
                            dash_name = ov_name
                        if isinstance(entry.get("active"), bool):
                            dash_active = entry["active"]
                        if isinstance(entry.get("seq_no"), int):
                            dash_seq_no = entry["seq_no"]
                    elif eid == 10:
                        ov_name = str(entry.get("name") or "").strip()
                        if ov_name:
                            sched_name = ov_name
                        if isinstance(entry.get("active"), bool):
                            sched_active = entry["active"]
                    elif eid == 16:
                        ov_name = str(entry.get("name") or "").strip()
                        if ov_name:
                            deleted_name = ov_name
                        if isinstance(entry.get("active"), bool):
                            deleted_nav_active = entry["active"]
                        if isinstance(entry.get("seq_no"), int):
                            deleted_seq_no = entry["seq_no"]
        except (json.JSONDecodeError, TypeError):
            pass

    sched_count = 0
    if _table_exists(cur, "BILLSDEPOSITS_V1"):
        cur.execute("SELECT COUNT(*) FROM BILLSDEPOSITS_V1")
        sched_count = int(cur.fetchone()[0] or 0)

    deleted_count = 0
    if _table_exists(cur, "CHECKINGACCOUNT_V1"):
        cur.execute("PRAGMA table_info(CHECKINGACCOUNT_V1)")
        trx_cols = {str(col[1]).upper() for col in cur.fetchall()}
        if "DELETEDTIME" in trx_cols:
            cur.execute("SELECT COUNT(*) FROM CHECKINGACCOUNT_V1 WHERE IFNULL(DELETEDTIME, '') != ''")
            deleted_count = int(cur.fetchone()[0] or 0)

    hide_deleted = bool(settings.get("hide_deleted_transactions", False))
    deleted_active = bool(deleted_nav_active and (not hide_deleted) and deleted_count > 0)

    return {
        "dashboard": {
            "id": "dashboard",
            "name": dash_name,
            "icon": "/static/icons/NAV_HOME.svg",
            "active": dash_active,
            "seq_no": dash_seq_no,
        },
        "scheduled": {
            "id": "scheduled",
            "name": sched_name,
            "icon": "/static/icons/RECURRING.svg",
            "active": sched_active,
            "count": sched_count,
        },
        "deleted": {
            "id": "deleted",
            "name": deleted_name,
            "icon": "/static/icons/TRASH.svg",
            "active": deleted_active,
            "seq_no": deleted_seq_no,
            "count": deleted_count,
            "saved_defaults": _extract_check_filter_defaults(
                infotable,
                -2,
                use_per_account_filter=use_per_acct,
                checking_ranges=checking_ranges,
                payee_id_by_name=payee_id_by_name,
                cat_id_by_fullname=cat_id_by_fullname,
            ),
        },
        "sections": visible_sections,
        "section": bank_section_fallback or {
            "id": "bank-all",
            "name": "Bank Accounts",
            "icon": "/static/icons/SAVINGS_NORMAL.svg",
            "saved_defaults": {},
        },
        "accounts": accounts_by_type.get("Checking", []),
        "stock_show_non_zero": bool(settings.get("stock_show_non_zero", False)),
        "lookups": {
            "payees": payees,
            "categories": categories,
            "tags": tags,
            "user_colors": settings.get("user_colors") or {},
            "checking_ranges": checking_ranges,
        },
    }


def _load_udfc_map(conn) -> Tuple[List[int], Dict[int, Dict[int, str]]]:
    cur = conn.cursor()
    if not _table_exists(cur, "FIELD_V1") or not _table_exists(cur, "FIELDVALUE_V1"):
        return [], {}
    cur.execute(
        "SELECT FIELDID FROM FIELD_V1 WHERE REFTYPE = 'Transaction' ORDER BY FIELDID LIMIT 5"
    )
    field_ids = [int(r["FIELDID"]) for r in cur.fetchall()]
    if not field_ids:
        return [], {}
    f_pos = {fid: idx for idx, fid in enumerate(field_ids)}
    ph = ",".join("?" for _ in field_ids)
    cur.execute(
        f"SELECT REFID, FIELDID, CONTENT FROM FIELDVALUE_V1 WHERE FIELDID IN ({ph})",
        field_ids,
    )
    by_trx: Dict[int, Dict[int, str]] = defaultdict(dict)
    for r in cur.fetchall():
        ref_id = int(r["REFID"])
        fid = int(r["FIELDID"])
        if fid in f_pos:
            by_trx[ref_id][f_pos[fid]] = str(r["CONTENT"] or "")
    return field_ids, by_trx


def get_account_transactions(
    conn,
    account_target: str,
    begin_date: Optional[str] = None,
    end_date: Optional[str] = None,
    status: Optional[str] = None,
    trans_code: Optional[str] = None,
    payee_id: Optional[int] = None,
    category_id: Optional[int] = None,
    include_subcategories: bool = False,
    amount_min: Optional[float] = None,
    amount_max: Optional[float] = None,
    number: Optional[str] = None,
    notes: Optional[str] = None,
    tag_id: Optional[int] = None,
    color_id: Optional[int] = None,
    search: Optional[str] = None,
    sort_col: Optional[int] = None,
    sort_asc: Optional[bool] = None,
    sort_col2: Optional[int] = None,
    sort_asc2: Optional[bool] = None,
    page: int = 1,
    page_size: int = 200,
) -> Optional[Dict[str, Any]]:
    """Query read-only Checking transactions with MMEX columns, running balance, filters, sorting, and row colors."""
    settings = load_db_settings(conn)
    cur = conn.cursor()
    date_fmt = settings.get("date_format", "%Y-%m-%d")
    use_dt = bool(settings.get("use_trans_datetime", False))
    user_colors = settings.get("user_colors") or {}
    do_not_color_future = bool(settings.get("do_not_color_future", True))
    do_special_reconciled = bool(settings.get("do_special_color_reconciled", False))
    treat_date_as_sn = bool(settings.get("treat_date_as_sn", False))

    if not _table_exists(cur, "ACCOUNTLIST_V1") or not _table_exists(cur, "CHECKINGACCOUNT_V1"):
        return None

    target = (account_target or "").strip()
    is_deleted_view = target.lower() == "deleted"
    group_meta = None if is_deleted_view else _SECTION_BY_TARGET.get(target.lower())
    is_group_view = group_meta is not None
    acct_info: Optional[Dict[str, Any]] = None
    target_ids: List[int] = []

    if is_deleted_view:
        setting_name = "DELETED"
        is_account = False
        has_credit = False
        acct_currency = settings["base_currency"]
        account_title = "Deleted Transactions"
        raw_nav = (settings.get("infotable") or {}).get("NAVIGATOR_SETTINGS") or ""
        if raw_nav:
            try:
                doc = json.loads(raw_nav)
                for entry in (doc.get("data") if isinstance(doc, dict) else None) or []:
                    if isinstance(entry, dict) and entry.get("id") == 16:
                        ov_name = str(entry.get("name") or "").strip()
                        if ov_name:
                            account_title = ov_name
                        break
            except (json.JSONDecodeError, TypeError):
                pass
        statement_date = ""
    elif is_group_view:
        cur.execute(
            "SELECT ACCOUNTID, INITIALBAL, CURRENCYID, CREDITLIMIT FROM ACCOUNTLIST_V1 WHERE ACCOUNTTYPE = ?",
            (group_meta["account_type"],),
        )
        all_chk = cur.fetchall()
        target_ids = [int(r["ACCOUNTID"]) for r in all_chk]
        setting_name = "TRANS2"
        is_account = False
        has_credit = False
        acct_currency = settings["base_currency"]
        nav_sections = {s["id"]: s for s in _resolve_navigator_sections(settings.get("infotable") or {})}
        account_title = (nav_sections.get(group_meta["id"]) or group_meta)["name"]
        statement_date = ""
    else:
        if not target.isdigit():
            return None
        aid = int(target)
        cur.execute(
            """
            SELECT a.*, c.PFX_SYMBOL, c.SFX_SYMBOL, c.DECIMAL_POINT, c.GROUP_SEPARATOR, c.SCALE, c.CURRENCY_SYMBOL
            FROM ACCOUNTLIST_V1 a
            LEFT JOIN CURRENCYFORMATS_V1 c ON a.CURRENCYID = c.CURRENCYID
            WHERE a.ACCOUNTID = ?
            LIMIT 1
            """,
            (aid,),
        )
        arow = cur.fetchone()
        if not arow:
            return None
        acct_info = dict(arow)
        target_ids = [aid]
        is_account = True
        has_credit = float(acct_info.get("CREDITLIMIT") or 0) != 0.0
        setting_name = "TRANS3" if has_credit else "TRANS1"
        acct_currency = {
            k: acct_info.get(k)
            for k in ("PFX_SYMBOL", "SFX_SYMBOL", "DECIMAL_POINT", "GROUP_SEPARATOR", "SCALE", "CURRENCY_SYMBOL")
        }
        account_title = str(acct_info.get("ACCOUNTNAME") or "")
        statement_date = str(acct_info.get("STATEMENTDATE") or "")[:10]

    list_prefs = load_journal_list_prefs(
        conn,
        setting_name,
        is_account=is_account,
        has_credit=has_credit,
        use_trans_datetime=use_dt,
        is_deleted=is_deleted_view,
    )

    p_sort_col = sort_col if sort_col is not None else list_prefs["sort_col_ids"][0]
    p_sort_asc = sort_asc if sort_asc is not None else list_prefs["sort_asc"][0]
    s_sort_col = sort_col2 if sort_col2 is not None else (list_prefs["sort_col_ids"][1] if len(list_prefs["sort_col_ids"]) > 1 else 1)
    s_sort_asc = sort_asc2 if sort_asc2 is not None else (list_prefs["sort_asc"][1] if len(list_prefs["sort_asc"]) > 1 else p_sort_asc)

    balance_valid = False if is_deleted_view else ((p_sort_col == 22) or (p_sort_col == 2 and treat_date_as_sn))

    cur.execute("PRAGMA table_info(CHECKINGACCOUNT_V1)")
    trx_cols = {str(col[1]).upper() for col in cur.fetchall()}

    if (not is_deleted_view and not target_ids) or (is_deleted_view and "DELETEDTIME" not in trx_cols):
        return {
            "account": {"id": target, "name": account_title, "is_account": is_account, "is_deleted": is_deleted_view, "show_summary": False, "setting_name": setting_name, "statement_date": statement_date},
            "summary": {"balance": format_currency(0.0, acct_currency, True), "reconciled_balance": format_currency(0.0, acct_currency, True), "difference": format_currency(0.0, acct_currency, True)},
            "columns": list_prefs["columns"],
            "sort": {"col1": p_sort_col, "asc1": p_sort_asc, "col2": s_sort_col, "asc2": s_sort_asc, "balance_valid": balance_valid},
            "checking_ranges": load_checking_date_ranges(conn, statement_date),
            "rows": [],
            "pagination": {"page": 1, "page_size": page_size, "total_count": 0, "total_pages": 1},
        }

    # Preload lookups
    acct_names: Dict[int, str] = {}
    acct_currencies: Dict[int, Dict[str, Any]] = {}
    cur.execute(
        """
        SELECT a.ACCOUNTID, a.ACCOUNTNAME, c.PFX_SYMBOL, c.SFX_SYMBOL, c.DECIMAL_POINT, c.GROUP_SEPARATOR, c.SCALE
        FROM ACCOUNTLIST_V1 a
        LEFT JOIN CURRENCYFORMATS_V1 c ON a.CURRENCYID = c.CURRENCYID
        """
    )
    for r in cur.fetchall():
        rid = int(r["ACCOUNTID"])
        acct_names[rid] = str(r["ACCOUNTNAME"] or "")
        acct_currencies[rid] = {k: r[k] for k in ("PFX_SYMBOL", "SFX_SYMBOL", "DECIMAL_POINT", "GROUP_SEPARATOR", "SCALE")}

    cat_fullnames = _load_category_fullnames(conn)

    splits_by_trx: Dict[int, List[Tuple[int, float, str]]] = defaultdict(list)
    if _table_exists(cur, "SPLITTRANSACTIONS_V1"):
        cur.execute("SELECT TRANSID, CATEGID, SPLITTRANSAMOUNT, COALESCE(NOTES, '') AS NOTES FROM SPLITTRANSACTIONS_V1")
        for sr in cur.fetchall():
            splits_by_trx[int(sr["TRANSID"])].append(
                (int(sr["CATEGID"]) if sr["CATEGID"] is not None else -1, float(sr["SPLITTRANSAMOUNT"] or 0), str(sr["NOTES"] or ""))
            )

    tags_by_trx: Dict[int, List[Tuple[int, str]]] = defaultdict(list)
    if _table_exists(cur, "TAGLINK_V1") and _table_exists(cur, "TAG_V1"):
        cur.execute(
            """
            SELECT tl.REFID, t.TAGID, t.TAGNAME
            FROM TAGLINK_V1 tl
            JOIN TAG_V1 t ON tl.TAGID = t.TAGID
            WHERE tl.REFTYPE = 'Transaction'
            """
        )
        for tr in cur.fetchall():
            tags_by_trx[int(tr["REFID"])].append((int(tr["TAGID"]), str(tr["TAGNAME"] or "")))

    _, udfc_by_trx = _load_udfc_map(conn)

    color_sel = "t.COLOR" if "COLOR" in trx_cols else "-1 AS COLOR"
    lastupd_sel = "t.LASTUPDATEDTIME" if "LASTUPDATEDTIME" in trx_cols else "'' AS LASTUPDATEDTIME"
    deleted_sel = "t.DELETEDTIME" if "DELETEDTIME" in trx_cols else "'' AS DELETEDTIME"

    order_sql = "t.TRANSDATE ASC, t.TRANSID ASC" if use_dt else "substr(t.TRANSDATE, 1, 10) ASC, t.TRANSID ASC"
    if is_deleted_view:
        cur.execute(
            f"""
            SELECT
                t.TRANSID, t.ACCOUNTID, t.TOACCOUNTID, t.PAYEEID, t.CATEGID,
                t.TRANSCODE, t.TRANSAMOUNT, t.TOTRANSAMOUNT, t.STATUS,
                t.TRANSACTIONNUMBER, t.NOTES, t.TRANSDATE, {color_sel}, {lastupd_sel}, {deleted_sel},
                COALESCE(p.PAYEENAME, '') AS PAYEENAME
            FROM CHECKINGACCOUNT_V1 t
            LEFT JOIN PAYEE_V1 p ON t.PAYEEID = p.PAYEEID
            WHERE IFNULL(t.DELETEDTIME, '') != ''
            ORDER BY {order_sql}
            """
        )
    else:
        ph = ",".join("?" for _ in target_ids)
        cur.execute(
            f"""
            SELECT
                t.TRANSID, t.ACCOUNTID, t.TOACCOUNTID, t.PAYEEID, t.CATEGID,
                t.TRANSCODE, t.TRANSAMOUNT, t.TOTRANSAMOUNT, t.STATUS,
                t.TRANSACTIONNUMBER, t.NOTES, t.TRANSDATE, {color_sel}, {lastupd_sel}, {deleted_sel},
                COALESCE(p.PAYEENAME, '') AS PAYEENAME
            FROM CHECKINGACCOUNT_V1 t
            LEFT JOIN PAYEE_V1 p ON t.PAYEEID = p.PAYEEID
            WHERE IFNULL(t.DELETEDTIME, '') = '' AND (t.ACCOUNTID IN ({ph}) OR (t.TRANSCODE = 'Transfer' AND t.TOACCOUNTID IN ({ph})))
            ORDER BY {order_sql}
            """,
            target_ids + target_ids,
        )

    target_set = set(target_ids)
    if is_deleted_view:
        running_bal = 0.0
    elif acct_info:
        running_bal = float(acct_info.get("INITIALBAL") or 0.0)
    else:
        rate_resolver = _CurrencyRateResolver(conn, settings)
        today_iso_bal = date.today().isoformat()
        running_bal = sum(
            float(chk["INITIALBAL"] or 0.0) * rate_resolver.get_rate(int(chk["CURRENCYID"] or -1), today_iso_bal)
            for chk in all_chk
        )
    reconciled_bal = running_bal
    credit_limit = float(acct_info.get("CREDITLIMIT") or 0.0) if acct_info else 0.0
    today_iso = date.today().isoformat()

    all_rows: List[Dict[str, Any]] = []
    sn = 0
    for r in cur.fetchall():
        tid = int(r["TRANSID"])
        aid = int(r["ACCOUNTID"])
        toid = int(r["TOACCOUNTID"]) if r["TOACCOUNTID"] is not None else -1
        pid = int(r["PAYEEID"]) if r["PAYEEID"] is not None else -1
        cid = int(r["CATEGID"]) if r["CATEGID"] is not None else -1
        tcode = str(r["TRANSCODE"] or "")
        amt = float(r["TRANSAMOUNT"] or 0)
        to_amt = float(r["TOTRANSAMOUNT"] or amt)
        tstatus = str(r["STATUS"] or "").strip()
        raw_dt = str(r["TRANSDATE"] or "")
        tdate = raw_dt[:10]
        ttime = raw_dt[11:19] if len(raw_dt) >= 19 else ""
        tnum = str(r["TRANSACTIONNUMBER"] or "")
        tnotes = str(r["NOTES"] or "")
        last_upd_raw = str(r["LASTUPDATEDTIME"] or "")
        last_upd = format_mmex_utc_datetime(last_upd_raw, date_fmt) if last_upd_raw else ""
        deleted_raw = str(r["DELETEDTIME"] or "")
        deleted_disp = format_mmex_utc_datetime(deleted_raw, date_fmt) if deleted_raw else ""

        try:
            row_color_id = int(r["COLOR"]) if r["COLOR"] is not None else 0
        except (ValueError, TypeError):
            row_color_id = 0
        if row_color_id < 0 or row_color_id > 7:
            row_color_id = 0

        # Compute account flow for single account or bank-all view
        is_void = tstatus.upper() == "V"
        if is_deleted_view:
            flow = 0.0
        elif is_void:
            flow = 0.0
        elif is_account:
            view_aid = target_ids[0]
            if tcode == "Withdrawal":
                flow = -amt if aid == view_aid else 0.0
            elif tcode == "Deposit":
                flow = amt if aid == view_aid else 0.0
            elif tcode == "Transfer":
                if aid == toid:
                    flow = 0.0
                elif aid == view_aid:
                    flow = -amt
                elif toid == view_aid:
                    flow = to_amt
                else:
                    flow = 0.0
            else:
                flow = 0.0
        else:
            # Bank Accounts combined: transfers between two checking accounts net to 0 per flow perspective
            if tcode == "Withdrawal" and aid in target_set:
                flow = -amt
            elif tcode == "Deposit" and aid in target_set:
                flow = amt
            elif tcode == "Transfer":
                if aid in target_set and toid not in target_set:
                    flow = -amt
                elif toid in target_set and aid not in target_set:
                    flow = to_amt
                elif aid in target_set and toid in target_set:
                    flow = 0.0
                else:
                    flow = 0.0
            else:
                flow = 0.0

        running_bal += flow
        if tstatus.upper() == "R" and not is_deleted_view:
            reconciled_bal += flow
        sn += 1

        # Account & Payee display (for transfers, mirror MMEX > Account / < Account)
        disp_acct_id = aid
        if tcode == "Transfer" and toid > 0:
            if is_deleted_view:
                payee_disp = f"> {acct_names.get(toid, '')}"
            elif is_account and toid == target_ids[0]:
                payee_disp = f"< {acct_names.get(aid, '')}"
            elif not is_account and aid not in target_set and toid in target_set:
                disp_acct_id = toid
                payee_disp = f"< {acct_names.get(aid, '')}"
            else:
                payee_disp = f"> {acct_names.get(toid, '')}"
        elif is_foreign_transfer_display(tcode, toid):
            prefix = "< " if tcode == "Deposit" else "> "
            payee_disp = f"{prefix}{r['PAYEENAME'] or ''}"
        else:
            payee_disp = str(r["PAYEENAME"] or "")
        status_disp = f"< {tstatus}" if is_foreign_transaction(tcode, toid) else tstatus

        sp_rows = splits_by_trx.get(tid)
        if sp_rows:
            cat_disp = "Split Category"
            cat_ids_set = {scid for scid, _, _ in sp_rows}
        else:
            cat_disp = cat_fullnames.get(cid, "") if cid > 0 else ""
            cat_ids_set = {cid} if cid > 0 else set()

        trx_tags = tags_by_trx.get(tid, [])
        tag_names = ", ".join(tn for _, tn in trx_tags)
        tag_ids_set = {tgid for tgid, _ in trx_tags}

        if is_deleted_view:
            if tcode == "Withdrawal":
                withdrawal_val, deposit_val = amt, None
                abs_amt_val = amt
            elif tcode == "Deposit":
                withdrawal_val, deposit_val = None, amt
                abs_amt_val = amt
            elif tcode == "Transfer":
                withdrawal_val, deposit_val = amt, to_amt
                abs_amt_val = amt
            else:
                withdrawal_val, deposit_val = None, None
                abs_amt_val = 0.0
        elif is_void:
            if tcode == "Withdrawal" and (is_account or aid in target_set):
                withdrawal_val, deposit_val = amt, None
            elif tcode == "Deposit" and (is_account or aid in target_set):
                withdrawal_val, deposit_val = None, amt
            elif tcode == "Transfer":
                if not is_account and aid in target_set and toid in target_set:
                    withdrawal_val, deposit_val = amt, to_amt
                elif is_account and toid == target_ids[0]:
                    withdrawal_val, deposit_val = None, to_amt
                elif not is_account and aid not in target_set and toid in target_set:
                    withdrawal_val, deposit_val = None, to_amt
                else:
                    withdrawal_val, deposit_val = amt, None
            else:
                withdrawal_val, deposit_val = None, None
            abs_amt_val = 0.0
        elif not is_account and tcode == "Transfer" and aid in target_set and toid in target_set:
            withdrawal_val = amt
            deposit_val = to_amt
            abs_amt_val = abs(flow)
        else:
            withdrawal_val = -flow if flow < -1e-9 else None
            deposit_val = flow if flow > 1e-9 else None
            abs_amt_val = abs(flow)
        row_cur = acct_currency if is_account else acct_currencies.get(disp_acct_id, acct_currency)
        dep_cur = acct_currencies.get(toid, row_cur) if (is_deleted_view and tcode == "Transfer" and toid > 0) else row_cur

        use_sym = not is_account
        w_str = format_currency(withdrawal_val, row_cur, with_symbol=use_sym) if withdrawal_val is not None else ""
        d_str = format_currency(deposit_val, dep_cur, with_symbol=use_sym) if deposit_val is not None else ""
        if is_void:
            if w_str:
                w_str = f"* {w_str}"
            if d_str:
                d_str = f"* {d_str}"

        udfc_vals = udfc_by_trx.get(tid, {})
        all_rows.append(
            {
                "id": tid,
                "sn": sn,
                "date_iso": tdate,
                "date_disp": format_mmex_date(tdate, date_fmt),
                "time": ttime,
                "number": tnum,
                "account_id": disp_acct_id,
                "account": acct_names.get(disp_acct_id, ""),
                "payee_id": pid,
                "payee": payee_disp,
                "status": status_disp,
                "status_raw": tstatus,
                "status_icon": _STATUS_ICONS.get(tstatus.upper(), _STATUS_ICONS[""]),
                "category_ids": cat_ids_set,
                "category": cat_disp,
                "tag_ids": tag_ids_set,
                "tags": tag_names,
                "trans_code": tcode,
                "withdrawal_val": withdrawal_val,
                "withdrawal": w_str,
                "deposit_val": deposit_val,
                "deposit": d_str,
                "balance_val": running_bal,
                "balance": format_currency(running_bal, row_cur),
                "credit_val": (credit_limit + running_bal) if has_credit else 0.0,
                "credit": format_currency(credit_limit + running_bal, row_cur) if has_credit else "",
                "notes": tnotes,
                "deleted_time": deleted_disp,
                "deleted_time_raw": deleted_raw,
                "updated_time": last_upd,
                "updated_time_raw": last_upd_raw,
                "udfc01": udfc_vals.get(0, ""),
                "udfc02": udfc_vals.get(1, ""),
                "udfc03": udfc_vals.get(2, ""),
                "udfc04": udfc_vals.get(3, ""),
                "udfc05": udfc_vals.get(4, ""),
                "color_id": row_color_id,
                "is_future": bool(tdate and tdate > today_iso),
                "abs_amount": abs_amt_val,
                "raw_datetime": raw_dt,
            }
        )

    # Apply filters
    status_set = {s.strip().upper() for s in status.split(",") if s is not None} if status is not None and status != "" else None
    if status == "NONE":
        status_set = {""}
    tcode_set = {c.strip() for c in trans_code.split(",") if c.strip()} if trans_code else None
    cat_filter_set: Optional[set] = None
    if category_id is not None and category_id > 0:
        cat_filter_set = _collect_category_subtree(conn, category_id) if include_subcategories else {category_id}

    num_q = (number or "").strip().lower()
    notes_q = (notes or "").strip().lower()
    search_q = (search or "").strip().lower()

    filtered: List[Dict[str, Any]] = []
    for row in all_rows:
        if begin_date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", begin_date.strip()) and row["date_iso"] < begin_date.strip():
            continue
        if end_date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", end_date.strip()) and row["date_iso"] > end_date.strip():
            continue
        if status_set is not None and row["status_raw"].upper() not in status_set:
            continue
        if tcode_set is not None and row["trans_code"] not in tcode_set:
            continue
        if payee_id is not None and payee_id > 0 and row["payee_id"] != payee_id:
            continue
        if cat_filter_set is not None and not (row["category_ids"] & cat_filter_set):
            continue
        if amount_min is not None and row["abs_amount"] < amount_min:
            continue
        if amount_max is not None and row["abs_amount"] > amount_max:
            continue
        if num_q and num_q not in row["number"].lower():
            continue
        if notes_q and notes_q not in row["notes"].lower():
            continue
        if tag_id is not None and tag_id > 0 and tag_id not in row["tag_ids"]:
            continue
        if color_id is not None and color_id >= 0 and row["color_id"] != color_id:
            continue
        if search_q:
            haystack = " ".join([
                str(row["id"]),
                row["date_disp"],
                row["number"],
                row["account"],
                row["payee"],
                row["category"],
                row["tags"],
                row["withdrawal"],
                row["deposit"],
                row["notes"],
                row["deleted_time"],
                row["updated_time"],
                row["udfc01"],
                row["udfc02"],
                row["udfc03"],
                row["udfc04"],
                row["udfc05"],
            ]).lower()
            if search_q not in haystack:
                continue
        filtered.append(row)

    # Primary & Secondary sorting (JournalList.cpp:545-625)
    def _sort_key(col_id: int):
        def _key(r: Dict[str, Any]):
            if col_id == 1:
                return r["id"]
            if col_id == 2:
                return (r["raw_datetime"] if use_dt else r["date_iso"], r["id"])
            if col_id == 3:
                return r["time"]
            if col_id == 4:
                return r["number"].lower()
            if col_id == 5:
                return r["account"].lower()
            if col_id == 6:
                return r["payee"].lower()
            if col_id == 7:
                return r["status"].lower()
            if col_id == 8:
                return r["category"].lower()
            if col_id == 9:
                return r["tags"].lower()
            if col_id == 10:
                return (r["withdrawal_val"] is None, r["withdrawal_val"] or 0.0)
            if col_id == 11:
                return (r["deposit_val"] is None, r["deposit_val"] or 0.0)
            if col_id in (12, 13):
                return r["balance_val"]
            if col_id == 14:
                return r["notes"].lower()
            if col_id == 15:
                return r["deleted_time_raw"]
            if col_id == 16:
                return r["udfc01"].lower()
            if col_id == 17:
                return r["udfc02"].lower()
            if col_id == 18:
                return r["udfc03"].lower()
            if col_id == 19:
                return r["udfc04"].lower()
            if col_id == 20:
                return r["udfc05"].lower()
            if col_id == 21:
                return r["updated_time_raw"]
            return r["sn"]
        return _key

    filtered.sort(key=_sort_key(s_sort_col), reverse=not s_sort_asc)
    filtered.sort(key=_sort_key(p_sort_col), reverse=not p_sort_asc)

    # Pagination (page_size <= 0 returns all rows for virtual scrolling)
    total_count = len(filtered)
    if int(page_size) <= 0:
        p_size = 0
        total_pages = 1
        cur_page = 1
        page_rows = filtered
    else:
        p_size = max(1, min(1000, int(page_size)))
        total_pages = max(1, (total_count + p_size - 1) // p_size)
        cur_page = max(1, min(total_pages, int(page)))
        start_idx = (cur_page - 1) * p_size
        page_rows = filtered[start_idx:start_idx + p_size]

    # Row coloring matching JournalList::OnGetItemAttr & mmImage.cpp:191-196
    alt_bg = "#E0E7F0" if is_group_view else "#F0F5EB"
    future_fg = "#7486A8"
    out_rows: List[Dict[str, Any]] = []
    for idx, row in enumerate(page_rows):
        in_future = row["is_future"]
        cid = row["color_id"]
        bg_color = ""
        fg_color = ""
        bold = False

        if in_future and do_not_color_future:
            fg_color = future_fg
            bg_color = alt_bg if idx % 2 else "#FFFFFF"
        else:
            not_rec = do_special_reconciled and (not in_future) and (row["status_raw"].upper() != "R")
            bold = not_rec
            if 1 <= cid <= 7:
                bg_color = user_colors.get(cid, "")
                fg_color = best_font_color(bg_color) if bg_color else ""
            else:
                if in_future:
                    fg_color = future_fg
                bg_color = alt_bg if idx % 2 else "#FFFFFF"

        out_rows.append(
            {
                "id": row["id"],
                "sn": row["sn"],
                "icon": row["status_icon"],
                "date": row["date_disp"],
                "time": row["time"],
                "number": row["number"],
                "account": row["account"],
                "payee": row["payee"],
                "status": row["status"],
                "status_raw": row["status_raw"],
                "category": row["category"],
                "tags": row["tags"],
                "withdrawal": row["withdrawal"],
                "deposit": row["deposit"],
                "balance": row["balance"] if balance_valid else "",
                "credit": row["credit"],
                "notes": row["notes"],
                "deleted_time": row["deleted_time"],
                "updated_time": row["updated_time"],
                "udfc01": row["udfc01"],
                "udfc02": row["udfc02"],
                "udfc03": row["udfc03"],
                "udfc04": row["udfc04"],
                "udfc05": row["udfc05"],
                "style": {
                    "bg_color": bg_color,
                    "fg_color": fg_color,
                    "bold": bold,
                    "color_id": cid,
                },
            }
        )

    diff_bal = running_bal - reconciled_bal
    summary_payload: Dict[str, Any] = {
        "balance": format_currency(running_bal, acct_currency, True),
        "reconciled_balance": format_currency(reconciled_bal, acct_currency, True),
        "difference": format_currency(diff_bal, acct_currency, True),
    }
    if has_credit:
        avail_credit = credit_limit + running_bal
        used_pct = 0.0
        if credit_limit > 0 and running_bal < 0:
            used_pct = max(0.0, (-running_bal / credit_limit) * 100.0)
        summary_payload["credit_limit"] = format_currency(credit_limit, acct_currency, True)
        summary_payload["available_credit"] = format_currency(avail_credit, acct_currency, True)
        summary_payload["credit_usage_pct"] = round(used_pct, 1)

    return {
        "account": {
            "id": target,
            "name": account_title,
            "is_account": is_account,
            "is_deleted": is_deleted_view,
            "show_summary": is_account,
            "setting_name": setting_name,
            "statement_date": statement_date,
            "has_credit": has_credit,
            "credit_limit": format_currency(credit_limit, acct_currency, True) if has_credit else None,
        },
        "summary": summary_payload,
        "columns": list_prefs["columns"],
        "sort": {
            "col1": p_sort_col,
            "asc1": p_sort_asc,
            "col2": s_sort_col,
            "asc2": s_sort_asc,
            "balance_valid": balance_valid,
        },
        "checking_ranges": load_checking_date_ranges(conn, statement_date),
        "rows": out_rows,
        "pagination": {
            "page": cur_page,
            "page_size": p_size,
            "total_count": total_count,
            "total_pages": total_pages,
        },
    }


def get_transaction_detail(conn, trans_id: int) -> Optional[Dict[str, Any]]:
    """Return full read-only transaction detail payload for the View Transaction modal."""
    settings = load_db_settings(conn)
    cur = conn.cursor()
    date_fmt = settings.get("date_format", "%Y-%m-%d")
    user_colors = settings.get("user_colors") or {}
    cat_fullnames = _load_category_fullnames(conn)

    if not _table_exists(cur, "CHECKINGACCOUNT_V1"):
        return None

    cur.execute("PRAGMA table_info(CHECKINGACCOUNT_V1)")
    trx_cols = {str(col[1]).upper() for col in cur.fetchall()}
    color_sel = "t.COLOR" if "COLOR" in trx_cols else "-1 AS COLOR"

    cur.execute(
        f"""
        SELECT
            t.TRANSID, t.ACCOUNTID, t.TOACCOUNTID, t.PAYEEID, t.CATEGID,
            t.TRANSCODE, t.TRANSAMOUNT, t.TOTRANSAMOUNT, t.STATUS,
            t.TRANSACTIONNUMBER, t.NOTES, t.TRANSDATE, {color_sel},
            a.ACCOUNTNAME, a.CURRENCYID,
            ta.ACCOUNTNAME AS TOACCOUNTNAME,
            COALESCE(p.PAYEENAME, '') AS PAYEENAME,
            c.PFX_SYMBOL, c.SFX_SYMBOL, c.DECIMAL_POINT, c.GROUP_SEPARATOR, c.SCALE, c.CURRENCY_SYMBOL,
            tc.PFX_SYMBOL AS T_PFX, tc.SFX_SYMBOL AS T_SFX, tc.DECIMAL_POINT AS T_DEC,
            tc.GROUP_SEPARATOR AS T_GRP, tc.SCALE AS T_SCALE
        FROM CHECKINGACCOUNT_V1 t
        LEFT JOIN ACCOUNTLIST_V1 a ON t.ACCOUNTID = a.ACCOUNTID
        LEFT JOIN ACCOUNTLIST_V1 ta ON t.TOACCOUNTID = ta.ACCOUNTID
        LEFT JOIN CURRENCYFORMATS_V1 tc ON ta.CURRENCYID = tc.CURRENCYID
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

    raw_dt = str(r["TRANSDATE"] or "")
    tdate = raw_dt[:10]
    ttime = raw_dt[11:19] if len(raw_dt) >= 19 else ""
    tcode = str(r["TRANSCODE"] or "")
    tstatus = str(r["STATUS"] or "").strip()
    amt = float(r["TRANSAMOUNT"] or 0)
    to_amt = float(r["TOTRANSAMOUNT"] or amt)
    cid = int(r["CATEGID"]) if r["CATEGID"] is not None else -1

    row_cur = {k: r[k] for k in ("PFX_SYMBOL", "SFX_SYMBOL", "DECIMAL_POINT", "GROUP_SEPARATOR", "SCALE")}
    to_cur = {
        "PFX_SYMBOL": r["T_PFX"],
        "SFX_SYMBOL": r["T_SFX"],
        "DECIMAL_POINT": r["T_DEC"],
        "GROUP_SEPARATOR": r["T_GRP"],
        "SCALE": r["T_SCALE"],
    }

    splits: List[Dict[str, Any]] = []
    if _table_exists(cur, "SPLITTRANSACTIONS_V1"):
        cur.execute(
            "SELECT CATEGID, SPLITTRANSAMOUNT, COALESCE(NOTES, '') AS NOTES FROM SPLITTRANSACTIONS_V1 WHERE TRANSID = ?",
            (trans_id,),
        )
        for sr in cur.fetchall():
            scid = int(sr["CATEGID"]) if sr["CATEGID"] is not None else -1
            samt = float(sr["SPLITTRANSAMOUNT"] or 0)
            splits.append(
                {
                    "category": cat_fullnames.get(scid, "Uncategorized"),
                    "amount": format_currency(samt, row_cur, with_symbol=True),
                    "notes": str(sr["NOTES"] or ""),
                }
            )

    tags: List[str] = []
    if _table_exists(cur, "TAGLINK_V1") and _table_exists(cur, "TAG_V1"):
        cur.execute(
            """
            SELECT t.TAGNAME
            FROM TAGLINK_V1 tl
            JOIN TAG_V1 t ON tl.TAGID = t.TAGID
            WHERE tl.REFTYPE = 'Transaction' AND tl.REFID = ?
            ORDER BY t.TAGNAME COLLATE NOCASE
            """,
            (trans_id,),
        )
        tags = [str(tr["TAGNAME"] or "") for tr in cur.fetchall()]

    attachments: List[str] = []
    if _table_exists(cur, "ATTACHMENT_V1"):
        cur.execute(
            "SELECT FILENAME, DESCRIPTION FROM ATTACHMENT_V1 WHERE REFTYPE = 'Transaction' AND REFID = ?",
            (trans_id,),
        )
        attachments = [str(ar["DESCRIPTION"] or ar["FILENAME"] or "") for ar in cur.fetchall()]

    custom_fields: List[Dict[str, str]] = []
    if _table_exists(cur, "FIELD_V1") and _table_exists(cur, "FIELDVALUE_V1"):
        cur.execute(
            """
            SELECT f.DESCRIPTION, fv.CONTENT
            FROM FIELDVALUE_V1 fv
            JOIN FIELD_V1 f ON f.FIELDID = fv.FIELDID
            WHERE f.REFTYPE = 'Transaction' AND fv.REFID = ?
            ORDER BY f.FIELDID
            """,
            (trans_id,),
        )
        custom_fields = [
            {"name": str(fr["DESCRIPTION"] or ""), "value": str(fr["CONTENT"] or "")}
            for fr in cur.fetchall()
        ]

    try:
        color_id = int(r["COLOR"]) if r["COLOR"] is not None else 0
    except (ValueError, TypeError):
        color_id = 0
    color_hex = user_colors.get(color_id, "") if 1 <= color_id <= 7 else ""
    weekday = ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", tdate):
        try:
            weekday = date.fromisoformat(tdate).strftime("%A")
        except ValueError:
            weekday = ""
    is_advanced = (tcode == "Transfer" and abs(to_amt - amt) > 1e-9)

    stock_link: Optional[Dict[str, Any]] = None
    if _table_exists(cur, "TRANSLINK_V1") and _table_exists(cur, "STOCK_V1"):
        cur.execute(
            """
            SELECT s.STOCKNAME, s.SYMBOL, s.NOTES AS STOCKNOTES,
                   si.SHARENUMBER, si.SHAREPRICE, si.SHARECOMMISSION, si.SHARELOT
            FROM TRANSLINK_V1 tl
            JOIN STOCK_V1 s ON s.STOCKID = tl.LINKRECORDID
            LEFT JOIN SHAREINFO_V1 si ON si.CHECKINGACCOUNTID = tl.CHECKINGACCOUNTID
            WHERE tl.LINKTYPE = 'Stock' AND tl.CHECKINGACCOUNTID = ?
            LIMIT 1
            """,
            (trans_id,),
        )
        slr = cur.fetchone()
        if slr:
            row_cur_4 = dict(row_cur)
            row_cur_4["SCALE"] = 10000
            sh_num = float(slr["SHARENUMBER"] or 0.0)
            sh_price = float(slr["SHAREPRICE"] or 0.0)
            sh_comm = float(slr["SHARECOMMISSION"] or 0.0)
            stock_link = {
                "company_name": str(slr["STOCKNAME"] or ""),
                "symbol": str(slr["SYMBOL"] or ""),
                "share_lot": str(slr["SHARELOT"] or ""),
                "share_number": _format_shares(abs(sh_num)) if sh_num else "0",
                "share_price": format_currency(sh_price, row_cur_4, with_symbol=False),
                "commission": format_currency(sh_comm, row_cur_4, with_symbol=False),
                "notes": str(slr["STOCKNOTES"] or ""),
            }

    return {
        "id": trans_id,
        "date": format_mmex_date(tdate, date_fmt),
        "time": ttime,
        "weekday": weekday,
        "status": tstatus,
        "status_label": _STATUS_LABELS.get(tstatus.upper(), tstatus or "Unreconciled"),
        "type": tcode,
        "advanced": is_advanced,
        "account_name": str(r["ACCOUNTNAME"] or ""),
        "to_account_name": str(r["TOACCOUNTNAME"] or ""),
        "currency_symbol": str(r["CURRENCY_SYMBOL"] or ""),
        "amount": format_currency(amt, row_cur, with_symbol=True),
        "amount_plain": format_currency(amt, row_cur, with_symbol=False),
        "to_amount": format_currency(to_amt, to_cur if r["T_SCALE"] else row_cur, with_symbol=True) if tcode == "Transfer" else "",
        "to_amount_plain": format_currency(to_amt, to_cur if r["T_SCALE"] else row_cur, with_symbol=False) if is_advanced else "",
        "fx_rate": f"{(to_amt / amt):.4f}" if (tcode == "Transfer" and amt > 0 and abs(to_amt - amt) > 1e-9) else "",
        "payee_name": str(r["PAYEENAME"] or ""),
        "category_name": "Split Category" if splits else (cat_fullnames.get(cid, "") if cid > 0 else ""),
        "splits": splits,
        "number": str(r["TRANSACTIONNUMBER"] or ""),
        "notes": str(r["NOTES"] or ""),
        "color_id": color_id,
        "color_hex": color_hex,
        "tags": tags,
        "attachments": attachments,
        "custom_fields": custom_fields,
        "stock_link": stock_link,
    }


_REPEAT_MODE_NAMES = {
    0: "Manual",
    1: "Suggested",
    2: "Automated",
}

_REPEAT_FREQ_NAMES = {
    0: "Once",
    1: "Weekly",
    2: "Fortnightly",
    3: "Monthly",
    4: "Every 2 Months",
    5: "Quarterly",
    6: "Half-Yearly",
    7: "Yearly",
    8: "Four Months",
    9: "Four Weeks",
    10: "Daily",
    11: "In %s Days",
    12: "In %s Months",
    13: "Every %s Days",
    14: "Every %s Months",
    15: "Monthly (last day)",
    16: "Monthly (last business day)",
}


def _decode_repeat(repeats_raw: Any, num_occ_raw: Any) -> Dict[str, Any]:
    """Decode MMEX BILLSDEPOSITS_V1 REPEATS & NUMOCCURRENCES per src/data/_Repeat.cpp."""
    try:
        repeats = int(repeats_raw or 0)
    except (ValueError, TypeError):
        repeats = 0
    try:
        num_occ = int(num_occ_raw if num_occ_raw is not None else -1)
    except (ValueError, TypeError):
        num_occ = -1

    mode_id = repeats // 100
    freq_id = repeats % 100
    if mode_id not in _REPEAT_MODE_NAMES:
        mode_id = 0
    if freq_id not in _REPEAT_FREQ_NAMES:
        freq_id = 0

    has_x = freq_id in (11, 12, 13, 14)
    is_in_x = freq_id in (11, 12)
    is_every_x = freq_id in (13, 14)
    is_once = freq_id == 0

    if is_once:
        m_num, m_x = 1, -1
    elif not has_x and (num_occ > 0 or num_occ == -1):
        m_num, m_x = num_occ, -1
    elif is_in_x and num_occ > 0:
        m_num, m_x = 2, num_occ
    elif is_every_x and num_occ > 0:
        m_num, m_x = -1, num_occ
    else:
        m_num, m_x = 1, -1

    freq_tpl = _REPEAT_FREQ_NAMES[freq_id]
    freq_list_label = freq_tpl.replace("%s", str(m_x if m_x > 0 else 0)) if has_x else freq_tpl
    freq_dialog_label = freq_tpl.replace("%s", "(n)") if has_x else freq_tpl

    if freq_id in (11, 13):
        num_label = "Days"
        num_value = str(m_x) if m_x > 0 else ""
    elif freq_id in (12, 14):
        num_label = "Months"
        num_value = str(m_x) if m_x > 0 else ""
    else:
        num_label = "Payments Left"
        num_value = str(m_num) if m_num > 0 else ""

    return {
        "mode_id": mode_id,
        "mode_name": _REPEAT_MODE_NAMES[mode_id],
        "freq_id": freq_id,
        "frequency": freq_list_label,
        "frequency_dialog": freq_dialog_label,
        "repeats_disp": "∞" if m_num == -1 else str(m_num),
        "repeats_num": m_num,
        "repeat_num_label": num_label,
        "repeat_num_value": num_value,
        "request_user_ack": mode_id == 1,
        "auto_execute_silent": mode_id == 2,
    }


def get_scheduled_transactions(
    conn,
    sort_col: Optional[int] = None,
    sort_asc: Optional[bool] = None,
) -> Optional[Dict[str, Any]]:
    """Query read-only Scheduled Transactions (BILLSDEPOSITS_V1) mirroring MMEX SchedPanel/SchedList."""
    settings = load_db_settings(conn)
    cur = conn.cursor()
    date_fmt = settings.get("date_format", "%Y-%m-%d")
    user_colors = settings.get("user_colors") or {}

    if not _table_exists(cur, "BILLSDEPOSITS_V1"):
        return None

    list_prefs = load_sched_list_prefs(conn)
    p_sort_col = sort_col if sort_col is not None else list_prefs["sort_col_ids"][0]
    p_sort_asc = sort_asc if sort_asc is not None else list_prefs["sort_asc"][0]

    cat_fullnames = _load_category_fullnames(conn)

    acct_names: Dict[int, str] = {}
    acct_currencies: Dict[int, Dict[str, Any]] = {}
    if _table_exists(cur, "ACCOUNTLIST_V1"):
        cur.execute(
            """
            SELECT a.ACCOUNTID, a.ACCOUNTNAME, c.PFX_SYMBOL, c.SFX_SYMBOL, c.DECIMAL_POINT, c.GROUP_SEPARATOR, c.SCALE
            FROM ACCOUNTLIST_V1 a
            LEFT JOIN CURRENCYFORMATS_V1 c ON a.CURRENCYID = c.CURRENCYID
            """
        )
        for r in cur.fetchall():
            rid = int(r["ACCOUNTID"])
            acct_names[rid] = str(r["ACCOUNTNAME"] or "")
            acct_currencies[rid] = {
                k: r[k] for k in ("PFX_SYMBOL", "SFX_SYMBOL", "DECIMAL_POINT", "GROUP_SEPARATOR", "SCALE")
            }

    splits_by_bd: Dict[int, List[Tuple[int, float, str]]] = defaultdict(list)
    if _table_exists(cur, "BUDGETSPLITTRANSACTIONS_V1"):
        cur.execute(
            "SELECT TRANSID, CATEGID, SPLITTRANSAMOUNT, COALESCE(NOTES, '') AS NOTES FROM BUDGETSPLITTRANSACTIONS_V1"
        )
        for sr in cur.fetchall():
            splits_by_bd[int(sr["TRANSID"])].append(
                (int(sr["CATEGID"]) if sr["CATEGID"] is not None else -1, float(sr["SPLITTRANSAMOUNT"] or 0), str(sr["NOTES"] or ""))
            )

    tags_by_bd: Dict[int, List[str]] = defaultdict(list)
    if _table_exists(cur, "TAGLINK_V1") and _table_exists(cur, "TAG_V1"):
        cur.execute(
            """
            SELECT tl.REFID, t.TAGNAME
            FROM TAGLINK_V1 tl
            JOIN TAG_V1 t ON tl.TAGID = t.TAGID
            WHERE tl.REFTYPE = 'RecurringTransaction'
            ORDER BY t.TAGNAME COLLATE NOCASE
            """
        )
        for tr in cur.fetchall():
            tags_by_bd[int(tr["REFID"])].append(str(tr["TAGNAME"] or ""))

    cur.execute("PRAGMA table_info(BILLSDEPOSITS_V1)")
    bd_cols = {str(col[1]).upper() for col in cur.fetchall()}
    color_sel = "b.COLOR" if "COLOR" in bd_cols else "-1 AS COLOR"

    cur.execute(
        f"""
        SELECT
            b.BDID, b.ACCOUNTID, b.TOACCOUNTID, b.PAYEEID, b.CATEGID,
            b.TRANSCODE, b.TRANSAMOUNT, b.TOTRANSAMOUNT, b.STATUS,
            b.TRANSACTIONNUMBER, b.NOTES, b.TRANSDATE, b.NEXTOCCURRENCEDATE,
            b.REPEATS, b.NUMOCCURRENCES, {color_sel},
            COALESCE(p.PAYEENAME, '') AS PAYEENAME
        FROM BILLSDEPOSITS_V1 b
        LEFT JOIN PAYEE_V1 p ON b.PAYEEID = p.PAYEEID
        ORDER BY b.TRANSDATE ASC, b.BDID ASC
        """
    )

    today = date.today()
    base_cur = settings["base_currency"]
    raw_rows: List[Dict[str, Any]] = []

    for r in cur.fetchall():
        bdid = int(r["BDID"])
        aid = int(r["ACCOUNTID"])
        toid = int(r["TOACCOUNTID"]) if r["TOACCOUNTID"] is not None else -1
        cid = int(r["CATEGID"]) if r["CATEGID"] is not None else -1
        tcode = str(r["TRANSCODE"] or "")
        amt = float(r["TRANSAMOUNT"] or 0)
        to_amt = float(r["TOTRANSAMOUNT"] or amt)
        tstatus = str(r["STATUS"] or "").strip()
        is_void = tstatus.upper() == "V"

        pay_iso = str(r["TRANSDATE"] or "")[:10]
        due_iso = str(r["NEXTOCCURRENCEDATE"] or "")[:10]

        due_days = 0
        pay_days = 0
        try:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", due_iso):
                due_days = (date.fromisoformat(due_iso) - today).days
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", pay_iso):
                pay_days = (date.fromisoformat(pay_iso) - today).days
        except ValueError:
            pass

        if due_days < 0:
            d = -due_days
            rem_text = f"*{d} day overdue" if d == 1 else f"*{d} days overdue"
            rem_sort = due_days
        elif pay_days < 0:
            d = -pay_days
            rem_text = f"*{d} day delay" if d == 1 else f"*{d} days delay"
            rem_sort = pay_days
        else:
            rem_text = f"{pay_days} day" if pay_days == 1 else f"{pay_days} days"
            rem_sort = pay_days

        rep = _decode_repeat(r["REPEATS"], r["NUMOCCURRENCES"])
        if due_days < 0:
            row_icon = "/static/icons/FOLLOW_UP.svg"
        elif rep["auto_execute_silent"]:
            row_icon = "/static/icons/RUN_AUTO.svg"
        elif rep["request_user_ack"]:
            row_icon = "/static/icons/RUN.svg"
        else:
            row_icon = ""

        # Payee display for transfers mirrors SchedModel::DataExt::real_payee_name()
        if tcode == "Transfer" and toid > 0:
            payee_disp = f"> {acct_names.get(toid, '')}"
        else:
            payee_disp = str(r["PAYEENAME"] or "")

        sp_rows = splits_by_bd.get(bdid)
        cat_disp = "Split Category" if sp_rows else (cat_fullnames.get(cid, "") if cid > 0 else "")

        from_cur = acct_currencies.get(aid, base_cur)
        to_cur = acct_currencies.get(toid, from_cur)
        withdrawal_str = ""
        deposit_str = ""
        w_val = -1.0
        d_val = -1.0
        if tcode in ("Withdrawal", "Transfer"):
            w_val = amt
            withdrawal_str = format_currency(amt, from_cur, with_symbol=True)
            if is_void and withdrawal_str:
                withdrawal_str = f"* {withdrawal_str}"
        if tcode == "Deposit":
            d_val = amt
            deposit_str = format_currency(amt, from_cur, with_symbol=True)
            if is_void and deposit_str:
                deposit_str = f"* {deposit_str}"
        elif tcode == "Transfer":
            d_val = to_amt
            deposit_str = format_currency(to_amt, to_cur, with_symbol=True)
            if is_void and deposit_str:
                deposit_str = f"* {deposit_str}"

        try:
            color_id = int(r["COLOR"]) if r["COLOR"] is not None else 0
        except (ValueError, TypeError):
            color_id = 0
        if color_id < 0 or color_id > 7:
            color_id = 0

        raw_rows.append(
            {
                "id": bdid,
                "icon": row_icon,
                "payment_date_iso": pay_iso,
                "payment_date": format_mmex_date(pay_iso, date_fmt),
                "due_date_iso": due_iso,
                "due_date": format_mmex_date(due_iso, date_fmt),
                "account": acct_names.get(aid, ""),
                "payee": payee_disp,
                "status": tstatus,
                "category": cat_disp,
                "tags": ", ".join(tags_by_bd.get(bdid, [])),
                "withdrawal": withdrawal_str,
                "withdrawal_val": w_val,
                "deposit": deposit_str,
                "deposit_val": d_val,
                "frequency": rep["frequency"],
                "repeats": rep["repeats_disp"],
                "repeats_num": rep["repeats_num"],
                "auto": rep["mode_name"],
                "remaining": rem_text,
                "remaining_sort": rem_sort,
                "number": str(r["TRANSACTIONNUMBER"] or ""),
                "notes": str(r["NOTES"] or "").replace("\n", " "),
                "notes_full": str(r["NOTES"] or ""),
                "color_id": color_id,
            }
        )

    def _sched_sort_key(row: Dict[str, Any]):
        if p_sort_col == 1:
            return row["id"]
        if p_sort_col == 2:
            return (row["payment_date_iso"], row["id"])
        if p_sort_col == 3:
            return (row["due_date_iso"], row["id"])
        if p_sort_col == 4:
            return row["account"].lower()
        if p_sort_col == 5:
            return row["payee"].lower()
        if p_sort_col == 6:
            return row["status"].lower()
        if p_sort_col == 7:
            return row["category"].lower()
        if p_sort_col == 8:
            return row["tags"].lower()
        if p_sort_col == 9:
            return row["withdrawal_val"]
        if p_sort_col == 10:
            return row["deposit_val"]
        if p_sort_col == 11:
            return row["frequency"].lower()
        if p_sort_col == 12:
            return float("inf") if row["repeats_num"] == -1 else row["repeats_num"]
        if p_sort_col == 13:
            return row["auto"].lower()
        if p_sort_col == 14:
            return row["remaining_sort"]
        if p_sort_col == 15:
            return row["number"].lower()
        if p_sort_col == 16:
            return row["notes"].lower()
        return (row["payment_date_iso"], row["id"])

    raw_rows.sort(key=_sched_sort_key, reverse=not p_sort_asc)

    alt_bg = "#F0F5EB"
    out_rows: List[Dict[str, Any]] = []
    for idx, row in enumerate(raw_rows):
        cid = row["color_id"]
        if 1 <= cid <= 7:
            bg_color = user_colors.get(cid, "")
            fg_color = best_font_color(bg_color) if bg_color else ""
        else:
            bg_color = alt_bg if idx % 2 else "#FFFFFF"
            fg_color = ""
        out_rows.append(
            {
                "id": row["id"],
                "icon": row["icon"],
                "payment_date": row["payment_date"],
                "due_date": row["due_date"],
                "account": row["account"],
                "payee": row["payee"],
                "status": row["status"],
                "category": row["category"],
                "tags": row["tags"],
                "withdrawal": row["withdrawal"],
                "deposit": row["deposit"],
                "frequency": row["frequency"],
                "repeats": row["repeats"],
                "auto": row["auto"],
                "remaining": row["remaining"],
                "number": row["number"],
                "notes": row["notes"],
                "notes_full": row["notes_full"],
                "style": {
                    "bg_color": bg_color,
                    "fg_color": fg_color,
                    "bold": False,
                    "color_id": cid,
                },
            }
        )

    return {
        "title": "Scheduled Transactions",
        "columns": list_prefs["columns"],
        "sort": {"col1": p_sort_col, "asc1": p_sort_asc},
        "rows": out_rows,
        "total_count": len(out_rows),
    }


def get_scheduled_transaction_detail(conn, bd_id: int) -> Optional[Dict[str, Any]]:
    """Return full read-only detail payload for the side-by-side SchedDialog modal."""
    settings = load_db_settings(conn)
    cur = conn.cursor()
    date_fmt = settings.get("date_format", "%Y-%m-%d")
    user_colors = settings.get("user_colors") or {}
    cat_fullnames = _load_category_fullnames(conn)

    if not _table_exists(cur, "BILLSDEPOSITS_V1"):
        return None

    cur.execute("PRAGMA table_info(BILLSDEPOSITS_V1)")
    bd_cols = {str(col[1]).upper() for col in cur.fetchall()}
    color_sel = "b.COLOR" if "COLOR" in bd_cols else "-1 AS COLOR"

    cur.execute(
        f"""
        SELECT
            b.BDID, b.ACCOUNTID, b.TOACCOUNTID, b.PAYEEID, b.CATEGID,
            b.TRANSCODE, b.TRANSAMOUNT, b.TOTRANSAMOUNT, b.STATUS,
            b.TRANSACTIONNUMBER, b.NOTES, b.TRANSDATE, b.NEXTOCCURRENCEDATE,
            b.REPEATS, b.NUMOCCURRENCES, {color_sel},
            a.ACCOUNTNAME, a.CURRENCYID,
            ta.ACCOUNTNAME AS TOACCOUNTNAME,
            COALESCE(p.PAYEENAME, '') AS PAYEENAME,
            c.PFX_SYMBOL, c.SFX_SYMBOL, c.DECIMAL_POINT, c.GROUP_SEPARATOR, c.SCALE, c.CURRENCY_SYMBOL,
            tc.PFX_SYMBOL AS T_PFX, tc.SFX_SYMBOL AS T_SFX, tc.DECIMAL_POINT AS T_DEC,
            tc.GROUP_SEPARATOR AS T_GRP, tc.SCALE AS T_SCALE
        FROM BILLSDEPOSITS_V1 b
        LEFT JOIN ACCOUNTLIST_V1 a ON b.ACCOUNTID = a.ACCOUNTID
        LEFT JOIN ACCOUNTLIST_V1 ta ON b.TOACCOUNTID = ta.ACCOUNTID
        LEFT JOIN CURRENCYFORMATS_V1 tc ON ta.CURRENCYID = tc.CURRENCYID
        LEFT JOIN PAYEE_V1 p ON b.PAYEEID = p.PAYEEID
        LEFT JOIN CURRENCYFORMATS_V1 c ON a.CURRENCYID = c.CURRENCYID
        WHERE b.BDID = ?
        LIMIT 1
        """,
        (bd_id,),
    )
    r = cur.fetchone()
    if not r:
        return None

    pay_dt_raw = str(r["TRANSDATE"] or "")
    pay_iso = pay_dt_raw[:10]
    due_iso = str(r["NEXTOCCURRENCEDATE"] or "")[:10]
    tcode = str(r["TRANSCODE"] or "")
    tstatus = str(r["STATUS"] or "").strip()
    amt = float(r["TRANSAMOUNT"] or 0)
    to_amt = float(r["TOTRANSAMOUNT"] or amt)
    cid = int(r["CATEGID"]) if r["CATEGID"] is not None else -1

    row_cur = {k: r[k] for k in ("PFX_SYMBOL", "SFX_SYMBOL", "DECIMAL_POINT", "GROUP_SEPARATOR", "SCALE")}
    to_cur = {
        "PFX_SYMBOL": r["T_PFX"],
        "SFX_SYMBOL": r["T_SFX"],
        "DECIMAL_POINT": r["T_DEC"],
        "GROUP_SEPARATOR": r["T_GRP"],
        "SCALE": r["T_SCALE"],
    }

    splits: List[Dict[str, Any]] = []
    if _table_exists(cur, "BUDGETSPLITTRANSACTIONS_V1"):
        cur.execute(
            "SELECT CATEGID, SPLITTRANSAMOUNT, COALESCE(NOTES, '') AS NOTES FROM BUDGETSPLITTRANSACTIONS_V1 WHERE TRANSID = ?",
            (bd_id,),
        )
        for sr in cur.fetchall():
            scid = int(sr["CATEGID"]) if sr["CATEGID"] is not None else -1
            samt = float(sr["SPLITTRANSAMOUNT"] or 0)
            splits.append(
                {
                    "category": cat_fullnames.get(scid, "Uncategorized"),
                    "amount": format_currency(samt, row_cur, with_symbol=True),
                    "notes": str(sr["NOTES"] or ""),
                }
            )

    tags: List[str] = []
    if _table_exists(cur, "TAGLINK_V1") and _table_exists(cur, "TAG_V1"):
        cur.execute(
            """
            SELECT t.TAGNAME
            FROM TAGLINK_V1 tl
            JOIN TAG_V1 t ON tl.TAGID = t.TAGID
            WHERE tl.REFTYPE = 'RecurringTransaction' AND tl.REFID = ?
            ORDER BY t.TAGNAME COLLATE NOCASE
            """,
            (bd_id,),
        )
        tags = [str(tr["TAGNAME"] or "") for tr in cur.fetchall()]

    custom_fields: List[Dict[str, str]] = []
    if _table_exists(cur, "FIELD_V1") and _table_exists(cur, "FIELDVALUE_V1"):
        cur.execute(
            """
            SELECT f.DESCRIPTION, fv.CONTENT
            FROM FIELDVALUE_V1 fv
            JOIN FIELD_V1 f ON f.FIELDID = fv.FIELDID
            WHERE f.REFTYPE = 'RecurringTransaction' AND fv.REFID = ?
            ORDER BY f.FIELDID
            """,
            (bd_id,),
        )
        custom_fields = [
            {"name": str(fr["DESCRIPTION"] or ""), "value": str(fr["CONTENT"] or "")}
            for fr in cur.fetchall()
        ]

    try:
        color_id = int(r["COLOR"]) if r["COLOR"] is not None else 0
    except (ValueError, TypeError):
        color_id = 0
    color_hex = user_colors.get(color_id, "") if 1 <= color_id <= 7 else ""

    def _weekday_of(iso_s: str) -> str:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso_s):
            try:
                return date.fromisoformat(iso_s).strftime("%A")
            except ValueError:
                return ""
        return ""

    rep = _decode_repeat(r["REPEATS"], r["NUMOCCURRENCES"])
    is_advanced = (tcode == "Transfer" and abs(to_amt - amt) > 1e-9)

    return {
        "id": bd_id,
        "schedule": {
            "due_date": format_mmex_date(due_iso, date_fmt),
            "due_weekday": _weekday_of(due_iso),
            "frequency_label": rep["frequency_dialog"],
            "repeat_num_label": rep["repeat_num_label"],
            "repeat_num_value": rep["repeat_num_value"],
            "request_user_ack": rep["request_user_ack"],
            "auto_execute_silent": rep["auto_execute_silent"],
        },
        "date": format_mmex_date(pay_iso, date_fmt),
        "weekday": _weekday_of(pay_iso),
        "status": tstatus,
        "status_label": _STATUS_LABELS.get(tstatus.upper(), tstatus or "Unreconciled"),
        "type": tcode,
        "advanced": is_advanced,
        "account_name": str(r["ACCOUNTNAME"] or ""),
        "to_account_name": str(r["TOACCOUNTNAME"] or ""),
        "currency_symbol": str(r["CURRENCY_SYMBOL"] or ""),
        "amount": format_currency(amt, row_cur, with_symbol=True),
        "amount_plain": format_currency(amt, row_cur, with_symbol=False),
        "to_amount": format_currency(to_amt, to_cur if r["T_SCALE"] else row_cur, with_symbol=True) if tcode == "Transfer" else "",
        "to_amount_plain": format_currency(to_amt, to_cur if r["T_SCALE"] else row_cur, with_symbol=False) if is_advanced else "",
        "fx_rate": f"{(to_amt / amt):.4f}" if (tcode == "Transfer" and amt > 0 and abs(to_amt - amt) > 1e-9) else "",
        "payee_name": str(r["PAYEENAME"] or ""),
        "category_name": "Split Category" if splits else (cat_fullnames.get(cid, "") if cid > 0 else ""),
        "splits": splits,
        "number": str(r["TRANSACTIONNUMBER"] or ""),
        "notes": str(r["NOTES"] or ""),
        "color_id": color_id,
        "color_hex": color_hex,
        "tags": tags,
        "attachments": [],
        "custom_fields": custom_fields,
    }


def _compute_stock_realized_gain(conn, stock_id: int) -> float:
    """Compute realized gain/loss for a stock holding matching StockModel::calculate_realized_gain."""
    cur = conn.cursor()
    if not (_table_exists(cur, "TRANSLINK_V1") and _table_exists(cur, "SHAREINFO_V1") and _table_exists(cur, "CHECKINGACCOUNT_V1")):
        return 0.0
    del_clause = "AND IFNULL(t.DELETEDTIME, '') = ''" if _has_deleted_col(cur) else ""
    cur.execute(
        f"""
        SELECT t.TRANSID, substr(t.TRANSDATE, 1, 10) AS TDATE,
               si.SHARENUMBER, si.SHAREPRICE, si.SHARECOMMISSION
        FROM TRANSLINK_V1 tl
        JOIN CHECKINGACCOUNT_V1 t ON t.TRANSID = tl.CHECKINGACCOUNTID
        JOIN SHAREINFO_V1 si ON si.CHECKINGACCOUNTID = t.TRANSID
        WHERE tl.LINKTYPE = 'Stock' AND tl.LINKRECORDID = ?
          AND IFNULL(t.STATUS, '') != 'V' {del_clause}
        ORDER BY substr(t.TRANSDATE, 1, 10) ASC, t.TRANSID ASC
        """,
        (stock_id,),
    )
    realized = 0.0
    total_shares = 0.0
    total_cost = 0.0
    avg_price = 0.0
    for r in cur.fetchall():
        num = float(r["SHARENUMBER"] or 0.0)
        price = float(r["SHAREPRICE"] or 0.0)
        comm = float(r["SHARECOMMISSION"] or 0.0)
        if num > 0:
            total_shares += num
            total_cost += num * price + comm
            avg_price = (total_cost / total_shares) if total_shares > 0 else 0.0
        elif num < 0:
            sold = -num
            realized += sold * (price - avg_price) - comm
            total_shares += num
            if total_shares <= 0:
                total_shares = 0.0
                total_cost = 0.0
                avg_price = 0.0
            else:
                total_cost += num * avg_price
    return realized


def _has_deleted_col(cur) -> bool:
    cur.execute("PRAGMA table_info(CHECKINGACCOUNT_V1)")
    return any(str(r["name"]).upper() == "DELETEDTIME" for r in cur.fetchall())


def _compute_investment_cash_balance(conn, settings: Dict[str, Any], account_id: Optional[int] = None) -> float:
    """Compute Investment account(s) cash balance in base currency (or account currency if single)."""
    cur = conn.cursor()
    if not _table_exists(cur, "ACCOUNTLIST_V1"):
        return 0.0
    if account_id is not None:
        cur.execute(
            "SELECT ACCOUNTID, INITIALBAL, CURRENCYID FROM ACCOUNTLIST_V1 WHERE ACCOUNTID = ? AND ACCOUNTTYPE = 'Investment' LIMIT 1",
            (account_id,),
        )
    else:
        cur.execute(
            "SELECT ACCOUNTID, INITIALBAL, CURRENCYID FROM ACCOUNTLIST_V1 WHERE ACCOUNTTYPE = 'Investment' AND STATUS = 'Open'"
        )
    accts = cur.fetchall()
    if not accts:
        return 0.0
    del_clause = "AND IFNULL(DELETEDTIME, '') = ''" if _has_deleted_col(cur) else ""
    rate_resolver = _CurrencyRateResolver(conn, settings) if account_id is None else None
    total_cash = 0.0
    for a in accts:
        aid = int(a["ACCOUNTID"])
        bal = float(a["INITIALBAL"] or 0.0)
        if _table_exists(cur, "CHECKINGACCOUNT_V1"):
            cur.execute(
                f"""
                SELECT ACCOUNTID, TOACCOUNTID, TRANSCODE, TRANSAMOUNT, TOTRANSAMOUNT
                FROM CHECKINGACCOUNT_V1
                WHERE (ACCOUNTID = ? OR (TRANSCODE = 'Transfer' AND TOACCOUNTID = ?))
                  AND IFNULL(STATUS, '') != 'V' {del_clause}
                """,
                (aid, aid),
            )
            for t in cur.fetchall():
                tcode = str(t["TRANSCODE"] or "")
                amt = float(t["TRANSAMOUNT"] or 0.0)
                to_amt = float(t["TOTRANSAMOUNT"] or amt)
                if tcode == "Deposit":
                    bal += amt
                elif tcode == "Withdrawal":
                    bal -= amt
                elif tcode == "Transfer":
                    if int(t["ACCOUNTID"]) == aid:
                        bal -= amt
                    if t["TOACCOUNTID"] is not None and int(t["TOACCOUNTID"]) == aid:
                        bal += to_amt
        if rate_resolver is not None:
            bal *= rate_resolver.get_rate(int(a["CURRENCYID"] or -1), date.today().isoformat())
        total_cash += bal
    return total_cash


def _format_shares(val: float) -> str:
    if abs(val - round(val)) < 1e-9:
        return f"{int(round(val))}"
    return f"{val:.4f}".rstrip("0").rstrip(".")


def get_stock_holdings(
    conn,
    account_id: Optional[int] = None,
    show_non_zero: Optional[bool] = None,
    search: str = "",
    sort_col: Optional[int] = None,
    sort_asc: Optional[bool] = None,
) -> Optional[Dict[str, Any]]:
    """Return read-only StockPanel data matching MMEX StockPanel / StockList."""
    cur = conn.cursor()
    settings = load_db_settings(conn)
    date_fmt = settings["date_format"]
    base_cur = settings.get("base_currency") or {}
    prefs = load_stock_list_prefs(conn)

    if show_non_zero is None:
        show_non_zero = bool(settings.get("stock_show_non_zero", False))

    acct_row = None
    header_title = "Stock Portfolios"
    header_cur = base_cur
    if account_id is not None:
        if not _table_exists(cur, "ACCOUNTLIST_V1"):
            return None
        cur.execute(
            """
            SELECT a.ACCOUNTID, a.ACCOUNTNAME, a.ACCOUNTTYPE, a.CURRENCYID,
                   c.PFX_SYMBOL, c.SFX_SYMBOL, c.DECIMAL_POINT, c.GROUP_SEPARATOR, c.SCALE, c.CURRENCY_SYMBOL
            FROM ACCOUNTLIST_V1 a
            LEFT JOIN CURRENCYFORMATS_V1 c ON a.CURRENCYID = c.CURRENCYID
            WHERE a.ACCOUNTID = ? AND a.ACCOUNTTYPE = 'Investment'
            LIMIT 1
            """,
            (account_id,),
        )
        acct_row = cur.fetchone()
        if not acct_row:
            return None
        header_title = str(acct_row["ACCOUNTNAME"] or "Stock Portfolio")
        if acct_row["SCALE"] is not None:
            header_cur = {k: acct_row[k] for k in ("PFX_SYMBOL", "SFX_SYMBOL", "DECIMAL_POINT", "GROUP_SEPARATOR", "SCALE", "CURRENCY_SYMBOL")}

    last_hist_date: Dict[str, str] = {}
    if _table_exists(cur, "STOCKHISTORY_V1"):
        cur.execute("SELECT SYMBOL, MAX(substr(DATE, 1, 10)) AS LASTDATE FROM STOCKHISTORY_V1 GROUP BY SYMBOL")
        for hr in cur.fetchall():
            if hr["SYMBOL"] and hr["LASTDATE"]:
                last_hist_date[str(hr["SYMBOL"])] = str(hr["LASTDATE"])

    rows: List[Dict[str, Any]] = []
    rate_resolver = _CurrencyRateResolver(conn, settings)
    today_iso = date.today().isoformat()
    total_invested = 0.0
    total_market = 0.0

    if _table_exists(cur, "STOCK_V1"):
        where = "WHERE s.HELDAT = ?" if account_id is not None else "WHERE 1=1"
        params: Tuple[Any, ...] = (account_id,) if account_id is not None else ()
        cur.execute(
            f"""
            SELECT s.STOCKID, s.HELDAT, s.PURCHASEDATE, s.STOCKNAME, s.SYMBOL,
                   s.NUMSHARES, s.PURCHASEPRICE, s.NOTES, s.CURRENTPRICE, s.VALUE, s.COMMISSION,
                   a.ACCOUNTNAME, a.CURRENCYID,
                   c.PFX_SYMBOL, c.SFX_SYMBOL, c.DECIMAL_POINT, c.GROUP_SEPARATOR, c.SCALE, c.CURRENCY_SYMBOL
            FROM STOCK_V1 s
            LEFT JOIN ACCOUNTLIST_V1 a ON s.HELDAT = a.ACCOUNTID
            LEFT JOIN CURRENCYFORMATS_V1 c ON a.CURRENCYID = c.CURRENCYID
            {where}
            ORDER BY s.PURCHASEDATE ASC, s.STOCKID ASC
            """,
            params,
        )
        q = (search or "").strip().lower()
        for r in cur.fetchall():
            sid = int(r["STOCKID"])
            shares = float(r["NUMSHARES"] or 0.0)
            if show_non_zero and abs(shares) < 1e-9:
                continue
            name = str(r["STOCKNAME"] or "")
            symbol = str(r["SYMBOL"] or "")
            notes = str(r["NOTES"] or "").replace("\n", " ")
            if q and q not in name.lower() and q not in symbol.lower() and q not in notes.lower():
                continue

            p_date = str(r["PURCHASEDATE"] or "")[:10]
            avg_price = float(r["PURCHASEPRICE"] or 0.0)
            comm = float(r["COMMISSION"] or 0.0)
            total_cost = float(r["VALUE"]) if r["VALUE"] is not None else (shares * avg_price + comm)
            curr_price = float(r["CURRENTPRICE"] or 0.0)
            curr_val = shares * curr_price
            unrealized = curr_val - total_cost
            realized = _compute_stock_realized_gain(conn, sid)
            price_date = last_hist_date.get(symbol, p_date)

            row_cur = (
                {k: r[k] for k in ("PFX_SYMBOL", "SFX_SYMBOL", "DECIMAL_POINT", "GROUP_SEPARATOR", "SCALE", "CURRENCY_SYMBOL")}
                if r["SCALE"] is not None
                else base_cur
            )
            cur_sym = str(row_cur.get("CURRENCY_SYMBOL") or "")

            conv = 1.0 if account_id is not None else rate_resolver.get_rate(int(r["CURRENCYID"] or -1), today_iso)
            total_invested += total_cost * conv
            total_market += curr_val * conv

            row_cur_4 = dict(row_cur)
            row_cur_4["SCALE"] = 10000
            icon_url = ""
            if unrealized > 1e-9:
                icon_url = "/static/icons/PROFIT.svg"
            elif unrealized < -1e-9:
                icon_url = "/static/icons/LOSS.svg"

            rows.append(
                {
                    "id": sid,
                    "account_id": int(r["HELDAT"] or -1),
                    "account_name": str(r["ACCOUNTNAME"] or ""),
                    "icon_url": icon_url,
                    "is_loss": unrealized < -1e-9,
                    "date": format_mmex_date(p_date, date_fmt),
                    "date_iso": p_date,
                    "name": name,
                    "symbol": symbol,
                    "number": _format_shares(shares),
                    "price": format_currency(avg_price, row_cur_4, with_symbol=False),
                    "value": format_currency(total_cost, row_cur, with_symbol=False),
                    "real_gain_loss": format_currency(realized, row_cur, with_symbol=False),
                    "gain_loss": format_currency(unrealized, row_cur, with_symbol=False),
                    "current": format_currency(curr_price, row_cur_4, with_symbol=False),
                    "currvalue": format_currency(curr_val, row_cur, with_symbol=False),
                    "pricedate": format_mmex_date(price_date, date_fmt),
                    "pricedate_iso": price_date,
                    "commission": format_currency(comm, row_cur, with_symbol=False),
                    "notes": notes,
                    "currency": cur_sym,
                    "_sort": {
                        1: sid,
                        2: p_date,
                        3: name.lower(),
                        4: symbol.lower(),
                        5: shares,
                        6: avg_price,
                        7: total_cost,
                        8: realized,
                        9: unrealized,
                        10: curr_price,
                        11: curr_val,
                        12: price_date,
                        13: comm,
                        14: notes.lower(),
                        15: cur_sym.lower(),
                    },
                }
            )

    eff_sort_col = sort_col if sort_col is not None else (prefs["sort_col_ids"][0] if prefs["sort_col_ids"] else 2)
    eff_sort_asc = sort_asc if sort_asc is not None else (prefs["sort_asc"][0] if prefs["sort_asc"] else True)
    rows.sort(key=lambda x: (x["_sort"].get(eff_sort_col, x["id"]), x["id"]), reverse=not eff_sort_asc)
    for row in rows:
        row.pop("_sort", None)

    cash_balance = _compute_investment_cash_balance(conn, settings, account_id=account_id)
    diff = total_market - total_invested
    is_loss = total_market < total_invested
    diff_abs = abs(diff)
    diff_pct = (
        ((total_market / total_invested) * 100.0 - 100.0) if total_market >= total_invested
        else -(total_market / total_invested * 100.0 - 100.0)
    ) if total_invested > 0 else 0.0

    return {
        "title": header_title,
        "account_id": account_id,
        "show_non_zero": bool(show_non_zero),
        "columns": prefs["columns"],
        "sort_col": eff_sort_col,
        "sort_asc": eff_sort_asc,
        "header": {
            "has_cash": account_id is not None and abs(cash_balance) > 1e-9,
            "total_str": format_currency(total_market + cash_balance, header_cur, with_symbol=True),
            "cash_balance_str": format_currency(cash_balance, header_cur, with_symbol=True),
            "market_value_str": format_currency(total_market, header_cur, with_symbol=True),
            "invested_str": format_currency(total_invested, header_cur, with_symbol=True),
            "gain_label": ("Loss" if is_loss else "Gain") if total_invested > 0 else "",
            "gain_str": format_currency(diff_abs, header_cur, with_symbol=True) if total_invested > 0 else "",
            "gain_pct_str": f"{diff_pct:.2f}%" if total_invested > 0 else "",
            "is_loss": is_loss and total_invested > 0,
        },
        "rows": rows,
        "total_count": len(rows),
    }


def get_stock_detail(conn, stock_id: int) -> Optional[Dict[str, Any]]:
    """Return read-only StockDialog fields and linked trade history."""
    cur = conn.cursor()
    if not _table_exists(cur, "STOCK_V1"):
        return None
    cur.execute(
        """
        SELECT s.*, a.ACCOUNTNAME, a.CURRENCYID,
               c.PFX_SYMBOL, c.SFX_SYMBOL, c.DECIMAL_POINT, c.GROUP_SEPARATOR, c.SCALE, c.CURRENCY_SYMBOL
        FROM STOCK_V1 s
        LEFT JOIN ACCOUNTLIST_V1 a ON s.HELDAT = a.ACCOUNTID
        LEFT JOIN CURRENCYFORMATS_V1 c ON a.CURRENCYID = c.CURRENCYID
        WHERE s.STOCKID = ?
        LIMIT 1
        """,
        (stock_id,),
    )
    r = cur.fetchone()
    if not r:
        return None
    settings = load_db_settings(conn)
    date_fmt = settings["date_format"]
    row_cur = (
        {k: r[k] for k in ("PFX_SYMBOL", "SFX_SYMBOL", "DECIMAL_POINT", "GROUP_SEPARATOR", "SCALE", "CURRENCY_SYMBOL")}
        if r["SCALE"] is not None
        else (settings.get("base_currency") or {})
    )
    row_cur_4 = dict(row_cur)
    row_cur_4["SCALE"] = 10000

    p_date = str(r["PURCHASEDATE"] or "")[:10]
    shares = float(r["NUMSHARES"] or 0.0)
    p_price = float(r["PURCHASEPRICE"] or 0.0)
    comm = float(r["COMMISSION"] or 0.0)
    val = float(r["VALUE"]) if r["VALUE"] is not None else (shares * p_price + comm)
    c_price = float(r["CURRENTPRICE"] or 0.0)
    c_val = shares * c_price
    unrealized = c_val - val
    realized = _compute_stock_realized_gain(conn, stock_id)

    price_date = p_date
    history: List[Dict[str, str]] = []
    if _table_exists(cur, "STOCKHISTORY_V1") and r["SYMBOL"]:
        cur.execute(
            "SELECT substr(DATE, 1, 10) AS HDATE, VALUE FROM STOCKHISTORY_V1 WHERE SYMBOL = ? ORDER BY substr(DATE, 1, 10) DESC, HISTID DESC",
            (str(r["SYMBOL"]),),
        )
        hist_rows = cur.fetchall()
        if hist_rows:
            price_date = str(hist_rows[0]["HDATE"] or p_date)
            for hr in hist_rows:
                history.append(
                    {
                        "date": format_mmex_date(str(hr["HDATE"] or ""), date_fmt),
                        "price": format_currency(float(hr["VALUE"] or 0.0), row_cur_4, with_symbol=False),
                    }
                )

    trades: List[Dict[str, Any]] = []
    if _table_exists(cur, "TRANSLINK_V1") and _table_exists(cur, "SHAREINFO_V1") and _table_exists(cur, "CHECKINGACCOUNT_V1"):
        del_clause = "AND IFNULL(t.DELETEDTIME, '') = ''" if _has_deleted_col(cur) else ""
        cur.execute(
            f"""
            SELECT t.TRANSID, substr(t.TRANSDATE, 1, 10) AS TDATE, t.TRANSCODE,
                   si.SHARENUMBER, si.SHAREPRICE, si.SHARECOMMISSION, si.SHARELOT
            FROM TRANSLINK_V1 tl
            JOIN CHECKINGACCOUNT_V1 t ON t.TRANSID = tl.CHECKINGACCOUNTID
            JOIN SHAREINFO_V1 si ON si.CHECKINGACCOUNTID = t.TRANSID
            WHERE tl.LINKTYPE = 'Stock' AND tl.LINKRECORDID = ? {del_clause}
            ORDER BY substr(t.TRANSDATE, 1, 10) ASC, t.TRANSID ASC
            """,
            (stock_id,),
        )
        for tr in cur.fetchall():
            sh_num = float(tr["SHARENUMBER"] or 0.0)
            sh_price = float(tr["SHAREPRICE"] or 0.0)
            sh_comm = float(tr["SHARECOMMISSION"] or 0.0)
            if sh_num <= 0 and sh_price <= 0 and abs(sh_num) < 1e-9:
                continue
            tcode = str(tr["TRANSCODE"] or "")
            trade_type = "Buy" if sh_num > 0 or tcode == "Withdrawal" else "Sell"
            total = abs(sh_num) * sh_price + sh_comm
            trades.append(
                {
                    "id": int(tr["TRANSID"]),
                    "date": format_mmex_date(str(tr["TDATE"] or "")[:10], date_fmt),
                    "lot": str(tr["SHARELOT"] or ""),
                    "shares": _format_shares(sh_num),
                    "trade_type": trade_type,
                    "price": format_currency(sh_price, row_cur_4, with_symbol=True),
                    "commission": format_currency(sh_comm, row_cur, with_symbol=True),
                    "total": format_currency(total, row_cur, with_symbol=True),
                }
            )

    return {
        "id": stock_id,
        "account_name": str(r["ACCOUNTNAME"] or ""),
        "name": str(r["STOCKNAME"] or ""),
        "symbol": str(r["SYMBOL"] or ""),
        "purchase_date": format_mmex_date(p_date, date_fmt),
        "shares": _format_shares(shares),
        "purchase_price": format_currency(p_price, row_cur_4, with_symbol=False),
        "current_price": format_currency(c_price, row_cur_4, with_symbol=False),
        "price_date": format_mmex_date(price_date, date_fmt),
        "commission": format_currency(comm, row_cur, with_symbol=False),
        "total_cost": format_currency(val, row_cur, with_symbol=False),
        "current_value": format_currency(c_val, row_cur, with_symbol=True),
        "unrealized_gain": format_currency(unrealized, row_cur, with_symbol=False),
        "realized_gain": format_currency(realized, row_cur, with_symbol=False),
        "is_loss": unrealized < -1e-9,
        "notes": str(r["NOTES"] or ""),
        "trades": trades,
        "history": history,
    }


def get_assets(
    conn,
    asset_type: str = "All",
    search: str = "",
    sort_col: Optional[int] = None,
    sort_asc: Optional[bool] = None,
) -> Dict[str, Any]:
    """Return read-only AssetPanel data matching MMEX AssetPanel / AssetList."""
    cur = conn.cursor()
    settings = load_db_settings(conn)
    date_fmt = settings["date_format"]
    base_cur = settings.get("base_currency") or {}
    prefs = load_asset_list_prefs(conn)
    rate_resolver = _CurrencyRateResolver(conn, settings)
    today_d = date.today()
    use_dt = bool(settings.get("use_trans_datetime", False))

    asset_types: List[str] = ["All"]
    rows: List[Dict[str, Any]] = []
    total_init = 0.0
    total_curr = 0.0

    if _table_exists(cur, "ASSETS_V1"):
        cur.execute("SELECT DISTINCT ASSETTYPE FROM ASSETS_V1 WHERE IFNULL(ASSETTYPE, '') != '' ORDER BY ASSETTYPE COLLATE NOCASE")
        for tr in cur.fetchall():
            asset_types.append(str(tr["ASSETTYPE"]))

        cur.execute("SELECT * FROM ASSETS_V1 ORDER BY STARTDATE ASC, ASSETID ASC")
        q = (search or "").strip().lower()
        t_filter = (asset_type or "All").strip()
        for r in cur.fetchall():
            atype = str(r["ASSETTYPE"] or "")
            if t_filter != "All" and atype.lower() != t_filter.lower():
                continue
            name = str(r["ASSETNAME"] or "")
            notes = str(r["NOTES"] or "").replace("\n", " ")
            if q and q not in name.lower() and q not in atype.lower() and q not in notes.lower():
                continue
            aid = int(r["ASSETID"])
            sdate = str(r["STARTDATE"] or "")[:10]
            init_v, curr_v = compute_asset_value_at_date(
                conn, r, today_d, rate_resolver, use_trans_datetime=use_dt
            )
            total_init += init_v
            total_curr += curr_v

            asset_icon_map = {
                "property": "/static/icons/PROPERTY.svg",
                "automobile": "/static/icons/CAR.svg",
                "household object": "/static/icons/HOUSEHOLD_OBJ.svg",
                "art": "/static/icons/ART.svg",
                "jewellery": "/static/icons/JEWELLERY.svg",
                "jewelery": "/static/icons/JEWELLERY.svg",
                "cash": "/static/icons/CASH_NORMAL.svg",
            }
            rows.append(
                {
                    "id": aid,
                    "icon_url": asset_icon_map.get(atype.lower(), "/static/icons/ASSET_NORMAL.svg"),
                    "name": name,
                    "date": format_mmex_date(sdate, date_fmt),
                    "date_iso": sdate,
                    "type": atype,
                    "value_initial": format_currency(init_v, base_cur, with_symbol=True),
                    "value_current": format_currency(curr_v, base_cur, with_symbol=True),
                    "notes": notes,
                    "_sort": {
                        1: aid,
                        2: name.lower(),
                        3: sdate,
                        4: atype.lower(),
                        5: init_v,
                        6: curr_v,
                        7: notes.lower(),
                    },
                }
            )

    eff_sort_col = sort_col if sort_col is not None else (prefs["sort_col_ids"][0] if prefs["sort_col_ids"] else 3)
    eff_sort_asc = sort_asc if sort_asc is not None else (prefs["sort_asc"][0] if prefs["sort_asc"] else True)
    rows.sort(key=lambda x: (x["_sort"].get(eff_sort_col, x["id"]), x["id"]), reverse=not eff_sort_asc)
    for row in rows:
        row.pop("_sort", None)

    return {
        "title": "Assets",
        "asset_type": asset_type or "All",
        "asset_types": asset_types,
        "columns": prefs["columns"],
        "sort_col": eff_sort_col,
        "sort_asc": eff_sort_asc,
        "header": {
            "total_str": format_currency(total_curr, base_cur, with_symbol=True),
            "initial_str": format_currency(total_init, base_cur, with_symbol=True),
        },
        "rows": rows,
        "total_count": len(rows),
    }


def get_asset_detail(conn, asset_id: int) -> Optional[Dict[str, Any]]:
    """Return read-only AssetDialog fields and linked asset transactions."""
    cur = conn.cursor()
    if not _table_exists(cur, "ASSETS_V1"):
        return None
    cur.execute("SELECT * FROM ASSETS_V1 WHERE ASSETID = ? LIMIT 1", (asset_id,))
    r = cur.fetchone()
    if not r:
        return None
    settings = load_db_settings(conn)
    date_fmt = settings["date_format"]
    base_cur = settings.get("base_currency") or {}
    rate_resolver = _CurrencyRateResolver(conn, settings)
    init_v, curr_v = compute_asset_value_at_date(
        conn,
        r,
        date.today(),
        rate_resolver,
        use_trans_datetime=bool(settings.get("use_trans_datetime", False)),
    )
    sdate = str(r["STARTDATE"] or "")[:10]

    transactions: List[Dict[str, Any]] = []
    if _table_exists(cur, "TRANSLINK_V1") and _table_exists(cur, "CHECKINGACCOUNT_V1"):
        del_clause = "AND IFNULL(t.DELETEDTIME, '') = ''" if _has_deleted_col(cur) else ""
        cur.execute(
            f"""
            SELECT t.TRANSID, substr(t.TRANSDATE, 1, 10) AS TDATE, t.TRANSCODE, t.TRANSAMOUNT,
                   a.ACCOUNTNAME
            FROM TRANSLINK_V1 tl
            JOIN CHECKINGACCOUNT_V1 t ON t.TRANSID = tl.CHECKINGACCOUNTID
            LEFT JOIN ACCOUNTLIST_V1 a ON a.ACCOUNTID = t.ACCOUNTID
            WHERE tl.LINKTYPE = 'Asset' AND tl.LINKRECORDID = ? {del_clause}
            ORDER BY substr(t.TRANSDATE, 1, 10) ASC, t.TRANSID ASC
            """,
            (asset_id,),
        )
        for tr in cur.fetchall():
            tcode = str(tr["TRANSCODE"] or "")
            trade_type = "Buy" if tcode == "Withdrawal" else ("Sell" if tcode == "Deposit" else tcode)
            transactions.append(
                {
                    "id": int(tr["TRANSID"]),
                    "account": str(tr["ACCOUNTNAME"] or ""),
                    "date": format_mmex_date(str(tr["TDATE"] or "")[:10], date_fmt),
                    "trade_type": trade_type,
                    "value": format_currency(float(tr["TRANSAMOUNT"] or 0.0), base_cur, with_symbol=True),
                }
            )

    infotable = settings.get("infotable") or {}
    compounding = str(infotable.get("ASSET_COMPOUNDING") or "Day").strip() or "Day"
    val_change = str(r["VALUECHANGE"] or "None")
    raw_rate = float(r["VALUECHANGERATE"] or 0.0)
    disp_rate = (
        convert_asset_rate(val_change, raw_rate, from_period="Day", to_period=compounding)
        if val_change != "None" and compounding != "Day"
        else raw_rate
    )

    return {
        "id": asset_id,
        "name": str(r["ASSETNAME"] or ""),
        "start_date": format_mmex_date(sdate, date_fmt),
        "asset_type": str(r["ASSETTYPE"] or ""),
        "status": str(r["ASSETSTATUS"] or "Open"),
        "value_change": val_change,
        "value_change_mode": str(r["VALUECHANGEMODE"] or "Percentage"),
        "compounding_period": compounding,
        "value_change_rate": f"{disp_rate:.3f}",
        "initial_value": format_currency(init_v, base_cur, with_symbol=False),
        "current_value": format_currency(curr_v, base_cur, with_symbol=False),
        "notes": str(r["NOTES"] or ""),
        "transactions": transactions,
    }


def get_account_detail(conn, account_id: int) -> Optional[Dict[str, Any]]:
    """Return read-only AccountDialog fields & attachments for ACCOUNTLIST_V1.ACCOUNTID."""
    cur = conn.cursor()
    if not _table_exists(cur, "ACCOUNTLIST_V1"):
        return None
    cur.execute(
        """
        SELECT a.*, c.CURRENCYNAME, c.PFX_SYMBOL, c.SFX_SYMBOL, c.DECIMAL_POINT,
               c.GROUP_SEPARATOR, c.SCALE, c.CURRENCY_SYMBOL
        FROM ACCOUNTLIST_V1 a
        LEFT JOIN CURRENCYFORMATS_V1 c ON a.CURRENCYID = c.CURRENCYID
        WHERE a.ACCOUNTID = ?
        LIMIT 1
        """,
        (account_id,),
    )
    r = cur.fetchone()
    if not r:
        return None

    settings = load_db_settings(conn)
    date_fmt = settings["date_format"]
    base_cur = settings.get("base_currency") or {}
    acct_cur = (
        {
            "PFX_SYMBOL": r["PFX_SYMBOL"],
            "SFX_SYMBOL": r["SFX_SYMBOL"],
            "DECIMAL_POINT": r["DECIMAL_POINT"],
            "GROUP_SEPARATOR": r["GROUP_SEPARATOR"],
            "SCALE": r["SCALE"],
            "CURRENCY_SYMBOL": r["CURRENCY_SYMBOL"],
        }
        if r["DECIMAL_POINT"] is not None or r["SCALE"] is not None
        else base_cur
    )

    atype = str(r["ACCOUNTTYPE"] or "")
    status = str(r["STATUS"] or "Open")
    sec_meta = _SECTION_BY_TYPE.get(atype) or {}
    icon = "/static/icons/ACCOUNT_CLOSED.svg" if status == "Closed" else sec_meta.get("icon", "/static/icons/SAVINGS_NORMAL.svg")
    access_info = str(r["ACCESSINFO"] or "")
    stmt_date_raw = str(r["STATEMENTDATE"] or "")[:10]
    due_date_raw = str(r["PAYMENTDUEDATE"] or "")[:10]
    init_date_raw = str(r["INITIALDATE"] or "")[:10]

    attachments: List[Dict[str, str]] = []
    if _table_exists(cur, "ATTACHMENT_V1"):
        cur.execute(
            """
            SELECT FILENAME, DESCRIPTION
            FROM ATTACHMENT_V1
            WHERE REFTYPE = 'BankAccount' AND REFID = ?
            ORDER BY ATTACHMENTID ASC
            """,
            (account_id,),
        )
        for ar in cur.fetchall():
            attachments.append(
                {
                    "filename": str(ar["FILENAME"] or ""),
                    "description": str(ar["DESCRIPTION"] or ""),
                }
            )

    return {
        "id": int(r["ACCOUNTID"]),
        "name": str(r["ACCOUNTNAME"] or ""),
        "account_type": atype,
        "status": status,
        "icon": icon,
        "initial_balance": format_currency(float(r["INITIALBAL"] or 0.0), acct_cur, with_symbol=True),
        "opening_date": format_mmex_date(init_date_raw, date_fmt) if init_date_raw else "",
        "currency_name": str(r["CURRENCYNAME"] or base_cur.get("CURRENCYNAME") or ""),
        "currency_symbol": str(r["CURRENCY_SYMBOL"] or base_cur.get("CURRENCY_SYMBOL") or ""),
        "favorite": str(r["FAVORITEACCT"] or "").strip().upper() == "TRUE",
        "notes": str(r["NOTES"] or ""),
        "number_label": "Card Number:" if atype == "Credit Card" else "Account Number:",
        "account_num": str(r["ACCOUNTNUM"] or ""),
        "held_at": str(r["HELDAT"] or ""),
        "website": str(r["WEBSITE"] or "").strip(),
        "contact_info": str(r["CONTACTINFO"] or ""),
        "access_info": access_info,
        "has_access_info": bool(access_info),
        "statement_locked": bool(r["STATEMENTLOCKED"] or 0),
        "statement_date": format_mmex_date(stmt_date_raw, date_fmt) if stmt_date_raw else "",
        "minimum_balance": format_currency(float(r["MINIMUMBALANCE"] or 0.0), acct_cur, with_symbol=True),
        "credit_limit": format_currency(float(r["CREDITLIMIT"] or 0.0), acct_cur, with_symbol=True),
        "interest_rate": f"{float(r['INTERESTRATE'] or 0.0):.2f}",
        "payment_due_date": format_mmex_date(due_date_raw, date_fmt) if due_date_raw else "",
        "minimum_payment": format_currency(float(r["MINIMUMPAYMENT"] or 0.0), acct_cur, with_symbol=True),
        "attachments": attachments,
    }
