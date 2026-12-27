import os
import shutil
import tempfile
from contextlib import contextmanager
from sqlcipher3 import dbapi2 as sqlcipher


def _escape_pragma(value: str) -> str:
    return value.replace("'", "''")


@contextmanager
def open_mmb_readonly(password: str):
    """Copy the encrypted .mmb file to tmpfs/tempdir and open it read-only."""
    mmb_path = os.getenv("MMB_PATH", "/data/database.mmb")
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
