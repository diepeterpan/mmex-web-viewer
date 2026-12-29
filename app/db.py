import os
import shutil
import sqlite3
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from sqlcipher3 import dbapi2 as sqlcipher

ALLOWED_DB_EXTENSIONS = {".mmb", ".emb"}
INI_FILENAME = "mmexini.db3"
SQLITE_HEADER = b"SQLite format 3\x00"


def is_mmb_encrypted(mmb_path: Optional[str | Path]) -> bool:
    """Return False when the file starts with the unencrypted SQLite3 header, else True."""
    if not mmb_path:
        return True
    p = Path(mmb_path)
    if not p.is_file():
        return True
    try:
        with p.open("rb") as fh:
            return fh.read(len(SQLITE_HEADER)) != SQLITE_HEADER
    except OSError:
        return True

# Stores (env_mmb_path_at_set_time, selected_path) so env overrides in tests reset automatically
_active_override: Optional[Tuple[str, str]] = None
_request_storage_dir: ContextVar[Optional[Path]] = ContextVar("mmex_request_storage_dir", default=None)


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


@contextmanager
def scoped_storage_dir(storage_dir: Optional[Path]):
    """Bind request-local storage_dir for multi-user isolation without touching global state."""
    token = _request_storage_dir.set(storage_dir.resolve() if storage_dir is not None else None)
    try:
        yield
    finally:
        _request_storage_dir.reset(token)


def get_mmb_storage_dir() -> Path:
    scoped = _request_storage_dir.get()
    if scoped is not None:
        return scoped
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


def resolve_db_file(filename: str, storage_dir: Optional[Path] = None) -> Path:
    """Resolve a sanitized .mmb/.emb filename inside the storage directory."""
    safe_name = sanitize_db_filename(filename)
    base_dir = (storage_dir or get_mmb_storage_dir()).resolve()
    target = (base_dir / safe_name).resolve()
    if target.parent != base_dir:
        raise ValueError("Invalid database path.")
    return target


def list_mmb_files(
    storage_dir: Optional[Path] = None,
    active_mmb_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List .mmb and .emb files in the active storage directory."""
    base_dir = (storage_dir or get_mmb_storage_dir()).resolve()
    if not base_dir.is_dir():
        return []
    active_str = active_mmb_path if active_mmb_path is not None else get_active_mmb_path()
    active_resolved = str(Path(active_str).resolve()) if active_str else ""
    items: List[Dict[str, Any]] = []
    for entry in sorted(base_dir.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_file() or entry.suffix.lower() not in ALLOWED_DB_EXTENSIONS:
            continue
        st = entry.stat()
        items.append(
            {
                "name": entry.name,
                "size_bytes": st.st_size,
                "modified": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                "active": bool(active_resolved and str(entry.resolve()) == active_resolved),
                "encrypted": is_mmb_encrypted(entry),
            }
        )
    return items


def _escape_pragma(value: str) -> str:
    return value.replace("'", "''")


@contextmanager
def open_mmb_readonly(password: str, mmb_path: Optional[str] = None):
    """Copy the encrypted .mmb/.emb file to tmpfs/tempdir and open it read-only."""
    resolved_mmb = mmb_path if mmb_path is not None else get_active_mmb_path()
    if not resolved_mmb or not os.path.exists(resolved_mmb):
        raise FileNotFoundError(f"Database not found at {resolved_mmb}")

    shm_dir = "/dev/shm" if os.path.isdir("/dev/shm") else tempfile.gettempdir()
    fd, tmp_path = tempfile.mkstemp(suffix=".mmb", dir=shm_dir)
    os.close(fd)

    conn = None
    try:
        shutil.copy2(resolved_mmb, tmp_path)

        if not is_mmb_encrypted(resolved_mmb):
            if password:
                raise ValueError("Database is not encrypted; leave password empty.")
            conn = sqlite3.connect(tmp_path)
            conn.row_factory = sqlite3.Row
            conn.execute("SELECT count(*) FROM sqlite_master;").fetchone()
            conn.execute("PRAGMA query_only = ON;")
        else:
            if not password:
                raise ValueError("Database password is required.")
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


def get_mmex_ini_path(storage_dir: Optional[Path] = None) -> Optional[Path]:
    """Return path to optional mmexini.db3 (per-user folder in multi-user mode, or MMEX_INI_PATH / active folder)."""
    scoped = storage_dir or _request_storage_dir.get()
    if scoped is not None:
        local_ini = scoped.resolve() / INI_FILENAME
        return local_ini.resolve() if local_ini.is_file() else None
    env_ini = os.getenv("MMEX_INI_PATH", "").strip()
    if env_ini:
        p = Path(env_ini)
        if p.is_file():
            return p.resolve()
    local_ini = get_mmb_storage_dir() / INI_FILENAME
    if local_ini.is_file():
        return local_ini.resolve()
    return None


def get_mmex_ini_info(storage_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Return metadata about the optional desktop mmexini.db3 settings database."""
    ini_path = get_mmex_ini_path(storage_dir=storage_dir)
    if not ini_path:
        return {
            "exists": False,
            "filename": INI_FILENAME,
            "size_bytes": 0,
            "modified": "",
            "source": "none",
            "deletable": False,
        }
    st = ini_path.stat()
    storage_dir = get_mmb_storage_dir()
    in_storage = ini_path.resolve().parent == storage_dir
    env_ini = os.getenv("MMEX_INI_PATH", "").strip()
    source = "env" if (env_ini and Path(env_ini).resolve() == ini_path.resolve()) else "folder"
    return {
        "exists": True,
        "filename": ini_path.name,
        "size_bytes": st.st_size,
        "modified": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "source": source,
        "deletable": in_storage,
    }


def validate_mmex_ini_file(path: Path) -> None:
    """Verify that an uploaded file is a readable SQLite database containing SETTING_V1."""
    conn = None
    try:
        conn = sqlite3.connect(str(path))
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='SETTING_V1'")
        if cur.fetchone() is None:
            raise ValueError("Invalid mmexini.db3: missing SETTING_V1 table.")
    except sqlite3.DatabaseError as exc:
        raise ValueError(f"Invalid SQLite settings database: {exc}") from exc
    finally:
        if conn:
            conn.close()


@contextmanager
def open_mmex_ini_readonly():
    """Copy optional mmexini.db3 to tmpfs/tempdir and open read-only, or yield None if missing/corrupt."""
    ini_path = get_mmex_ini_path()
    if not ini_path or not ini_path.is_file():
        yield None
        return

    shm_dir = "/dev/shm" if os.path.isdir("/dev/shm") else tempfile.gettempdir()
    fd, tmp_path = tempfile.mkstemp(suffix=".db3", dir=shm_dir)
    os.close(fd)

    conn = None
    try:
        shutil.copy2(str(ini_path), tmp_path)
        conn = sqlite3.connect(tmp_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON;")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1;").fetchone()
    except (sqlite3.DatabaseError, OSError):
        if conn:
            conn.close()
            conn = None
        yield None
    else:
        try:
            yield conn
        finally:
            if conn:
                conn.close()
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
