import logging
import math
import os
import re
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit

from a2wsgi import WSGIMiddleware
from wsgidav.dc.base_dc import BaseDomainController
from wsgidav.fs_dav_provider import FilesystemProvider
from wsgidav.wsgidav_app import WsgiDAVApp

from app.auth_store import (
    get_data_dir,
    get_oidc_user_by_username,
    get_user_storage_dir,
    get_webdav_digest_ha1,
    verify_webdav_basic,
)
from app.db import get_mmb_storage_dir
from app.oidc import is_oidc_enabled

logger = logging.getLogger(__name__)

_ALLOWED_EXACT_NAMES = {"mmexini.db3", "sync.ffs_db"}
_ALLOWED_SUFFIXES = (".mmb", ".emb", ".ffs_tmp", ".ffs_lock")
_MUTATING_METHODS = {"PUT", "DELETE", "LOCK", "UNLOCK", "MOVE", "COPY", "PROPPATCH"}


def is_webdav_enabled() -> bool:
    return os.getenv("WEBDAV_ENABLE", "false").strip().lower() in ("1", "true", "yes")


def get_webdav_mount_path() -> str:
    raw = (os.getenv("WEBDAV_PATH", "/webdav") or "/webdav").strip()
    if not raw.startswith("/"):
        raw = "/" + raw
    if len(raw) > 1:
        raw = raw.rstrip("/")
    return raw


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        val = int(raw)
        return val if val >= 1 else default
    except ValueError:
        return default


def load_webdav_config() -> Dict[str, Any]:
    """Load and validate WebDAV credentials and rate-limit settings (fail-closed)."""
    user = (os.getenv("WEBDAV_USER") or "").strip()
    password = os.getenv("WEBDAV_PASSWORD") or ""
    if not password:
        pw_file = (os.getenv("WEBDAV_PASSWORD_FILE") or "").strip()
        if pw_file:
            p = Path(pw_file)
            if p.is_file():
                password = p.read_text(encoding="utf-8").strip()

    if not user or not password:
        raise ValueError(
            "WEBDAV_ENABLE=true requires non-empty WEBDAV_USER and WEBDAV_PASSWORD (or WEBDAV_PASSWORD_FILE)."
        )

    return {
        "user": user,
        "password": password,
        "mount_path": get_webdav_mount_path(),
        "max_failed_attempts": _env_int("WEBDAV_MAX_FAILED_ATTEMPTS", 5),
        "lockout_seconds": _env_int("WEBDAV_LOCKOUT_SECONDS", 60),
    }


def is_allowed_webdav_path(rel_path: str) -> bool:
    """Allow only MMEX DB/INI and FreeFileSync atomic/lock files in the root storage folder."""
    decoded = unquote(rel_path or "").strip().lstrip("/")
    if not decoded or "/" in decoded or "\\" in decoded or ".." in decoded:
        return False
    if decoded.startswith("."):
        return False
    lower = decoded.lower()
    if lower in _ALLOWED_EXACT_NAMES:
        return True
    for sfx in _ALLOWED_SUFFIXES:
        if lower.endswith(sfx) and len(lower) > len(sfx):
            return True
    return False


async def _send_plain(send, status: int, body: bytes, extra_headers: Optional[List[Tuple[bytes, bytes]]] = None):
    headers: List[Tuple[bytes, bytes]] = [
        (b"content-type", b"text/plain; charset=utf-8"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class WebDAVGuardASGI:
    """ASGI guard adding per-IP brute-force lockout and strict MMEX+FreeFileSync filename allowlist."""

    def __init__(
        self,
        inner_app,
        mount_path: str,
        root_dir: Optional[Path] = None,
        multi_user: bool = False,
        max_failed_attempts: int = 5,
        lockout_seconds: int = 60,
    ):
        self.inner_app = inner_app
        self.mount_path = mount_path.rstrip("/")
        self.root_dir = root_dir.resolve() if root_dir is not None else None
        self.multi_user = multi_user
        self.max_failed_attempts = max_failed_attempts
        self.lockout_seconds = lockout_seconds
        self._lock = threading.Lock()
        self._failures: Dict[str, int] = defaultdict(int)
        self._locked_until: Dict[str, float] = {}

    @staticmethod
    def _client_ip(scope: Dict[str, Any]) -> str:
        for k, v in scope.get("headers") or []:
            if k.lower() == b"x-forwarded-for":
                first = v.decode("latin-1", errors="ignore").split(",")[0].strip()
                if first:
                    return first
        client = scope.get("client")
        if isinstance(client, (list, tuple)) and client:
            return str(client[0])
        return "unknown"

    @staticmethod
    def _has_auth_header(scope: Dict[str, Any]) -> bool:
        for k, v in scope.get("headers") or []:
            if k.lower() == b"authorization" and v.strip():
                return True
        return False

    @staticmethod
    def _parse_oc_mtime(scope: Dict[str, Any]) -> Optional[float]:
        for k, v in scope.get("headers") or []:
            if k.lower() == b"x-oc-mtime":
                try:
                    ts = float(v.decode("latin-1", errors="ignore").strip())
                    if math.isfinite(ts) and ts > 0:
                        return ts
                except ValueError:
                    return None
        return None

    @staticmethod
    def _extract_auth_username(scope: Dict[str, Any]) -> Optional[str]:
        import base64
        for k, v in scope.get("headers") or []:
            if k.lower() == b"authorization":
                val = v.decode("latin-1", errors="ignore").strip()
                if val.lower().startswith("basic "):
                    try:
                        decoded = base64.b64decode(val[6:].strip()).decode("utf-8", errors="ignore")
                        return decoded.split(":", 1)[0].strip() or None
                    except Exception:
                        return None
                if val.lower().startswith("digest "):
                    m = re.search(r'username="([^"]+)"', val)
                    if m:
                        return m.group(1).strip() or None
        return None

    def _resolve_target_root(self, scope: Dict[str, Any]) -> Optional[Path]:
        if not self.multi_user:
            return self.root_dir
        uname = self._extract_auth_username(scope)
        if not uname:
            return None
        user = get_oidc_user_by_username(uname)
        if not user or not user.enabled or not user.folder_slug:
            return None
        return get_user_storage_dir(user.folder_slug).resolve()

    def _apply_oc_mtime(self, rel_path: str, mtime: Optional[float], target_root: Optional[Path]) -> None:
        if mtime is None or target_root is None:
            return
        name = unquote(rel_path or "").strip().lstrip("/")
        if not name or "/" in name or "\\" in name or ".." in name:
            return
        target = (target_root / name).resolve()
        if target.parent == target_root and target.is_file():
            try:
                os.utime(target, (mtime, mtime))
            except OSError:
                pass

    def _strip_mount(self, path: str) -> str:
        if self.mount_path and path == self.mount_path:
            return "/"
        if self.mount_path and path.startswith(self.mount_path + "/"):
            return path[len(self.mount_path):]
        return path

    def _dest_rel_path(self, scope: Dict[str, Any]) -> Optional[str]:
        for k, v in scope.get("headers") or []:
            if k.lower() == b"destination":
                raw = v.decode("latin-1", errors="ignore").strip()
                return self._strip_mount(urlsplit(raw).path)
        return None

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.inner_app(scope, receive, send)
            return

        ip = self._client_ip(scope)
        now = time.monotonic()
        with self._lock:
            until = self._locked_until.get(ip, 0.0)
            if now < until:
                retry_after = max(1, int(until - now))
                await _send_plain(
                    send,
                    429,
                    b"Too many failed WebDAV authentication attempts.",
                    [(b"retry-after", str(retry_after).encode("ascii"))],
                )
                return

        method = str(scope.get("method") or "GET").upper()
        rel_path = self._strip_mount(str(scope.get("path") or "/"))

        if method == "MKCOL":
            await _send_plain(send, 403, b"Subdirectories are not permitted.")
            return

        if method in _MUTATING_METHODS:
            if not is_allowed_webdav_path(rel_path):
                await _send_plain(send, 403, b"Filename not permitted for MMEX WebDAV sync.")
                return
            if method in ("MOVE", "COPY"):
                dest_rel = self._dest_rel_path(scope)
                if dest_rel is not None and not is_allowed_webdav_path(dest_rel):
                    await _send_plain(send, 403, b"Destination filename not permitted for MMEX WebDAV sync.")
                    return

        has_auth = self._has_auth_header(scope)
        oc_mtime = self._parse_oc_mtime(scope) if method == "PUT" else None
        target_root = self._resolve_target_root(scope) if (method == "PUT" and oc_mtime is not None) else None

        async def guarded_send(message):
            if message.get("type") == "http.response.start":
                status = int(message.get("status") or 0)
                if method == "PUT" and 200 <= status < 300 and oc_mtime is not None:
                    self._apply_oc_mtime(rel_path, oc_mtime, target_root)
                if has_auth:
                    with self._lock:
                        if status == 401:
                            self._failures[ip] += 1
                            if self._failures[ip] >= self.max_failed_attempts:
                                self._locked_until[ip] = time.monotonic() + self.lockout_seconds
                                self._failures[ip] = 0
                        elif 200 <= status < 400:
                            self._failures.pop(ip, None)
                            self._locked_until.pop(ip, None)
            await send(message)

        await self.inner_app(scope, receive, guarded_send)


class FailClosedWebDAVASGI:
    """Returned when WEBDAV_ENABLE=true but credentials are missing/invalid."""

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            await _send_plain(send, 503, b"WebDAV is misconfigured (missing credentials).")


class MultiUserWebDAVDomainController(BaseDomainController):
    """WsgiDAV DomainController authenticating OIDC users via per-user WebDAV App Passwords."""

    def get_domain_realm(self, path_info, environ):
        return "/"

    def require_authentication(self, realm, environ):
        return True

    def supports_http_digest_auth(self):
        return True

    def basic_auth_user(self, realm, user_name, password, environ):
        user = verify_webdav_basic(user_name, password)
        if not user or not user.folder_slug:
            return False
        environ["mmex.user_dir"] = str(get_user_storage_dir(user.folder_slug))
        environ["mmex.username"] = user.username
        environ["wsgidav.auth.roles"] = ["editor"]
        return True

    def digest_auth_user(self, realm, user_name, environ):
        res = get_webdav_digest_ha1(user_name)
        if not res:
            return False
        user, ha1 = res
        if not user.folder_slug:
            return False
        environ["mmex.user_dir"] = str(get_user_storage_dir(user.folder_slug))
        environ["mmex.username"] = user.username
        environ["wsgidav.auth.roles"] = ["editor"]
        return ha1


class PerUserFilesystemProvider(FilesystemProvider):
    """Chroots WebDAV `/` dynamically to the authenticated OIDC user's storage folder."""

    def __init__(self, base_dir: Path):
        base_dir.mkdir(parents=True, exist_ok=True)
        super().__init__(str(base_dir.resolve()))

    def _loc_to_file_path(self, path: str, environ: Optional[Dict[str, Any]] = None) -> str:
        user_dir = environ.get("mmex.user_dir") if environ else None
        if not user_dir:
            raise PermissionError("Unauthenticated WebDAV user directory.")
        root_path = os.path.abspath(user_dir)
        path_parts = [p for p in (path or "").strip("/").split("/") if p]
        file_path = os.path.abspath(os.path.join(root_path, *path_parts))
        if file_path != root_path and not file_path.startswith(root_path + os.sep):
            raise RuntimeError(f"Security exception: tried to access file outside user root: {file_path}")
        return file_path


def build_webdav_app(storage_dir: Optional[Path] = None):
    """Build guarded WsgiDAV ASGI app (single-user env auth, or multi-user per-user chroot when OIDC_ENABLED=true)."""
    mount_path = get_webdav_mount_path()
    max_attempts = _env_int("WEBDAV_MAX_FAILED_ATTEMPTS", 5)
    lockout_secs = _env_int("WEBDAV_LOCKOUT_SECONDS", 60)

    if is_oidc_enabled():
        users_root = (get_data_dir() / "users").resolve()
        dav_config = {
            "provider_mapping": {"/": PerUserFilesystemProvider(users_root)},
            "mount_path": mount_path,
            "http_authenticator": {
                "domain_controller": MultiUserWebDAVDomainController,
                "accept_basic": True,
                "accept_digest": True,
                "default_to_digest": True,
            },
            "dir_browser": {"enable": False},
            "verbose": 0,
            "logging": {"enable": False},
        }
        wsgi_app = WsgiDAVApp(dav_config)
        return WebDAVGuardASGI(
            WSGIMiddleware(wsgi_app),
            mount_path=mount_path,
            multi_user=True,
            max_failed_attempts=max_attempts,
            lockout_seconds=lockout_secs,
        )

    cfg = load_webdav_config()
    root_dir = (storage_dir or get_mmb_storage_dir()).resolve()
    root_dir.mkdir(parents=True, exist_ok=True)

    dav_config = {
        "provider_mapping": {"/": str(root_dir)},
        "mount_path": cfg["mount_path"],
        "http_authenticator": {
            "domain_controller": "wsgidav.dc.simple_dc.SimpleDomainController",
            "accept_basic": True,
            "accept_digest": True,
            "default_to_digest": True,
        },
        "simple_dc": {
            "user_mapping": {
                "*": {
                    cfg["user"]: {
                        "password": cfg["password"],
                    }
                }
            }
        },
        "dir_browser": {"enable": False},
        "verbose": 0,
        "logging": {"enable": False},
    }
    wsgi_app = WsgiDAVApp(dav_config)
    return WebDAVGuardASGI(
        WSGIMiddleware(wsgi_app),
        mount_path=cfg["mount_path"],
        root_dir=root_dir,
        multi_user=False,
        max_failed_attempts=cfg["max_failed_attempts"],
        lockout_seconds=cfg["lockout_seconds"],
    )
