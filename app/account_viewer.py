import json
import re
from collections import defaultdict
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from app.date_ranges import load_checking_date_ranges
from app.html_builder import format_currency
from app.native_reports import _collect_category_subtree, _load_category_fullnames
from app.settings import (
    format_mmex_date,
    load_db_settings,
    load_journal_list_prefs,
    load_sched_list_prefs,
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
    },
    {
        "type_id": 2,  # mmNavigatorItem::TYPE_ID_CREDIT_CARD
        "group_id": -6,
        "id": "credit-card-all",
        "account_type": "Credit Card",
        "name": "Credit Card Accounts",
        "icon": "/static/icons/CC_NORMAL.svg",
    },
    {
        "type_id": 0,  # mmNavigatorItem::TYPE_ID_CASH
        "group_id": -4,
        "id": "cash-all",
        "account_type": "Cash",
        "name": "Cash Accounts",
        "icon": "/static/icons/CASH_NORMAL.svg",
    },
    {
        "type_id": 4,  # mmNavigatorItem::TYPE_ID_TERM
        "group_id": -8,
        "id": "term-all",
        "account_type": "Term",
        "name": "Term Accounts",
        "icon": "/static/icons/TERM_NORMAL.svg",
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
    supported_types = tuple(_SECTION_BY_TYPE.keys())
    if _table_exists(cur, "ACCOUNTLIST_V1"):
        ph = ",".join("?" for _ in supported_types)
        cur.execute(
            f"""
            SELECT ACCOUNTID, ACCOUNTNAME, ACCOUNTTYPE, STATUS, CURRENCYID, CREDITLIMIT, FAVORITEACCT, STATEMENTDATE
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
            stmt_date = str(r["STATEMENTDATE"] or "")[:10]
            acct_ranges = load_checking_date_ranges(conn, stmt_date) if stmt_date else checking_ranges
            accounts_by_type[atype].append(
                {
                    "id": aid,
                    "name": str(r["ACCOUNTNAME"] or ""),
                    "account_type": atype,
                    "status": status,
                    "icon": "/static/icons/ACCOUNT_CLOSED.svg" if status == "Closed" else sec_meta["icon"],
                    "currency_id": int(r["CURRENCYID"] or -1),
                    "credit_limit": float(r["CREDITLIMIT"] or 0),
                    "favorite": fav,
                    "statement_date": stmt_date,
                    "saved_defaults": _extract_check_filter_defaults(
                        infotable,
                        aid,
                        use_per_account_filter=use_per_acct,
                        checking_ranges=acct_ranges,
                        payee_id_by_name=payee_id_by_name,
                        cat_id_by_fullname=cat_id_by_fullname,
                    ),
                }
            )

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
        # Mirror mmFrame.cpp:1143-1150: hide empty or inactive account sections
        if sec["active"] and sec_accounts:
            visible_sections.append(sec_obj)

    # Resolve NAV_ENTRY_SCHEDULED_TRANSACTIONS (id=10 in mmNavigatorList.h)
    info_upper = {k.upper(): v for k, v in (infotable or {}).items()}
    sched_name = "Scheduled Transactions"
    sched_active = True
    raw_nav = info_upper.get("NAVIGATOR_SETTINGS")
    if raw_nav:
        try:
            doc = json.loads(raw_nav)
            items = doc.get("data") if isinstance(doc, dict) else None
            if isinstance(items, list):
                for entry in items:
                    if isinstance(entry, dict) and entry.get("id") == 10:
                        ov_name = str(entry.get("name") or "").strip()
                        if ov_name:
                            sched_name = ov_name
                        if isinstance(entry.get("active"), bool):
                            sched_active = entry["active"]
                        break
        except (json.JSONDecodeError, TypeError):
            pass

    sched_count = 0
    if _table_exists(cur, "BILLSDEPOSITS_V1"):
        cur.execute("SELECT COUNT(*) FROM BILLSDEPOSITS_V1")
        sched_count = int(cur.fetchone()[0] or 0)

    return {
        "scheduled": {
            "id": "scheduled",
            "name": sched_name,
            "icon": "/static/icons/RECURRING.svg",
            "active": sched_active,
            "count": sched_count,
        },
        "sections": visible_sections,
        "section": bank_section_fallback or {
            "id": "bank-all",
            "name": "Bank Accounts",
            "icon": "/static/icons/SAVINGS_NORMAL.svg",
            "saved_defaults": {},
        },
        "accounts": accounts_by_type.get("Checking", []),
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
    group_meta = _SECTION_BY_TARGET.get(target.lower())
    is_group_view = group_meta is not None
    acct_info: Optional[Dict[str, Any]] = None
    target_ids: List[int] = []

    if is_group_view:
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
    )

    p_sort_col = sort_col if sort_col is not None else list_prefs["sort_col_ids"][0]
    p_sort_asc = sort_asc if sort_asc is not None else list_prefs["sort_asc"][0]
    s_sort_col = sort_col2 if sort_col2 is not None else (list_prefs["sort_col_ids"][1] if len(list_prefs["sort_col_ids"]) > 1 else 1)
    s_sort_asc = sort_asc2 if sort_asc2 is not None else (list_prefs["sort_asc"][1] if len(list_prefs["sort_asc"]) > 1 else p_sort_asc)

    balance_valid = (p_sort_col == 22) or (p_sort_col == 2 and treat_date_as_sn)

    if not target_ids:
        return {
            "account": {"id": target, "name": account_title, "is_account": is_account, "statement_date": statement_date},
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

    cur.execute("PRAGMA table_info(CHECKINGACCOUNT_V1)")
    trx_cols = {str(col[1]).upper() for col in cur.fetchall()}
    color_sel = "t.COLOR" if "COLOR" in trx_cols else "-1 AS COLOR"
    lastupd_sel = "t.LASTUPDATEDTIME" if "LASTUPDATEDTIME" in trx_cols else "'' AS LASTUPDATEDTIME"

    ph = ",".join("?" for _ in target_ids)
    order_sql = "t.TRANSDATE ASC, t.TRANSID ASC" if use_dt else "substr(t.TRANSDATE, 1, 10) ASC, t.TRANSID ASC"
    cur.execute(
        f"""
        SELECT
            t.TRANSID, t.ACCOUNTID, t.TOACCOUNTID, t.PAYEEID, t.CATEGID,
            t.TRANSCODE, t.TRANSAMOUNT, t.TOTRANSAMOUNT, t.STATUS,
            t.TRANSACTIONNUMBER, t.NOTES, t.TRANSDATE, {color_sel}, {lastupd_sel},
            COALESCE(p.PAYEENAME, '') AS PAYEENAME
        FROM CHECKINGACCOUNT_V1 t
        LEFT JOIN PAYEE_V1 p ON t.PAYEEID = p.PAYEEID
        WHERE IFNULL(t.DELETEDTIME, '') = '' AND (t.ACCOUNTID IN ({ph}) OR t.TOACCOUNTID IN ({ph}))
        ORDER BY {order_sql}
        """,
        target_ids + target_ids,
    )

    target_set = set(target_ids)
    running_bal = float(acct_info.get("INITIALBAL") or 0.0) if acct_info else 0.0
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
        last_upd = str(r["LASTUPDATEDTIME"] or "")

        try:
            row_color_id = int(r["COLOR"]) if r["COLOR"] is not None else 0
        except (ValueError, TypeError):
            row_color_id = 0
        if row_color_id < 0 or row_color_id > 7:
            row_color_id = 0

        # Compute account flow for single account or bank-all view
        is_void = tstatus.upper() == "V"
        if is_void:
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
        if tstatus.upper() == "R":
            reconciled_bal += flow
        sn += 1

        # Payee display (for transfers, mirror MMEX > Account / < Account)
        if tcode == "Transfer" and toid > 0:
            if is_account and toid == target_ids[0]:
                payee_disp = f"< {acct_names.get(aid, '')}"
            else:
                payee_disp = f"> {acct_names.get(toid, '')}"
        else:
            payee_disp = str(r["PAYEENAME"] or "")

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

        withdrawal_val = -flow if flow < -1e-9 else None
        deposit_val = flow if flow > 1e-9 else None
        row_cur = acct_currency if is_account else acct_currencies.get(aid, acct_currency)

        udfc_vals = udfc_by_trx.get(tid, {})
        all_rows.append(
            {
                "id": tid,
                "sn": sn,
                "date_iso": tdate,
                "date_disp": format_mmex_date(tdate, date_fmt),
                "time": ttime,
                "number": tnum,
                "account_id": aid,
                "account": acct_names.get(aid, ""),
                "payee_id": pid,
                "payee": payee_disp,
                "status": tstatus,
                "status_icon": _STATUS_ICONS.get(tstatus.upper(), _STATUS_ICONS[""]),
                "category_ids": cat_ids_set,
                "category": cat_disp,
                "tag_ids": tag_ids_set,
                "tags": tag_names,
                "trans_code": tcode,
                "withdrawal_val": withdrawal_val,
                "withdrawal": format_currency(withdrawal_val, row_cur) if withdrawal_val is not None else "",
                "deposit_val": deposit_val,
                "deposit": format_currency(deposit_val, row_cur) if deposit_val is not None else "",
                "balance_val": running_bal,
                "balance": format_currency(running_bal, row_cur),
                "credit_val": (credit_limit + running_bal) if has_credit else 0.0,
                "credit": format_currency(credit_limit + running_bal, row_cur) if has_credit else "",
                "notes": tnotes,
                "updated_time": last_upd,
                "udfc01": udfc_vals.get(0, ""),
                "udfc02": udfc_vals.get(1, ""),
                "udfc03": udfc_vals.get(2, ""),
                "udfc04": udfc_vals.get(3, ""),
                "udfc05": udfc_vals.get(4, ""),
                "color_id": row_color_id,
                "is_future": bool(tdate and tdate > today_iso),
                "abs_amount": abs(flow) if not is_void else 0.0,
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
        if status_set is not None and row["status"].upper() not in status_set:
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
                return r["updated_time"]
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
            not_rec = do_special_reconciled and (not in_future) and (row["status"].upper() != "R")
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
                "category": row["category"],
                "tags": row["tags"],
                "withdrawal": row["withdrawal"],
                "deposit": row["deposit"],
                "balance": row["balance"] if balance_valid else "",
                "credit": row["credit"],
                "notes": row["notes"],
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
            used_pct = min(100.0, max(0.0, (-running_bal / credit_limit) * 100.0))
        summary_payload["credit_limit"] = format_currency(credit_limit, acct_currency, True)
        summary_payload["available_credit"] = format_currency(avail_credit, acct_currency, True)
        summary_payload["credit_usage_pct"] = round(used_pct, 1)

    return {
        "account": {
            "id": target,
            "name": account_title,
            "is_account": is_account,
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
        ORDER BY b.NEXTOCCURRENCEDATE ASC, b.BDID ASC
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

        pay_iso = str(r["NEXTOCCURRENCEDATE"] or "")[:10]
        due_iso = str(r["TRANSDATE"] or "")[:10]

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

    pay_dt_raw = str(r["NEXTOCCURRENCEDATE"] or "")
    pay_iso = pay_dt_raw[:10]
    due_iso = str(r["TRANSDATE"] or "")[:10]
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
