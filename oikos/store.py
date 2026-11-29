"""SQLite state on the Sprite's persistent filesystem."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator

from . import config

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id            TEXT PRIMARY KEY,
    source        TEXT NOT NULL,          -- box | local | upload
    source_id     TEXT NOT NULL,
    name          TEXT NOT NULL,
    link          TEXT,
    sha256        TEXT NOT NULL,
    version       TEXT,
    text          TEXT,
    extraction    TEXT,                   -- JSON (Extraction model)
    extractor     TEXT,                   -- e.g. ollama:llama3.1:8b | heuristic
    confidence    REAL,
    needs_review  INTEGER DEFAULT 0,
    review_reasons TEXT,
    status        TEXT NOT NULL,          -- ingested | error
    error         TEXT,
    indexed       TEXT,                   -- vector backend used, NULL if not indexed
    ingested_at   TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS documents_src ON documents(source, source_id);

CREATE TABLE IF NOT EXISTS obligations (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id    TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    kind      TEXT NOT NULL,              -- due | renewal | notice_deadline | warranty_end | end
    date      TEXT NOT NULL,              -- ISO date
    vendor    TEXT,
    amount    REAL,
    currency  TEXT,
    label     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS obligations_date ON obligations(date);

CREATE TABLE IF NOT EXISTS chunks (
    id        TEXT PRIMARY KEY,
    doc_id    TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    ord       INTEGER NOT NULL,
    text      TEXT NOT NULL,
    embedding TEXT,                       -- JSON list (kept for the local vector fallback)
    embedder  TEXT
);

CREATE TABLE IF NOT EXISTS price_snapshots (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    vendor     TEXT NOT NULL,
    plan       TEXT,
    url        TEXT NOT NULL,
    price      REAL,
    currency   TEXT,
    plans      TEXT,                      -- JSON: all plans seen on the page
    via        TEXT NOT NULL,             -- apify | direct
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alerts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,             -- price_increase | cheaper_plan | price_decrease | watch_error
    vendor     TEXT,
    message    TEXT NOT NULL,
    data       TEXT,
    created_at TEXT NOT NULL,
    dismissed  INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS digests (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    persona    TEXT NOT NULL,
    facts      TEXT NOT NULL,
    text       TEXT NOT NULL,
    parity_ok  INTEGER NOT NULL,
    parity     TEXT,
    writer     TEXT,
    delivered  TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,
    message    TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);

-- Done / snoozed state for a deadline. Keyed by a stable key (doc_id|kind|date or manual:<id>|date)
-- because obligation rows are regenerated on every re-read.
CREATE TABLE IF NOT EXISTS deadline_state (
    key          TEXT PRIMARY KEY,
    status       TEXT NOT NULL,           -- done | snoozed
    snooze_until TEXT,
    note         TEXT,
    updated_at   TEXT NOT NULL
);

-- Reminders the household adds by hand (no document behind them).
CREATE TABLE IF NOT EXISTS reminders (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    title      TEXT NOT NULL,
    date       TEXT NOT NULL,
    vendor     TEXT,
    amount     REAL,
    currency   TEXT,
    repeat     TEXT NOT NULL DEFAULT 'none',   -- none | monthly | yearly
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS budgets (
    category      TEXT PRIMARY KEY,
    monthly_limit REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS savings (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id       TEXT,
    vendor       TEXT NOT NULL,
    item         TEXT,
    monthly      REAL NOT NULL,
    currency     TEXT NOT NULL,
    cancelled_on TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS watchers (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    vendor     TEXT NOT NULL,
    url        TEXT NOT NULL,
    plan       TEXT NOT NULL,
    enabled    INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS questions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    q          TEXT NOT NULL,
    answer     TEXT NOT NULL,
    method     TEXT,
    persona    TEXT,
    sources    TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    key     TEXT PRIMARY KEY,
    channel TEXT,
    sent_at TEXT NOT NULL
);
"""

# Columns added after the first release. Existing databases get them via ALTER TABLE.
MIGRATIONS = {
    "documents": {
        "raw_extraction": "TEXT",     # what the extractor read, before corrections
        "overrides": "TEXT",          # JSON: user corrections, dotted field -> value
        "tags": "TEXT",               # JSON list
        "notes": "TEXT",
        "archived": "INTEGER DEFAULT 0",
        "reviewed": "INTEGER DEFAULT 0",
        "category": "TEXT",
        "duplicate_of": "TEXT",
    },
}


# Ordered one-off data migrations, tracked with PRAGMA user_version. Append only; never reorder.
# Each entry runs once per database, inside a transaction, after all columns exist.
DATA_MIGRATIONS: list[str] = [
    # 1: the Pinecone index cache key changed from "pinecone_index_ok" to "pinecone_index:<index>:<dim>".
    "DELETE FROM kv WHERE key = 'pinecone_index_ok'",
]

_migrate_lock = threading.Lock()
_migrated: set[str] = set()
_generation = 0   # bumped by reset_connection(); other threads then reopen


def _statements(script: str) -> list[str]:
    out, buf = [], ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out


def _reference_columns() -> dict[str, list[tuple]]:
    """Columns each table *should* have, read from SCHEMA in a scratch in-memory database."""
    ref = sqlite3.connect(":memory:")
    try:
        ref.executescript(SCHEMA)
        tables = [r[0] for r in ref.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                            "AND name NOT LIKE 'sqlite_%'")]
        return {t: list(ref.execute(f"PRAGMA table_info({t})")) for t in tables}
    finally:
        ref.close()


def _add_column(conn: sqlite3.Connection, table: str, col: str, decl: str) -> None:
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():   # another process got there first
            raise


def migrate(conn: sqlite3.Connection) -> None:
    """Bring an existing database up to SCHEMA. Idempotent and safe to run on every start.

    1. Every column declared in SCHEMA but missing from an older table is added (this is how
       e.g. documents.version reaches databases created before it existed). SQLite cannot ADD a
       PRIMARY KEY/UNIQUE column, or a NOT NULL one without a default; those are added nullable.
    2. MIGRATIONS: explicit extra columns (kept for columns not declared in SCHEMA).
    3. DATA_MIGRATIONS beyond PRAGMA user_version run in order.
    """
    have_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, cols in _reference_columns().items():
        if table not in have_tables:
            continue
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for _cid, name, ctype, notnull, default, pk in cols:
            if name in have or pk:
                continue
            decl = ctype or ""
            if default is not None:
                decl += f" DEFAULT {default}" + (" NOT NULL" if notnull else "")
            _add_column(conn, table, name, decl)
    for table, cols in MIGRATIONS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, decl in cols.items():
            if col not in have:
                _add_column(conn, table, col, decl)
    conn.commit()
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    for n, sql in enumerate(DATA_MIGRATIONS, start=1):
        if n <= version:
            continue
        with conn:
            for stmt in _statements(sql):
                conn.execute(stmt)
            conn.execute(f"PRAGMA user_version = {n}")


def _apply_schema(conn: sqlite3.Connection) -> None:
    """CREATE ... IF NOT EXISTS for every statement, then migrate, then retry statements that
    failed because they reference a column only the migration adds (e.g. a new index)."""
    deferred = []
    for stmt in _statements(SCHEMA):
        try:
            conn.execute(stmt)
        except sqlite3.OperationalError:
            deferred.append(stmt)
    conn.commit()
    migrate(conn)
    for stmt in deferred:
        conn.execute(stmt)
    conn.commit()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _open(path) -> sqlite3.Connection:
    # One connection per thread (uvicorn workers, APScheduler jobs); WAL lets readers and the
    # single writer proceed concurrently, busy_timeout makes a second writer wait, not fail.
    conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    # WAL is persistent in the file; switching needs an exclusive moment, which can fail with
    # "database is locked" (busy_timeout doesn't cover it) while another thread writes. Only switch
    # when needed, and retry briefly.
    for attempt in range(20):
        try:
            if str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
                conn.execute("PRAGMA journal_mode = WAL")
            break
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or attempt == 19:
                raise
            time.sleep(0.05 * (attempt + 1))
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    key = str(path)
    if key not in _migrated:
        with _migrate_lock:   # one migration per process and database, not one per thread
            if key not in _migrated:
                _apply_schema(conn)
                _migrated.add(key)
    return conn


def db() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    path = config.data_dir() / "oikos.sqlite3"
    if conn is not None and (getattr(_local, "path", None) != str(path) or getattr(_local, "gen", 0) != _generation):
        try:
            conn.close()
        except Exception:
            pass
        conn = None
    if conn is None:
        conn = _open(path)
        _local.conn, _local.path, _local.gen = conn, str(path), _generation
    return conn


def reset_connection() -> None:
    """Close this thread's connection; other threads reopen on their next db() call."""
    global _generation
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        _local.conn = None
    _generation += 1
    _migrated.clear()


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    """A write transaction on this thread's connection: commits on success, rolls back on error."""
    conn = db()
    with conn:
        yield conn


def q(sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
    return db().execute(sql, tuple(params)).fetchall()


def one(sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
    return db().execute(sql, tuple(params)).fetchone()


def run(sql: str, params: Iterable[Any] = ()) -> int:
    conn = db()
    cur = conn.execute(sql, tuple(params))
    conn.commit()
    return cur.lastrowid or 0


def event(kind: str, message: str) -> None:
    run("INSERT INTO events(kind, message, created_at) VALUES (?,?,?)", (kind, message, now()))


def kv_get(key: str, default: Any = None) -> Any:
    row = one("SELECT value FROM kv WHERE key=?", (key,))
    return json.loads(row["value"]) if row else default


def kv_del(key: str) -> None:
    run("DELETE FROM kv WHERE key=?", (key,))


def kv_set(key: str, value: Any) -> None:
    run("INSERT INTO kv(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value)))
