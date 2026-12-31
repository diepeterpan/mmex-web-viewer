import html
import json
import os
import secrets
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlencode
from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from app.account_viewer import (
    get_account_detail,
    get_account_transactions,
    get_asset_detail,
    get_assets,
    get_bank_accounts_payload,
    get_scheduled_transaction_detail,
    get_scheduled_transactions,
    get_stock_detail,
    get_stock_holdings,
    get_transaction_detail,
)
from app.dashboard import render_dashboard_html
from app.auth_store import (
    AUTH_COOKIE_NAME,
    AuthUser,
    authenticate_admin,
    create_admin,
    create_auth_session,
    create_oidc_user,
    delete_auth_session,
    delete_oidc_user,
    generate_webdav_app_password,
    get_auth_session_user,
    get_oidc_user_by_username,
    get_user_storage_dir,
    has_admin,
    init_auth_db,
    list_oidc_users,
    revoke_webdav_app_password,
    set_oidc_user_enabled,
    update_admin_password,
)
from app.date_ranges import load_date_ranges
from app.db import (
    INI_FILENAME,
    get_active_mmb_path,
    get_mmb_storage_dir,
    get_mmex_ini_info,
    is_mmb_encrypted,
    list_mmb_files,
    open_mmb_readonly,
    reset_active_mmb_path,
    resolve_db_file,
    scoped_storage_dir,
    set_active_mmb_path,
    validate_mmex_ini_file,
)
from app.native_reports import build_visible_native_tree, render_native_report, render_transaction_details
from app.preferences import load_preferences_payload, save_navigator_settings, save_preferences
from app.oidc import OIDCError, OIDCService, is_oidc_enabled
from app.report_engine import render_grm_report
from app.settings import extract_saved_report_defaults, load_db_settings, parse_grm_icon_mapping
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
USER_SESSIONS: Dict[str, Tuple[int, str, str, float]] = {}
USER_ACTIVE_MMB: Dict[int, str] = {}
SESSION_TTL_SECONDS = 1800
SECURE_COOKIES = os.getenv("SECURE_COOKIES", "false").lower() in ("1", "true", "yes")
_OIDC_SERVICE_CACHE: Optional[Tuple[Tuple[str, ...], OIDCService]] = None

if is_oidc_enabled():
    init_auth_db()


class LoginRequest(BaseModel):
    password: str = ""


class SelectDatabaseRequest(BaseModel):
    filename: str


class SetupAdminRequest(BaseModel):
    username: str = Field(min_length=2, max_length=64)
    password: str = Field(min_length=8, max_length=128)


class AdminLoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class ChangeAdminPasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class CreateOIDCUserRequest(BaseModel):
    username: str = Field(min_length=2, max_length=128)


class ToggleUserRequest(BaseModel):
    enabled: bool


def _is_upload_enabled() -> bool:
    return os.getenv("MMB_UPLOAD_ENABLE", "true").strip().lower() in ("1", "true", "yes")


def _max_upload_mb() -> int:
    raw = os.getenv("MMB_MAX_UPLOAD_MB", "100").strip()
    try:
        val = int(raw)
        return val if val > 0 else 100
    except ValueError:
        return 100


def _session_ttl_hours() -> int:
    raw = os.getenv("SESSION_TTL_HOURS", "12").strip()
    try:
        val = int(raw)
        return val if val >= 1 else 12
    except ValueError:
        return 12


def _get_oidc_service() -> OIDCService:
    global _OIDC_SERVICE_CACHE
    injected = getattr(app.state, "oidc_service", None)
    if isinstance(injected, OIDCService):
        return injected
    sig = (
        os.getenv("OIDC_ENABLED", ""),
        os.getenv("OIDC_ISSUER_URL", ""),
        os.getenv("OIDC_CLIENT_ID", ""),
        os.getenv("OIDC_CLIENT_SECRET", ""),
        os.getenv("OIDC_REDIRECT_URI", ""),
        os.getenv("OIDC_DISPLAY_NAME", ""),
        os.getenv("OIDC_SCOPES", ""),
        os.getenv("OIDC_USERNAME_CLAIM", ""),
        os.getenv("OIDC_CA_CERT", ""),
        os.getenv("OIDC_TLS_SKIP_VERIFY", ""),
    )
    if _OIDC_SERVICE_CACHE is None or _OIDC_SERVICE_CACHE[0] != sig:
        _OIDC_SERVICE_CACHE = (sig, OIDCService.from_env())
    return _OIDC_SERVICE_CACHE[1]


def _is_https_request(request: Request) -> bool:
    fwd = (request.headers.get("x-forwarded-proto") or "").lower()
    return SECURE_COOKIES or request.url.scheme == "https" or fwd == "https"


def _default_oidc_callback_url(request: Request) -> str:
    scheme = "https" if _is_https_request(request) else (request.url.scheme or "http")
    fwd_host = (request.headers.get("x-forwarded-host") or "").strip()
    host = fwd_host.split(",")[0].strip() if fwd_host else (request.headers.get("host") or request.url.netloc)
    return f"{scheme}://{host}/api/auth/oidc/callback"


def _set_auth_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
        max_age=_session_ttl_hours() * 3600,
        path="/",
    )


def _ensure_auth_ready() -> None:
    if is_oidc_enabled():
        init_auth_db()


def _require_auth_user(request: Request) -> AuthUser:
    _ensure_auth_ready()
    token = request.cookies.get(AUTH_COOKIE_NAME)
    user = get_auth_session_user(token)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def _require_admin(request: Request) -> AuthUser:
    if not is_oidc_enabled():
        raise HTTPException(status_code=404, detail="Multi-user mode is not enabled")
    user = _require_auth_user(request)
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin privileges required")
    return user


def _require_oidc_user(request: Request) -> AuthUser:
    user = _require_auth_user(request)
    if user.role != "user" or not user.folder_slug:
        raise HTTPException(status_code=403, detail="Admin accounts cannot access financial databases")
    return user


def _get_user_active_mmb(user: AuthUser) -> Tuple[Path, str]:
    storage_dir = get_user_storage_dir(user.folder_slug or "user")
    cur_path = USER_ACTIVE_MMB.get(user.id)
    if cur_path:
        p = Path(cur_path).resolve()
        if p.parent == storage_dir and p.is_file():
            return storage_dir, str(p)
    files = list_mmb_files(storage_dir=storage_dir, active_mmb_path="")
    if files:
        first = str((storage_dir / files[0]["name"]).resolve())
        USER_ACTIVE_MMB[user.id] = first
        return storage_dir, first
    USER_ACTIVE_MMB.pop(user.id, None)
    return storage_dir, ""


def _clear_user_unlock_sessions(user_id: int) -> None:
    for tok in [k for k, v in USER_SESSIONS.items() if v[0] == user_id]:
        del USER_SESSIONS[tok]


def _current_status(request: Optional[Request] = None) -> Dict[str, Any]:
    if is_oidc_enabled():
        _ensure_auth_ready()
        if request is None:
            return {
                "version": APP_VERSION,
                "oidc_mode": True,
                "db_exists": False,
                "db_filename": "",
                "db_encrypted": True,
                "db_count": 0,
                "upload_enabled": _is_upload_enabled(),
                "max_upload_mb": _max_upload_mb(),
                "ini_file": {"exists": False, "filename": INI_FILENAME, "size_bytes": 0, "modified": "", "source": "none", "deletable": False},
                "webdav_enabled": is_webdav_enabled(),
                "webdav_path": get_webdav_mount_path() if is_webdav_enabled() else None,
            }
        user = _require_oidc_user(request)
        storage_dir, active_mmb = _get_user_active_mmb(user)
        files = list_mmb_files(storage_dir=storage_dir, active_mmb_path=active_mmb)
        active_path = Path(active_mmb) if active_mmb else None
        return {
            "version": APP_VERSION,
            "oidc_mode": True,
            "db_exists": bool(active_path and active_path.is_file()),
            "db_filename": active_path.name if active_path else "",
            "db_encrypted": is_mmb_encrypted(active_path) if (active_path and active_path.is_file()) else True,
            "db_count": len(files),
            "upload_enabled": _is_upload_enabled(),
            "max_upload_mb": _max_upload_mb(),
            "ini_file": get_mmex_ini_info(storage_dir=storage_dir),
            "webdav_enabled": is_webdav_enabled(),
            "webdav_path": get_webdav_mount_path() if is_webdav_enabled() else None,
        }

    active_path = Path(get_active_mmb_path())
    files = list_mmb_files()
    return {
        "version": APP_VERSION,
        "oidc_mode": False,
        "db_exists": active_path.is_file(),
        "db_filename": active_path.name,
        "db_encrypted": is_mmb_encrypted(active_path) if active_path.is_file() else True,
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
    if is_oidc_enabled():
        user = _require_oidc_user(request)
        if not token or token not in USER_SESSIONS:
            raise HTTPException(status_code=401, detail="Not authenticated")
        uid, mmb_path, password, expiry = USER_SESSIONS[token]
        if uid != user.id:
            raise HTTPException(status_code=401, detail="Not authenticated")
        if time.time() > expiry:
            del USER_SESSIONS[token]
            raise HTTPException(status_code=401, detail="Session expired")
        USER_SESSIONS[token] = (uid, mmb_path, password, time.time() + SESSION_TTL_SECONDS)
        return password

    if not token or token not in SESSIONS:
        raise HTTPException(status_code=401, detail="Not authenticated")

    password, expiry = SESSIONS[token]
    if time.time() > expiry:
        del SESSIONS[token]
        raise HTTPException(status_code=401, detail="Session expired")

    SESSIONS[token] = (password, time.time() + SESSION_TTL_SECONDS)
    return password


@contextmanager
def _open_user_db(request: Request):
    if is_oidc_enabled():
        user = _require_oidc_user(request)
        storage_dir, active_mmb = _get_user_active_mmb(user)
        token = request.cookies.get("mmex_session")
        if not token or token not in USER_SESSIONS:
            raise HTTPException(status_code=401, detail="Not authenticated")
        uid, mmb_path, password, expiry = USER_SESSIONS[token]
        if uid != user.id:
            raise HTTPException(status_code=401, detail="Not authenticated")
        if time.time() > expiry:
            del USER_SESSIONS[token]
            raise HTTPException(status_code=401, detail="Session expired")
        USER_SESSIONS[token] = (uid, mmb_path, password, time.time() + SESSION_TTL_SECONDS)
        with scoped_storage_dir(storage_dir):
            with open_mmb_readonly(password, mmb_path=mmb_path or active_mmb) as conn:
                yield conn
        return

    password = _get_password(request)
    with open_mmb_readonly(password) as conn:
        yield conn


def _get_user_db_context(request: Request) -> Tuple[str, Optional[str], Optional[Path]]:
    """Return (password, mmb_path, storage_dir) for authenticated user requests."""
    if is_oidc_enabled():
        user = _require_oidc_user(request)
        storage_dir, active_mmb = _get_user_active_mmb(user)
        token = request.cookies.get("mmex_session")
        if not token or token not in USER_SESSIONS:
            raise HTTPException(status_code=401, detail="Not authenticated")
        uid, mmb_path, password, expiry = USER_SESSIONS[token]
        if uid != user.id:
            raise HTTPException(status_code=401, detail="Not authenticated")
        if time.time() > expiry:
            del USER_SESSIONS[token]
            raise HTTPException(status_code=401, detail="Session expired")
        USER_SESSIONS[token] = (uid, mmb_path, password, time.time() + SESSION_TTL_SECONDS)
        return password, (mmb_path or active_mmb), storage_dir

    return _get_password(request), None, None


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    manifest = _load_native_manifest()
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "version": APP_VERSION,
            "mmex_release": manifest.get("tag", "") or "v1.9.5",
        },
    )


# --- Multi-User Auth, OIDC & Admin User Management Endpoints ---


@app.get("/api/auth/status")
def auth_status(request: Request):
    if not is_oidc_enabled():
        return {
            "oidc_mode": False,
            "initialized": True,
            "authenticated": True,
            "username": None,
            "role": "single",
            "auth_type": "single",
            "oidc": {"enabled": False, "display_name": "SSO / OIDC"},
            "webdav_enabled": is_webdav_enabled(),
            "webdav_path": get_webdav_mount_path() if is_webdav_enabled() else None,
        }
    _ensure_auth_ready()
    initialized = has_admin()
    user = get_auth_session_user(request.cookies.get(AUTH_COOKIE_NAME)) if initialized else None
    oidc = _get_oidc_service()
    oidc_on, display_name = oidc.public_config()
    return {
        "oidc_mode": True,
        "initialized": initialized,
        "authenticated": user is not None,
        "username": user.username if user else None,
        "role": user.role if user else None,
        "auth_type": user.auth_type if user else None,
        "has_webdav_password": user.has_webdav_password if user else False,
        "oidc": {"enabled": oidc_on, "display_name": display_name},
        "webdav_enabled": is_webdav_enabled(),
        "webdav_path": get_webdav_mount_path() if is_webdav_enabled() else None,
    }


@app.post("/api/auth/setup")
def auth_setup(payload: SetupAdminRequest, request: Request, response: Response):
    if not is_oidc_enabled():
        raise HTTPException(status_code=404, detail="Multi-user mode is not enabled")
    _ensure_auth_ready()
    try:
        admin = create_admin(payload.username, payload.password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    tok = create_auth_session(admin.id, ttl_hours=_session_ttl_hours())
    _set_auth_cookie(response, request, tok)
    return {"status": "ok", "username": admin.username, "role": admin.role}


@app.post("/api/auth/login")
def auth_login(payload: AdminLoginRequest, request: Request, response: Response):
    if not is_oidc_enabled():
        raise HTTPException(status_code=404, detail="Multi-user mode is not enabled")
    _ensure_auth_ready()
    if not has_admin():
        raise HTTPException(status_code=400, detail="Admin account has not been initialized yet")
    admin = authenticate_admin(payload.username, payload.password)
    if not admin:
        raise HTTPException(status_code=401, detail="Invalid admin username or password")
    tok = create_auth_session(admin.id, ttl_hours=_session_ttl_hours())
    _set_auth_cookie(response, request, tok)
    return {"status": "ok", "username": admin.username, "role": admin.role}


@app.post("/api/auth/logout")
def auth_logout(request: Request, response: Response):
    delete_auth_session(request.cookies.get(AUTH_COOKIE_NAME))
    mmex_tok = request.cookies.get("mmex_session")
    if mmex_tok:
        SESSIONS.pop(mmex_tok, None)
        USER_SESSIONS.pop(mmex_tok, None)
    response.delete_cookie(key=AUTH_COOKIE_NAME, path="/", httponly=True, samesite="lax")
    response.delete_cookie(key="mmex_session", httponly=True, samesite="strict", secure=SECURE_COOKIES)
    return {"status": "logged_out"}


@app.post("/api/auth/password")
def auth_change_admin_password(payload: ChangeAdminPasswordRequest, request: Request):
    admin = _require_admin(request)
    try:
        update_admin_password(admin.id, payload.current_password, payload.new_password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"status": "updated"}


@app.get("/api/auth/oidc/config")
def oidc_public_config():
    oidc = _get_oidc_service()
    enabled, display_name = oidc.public_config()
    return {"enabled": enabled, "display_name": display_name}


@app.get("/api/auth/oidc/login")
async def oidc_login(request: Request):
    if not is_oidc_enabled():
        raise HTTPException(status_code=404, detail="OIDC is not enabled")
    _ensure_auth_ready()
    oidc = _get_oidc_service()
    try:
        auth_url = await oidc.begin_auth(_default_oidc_callback_url(request))
    except OIDCError as exc:
        return RedirectResponse(url=f"/?{urlencode({'oidc_error': str(exc)})}", status_code=302)
    return RedirectResponse(url=auth_url, status_code=302)


@app.get("/api/auth/oidc/callback")
async def oidc_callback(request: Request, code: str = "", state: str = "", error: str = "", error_description: str = ""):
    if not is_oidc_enabled():
        raise HTTPException(status_code=404, detail="OIDC is not enabled")
    _ensure_auth_ready()
    if error:
        msg = error_description.strip() or error.strip()
        return RedirectResponse(url=f"/?{urlencode({'oidc_error': f'OIDC error: {msg}'})}", status_code=302)
    oidc = _get_oidc_service()
    try:
        username = await oidc.complete_auth(code=code, state=state)
    except OIDCError as exc:
        return RedirectResponse(url=f"/?{urlencode({'oidc_error': str(exc)})}", status_code=302)

    user = get_oidc_user_by_username(username)
    if not user or not user.enabled or not user.folder_slug:
        return RedirectResponse(
            url=f"/?{urlencode({'oidc_error': 'Account is not authorized. Contact your administrator.'})}",
            status_code=302,
        )

    get_user_storage_dir(user.folder_slug)
    tok = create_auth_session(user.id, ttl_hours=_session_ttl_hours())
    resp = RedirectResponse(url="/", status_code=302)
    _set_auth_cookie(resp, request, tok)
    return resp


@app.get("/api/admin/users")
def admin_list_users(request: Request):
    _require_admin(request)
    oidc = _get_oidc_service()
    return {
        "users": [
            {
                "id": u.id,
                "username": u.username,
                "folder_slug": u.folder_slug,
                "enabled": u.enabled,
                "has_webdav_password": u.has_webdav_password,
                "created_at": u.created_at,
            }
            for u in list_oidc_users()
        ],
        "oidc": oidc.admin_summary(_default_oidc_callback_url(request)),
        "webdav_enabled": is_webdav_enabled(),
        "webdav_path": get_webdav_mount_path() if is_webdav_enabled() else None,
    }


@app.post("/api/admin/users")
def admin_create_user(payload: CreateOIDCUserRequest, request: Request):
    _require_admin(request)
    try:
        u = create_oidc_user(payload.username)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "id": u.id,
        "username": u.username,
        "folder_slug": u.folder_slug,
        "enabled": u.enabled,
        "has_webdav_password": u.has_webdav_password,
        "created_at": u.created_at,
    }


@app.post("/api/admin/users/{user_id}/toggle")
def admin_toggle_user(user_id: int, payload: ToggleUserRequest, request: Request):
    _require_admin(request)
    try:
        u = set_oidc_user_enabled(user_id, payload.enabled)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if not u.enabled:
        _clear_user_unlock_sessions(u.id)
    return {"id": u.id, "username": u.username, "enabled": u.enabled}


@app.post("/api/admin/users/{user_id}/webdav-password")
def admin_generate_webdav_password(user_id: int, request: Request):
    _require_admin(request)
    try:
        return generate_webdav_app_password(user_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.delete("/api/admin/users/{user_id}/webdav-password")
def admin_revoke_webdav_password(user_id: int, request: Request):
    _require_admin(request)
    try:
        revoke_webdav_app_password(user_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"status": "revoked"}


@app.delete("/api/admin/users/{user_id}")
def admin_delete_user(user_id: int, request: Request, delete_files: bool = False):
    _require_admin(request)
    try:
        username = delete_oidc_user(user_id, delete_files=delete_files)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    _clear_user_unlock_sessions(user_id)
    USER_ACTIVE_MMB.pop(user_id, None)
    return {"status": "deleted", "username": username, "deleted_files": delete_files}


@app.post("/api/me/webdav-password")
def me_generate_webdav_password(request: Request):
    if not is_oidc_enabled():
        raise HTTPException(status_code=404, detail="Multi-user mode is not enabled")
    user = _require_oidc_user(request)
    return generate_webdav_app_password(user.id)


@app.delete("/api/me/webdav-password")
def me_revoke_webdav_password(request: Request):
    if not is_oidc_enabled():
        raise HTTPException(status_code=404, detail="Multi-user mode is not enabled")
    user = _require_oidc_user(request)
    revoke_webdav_app_password(user.id)
    return {"status": "revoked"}


@app.get("/api/status")
def get_status(request: Request):
    if is_oidc_enabled():
        token = request.cookies.get(AUTH_COOKIE_NAME)
        user = get_auth_session_user(token)
        if not user:
            return _current_status(None)
        if user.role == "admin":
            raise HTTPException(status_code=403, detail="Admin accounts cannot access financial databases")
        return _current_status(request)
    return _current_status()


@app.get("/api/databases")
def get_databases(request: Request):
    if is_oidc_enabled():
        user = _require_oidc_user(request)
        storage_dir, active_mmb = _get_user_active_mmb(user)
        return {
            **_current_status(request),
            "databases": list_mmb_files(storage_dir=storage_dir, active_mmb_path=active_mmb),
        }
    return {
        **_current_status(),
        "databases": list_mmb_files(),
    }


@app.post("/api/databases/select")
def select_database(payload: SelectDatabaseRequest, request: Request):
    if is_oidc_enabled():
        user = _require_oidc_user(request)
        storage_dir, _ = _get_user_active_mmb(user)
        try:
            target = resolve_db_file(payload.filename, storage_dir=storage_dir)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not target.is_file():
            raise HTTPException(status_code=404, detail=f"Database '{target.name}' not found.")
        USER_ACTIVE_MMB[user.id] = str(target)
        _clear_user_unlock_sessions(user.id)
        return _current_status(request)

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
def delete_database(filename: str, request: Request):
    if not _is_upload_enabled():
        raise HTTPException(status_code=403, detail="Database upload/delete is disabled (MMB_UPLOAD_ENABLE=false).")

    if is_oidc_enabled():
        user = _require_oidc_user(request)
        storage_dir, active_mmb = _get_user_active_mmb(user)
        try:
            target = resolve_db_file(filename, storage_dir=storage_dir)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not target.is_file():
            raise HTTPException(status_code=404, detail=f"Database '{target.name}' not found.")
        was_active = bool(active_mmb and str(target.resolve()) == str(Path(active_mmb).resolve()))
        target.unlink()
        if was_active:
            _clear_user_unlock_sessions(user.id)
            USER_ACTIVE_MMB.pop(user.id, None)
            _, next_active = _get_user_active_mmb(user)
        else:
            next_active = active_mmb
        return {
            "status": "deleted",
            "deleted": target.name,
            **_current_status(request),
            "databases": list_mmb_files(storage_dir=storage_dir, active_mmb_path=next_active),
        }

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
async def upload_database(request: Request, file: UploadFile = File(...), overwrite: bool = Form(False)):
    if not _is_upload_enabled():
        raise HTTPException(status_code=403, detail="Database upload is disabled (MMB_UPLOAD_ENABLE=false).")

    if is_oidc_enabled():
        user = _require_oidc_user(request)
        storage_dir, _ = _get_user_active_mmb(user)
    else:
        user = None
        storage_dir = get_mmb_storage_dir()

    try:
        target = resolve_db_file(file.filename or "", storage_dir=storage_dir)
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

    if user is not None:
        USER_ACTIVE_MMB[user.id] = str(target)
        _clear_user_unlock_sessions(user.id)
        return {
            "status": "uploaded",
            "filename": target.name,
            **_current_status(request),
            "databases": list_mmb_files(storage_dir=storage_dir, active_mmb_path=str(target)),
        }

    set_active_mmb_path(str(target))
    SESSIONS.clear()
    return {
        "status": "uploaded",
        "filename": target.name,
        **_current_status(),
        "databases": list_mmb_files(),
    }


@app.post("/api/settings-db/upload")
async def upload_settings_db(request: Request, file: UploadFile = File(...), overwrite: bool = Form(False)):
    if not _is_upload_enabled():
        raise HTTPException(status_code=403, detail="Settings database upload is disabled (MMB_UPLOAD_ENABLE=false).")

    if is_oidc_enabled():
        user = _require_oidc_user(request)
        storage_dir, _ = _get_user_active_mmb(user)
    else:
        user = None
        storage_dir = get_mmb_storage_dir()

    raw_name = (file.filename or "").strip()
    if Path(raw_name).suffix.lower() != ".db3":
        raise HTTPException(status_code=400, detail="Only .db3 settings files (mmexini.db3) are supported.")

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
        **_current_status(request if user is not None else None),
    }


@app.delete("/api/settings-db")
def delete_settings_db(request: Request):
    if not _is_upload_enabled():
        raise HTTPException(status_code=403, detail="Settings database delete is disabled (MMB_UPLOAD_ENABLE=false).")

    if is_oidc_enabled():
        user = _require_oidc_user(request)
        storage_dir, _ = _get_user_active_mmb(user)
    else:
        user = None
        storage_dir = get_mmb_storage_dir()

    target = (storage_dir / INI_FILENAME).resolve()
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"Settings file '{INI_FILENAME}' not found in folder.")

    target.unlink()
    return {
        "status": "deleted",
        "deleted": INI_FILENAME,
        **_current_status(request if user is not None else None),
    }


@app.post("/api/login")
def login(payload: LoginRequest, request: Request, response: Response):
    if is_oidc_enabled():
        user = _require_oidc_user(request)
        _, active_mmb = _get_user_active_mmb(user)
        if not active_mmb:
            raise HTTPException(status_code=404, detail="No database found in your folder. Please upload a .mmb or .emb file.")
        try:
            with open_mmb_readonly(payload.password, mmb_path=active_mmb):
                pass
        except Exception as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        token = secrets.token_urlsafe(32)
        USER_SESSIONS[token] = (user.id, active_mmb, payload.password, time.time() + SESSION_TTL_SECONDS)
    else:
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
    if token:
        SESSIONS.pop(token, None)
        USER_SESSIONS.pop(token, None)
    response.delete_cookie(
        key="mmex_session",
        httponly=True,
        samesite="strict",
        secure=SECURE_COOKIES,
    )
    return {"status": "logged_out"}


@app.get("/api/settings")
def get_settings(request: Request):
    with _open_user_db(request) as conn:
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
    with _open_user_db(request) as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT ACCOUNTID, ACCOUNTNAME, ACCOUNTTYPE, FAVORITEACCT
            FROM ACCOUNTLIST_V1
            WHERE STATUS = 'Open' AND ACCOUNTTYPE != 'Investment'
            ORDER BY ACCOUNTTYPE COLLATE NOCASE, ACCOUNTNAME COLLATE NOCASE
        """)
        accounts = [
            {
                "id": r["ACCOUNTID"],
                "name": r["ACCOUNTNAME"],
                "type": r["ACCOUNTTYPE"],
                "favorite": str(r["FAVORITEACCT"] or "").upper() == "TRUE",
            }
            for r in cur.fetchall()
        ]

        type_labels = {
            "Checking": "Bank Accounts",
            "Credit Card": "Credit Card Accounts",
            "Cash": "Cash Accounts",
            "Loan": "Loan Accounts",
            "Term": "Term Accounts",
            "Investment": "Stock Portfolios",
            "Shares": "Share Accounts",
            "Asset": "Assets",
        }
        cur.execute("""
            SELECT DISTINCT ACCOUNTTYPE
            FROM ACCOUNTLIST_V1
            WHERE STATUS = 'Open'
            ORDER BY ACCOUNTTYPE COLLATE NOCASE
        """)
        account_types = [
            {
                "type": str(r["ACCOUNTTYPE"]),
                "label": type_labels.get(str(r["ACCOUNTTYPE"]), str(r["ACCOUNTTYPE"])),
            }
            for r in cur.fetchall()
            if r["ACCOUNTTYPE"]
        ]

        stock_names = []
        cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='STOCK_V1'")
        if cur.fetchone():
            cur.execute("""
                SELECT s.STOCKNAME, s.SYMBOL
                FROM STOCK_V1 s
                JOIN ACCOUNTLIST_V1 a ON a.ACCOUNTID = s.HELDAT
                WHERE a.ACCOUNTTYPE = 'Investment' AND a.STATUS != 'Closed'
                ORDER BY s.STOCKNAME COLLATE NOCASE, s.STOCKID ASC
            """)
            prev_sym = None
            for sr in cur.fetchall():
                sym = str(sr["SYMBOL"] or "")
                sname = str(sr["STOCKNAME"] or "")
                if sname and sym != prev_sym:
                    stock_names.append(sname)
                    prev_sym = sym

        budgets = []
        cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='BUDGETYEAR_V1'")
        if cur.fetchone():
            cur.execute("SELECT BUDGETYEARID, BUDGETYEARNAME FROM BUDGETYEAR_V1 ORDER BY BUDGETYEARNAME ASC")
            for br in cur.fetchall():
                bname = str(br["BUDGETYEARNAME"] or "").strip()
                if bname:
                    budgets.append({
                        "id": int(br["BUDGETYEARID"]),
                        "name": bname,
                        "is_year": len(bname) == 4,
                    })

        return {
            "accounts": accounts,
            "account_types": account_types,
            "stock_names": stock_names,
            "budgets": budgets,
        }


@app.get("/api/date-ranges")
def get_date_ranges(request: Request):
    with _open_user_db(request) as conn:
        return load_date_ranges(conn)


@app.get("/api/bank-accounts")
def list_bank_accounts(request: Request):
    with _open_user_db(request) as conn:
        return get_bank_accounts_payload(conn)


@app.get("/api/dashboard", response_class=HTMLResponse)
def get_dashboard(request: Request):
    with _open_user_db(request) as conn:
        return HTMLResponse(content=render_dashboard_html(conn))


@app.get("/api/preferences")
def get_preferences(request: Request):
    _password, mmb_path, storage_dir = _get_user_db_context(request)
    with _open_user_db(request) as conn:
        return load_preferences_payload(conn, mmb_path=mmb_path, storage_dir=storage_dir)


class PreferencesSaveRequest(BaseModel):
    page: Optional[str] = None
    values: Dict[str, Any] = Field(default_factory=dict)
    confirm_purge_currency_history: bool = False


@app.put("/api/preferences")
def put_preferences(payload: PreferencesSaveRequest, request: Request):
    password, mmb_path, storage_dir = _get_user_db_context(request)
    try:
        save_preferences(
            password=password,
            values=payload.values,
            page=payload.page,
            confirm_purge_currency_history=payload.confirm_purge_currency_history,
            mmb_path=mmb_path,
            storage_dir=storage_dir,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    with _open_user_db(request) as conn:
        updated = load_preferences_payload(conn, mmb_path=mmb_path, storage_dir=storage_dir)
    return {"status": "ok", "saved_page": payload.page, "preferences": updated}


class NavigatorSaveRequest(BaseModel):
    items: list[Dict[str, Any]] = Field(default_factory=list)


@app.put("/api/preferences/navigator")
def put_navigator_preferences(payload: NavigatorSaveRequest, request: Request):
    password, mmb_path, storage_dir = _get_user_db_context(request)
    try:
        res = save_navigator_settings(
            password=password,
            items=payload.items,
            mmb_path=mmb_path,
            storage_dir=storage_dir,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return res


@app.get("/api/accounts/{account_id}/detail")
def read_account_detail(account_id: int, request: Request):
    with _open_user_db(request) as conn:
        detail = get_account_detail(conn, account_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Account not found")
        return detail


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
    with _open_user_db(request) as conn:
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
    with _open_user_db(request) as conn:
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
    with _open_user_db(request) as conn:
        data = get_scheduled_transactions(conn, sort_col=sort_col, sort_asc=sort_asc)
        if data is None:
            raise HTTPException(status_code=404, detail="Scheduled transactions unavailable")
        return data


@app.get("/api/scheduled-transactions/{bd_id}")
def read_scheduled_transaction_detail(bd_id: int, request: Request):
    with _open_user_db(request) as conn:
        detail = get_scheduled_transaction_detail(conn, bd_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Scheduled transaction not found")
        return detail


@app.get("/api/stocks")
def list_stocks(
    request: Request,
    account_id: Optional[int] = None,
    show_non_zero: Optional[bool] = None,
    search: str = "",
    sort_col: Optional[int] = None,
    sort_asc: Optional[bool] = None,
):
    with _open_user_db(request) as conn:
        data = get_stock_holdings(
            conn,
            account_id=account_id,
            show_non_zero=show_non_zero,
            search=search,
            sort_col=sort_col,
            sort_asc=sort_asc,
        )
        if data is None:
            raise HTTPException(status_code=404, detail="Stock portfolio not found")
        return data


@app.get("/api/stocks/{stock_id}")
def read_stock_detail(stock_id: int, request: Request):
    with _open_user_db(request) as conn:
        detail = get_stock_detail(conn, stock_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Stock holding not found")
        return detail


@app.get("/api/assets")
def list_assets(
    request: Request,
    asset_type: str = "All",
    search: str = "",
    sort_col: Optional[int] = None,
    sort_asc: Optional[bool] = None,
):
    with _open_user_db(request) as conn:
        return get_assets(
            conn,
            asset_type=asset_type,
            search=search,
            sort_col=sort_col,
            sort_asc=sort_asc,
        )


@app.get("/api/assets/{asset_id}")
def read_asset_detail(asset_id: int, request: Request):
    with _open_user_db(request) as conn:
        detail = get_asset_detail(conn, asset_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Asset not found")
        return detail


@app.get("/api/reports")
def list_reports(request: Request):
    manifest = _load_native_manifest()
    with _open_user_db(request) as conn:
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
        grm_icon_map = parse_grm_icon_mapping(infotable)
        custom = []
        custom_group_icons: Dict[str, str] = {}
        for r in cur.fetchall():
            sql_lower = str(r["SQLCONTENT"] or "").lower()
            has_date = any(tok in sql_lower for tok in ("&begin_date", "&end_date", "&single_date"))
            rname = str(r["REPORTNAME"] or "")
            grp = str(r["GROUPNAME"] or "").strip()
            rel_path = f"{grp}/{rname}" if grp else rname
            if grp and grp in grm_icon_map and grp not in custom_group_icons:
                custom_group_icons[grp] = grm_icon_map[grp]
            custom.append(
                {
                    "REPORTID": r["REPORTID"],
                    "REPORTNAME": r["REPORTNAME"],
                    "GROUPNAME": r["GROUPNAME"],
                    "icon": grm_icon_map.get(rel_path),
                    "params": ["date_range"] if has_date else [],
                    "saved_defaults": extract_saved_report_defaults(infotable, int(r["REPORTID"])),
                }
            )

    return {
        "mmex_release": manifest.get("tag", ""),
        "native_tree": native_tree,
        "custom": custom,
        "custom_group_icons": custom_group_icons,
    }


@app.get("/api/reports/custom/{report_id}", response_class=HTMLResponse)
def run_custom_report(
    report_id: int,
    request: Request,
    begin_date: Optional[str] = None,
    end_date: Optional[str] = None,
):
    with _open_user_db(request) as conn:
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
    with _open_user_db(request) as conn:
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
    forward_months: Optional[int] = None,
    chart: Optional[str] = None,
    month_shift: int = 0,
    view_mode: Optional[str] = None,
    stock_name: Optional[str] = None,
    budget_id: Optional[int] = None,
):
    with _open_user_db(request) as conn:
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
                stock_name=stock_name,
                budget_id=budget_id,
            )
            if rendered is None:
                raise HTTPException(status_code=404, detail="Native report not found")
            return HTMLResponse(content=rendered)
        except HTTPException:
            raise
        except Exception as exc:
            return _render_error_html(f"Report Error ({report_id})", str(exc))
