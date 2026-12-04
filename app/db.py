import sqlite3
import threading
import time
from pathlib import Path

from .config import DATA_DIR

_DB = Path(DATA_DIR) / "bot.db"
_lock = threading.Lock()
# Render has no persistent disk, so a redeploy starts with an empty folder. Pull
# the Drive snapshot back BEFORE the schema is created; otherwise the fresh
# (empty) database would always win and history would look like it vanished.
try:
    from . import backup as _backup
    _backup.restore()
except Exception:
    pass
_conn = sqlite3.connect(_DB, check_same_thread=False)
_conn.row_factory = sqlite3.Row
_conn.execute("PRAGMA journal_mode=WAL")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id     INTEGER PRIMARY KEY,
    username    TEXT,
    first_seen  INTEGER,
    last_seen   INTEGER,
    quality     TEXT DEFAULT '720',
    target      TEXT DEFAULT 'telegram',
    lang        TEXT DEFAULT 'fa'
);
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER,
    anime       TEXT,
    slug        TEXT,
    episode     INTEGER,
    audio       TEXT,
    quality     TEXT,
    target      TEXT,
    status      TEXT DEFAULT 'queued',
    file_path   TEXT,
    size_bytes  INTEGER DEFAULT 0,
    result_link TEXT,
    error       TEXT,
    created_at  INTEGER,
    finished_at INTEGER
);
CREATE TABLE IF NOT EXISTS history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER,
    anime       TEXT,
    episode     INTEGER,
    audio       TEXT,
    quality     TEXT,
    target      TEXT,
    link        TEXT,
    ts          INTEGER
);
CREATE TABLE IF NOT EXISTS cache (
    key         TEXT PRIMARY KEY,
    value       TEXT,
    ts          INTEGER
);
CREATE INDEX IF NOT EXISTS idx_jobs_user ON jobs(user_id, status);
CREATE INDEX IF NOT EXISTS idx_hist_user ON history(user_id, ts);
"""

with _conn:
    _conn.executescript(SCHEMA)
    _cols = {r["name"] for r in _conn.execute("PRAGMA table_info(jobs)").fetchall()}
    for _name, _decl in (
        ("chat_id", "INTEGER"),
        ("message_id", "INTEGER"),
        ("attempts", "INTEGER DEFAULT 0"),
        ("kind", "TEXT DEFAULT 'video'"),
        ("uploaded", "INTEGER DEFAULT 0"),
        ("codec", "TEXT DEFAULT 'x265'"),
    ):
        if _name not in _cols:
            _conn.execute(f"ALTER TABLE jobs ADD COLUMN {_name} {_decl}")
    # Existing rows were created when the interface was Persian-only; give them
    # the Persian default once, then leave each user's own choice alone.
    if not _conn.execute("SELECT 1 FROM cache WHERE key='lang_migrated'").fetchone():
        _conn.execute("UPDATE users SET lang='fa'")
        _conn.execute("INSERT INTO cache(key, value, ts) VALUES('lang_migrated','1',?)",
                      (int(time.time()),))


def _now() -> int:
    return int(time.time())


def touch_user(user_id: int, username: str = None):
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO users(user_id, username, first_seen, last_seen) VALUES(?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET last_seen=excluded.last_seen, "
            "username=COALESCE(excluded.username, users.username)",
            (user_id, username, _now(), _now()),
        )


def get_user(user_id: int):
    with _lock:
        row = _conn.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
    return dict(row) if row else None


def set_pref(user_id: int, key: str, value: str):
    if key not in ("quality", "target", "lang"):
        raise ValueError(key)
    with _lock, _conn:
        _conn.execute(f"UPDATE users SET {key}=? WHERE user_id=?", (value, user_id))


def create_job(user_id, anime, slug, episode, audio, quality, target,
               chat_id=None, message_id=None, kind="video", codec="x265") -> int:
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO jobs(user_id, anime, slug, episode, audio, quality, target,"
            " chat_id, message_id, kind, codec, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, anime, slug, episode, audio, quality, target,
             chat_id, message_id, kind, codec, _now()),
        )
        return int(cur.lastrowid)


def recover_jobs(limit: int = 20) -> list[dict]:
    """Re-queue jobs that were interrupted by a restart or a crash."""
    with _lock, _conn:
        _conn.execute("UPDATE jobs SET status='queued' "
                      "WHERE status IN ('running','downloading','uploading')")
        rows = _conn.execute(
            "SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def bump_attempt(job_id: int) -> int:
    with _lock, _conn:
        row = _conn.execute(
            "SELECT attempts FROM jobs WHERE id=?", (job_id,)).fetchone()
        tries = int((row["attempts"] if row else 0) or 0) + 1
        _conn.execute("UPDATE jobs SET attempts=? WHERE id=?", (tries, job_id))
    return tries


def active_jobs() -> int:
    with _lock:
        row = _conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE status IN ('queued','running','downloading','uploading')"
        ).fetchone()
    return int(row["c"])


def update_job(job_id: int, **kw):
    if not kw:
        return
    cols = ", ".join(f"{k}=?" for k in kw)
    with _lock, _conn:
        _conn.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*kw.values(), job_id))


def get_job(job_id: int):
    with _lock:
        row = _conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    return dict(row) if row else None


def add_history(user_id, anime, episode, audio, quality, target, link):
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO history(user_id, anime, episode, audio, quality, target, link, ts) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (user_id, anime, episode, audio, quality, target, link, _now()),
        )


def user_history(user_id, limit=10):
    with _lock:
        rows = _conn.execute(
            "SELECT * FROM history WHERE user_id=? ORDER BY ts DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def count_today(user_id) -> int:
    start = _now() - 86400
    with _lock:
        row = _conn.execute(
            "SELECT COUNT(*) c FROM history WHERE user_id=? AND ts>?", (user_id, start)
        ).fetchone()
    return int(row["c"])


def cache_get(key: str, ttl: int = 3600):
    with _lock:
        row = _conn.execute("SELECT value, ts FROM cache WHERE key=?", (key,)).fetchone()
    if row and _now() - row["ts"] < ttl:
        return row["value"]
    return None


def cache_set(key: str, value: str):
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO cache(key, value, ts) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, ts=excluded.ts",
            (key, value, _now()),
        )


def stats():
    with _lock:
        users = _conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
        jobs = _conn.execute("SELECT COUNT(*) c FROM jobs").fetchone()["c"]
        done = _conn.execute("SELECT COUNT(*) c FROM jobs WHERE status='done'").fetchone()["c"]
    return {"users": users, "jobs": jobs, "done": done}
