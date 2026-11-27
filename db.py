import sqlite3
from pathlib import Path

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS shots (
  sha256 TEXT PRIMARY KEY, phash TEXT, path TEXT, kind TEXT, confidence REAL,
  data TEXT, status TEXT, ocr_text TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS items (            -- things the agent is tracking for you
  id INTEGER PRIMARY KEY AUTOINCREMENT, sha256 TEXT UNIQUE, kind TEXT, title TEXT,
  date TEXT, expires TEXT, amount REAL, currency TEXT, location TEXT,
  status TEXT, created_at TEXT);              -- active | overdue | paid | archived
CREATE TABLE IF NOT EXISTS pending (          -- waiting for your approval
  id INTEGER PRIMARY KEY AUTOINCREMENT, sha256 TEXT, path TEXT, data TEXT,
  tg_message_id INTEGER, state TEXT, created_at TEXT);  -- waiting | needs_date | approved | rejected
CREATE TABLE IF NOT EXISTS emb (sha256 TEXT PRIMARY KEY, vec BLOB, dim INTEGER, model TEXT);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""


def open_db(path) -> sqlite3.Connection:
    """Each thread opens its OWN connection (SQLite handles the locking)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA_SQL)
    return conn


def kv_get(conn, key, default=None):
    r = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def kv_set(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, str(value)))
    conn.commit()
