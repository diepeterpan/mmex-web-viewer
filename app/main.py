import html
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app.date_ranges import load_date_ranges
from app.db import open_mmb_readonly
from app.report_engine import render_grm_report
from app.settings import load_db_settings

STANDARD_REPORTS_DIR = Path(os.getenv("STANDARD_REPORTS_DIR", "standard_reports"))
VERSION_FILE = Path(__file__).resolve().parent.parent / "VERSION"
APP_VERSION = VERSION_FILE.read_text(encoding="utf-8").strip() if VERSION_FILE.is_file() else "0.0.0"

app = FastAPI(title="MMEX Web Reports", version=APP_VERSION)
app.mount("/static", StaticFiles(directory=str(Path(__file__).resolve().parent / "static")), name="static")
templates = Jinja2Templates(directory="app/templates")

SESSIONS: Dict[str, Tuple[str, float]] = {}
SESSION_TTL_SECONDS = 1800
SECURE_COOKIES = os.getenv("SECURE_COOKIES", "false").lower() in ("1", "true", "yes")


class LoginRequest(BaseModel):
    password: str


def _load_standard_manifest() -> Dict[str, Any]:
    manifest_path = STANDARD_REPORTS_DIR / "manifest.json"
    if not manifest_path.is_file():
        return {"tag": "", "reports": []}
    try:
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return {"tag": "", "reports": []}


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
    return templates.TemplateResponse(request=request, name="index.html")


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


@app.get("/api/date-ranges")
def get_date_ranges(request: Request):
    password = _get_password(request)
    with open_mmb_readonly(password) as conn:
        return load_date_ranges(conn)


@app.get("/api/reports")
def list_reports(request: Request):
    password = _get_password(request)
    with open_mmb_readonly(password) as conn:
        settings = load_db_settings(conn)
        cur = conn.cursor()
        # Matches MMEX mmFrame::DoUpdateGRMNavigation: active reports only, ungrouped = ""
        cur.execute("""
            SELECT
                REPORTID,
                REPORTNAME,
                COALESCE(TRIM(GROUPNAME), '') AS GROUPNAME
            FROM REPORT_V1
            WHERE COALESCE(ACTIVE, 1) = 1
            ORDER BY GROUPNAME COLLATE NOCASE, REPORTNAME COLLATE NOCASE
        """)
        custom = [dict(r) for r in cur.fetchall()]

    manifest = _load_standard_manifest()
    hidden_lower = {h.lower() for h in settings["hidden_reports"]}
    standard = [
        r
        for r in manifest.get("reports", [])
        if r.get("name", "").lower() not in hidden_lower
        and r.get("group", "").lower() not in hidden_lower
        and r.get("group_label", "").lower() not in hidden_lower
    ]
    return {
        "standard_release": manifest.get("tag", ""),
        "standard": standard,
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


@app.get("/api/reports/standard/{report_id}", response_class=HTMLResponse)
def run_standard_report(
    report_id: str,
    request: Request,
    begin_date: Optional[str] = None,
    end_date: Optional[str] = None,
):
    password = _get_password(request)
    manifest = _load_standard_manifest()
    meta = next((r for r in manifest.get("reports", []) if r.get("id") == report_id), None)
    if not meta:
        raise HTTPException(status_code=404, detail="Standard report not found")

    report_dir = (STANDARD_REPORTS_DIR / meta["path"]).resolve()
    base_dir = STANDARD_REPORTS_DIR.resolve()
    if not str(report_dir).startswith(str(base_dir)) or not report_dir.is_dir():
        raise HTTPException(status_code=404, detail="Standard report files not found")

    def _read_opt(fname: str) -> str:
        p = report_dir / fname
        return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""

    sql_content = _read_opt("sqlcontent.sql")
    lua_content = _read_opt("luacontent.lua")
    template_content = _read_opt("template.htt")

    with open_mmb_readonly(password) as conn:
        try:
            rendered = render_grm_report(
                conn,
                sql_content,
                lua_content,
                template_content,
                begin_date=begin_date,
                end_date=end_date,
                report_name=meta.get("name", ""),
            )
            return HTMLResponse(content=rendered)
        except Exception as exc:
            return _render_error_html(meta.get("name", "Standard Report Error"), str(exc))
