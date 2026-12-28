import html
import json
import os
import secrets
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app.account_viewer import (
    get_account_transactions,
    get_bank_accounts_payload,
    get_scheduled_transaction_detail,
    get_scheduled_transactions,
    get_transaction_detail,
)
from app.date_ranges import load_date_ranges
from app.db import (
    INI_FILENAME,
    get_active_mmb_path,
    get_mmb_storage_dir,
    get_mmex_ini_info,
    list_mmb_files,
    open_mmb_readonly,
    reset_active_mmb_path,
    resolve_db_file,
    set_active_mmb_path,
    validate_mmex_ini_file,
)
from app.native_reports import build_visible_native_tree, render_native_report, render_transaction_details
from app.report_engine import render_grm_report
from app.settings import extract_saved_report_defaults, load_db_settings
from app.webdav import (
    FailClosedWebDAVASGI,
    build_webdav_app,
    get_webdav_mount_path,
    is_webdav_enabled,
)

NATIVE_MANIFEST_PATH = Path(
    os.getenv("NATIVE_MANIFEST_PATH", str(Path(__file__).resolve().parent / "native_reports_manifest.json"))
)
VERSION_FILE = Path(__file__).resolve().parent.parent / "VERSION"
APP_VERSION = VERSION_FILE.read_text(encoding="utf-8").strip() if VERSION_FILE.is_file() else "0.0.0"

app = FastAPI(title="MMEX Web Viewer", version=APP_VERSION)
app.mount("/static", StaticFiles(directory=str(Path(__file__).resolve().parent / "static")), name="static")
templates = Jinja2Templates(directory="app/templates")


def mount_webdav_if_enabled(target_app: FastAPI, storage_dir: Optional[Path] = None) -> None:
    """Mount or unmount the guarded WebDAV ASGI app based on WEBDAV_ENABLE."""
    mount_path = get_webdav_mount_path()
    target_app.router.routes = [
        r for r in target_app.router.routes if getattr(r, "name", None) != "webdav"
    ]
    if not is_webdav_enabled():
        return
    try:
        dav_app = build_webdav_app(storage_dir=storage_dir)
    except ValueError:
        dav_app = FailClosedWebDAVASGI()
    target_app.mount(mount_path, dav_app, name="webdav")


mount_webdav_if_enabled(app)

SESSIONS: Dict[str, Tuple[str, float]] = {}
SESSION_TTL_SECONDS = 1800
SECURE_COOKIES = os.getenv("SECURE_COOKIES", "false").lower() in ("1", "true", "yes")


class LoginRequest(BaseModel):
    password: str


class SelectDatabaseRequest(BaseModel):
    filename: str


def _is_upload_enabled() -> bool:
    return os.getenv("MMB_UPLOAD_ENABLE", "true").strip().lower() in ("1", "true", "yes")


def _max_upload_mb() -> int:
    raw = os.getenv("MMB_MAX_UPLOAD_MB", "100").strip()
    try:
        val = int(raw)
        return val if val > 0 else 100
    except ValueError:
        return 100


def _current_status() -> Dict[str, Any]:
    active_path = Path(get_active_mmb_path())
    files = list_mmb_files()
    return {
        "version": APP_VERSION,
        "db_exists": active_path.is_file(),
        "db_filename": active_path.name,
        "db_count": len(files),
        "upload_enabled": _is_upload_enabled(),
        "max_upload_mb": _max_upload_mb(),
        "ini_file": get_mmex_ini_info(),
        "webdav_enabled": is_webdav_enabled(),
        "webdav_path": get_webdav_mount_path() if is_webdav_enabled() else None,
    }


def _load_native_manifest() -> Dict[str, Any]:
    if not NATIVE_MANIFEST_PATH.is_file():
        return {"tag": "", "tree": []}
    try:
        return json.loads(NATIVE_MANIFEST_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"tag": "", "tree": []}


def _render_error_html(title: str, detail: str) -> HTMLResponse:
    safe_title = html.escape(title)
    safe_detail = html.escape(detail)
    body = f"""<!DOCTYPE html>
<html><head><meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; padding: 24px; color: #1e293b; }}
  .box {{ max-width: 640px; border: 1px solid #fecaca; background: #fef2f2; border-radius: 8px; padding: 16px 20px; }}
  h3 {{ color: #991b1b; margin: 0 0 8px; }}
  pre {{ white-space: pre-wrap; font-size: 13px; color: #7f1d1d; margin: 8px 0 0; }}
</style></head>
<body><div class="box"><h3>{safe_title}</h3>
<p>This report could not be rendered against the current database.</p>
<pre>{safe_detail}</pre></div></body></html>"""
    return HTMLResponse(content=body, status_code=200)


def _get_password(request: Request) -> str:
    token = request.cookies.get("mmex_session")
    if not token or token not in SESSIONS:
        raise HTTPException(status_code=401, detail="Not authenticated")

    password, expiry = SESSIONS[token]
    if time.time() > expiry:
        del SESSIONS[token]
        raise HTTPException(status_code=401, detail="Session expired")

    SESSIONS[token] = (password, time.time() + SESSION_TTL_SECONDS)
    return password


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(request=request, name="index.html", context={"version": APP_VERSION})


@app.get("/api/status")
def get_status():
    return _current_status()


@app.get("/api/databases")
def get_databases():
    return {
        **_current_status(),
        "databases": list_mmb_files(),
    }


@app.post("/api/databases/select")
def select_database(payload: SelectDatabaseRequest):
    try:
        target = resolve_db_file(payload.filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"Database '{target.name}' not found.")

    set_active_mmb_path(str(target))
    SESSIONS.clear()
    return _current_status()


@app.delete("/api/databases/{filename}")
def delete_database(filename: str):
    if not _is_upload_enabled():
        raise HTTPException(status_code=403, detail="Database upload/delete is disabled (MMB_UPLOAD_ENABLE=false).")

    try:
        target = resolve_db_file(filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"Database '{target.name}' not found.")

    was_active = str(target.resolve()) == str(Path(get_active_mmb_path()).resolve())
    target.unlink()

    if was_active:
        SESSIONS.clear()
        remaining = list_mmb_files()
        if remaining:
            next_file = get_mmb_storage_dir() / remaining[0]["name"]
            set_active_mmb_path(str(next_file))
        else:
            reset_active_mmb_path()

    return {
        "status": "deleted",
        "deleted": target.name,
        **_current_status(),
        "databases": list_mmb_files(),
    }


@app.post("/api/upload")
async def upload_database(file: UploadFile = File(...), overwrite: bool = Form(False)):
    if not _is_upload_enabled():
        raise HTTPException(status_code=403, detail="Database upload is disabled (MMB_UPLOAD_ENABLE=false).")

    try:
        target = resolve_db_file(file.filename or "")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if target.exists() and not overwrite:
        return JSONResponse(
            status_code=409,
            content={
                "code": "file_exists",
                "filename": target.name,
                "detail": f"A database named '{target.name}' already exists. Replace it?",
            },
        )

    max_bytes = _max_upload_mb() * 1024 * 1024
    storage_dir = get_mmb_storage_dir()
    storage_dir.mkdir(parents=True, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(prefix=".upload_", suffix=".tmp", dir=str(storage_dir))
    total_bytes = 0
    try:
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File exceeds max upload size of {_max_upload_mb()} MB.",
                    )
                out.write(chunk)

        if total_bytes == 0:
            raise HTTPException(status_code=400, detail="Uploaded file is empty.")

        os.replace(tmp_path, str(target))
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise

    set_active_mmb_path(str(target))
    SESSIONS.clear()
    return {
        "status": "uploaded",
        "filename": target.name,
        **_current_status(),
        "databases": list_mmb_files(),
    }


@app.post("/api/settings-db/upload")
async def upload_settings_db(file: UploadFile = File(...), overwrite: bool = Form(False)):
    if not _is_upload_enabled():
        raise HTTPException(status_code=403, detail="Settings database upload is disabled (MMB_UPLOAD_ENABLE=false).")

    raw_name = (file.filename or "").strip()
    if Path(raw_name).suffix.lower() != ".db3":
        raise HTTPException(status_code=400, detail="Only .db3 settings files (mmexini.db3) are supported.")

    storage_dir = get_mmb_storage_dir()
    storage_dir.mkdir(parents=True, exist_ok=True)
    target = (storage_dir / INI_FILENAME).resolve()

    if target.exists() and not overwrite:
        return JSONResponse(
            status_code=409,
            content={
                "code": "file_exists",
                "filename": INI_FILENAME,
                "detail": f"A settings file named '{INI_FILENAME}' already exists. Replace it?",
            },
        )

    max_bytes = _max_upload_mb() * 1024 * 1024
    fd, tmp_path = tempfile.mkstemp(prefix=".ini_upload_", suffix=".db3", dir=str(storage_dir))
    total_bytes = 0
    try:
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File exceeds max upload size of {_max_upload_mb()} MB.",
                    )
                out.write(chunk)

        if total_bytes == 0:
            raise HTTPException(status_code=400, detail="Uploaded file is empty.")

        try:
            validate_mmex_ini_file(Path(tmp_path))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        os.replace(tmp_path, str(target))
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise

    return {
        "status": "uploaded",
        "filename": INI_FILENAME,
        **_current_status(),
    }


@app.delete("/api/settings-db")
def delete_settings_db():
    if not _is_upload_enabled():
        raise HTTPException(status_code=403, detail="Settings database delete is disabled (MMB_UPLOAD_ENABLE=false).")

    target = (get_mmb_storage_dir() / INI_FILENAME).resolve()
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"Settings file '{INI_FILENAME}' not found in folder.")

    target.unlink()
    return {
        "status": "deleted",
        "deleted": INI_FILENAME,
        **_current_status(),
    }


@app.post("/api/login")
def login(payload: LoginRequest, response: Response):
    try:
        with open_mmb_readonly(payload.password):
            pass
    except Exception as exc:
        raise HTTPException(status_code=401, detail=str(exc))

    token = secrets.token_urlsafe(32)
    SESSIONS[token] = (payload.password, time.time() + SESSION_TTL_SECONDS)
    response.set_cookie(
        key="mmex_session",
        value=token,
        httponly=True,
        samesite="strict",
        secure=SECURE_COOKIES,
        max_age=SESSION_TTL_SECONDS,
    )
    return {"status": "ok"}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get("mmex_session")
    if token and token in SESSIONS:
        del SESSIONS[token]
    response.delete_cookie(
        key="mmex_session",
        httponly=True,
        samesite="strict",
        secure=SECURE_COOKIES,
    )
    return {"status": "logged_out"}


@app.get("/api/settings")
def get_settings(request: Request):
    password = _get_password(request)
    with open_mmb_readonly(password) as conn:
        s = load_db_settings(conn)
        return {
            "username": s["username"],
            "date_format": s["date_format"],
            "financial_year": s["financial_year"],
            "reporting_first_day": s["reporting_first_day"],
            "reporting_first_weekday": s["reporting_first_weekday"],
            "base_currency": s["base_currency"],
            "html_scale": s["html_scale"],
            "hidden_reports": s["hidden_reports"],
        }


@app.get("/api/accounts")
def list_accounts(request: Request):
    password = _get_password(request)
    with open_mmb_readonly(password) as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT ACCOUNTID, ACCOUNTNAME, ACCOUNTTYPE, FAVORITEACCT
            FROM ACCOUNTLIST_V1
            WHERE STATUS = 'Open' AND ACCOUNTTYPE != 'Investment'
            ORDER BY ACCOUNTTYPE COLLATE NOCASE, ACCOUNTNAME COLLATE NOCASE
        """)
        return {
            "accounts": [
                {
                    "id": r["ACCOUNTID"],
                    "name": r["ACCOUNTNAME"],
                    "type": r["ACCOUNTTYPE"],
                    "favorite": str(r["FAVORITEACCT"] or "").upper() == "TRUE",
                }
                for r in cur.fetchall()
            ]
        }


@app.get("/api/date-ranges")
def get_date_ranges(request: Request):
    password = _get_password(request)
    with open_mmb_readonly(password) as conn:
        return load_date_ranges(conn)


@app.get("/api/bank-accounts")
def list_bank_accounts(request: Request):
    password = _get_password(request)
    with open_mmb_readonly(password) as conn:
        return get_bank_accounts_payload(conn)


@app.get("/api/accounts/{account_target}/transactions")
def list_account_transactions(
    account_target: str,
    request: Request,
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
):
    password = _get_password(request)
    with open_mmb_readonly(password) as conn:
        data = get_account_transactions(
            conn,
            account_target=account_target,
            begin_date=begin_date,
            end_date=end_date,
            status=status,
            trans_code=trans_code,
            payee_id=payee_id,
            category_id=category_id,
            include_subcategories=include_subcategories,
            amount_min=amount_min,
            amount_max=amount_max,
            number=number,
            notes=notes,
            tag_id=tag_id,
            color_id=color_id,
            search=search,
            sort_col=sort_col,
            sort_asc=sort_asc,
            sort_col2=sort_col2,
            sort_asc2=sort_asc2,
            page=page,
            page_size=page_size,
        )
        if data is None:
            raise HTTPException(status_code=404, detail="Account not found")
        return data


@app.get("/api/transactions/{trans_id}")
def read_transaction_detail(trans_id: int, request: Request):
    password = _get_password(request)
    with open_mmb_readonly(password) as conn:
        detail = get_transaction_detail(conn, trans_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Transaction not found")
        return detail


@app.get("/api/scheduled-transactions")
def list_scheduled_transactions(
    request: Request,
    sort_col: Optional[int] = None,
    sort_asc: Optional[bool] = None,
):
    password = _get_password(request)
    with open_mmb_readonly(password) as conn:
        data = get_scheduled_transactions(conn, sort_col=sort_col, sort_asc=sort_asc)
        if data is None:
            raise HTTPException(status_code=404, detail="Scheduled transactions unavailable")
        return data


@app.get("/api/scheduled-transactions/{bd_id}")
def read_scheduled_transaction_detail(bd_id: int, request: Request):
    password = _get_password(request)
    with open_mmb_readonly(password) as conn:
        detail = get_scheduled_transaction_detail(conn, bd_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Scheduled transaction not found")
        return detail


@app.get("/api/reports")
def list_reports(request: Request):
    password = _get_password(request)
    manifest = _load_native_manifest()
    with open_mmb_readonly(password) as conn:
        settings = load_db_settings(conn)
        infotable = settings["infotable"]
        native_tree = build_visible_native_tree(
            conn, manifest, settings["hidden_reports"], infotable=infotable
        )
        cur = conn.cursor()
        # Matches MMEX mmFrame::DoUpdateGRMNavigation & mmGeneralReport::extractParameters
        cur.execute("""
            SELECT
                REPORTID,
                REPORTNAME,
                COALESCE(TRIM(GROUPNAME), '') AS GROUPNAME,
                COALESCE(SQLCONTENT, '') AS SQLCONTENT
            FROM REPORT_V1
            WHERE COALESCE(ACTIVE, 1) = 1
            ORDER BY GROUPNAME COLLATE NOCASE, REPORTNAME COLLATE NOCASE
        """)
        custom = []
        for r in cur.fetchall():
            sql_lower = str(r["SQLCONTENT"] or "").lower()
            has_date = any(tok in sql_lower for tok in ("&begin_date", "&end_date", "&single_date"))
            custom.append(
                {
                    "REPORTID": r["REPORTID"],
                    "REPORTNAME": r["REPORTNAME"],
                    "GROUPNAME": r["GROUPNAME"],
                    "params": ["date_range"] if has_date else [],
                    "saved_defaults": extract_saved_report_defaults(infotable, int(r["REPORTID"])),
                }
            )

    return {
        "mmex_release": manifest.get("tag", ""),
        "native_tree": native_tree,
        "custom": custom,
    }


@app.get("/api/reports/custom/{report_id}", response_class=HTMLResponse)
def run_custom_report(
    report_id: int,
    request: Request,
    begin_date: Optional[str] = None,
    end_date: Optional[str] = None,
):
    password = _get_password(request)
    with open_mmb_readonly(password) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT REPORTNAME, SQLCONTENT, LUACONTENT, TEMPLATECONTENT FROM REPORT_V1 WHERE REPORTID = ?",
            (report_id,),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Report not found")

        try:
            rendered = render_grm_report(
                conn,
                row["SQLCONTENT"] or "",
                row["LUACONTENT"] or "",
                row["TEMPLATECONTENT"] or "",
                begin_date=begin_date,
                end_date=end_date,
                report_name=row["REPORTNAME"] or "",
            )
            return HTMLResponse(content=rendered)
        except Exception as exc:
            return _render_error_html(row["REPORTNAME"] or "Custom Report Error", str(exc))


@app.get("/api/reports/native/transaction-details", response_class=HTMLResponse)
def run_transaction_details(
    request: Request,
    category_id: Optional[int] = None,
    include_subcategories: bool = False,
    payee_id: Optional[int] = None,
    account: Optional[str] = None,
    begin_date: Optional[str] = None,
    end_date: Optional[str] = None,
    trans_code: Optional[str] = None,
    trans_id: Optional[int] = None,
):
    password = _get_password(request)
    with open_mmb_readonly(password) as conn:
        try:
            rendered = render_transaction_details(
                conn,
                category_id=category_id,
                include_subcategories=include_subcategories,
                payee_id=payee_id,
                account=account,
                begin_date=begin_date,
                end_date=end_date,
                trans_code=trans_code,
                trans_id=trans_id,
            )
            if rendered is None:
                raise HTTPException(status_code=404, detail="Transaction not found")
            return HTMLResponse(content=rendered)
        except HTTPException:
            raise
        except Exception as exc:
            return _render_error_html("Transaction Details Error", str(exc))


@app.get("/api/reports/native/{report_id}", response_class=HTMLResponse)
def run_native_report(
    report_id: str,
    request: Request,
    begin_date: Optional[str] = None,
    end_date: Optional[str] = None,
    account: Optional[str] = None,
    forward_months: int = 12,
    chart: Optional[str] = None,
    month_shift: int = 0,
    view_mode: Optional[str] = None,
):
    password = _get_password(request)
    with open_mmb_readonly(password) as conn:
        try:
            rendered = render_native_report(
                conn,
                report_id,
                begin_date=begin_date,
                end_date=end_date,
                account=account,
                forward_months=forward_months,
                chart=chart,
                month_shift=month_shift,
                view_mode=view_mode,
            )
            if rendered is None:
                raise HTTPException(status_code=404, detail="Native report not found")
            return HTMLResponse(content=rendered)
        except HTTPException:
            raise
        except Exception as exc:
            return _render_error_html(f"Report Error ({report_id})", str(exc))
