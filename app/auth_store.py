import hashlib
import logging
import os
import re
import secrets
import shutil
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

from app.db import get_active_mmb_path

logger = logging.getLogger(__name__)

_hasher = PasswordHasher()
AUTH_COOKIE_NAME = "mmex_auth_session"
OIDC_PASSWORD_SENTINEL = "!oidc-only"
_LAST_APPLIED_RESET: Optional[tuple[str, str]] = None


@dataclass(frozen=True)
class AuthUser:
    id: int
    username: str
    role: str
    auth_type: str
    folder_slug: Optional[str]
    enabled: bool
    has_webdav_password: bool
    created_at: str


def get_data_dir() -> Path:
    """Base data directory for multi-user auth DB and per-user folders."""
    raw = (os.getenv("DATA_DIR") or "").strip()
    if raw:
        return Path(raw).resolve()
    return Path(get_active_mmb_path()).resolve().parent


def get_auth_db_path() -> Path:
    return get_data_dir() / ".mmex-auth" / "users.db"


def get_user_storage_dir(folder_slug: str) -> Path:
    """Resolve and ensure a user's isolated storage folder under <DATA_DIR>/users/<slug>/."""
    users_root = (get_data_dir() / "users").resolve()
    target = (users_root / folder_slug).resolve()
    if target.parent != users_root:
        raise ValueError("Invalid user folder path.")
    target.mkdir(parents=True, exist_ok=True)
    return target


def _slugify_username(username: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", username.strip().lower()).strip("_-")
    return cleaned[:48] or "user"


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    if not password_hash or password_hash == OIDC_PASSWORD_SENTINEL:
        return False
    try:
        return _hasher.verify(password_hash, password)
    except VerifyMismatchError:
        return False


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _digest_ha1(username: str, password: str, realm: str = "/") -> str:
    return hashlib.md5(f"{username}:{realm}:{password}".encode("utf-8")).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def _connect():
    db_path = get_auth_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    try:
        yield conn
    finally:
        conn.close()


def init_auth_db() -> None:
    """Initialize users.db schema and apply env bootstrap or ADMIN_RESET_PASSWORD recovery."""
    with _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                role TEXT NOT NULL CHECK (role IN ('admin', 'user')),
                auth_type TEXT NOT NULL CHECK (auth_type IN ('local', 'oidc')),
                folder_slug TEXT UNIQUE,
                password_hash TEXT NOT NULL,
                webdav_pw_hash TEXT,
                webdav_ha1 TEXT,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS auth_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at TEXT NOT NULL
            );
            """
        )
        conn.commit()

    _ensure_env_admin()
    _apply_admin_reset_password()


def _ensure_env_admin() -> None:
    username = (os.getenv("ADMIN_USERNAME") or "").strip()
    password = os.getenv("ADMIN_PASSWORD") or ""
    if not username or not password:
        return
    if has_admin():
        return
    if len(password) < 8:
        logger.error("ADMIN_PASSWORD must be at least 8 characters; skipping env admin bootstrap.")
        return
    create_admin(username, password)


def _apply_admin_reset_password() -> None:
    global _LAST_APPLIED_RESET
    reset_pw = os.getenv("ADMIN_RESET_PASSWORD") or ""
    if not reset_pw:
        _LAST_APPLIED_RESET = None
        return
    sig = (str(get_auth_db_path()), reset_pw)
    if _LAST_APPLIED_RESET == sig:
        return
    if len(reset_pw) < 8:
        logger.error("ADMIN_RESET_PASSWORD must be at least 8 characters; ignoring recovery reset.")
        return
    _LAST_APPLIED_RESET = sig
    pw_hash = hash_password(reset_pw)
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, username FROM users WHERE role = 'admin' ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if row:
            admin_id = int(row["id"])
            conn.execute("UPDATE users SET password_hash = ?, enabled = 1 WHERE id = ?", (pw_hash, admin_id))
            conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (admin_id,))
            conn.commit()
            logger.warning(
                "ADMIN_RESET_PASSWORD applied for admin '%s'. Remove ADMIN_RESET_PASSWORD from your environment after signing in.",
                row["username"],
            )
        else:
            username = (os.getenv("ADMIN_USERNAME") or "admin").strip() or "admin"
            conn.execute(
                """
                INSERT INTO users (username, role, auth_type, folder_slug, password_hash, enabled, created_at)
                VALUES (?, 'admin', 'local', NULL, ?, 1, ?)
                """,
                (username, pw_hash, _utc_now_iso()),
            )
            conn.commit()
            logger.warning(
                "ADMIN_RESET_PASSWORD created admin '%s'. Remove ADMIN_RESET_PASSWORD from your environment after signing in.",
                username,
            )


def _row_to_user(row: sqlite3.Row) -> AuthUser:
    return AuthUser(
        id=int(row["id"]),
        username=str(row["username"]),
        role=str(row["role"]),
        auth_type=str(row["auth_type"]),
        folder_slug=str(row["folder_slug"]) if row["folder_slug"] else None,
        enabled=bool(row["enabled"]),
        has_webdav_password=bool(row["webdav_pw_hash"]),
        created_at=str(row["created_at"]),
    )


def has_admin() -> bool:
    with _connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin'").fetchone()
        return bool(row and row["cnt"] > 0)


def create_admin(username: str, password: str) -> AuthUser:
    clean = username.strip()
    if len(clean) < 2 or len(clean) > 64:
        raise ValueError("Admin username must be between 2 and 64 characters.")
    if len(password) < 8:
        raise ValueError("Admin password must be at least 8 characters.")
    with _connect() as conn:
        if conn.execute("SELECT 1 FROM users WHERE role = 'admin'").fetchone():
            raise ValueError("Admin account is already initialized.")
        if conn.execute("SELECT 1 FROM users WHERE username = ?", (clean,)).fetchone():
            raise ValueError(f"User '{clean}' already exists.")
        cur = conn.execute(
            """
            INSERT INTO users (username, role, auth_type, folder_slug, password_hash, enabled, created_at)
            VALUES (?, 'admin', 'local', NULL, ?, 1, ?)
            """,
            (clean, hash_password(password), _utc_now_iso()),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _row_to_user(row)


def authenticate_admin(username: str, password: str) -> Optional[AuthUser]:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ? AND role = 'admin' AND auth_type = 'local'",
            (username.strip(),),
        ).fetchone()
        if not row or not bool(row["enabled"]):
            return None
        if not verify_password(password, str(row["password_hash"])):
            return None
        return _row_to_user(row)


def update_admin_password(user_id: int, current_password: str, new_password: str) -> None:
    if len(new_password) < 8:
        raise ValueError("New password must be at least 8 characters.")
    with _connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ? AND role = 'admin'", (user_id,)).fetchone()
        if not row:
            raise LookupError("Admin user not found.")
        if not verify_password(current_password, str(row["password_hash"])):
            raise ValueError("Current password is incorrect.")
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(new_password), user_id))
        conn.commit()


def create_oidc_user(username: str) -> AuthUser:
    clean = username.strip()
    if len(clean) < 2 or len(clean) > 128:
        raise ValueError("OIDC username must be between 2 and 128 characters.")
    base_slug = _slugify_username(clean)
    with _connect() as conn:
        if conn.execute("SELECT 1 FROM users WHERE username = ?", (clean,)).fetchone():
            raise ValueError(f"User '{clean}' already exists.")
        slug = base_slug
        suffix = 2
        while conn.execute("SELECT 1 FROM users WHERE folder_slug = ?", (slug,)).fetchone():
            slug = f"{base_slug}_{suffix}"
            suffix += 1
        cur = conn.execute(
            """
            INSERT INTO users (username, role, auth_type, folder_slug, password_hash, enabled, created_at)
            VALUES (?, 'user', 'oidc', ?, ?, 1, ?)
            """,
            (clean, slug, OIDC_PASSWORD_SENTINEL, _utc_now_iso()),
        )
        conn.commit()
        get_user_storage_dir(slug)
        row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _row_to_user(row)


def get_oidc_user_by_username(username: str) -> Optional[AuthUser]:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ? AND role = 'user' AND auth_type = 'oidc'",
            (username.strip(),),
        ).fetchone()
        return _row_to_user(row) if row else None


def list_oidc_users() -> List[AuthUser]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM users WHERE role = 'user' AND auth_type = 'oidc' ORDER BY id ASC"
        ).fetchall()
        return [_row_to_user(r) for r in rows]


def set_oidc_user_enabled(user_id: int, enabled: bool) -> AuthUser:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE id = ? AND role = 'user' AND auth_type = 'oidc'",
            (user_id,),
        ).fetchone()
        if not row:
            raise LookupError("OIDC user not found.")
        conn.execute("UPDATE users SET enabled = ? WHERE id = ?", (1 if enabled else 0, user_id))
        if not enabled:
            conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))
        conn.commit()
        updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return _row_to_user(updated)


def delete_oidc_user(user_id: int, delete_files: bool = False) -> str:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE id = ? AND role = 'user' AND auth_type = 'oidc'",
            (user_id,),
        ).fetchone()
        if not row:
            raise LookupError("OIDC user not found.")
        username = str(row["username"])
        slug = str(row["folder_slug"] or "")
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()

    if delete_files and slug:
        users_root = (get_data_dir() / "users").resolve()
        target = (users_root / slug).resolve()
        if target.parent == users_root and target.is_dir():
            shutil.rmtree(target)
    return username


def generate_webdav_app_password(user_id: int) -> Dict[str, str]:
    """Generate and store a new WebDAV App Password (Argon2id + Digest HA1) for an OIDC user."""
    raw_pw = secrets.token_urlsafe(20)
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE id = ? AND role = 'user' AND auth_type = 'oidc'",
            (user_id,),
        ).fetchone()
        if not row:
            raise LookupError("OIDC user not found.")
        username = str(row["username"])
        conn.execute(
            "UPDATE users SET webdav_pw_hash = ?, webdav_ha1 = ? WHERE id = ?",
            (hash_password(raw_pw), _digest_ha1(username, raw_pw, "/"), user_id),
        )
        conn.commit()
    return {"username": username, "password": raw_pw}


def revoke_webdav_app_password(user_id: int) -> None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT id FROM users WHERE id = ? AND role = 'user' AND auth_type = 'oidc'",
            (user_id,),
        ).fetchone()
        if not row:
            raise LookupError("OIDC user not found.")
        conn.execute(
            "UPDATE users SET webdav_pw_hash = NULL, webdav_ha1 = NULL WHERE id = ?",
            (user_id,),
        )
        conn.commit()


def verify_webdav_basic(username: str, password: str) -> Optional[AuthUser]:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ? AND role = 'user' AND auth_type = 'oidc' AND enabled = 1",
            (username.strip(),),
        ).fetchone()
        if not row or not row["webdav_pw_hash"]:
            return None
        if not verify_password(password, str(row["webdav_pw_hash"])):
            return None
        return _row_to_user(row)


def get_webdav_digest_ha1(username: str) -> Optional[tuple[AuthUser, str]]:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ? AND role = 'user' AND auth_type = 'oidc' AND enabled = 1",
            (username.strip(),),
        ).fetchone()
        if not row or not row["webdav_ha1"]:
            return None
        return _row_to_user(row), str(row["webdav_ha1"])


def create_auth_session(user_id: int, ttl_hours: int = 12) -> str:
    raw_token = secrets.token_urlsafe(32)
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=ttl_hours)).isoformat()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO auth_sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
            (_hash_token(raw_token), user_id, expires_at),
        )
        conn.commit()
    return raw_token


def get_auth_session_user(raw_token: Optional[str]) -> Optional[AuthUser]:
    if not raw_token:
        return None
    now_iso = _utc_now_iso()
    th = _hash_token(raw_token)
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT u.*, s.expires_at
            FROM auth_sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = ?
            """,
            (th,),
        ).fetchone()
        if not row:
            return None
        if str(row["expires_at"]) <= now_iso or not bool(row["enabled"]):
            conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (th,))
            conn.commit()
            return None
        return _row_to_user(row)


def delete_auth_session(raw_token: Optional[str]) -> None:
    if not raw_token:
        return
    with _connect() as conn:
        conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (_hash_token(raw_token),))
        conn.commit()
