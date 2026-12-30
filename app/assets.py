"""Shared MMEX v1.9.5 AssetModel & AssetDialog valuation and rate conversion helpers."""

import math
import re
from datetime import date
from typing import Any, Optional, Tuple

COMPOUNDING_N = {
    "Day": 365,
    "Week": 52,
    "Month": 12,
    "Year": 1,
}


def _table_exists(cur, table_name: str) -> bool:
    cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (table_name,),
    )
    return cur.fetchone() is not None


def _has_deleted_col(cur) -> bool:
    cur.execute("PRAGMA table_info(CHECKINGACCOUNT_V1)")
    return any(str(r["name"]).upper() == "DELETEDTIME" for r in cur.fetchall())


def convert_asset_rate(
    change_type: str,
    rate: float,
    from_period: str = "Day",
    to_period: str = "Day",
) -> float:
    """Convert an asset appreciation/depreciation rate between compounding periods.

    Mirrors AssetDialog::convertRate() in MMEX v1.9.5 (src/dialog/AssetDialog.cpp:431-442):
    solves (1 + sign*xRate/(xN*100))^xN = (1 + sign*yRate/(yN*100))^yN.
    """
    if from_period == to_period or change_type == "None":
        return float(rate)
    x_n = COMPOUNDING_N.get(from_period, 365)
    y_n = COMPOUNDING_N.get(to_period, 365)
    sign = -1.0 if change_type == "Depreciates" else 1.0
    x_mult = 1.0 + sign * float(rate) / (x_n * 100.0)
    y_mult = (x_mult ** (float(x_n) / float(y_n))) if x_mult > 0.0 else 0.0
    y_rate = sign * (y_mult - 1.0) * (y_n * 100.0)
    return y_rate if y_rate > 0.0 else 0.0


def compute_asset_value_at_date(
    conn,
    asset_row,
    target_date: date,
    rate_resolver: Any,
    use_trans_datetime: bool = False,
) -> Tuple[float, float]:
    """Return (initial_value, current_value) matching AssetModel::get_data_value_date()."""
    cur = conn.cursor()
    target_iso = target_date.isoformat()
    sdate_str = str(asset_row["STARTDATE"] or "")[:10]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", sdate_str):
        start_d = date.fromisoformat(sdate_str)
        if target_date < start_d:
            return 0.0, 0.0
    else:
        start_d = target_date

    change_type = str(asset_row["VALUECHANGE"] or "None").strip()
    daily_rate = float(asset_row["VALUECHANGERATE"] or 0.0) / 36500.0

    def _apply_change(val: float, from_d: date, to_d: date) -> float:
        if change_type == "None" or abs(daily_rate) < 1e-15:
            return val
        days = float((to_d - from_d).days)
        if change_type == "Appreciates":
            return val * math.exp(daily_rate * days)
        if change_type == "Depreciates":
            return val * math.exp(-daily_rate * days)
        return val

    asset_id = int(asset_row["ASSETID"])
    has_any_link = False
    linked_rows = []
    if _table_exists(cur, "TRANSLINK_V1"):
        cur.execute(
            "SELECT 1 FROM TRANSLINK_V1 WHERE LINKTYPE = 'Asset' AND LINKRECORDID = ? LIMIT 1",
            (asset_id,),
        )
        has_any_link = cur.fetchone() is not None
        if has_any_link and _table_exists(cur, "CHECKINGACCOUNT_V1"):
            del_clause = "AND IFNULL(t.DELETEDTIME, '') = ''" if _has_deleted_col(cur) else ""
            order_col = "t.TRANSDATE" if use_trans_datetime else "substr(t.TRANSDATE, 1, 10)"
            cur.execute(
                f"""
                SELECT t.TRANSID, t.ACCOUNTID, t.TOACCOUNTID, t.TRANSCODE, t.TRANSAMOUNT, t.TOTRANSAMOUNT,
                       substr(t.TRANSDATE, 1, 10) AS TDATE, a.CURRENCYID AS ACUR
                FROM TRANSLINK_V1 tl
                JOIN CHECKINGACCOUNT_V1 t ON t.TRANSID = tl.CHECKINGACCOUNTID
                LEFT JOIN ACCOUNTLIST_V1 a ON a.ACCOUNTID = t.ACCOUNTID
                WHERE tl.LINKTYPE = 'Asset' AND tl.LINKRECORDID = ?
                  {del_clause}
                  AND t.ACCOUNTID > 0
                  AND substr(t.TRANSDATE, 1, 10) <= ?
                ORDER BY {order_col} ASC, t.TRANSID ASC
                """,
                (asset_id, target_iso),
            )
            linked_rows = cur.fetchall()

    if not has_any_link:
        init_v = float(asset_row["VALUE"] or 0.0)
        return init_v, _apply_change(init_v, start_d, target_date)

    init_v = 0.0
    curr_v = 0.0
    last_d: Optional[date] = None
    for lr in linked_rows:
        td_str = str(lr["TDATE"] or "")[:10]
        try:
            td = date.fromisoformat(td_str)
        except ValueError:
            td = target_date
        tcode = str(lr["TRANSCODE"] or "")
        amt = float(lr["TRANSAMOUNT"] or 0.0)
        acct_flow = amt if tcode == "Deposit" else (-amt if tcode in ("Withdrawal", "Transfer") else 0.0)
        c_rate = rate_resolver.get_rate(int(lr["ACUR"] or -1), td_str)
        base_amt = -(acct_flow * c_rate)

        if last_d is None:
            last_d = td
        elif last_d < td:
            curr_v = _apply_change(curr_v, last_d, td)
            last_d = td

        if base_amt >= 0:
            init_v += base_amt
        else:
            unrealized = curr_v - init_v
            init_v += min(unrealized + base_amt, 0.0)
        curr_v += base_amt

        if tcode == "Transfer" and lr["TOACCOUNTID"] is not None and int(lr["ACCOUNTID"]) == int(lr["TOACCOUNTID"]):
            curr_v = float(lr["TOTRANSAMOUNT"] or amt)

    if last_d is not None:
        curr_v = _apply_change(curr_v, last_d, target_date)
    return init_v, curr_v


def compute_all_assets_balance(
    conn,
    target_date: date,
    rate_resolver: Any,
    use_trans_datetime: bool = False,
) -> float:
    """Return total current value of all ASSETS_V1 rows matching AssetModel::find_all_balance()."""
    cur = conn.cursor()
    if not _table_exists(cur, "ASSETS_V1"):
        return 0.0
    cur.execute("SELECT * FROM ASSETS_V1")
    total = 0.0
    for r in cur.fetchall():
        _, curr_v = compute_asset_value_at_date(
            conn, r, target_date, rate_resolver, use_trans_datetime=use_trans_datetime
        )
        total += curr_v
    return total
