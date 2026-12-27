import os
import shutil
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from sqlcipher3 import dbapi2 as sqlcipher

ALLOWED_DB_EXTENSIONS = {".mmb", ".emb"}

# Stores (env_mmb_path_at_set_time, selected_path) so env overrides in tests reset automatically
_active_override: Optional[Tuple[str, str]] = None


def _env_mmb_path() -> str:
    return os.getenv("MMB_PATH", "/data/database.mmb")


def get_active_mmb_path() -> str:
    env_path = _env_mmb_path()
    if _active_override is not None and _active_override[0] == env_path:
        return _active_override[1]
    return env_path


def set_active_mmb_path(path: str) -> None:
    global _active_override
    _active_override = (_env_mmb_path(), path)


def reset_active_mmb_path() -> None:
    global _active_override
    _active_override = None


def get_mmb_storage_dir() -> Path:
    return Path(get_active_mmb_path()).resolve().parent


def sanitize_db_filename(filename: str) -> str:
    """Validate and return a safe .mmb/.emb basename without directory traversal."""
    cleaned = (filename or "").strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise ValueError("Invalid database filename.")
    base = Path(cleaned).name
    if base != cleaned or base.startswith("."):
        raise ValueError("Invalid database filename.")
    if Path(base).suffix.lower() not in ALLOWED_DB_EXTENSIONS:
        raise ValueError("Only .mmb and .emb database files are supported.")
    return base


def resolve_db_file(filename: str) -> Path:
    """Resolve a sanitized .mmb/.emb filename inside the storage directory."""
    safe_name = sanitize_db_filename(filename)
    storage_dir = get_mmb_storage_dir()
    target = (storage_dir / safe_name).resolve()
    if target.parent != storage_dir:
        raise ValueError("Invalid database path.")
    return target


def list_mmb_files() -> List[Dict[str, Any]]:
    """List .mmb and .emb files in the active storage directory."""
    storage_dir = get_mmb_storage_dir()
    if not storage_dir.is_dir():
        return []
    active_resolved = str(Path(get_active_mmb_path()).resolve())
    items: List[Dict[str, Any]] = []
    for entry in sorted(storage_dir.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_file() or entry.suffix.lower() not in ALLOWED_DB_EXTENSIONS:
            continue
        st = entry.stat()
        items.append(
            {
                "name": entry.name,
                "size_bytes": st.st_size,
                "modified": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                "active": str(entry.resolve()) == active_resolved,
            }
        )
    return items


def _escape_pragma(value: str) -> str:
    return value.replace("'", "''")


@contextmanager
def open_mmb_readonly(password: str):
    """Copy the encrypted .mmb/.emb file to tmpfs/tempdir and open it read-only."""
    mmb_path = get_active_mmb_path()
    if not os.path.exists(mmb_path):
        raise FileNotFoundError(f"Database not found at {mmb_path}")

    shm_dir = "/dev/shm" if os.path.isdir("/dev/shm") else tempfile.gettempdir()
    fd, tmp_path = tempfile.mkstemp(suffix=".mmb", dir=shm_dir)
    os.close(fd)

    conn = None
    try:
        shutil.copy2(mmb_path, tmp_path)
        escaped_pw = _escape_pragma(password)

        # Try SQLCipher 4 defaults first, then fall back to SQLCipher 3
        for compat in (4, 3):
            conn = sqlcipher.connect(tmp_path)
            conn.row_factory = sqlcipher.Row
            cur = conn.cursor()
            cur.execute(f"PRAGMA key = '{escaped_pw}';")
            if compat == 3:
                cur.execute("PRAGMA cipher_compatibility = 3;")
            try:
                cur.execute("SELECT count(*) FROM sqlite_master;")
                cur.fetchone()
                cur.execute("PRAGMA query_only = ON;")
                break
            except sqlcipher.DatabaseError:
                conn.close()
                conn = None

        if conn is None:
            raise ValueError("Invalid database password or unsupported SQLCipher format.")

        yield conn
    finally:
        if conn:
            conn.close()
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
