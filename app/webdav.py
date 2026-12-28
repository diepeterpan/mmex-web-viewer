import logging
import math
import os
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit

from a2wsgi import WSGIMiddleware
from wsgidav.wsgidav_app import WsgiDAVApp

from app.db import get_mmb_storage_dir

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
        max_failed_attempts: int = 5,
        lockout_seconds: int = 60,
    ):
        self.inner_app = inner_app
        self.mount_path = mount_path.rstrip("/")
        self.root_dir = root_dir.resolve() if root_dir is not None else None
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

    def _apply_oc_mtime(self, rel_path: str, mtime: Optional[float]) -> None:
        if mtime is None or self.root_dir is None:
            return
        name = unquote(rel_path or "").strip().lstrip("/")
        if not name or "/" in name or "\\" in name or ".." in name:
            return
        target = (self.root_dir / name).resolve()
        if target.parent == self.root_dir and target.is_file():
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

        async def guarded_send(message):
            if message.get("type") == "http.response.start":
                status = int(message.get("status") or 0)
                if method == "PUT" and 200 <= status < 300 and oc_mtime is not None:
                    self._apply_oc_mtime(rel_path, oc_mtime)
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


def build_webdav_app(storage_dir: Optional[Path] = None):
    """Build guarded WsgiDAV ASGI app serving MMEX storage_dir."""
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
        max_failed_attempts=cfg["max_failed_attempts"],
        lockout_seconds=cfg["lockout_seconds"],
    )
