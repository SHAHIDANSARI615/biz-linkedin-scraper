import os
import json
import threading
from urllib.parse import quote, unquote

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
_DB_LOCK = threading.RLock()
_DB_READY = False
_LAST_DB_ERROR = ""
_KV_CACHE = {}
_KV_CACHE_MISS = object()

try:
    import psycopg2
    PSYCOPG2_AVAILABLE = True
except ImportError:
    PSYCOPG2_AVAILABLE = False


def is_db_enabled() -> bool:
    return bool(DATABASE_URL and PSYCOPG2_AVAILABLE)


def get_db_status() -> dict:
    ok = init_db()
    return {
        "configured": is_db_enabled(),
        "connected": ok,
        "error": "" if ok else (_LAST_DB_ERROR or ("DATABASE_URL not set" if not DATABASE_URL else "psycopg2 not installed")),
    }


def _sanitize_pg_url(url: str) -> str:
    """Safely encode special characters (like @, #, $) in PostgreSQL password if present."""
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if "://" in url and "@" in url:
        scheme, rest = url.split("://", 1)
        userinfo, host_part = rest.rsplit("@", 1)
        if ":" in userinfo:
            user, raw_pw = userinfo.split(":", 1)
            # Decode first in case partially encoded, then cleanly percent-encode
            clean_pw = quote(unquote(raw_pw), safe="")
            return f"{scheme}://{user}:{clean_pw}@{host_part}"
    return url


def _get_conn():
    url = _sanitize_pg_url(DATABASE_URL)
    if "sslmode=" not in url:
        return psycopg2.connect(url, connect_timeout=8, sslmode="require")
    return psycopg2.connect(url, connect_timeout=8)


def init_db():
    global _DB_READY, _LAST_DB_ERROR
    if not is_db_enabled():
        return False
    with _DB_LOCK:
        if _DB_READY:
            return True
        try:
            with _get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS app_kv (
                            key TEXT PRIMARY KEY,
                            value_json TEXT NOT NULL,
                            updated_at TIMESTAMPTZ DEFAULT NOW()
                        )
                        """
                    )
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS run_records (
                            run_id TEXT PRIMARY KEY,
                            records_json TEXT NOT NULL,
                            created_at TIMESTAMPTZ DEFAULT NOW()
                        )
                        """
                    )
                conn.commit()
            _DB_READY = True
            _LAST_DB_ERROR = ""
            print("[Storage] Permanent PostgreSQL database connected & ready.")
            return True
        except Exception as e:
            _LAST_DB_ERROR = str(e)
            print(f"[Storage Warning] DB init failed: {e}")
            return False


def db_get_json(key: str, default=None):
    with _DB_LOCK:
        cached = _KV_CACHE.get(key, _KV_CACHE_MISS)
        if cached is not _KV_CACHE_MISS:
            return cached
    if not init_db():
        return default
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT value_json FROM app_kv WHERE key = %s", (key,))
                row = cur.fetchone()
                if row and row[0]:
                    val = json.loads(row[0])
                    with _DB_LOCK:
                        _KV_CACHE[key] = val
                    return val
    except Exception as e:
        print(f"[Storage Warning] db_get_json({key}) error: {e}")
    with _DB_LOCK:
        _KV_CACHE[key] = default
    return default


def db_set_json(key: str, value) -> bool:
    with _DB_LOCK:
        _KV_CACHE[key] = value
    if not init_db():
        return False
    try:
        payload = json.dumps(value, ensure_ascii=False)
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO app_kv (key, value_json, updated_at)
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (key) DO UPDATE
                    SET value_json = EXCLUDED.value_json, updated_at = NOW()
                    """,
                    (key, payload),
                )
            conn.commit()
        return True
    except Exception as e:
        print(f"[Storage Warning] db_set_json({key}) error: {e}")
        return False


def db_save_run_records(run_id: str, records: list) -> bool:
    if not init_db():
        return False
    try:
        payload = json.dumps(records, ensure_ascii=False)
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO run_records (run_id, records_json, created_at)
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (run_id) DO UPDATE
                    SET records_json = EXCLUDED.records_json
                    """,
                    (run_id, payload),
                )
            conn.commit()
        return True
    except Exception as e:
        print(f"[Storage Warning] db_save_run_records({run_id}) error: {e}")
        return False


def db_get_run_records(run_id: str):
    if not init_db():
        return None
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT records_json FROM run_records WHERE run_id = %s", (run_id,))
                row = cur.fetchone()
                if row and row[0]:
                    return json.loads(row[0])
    except Exception as e:
        print(f"[Storage Warning] db_get_run_records({run_id}) error: {e}")
    return None


def db_delete_run_records(run_id: str) -> bool:
    if not init_db():
        return False
    try:
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM run_records WHERE run_id = %s", (run_id,))
            conn.commit()
        return True
    except Exception as e:
        print(f"[Storage Warning] db_delete_run_records({run_id}) error: {e}")
        return False
