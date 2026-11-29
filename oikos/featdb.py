"""Tables used by the household features (planner, budgets, savings, payments...).

The DDL is idempotent and applied lazily on first use per connection, so these features work whatever
migration scheme store.py uses.
"""

from __future__ import annotations

import sqlite3

from . import store

DDL = """
CREATE TABLE IF NOT EXISTS deadline_state (
    key TEXT PRIMARY KEY, status TEXT NOT NULL, snooze_until TEXT, note TEXT, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, date TEXT NOT NULL, vendor TEXT, amount REAL,
    currency TEXT, repeat TEXT NOT NULL DEFAULT 'none', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS budgets (category TEXT PRIMARY KEY, monthly_limit REAL NOT NULL);
CREATE TABLE IF NOT EXISTS savings (
    id INTEGER PRIMARY KEY AUTOINCREMENT, doc_id TEXT, vendor TEXT NOT NULL, item TEXT, monthly REAL NOT NULL,
    currency TEXT NOT NULL, cancelled_on TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS watchers (
    id INTEGER PRIMARY KEY AUTOINCREMENT, vendor TEXT NOT NULL, url TEXT NOT NULL, plan TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, q TEXT NOT NULL, answer TEXT NOT NULL, method TEXT, persona TEXT,
    sources TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS notifications (key TEXT PRIMARY KEY, channel TEXT, sent_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT, doc_id TEXT, deadline_key TEXT, vendor TEXT NOT NULL, amount REAL NOT NULL,
    currency TEXT NOT NULL, paid_on TEXT NOT NULL, method TEXT, note TEXT, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS payments_vendor ON payments(vendor);
CREATE TABLE IF NOT EXISTS members (name TEXT PRIMARY KEY, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS assignments (target TEXT PRIMARY KEY, member TEXT NOT NULL REFERENCES members(name)
    ON DELETE CASCADE, updated_at TEXT NOT NULL);
-- round 2: household register, bank import, reports
CREATE TABLE IF NOT EXISTS assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, category TEXT, vendor TEXT, purchased_on TEXT,
    price REAL, currency TEXT, serial_last4 TEXT, location TEXT, warranty_doc_id TEXT, return_by TEXT, notes TEXT,
    deleted_at TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS maintenance (
    id INTEGER PRIMARY KEY AUTOINCREMENT, asset_id INTEGER, task TEXT NOT NULL, interval_months INTEGER NOT NULL,
    last_done TEXT, notes TEXT, deleted_at TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS maintenance_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, maintenance_id INTEGER NOT NULL, done_on TEXT NOT NULL, cost REAL,
    currency TEXT, note TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS contacts (
    vendor TEXT PRIMARY KEY, phone TEXT, email TEXT, website TEXT, portal TEXT, customer_last4 TEXT, notes TEXT,
    updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS board (
    id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, pinned INTEGER NOT NULL DEFAULT 0, author TEXT,
    deleted_at TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS goals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, target REAL NOT NULL, currency TEXT NOT NULL,
    target_date TEXT, deleted_at TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS goal_contributions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, goal_id INTEGER NOT NULL, amount REAL NOT NULL, on_date TEXT NOT NULL,
    member TEXT, note TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS income (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, amount REAL NOT NULL, currency TEXT NOT NULL,
    period TEXT NOT NULL, member TEXT, next_date TEXT, deleted_at TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS shares (target TEXT PRIMARY KEY, split TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, posted_on TEXT NOT NULL, description TEXT NOT NULL, amount REAL NOT NULL,
    currency TEXT NOT NULL, account TEXT, import_id INTEGER, hash TEXT UNIQUE, payment_id INTEGER, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS transactions_date ON transactions(posted_on);
CREATE TABLE IF NOT EXISTS imports (
    id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT, rows INTEGER, added INTEGER, matched INTEGER, info TEXT,
    created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS trials (
    id INTEGER PRIMARY KEY AUTOINCREMENT, vendor TEXT NOT NULL, item TEXT, ends_on TEXT NOT NULL, price_after REAL,
    currency TEXT, status TEXT NOT NULL DEFAULT 'open', deleted_at TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS offers (
    id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT NOT NULL, vendor TEXT NOT NULL, plan TEXT, monthly REAL NOT NULL,
    currency TEXT NOT NULL, url TEXT, note TEXT, deleted_at TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS spend_snapshots (month TEXT PRIMARY KEY, total REAL NOT NULL, currency TEXT NOT NULL,
    by_category TEXT NOT NULL, created_at TEXT NOT NULL);
"""

DOC_COLUMNS = {"raw_extraction": "TEXT", "overrides": "TEXT", "tags": "TEXT", "notes": "TEXT",
               "archived": "INTEGER DEFAULT 0", "reviewed": "INTEGER DEFAULT 0", "category": "TEXT",
               "duplicate_of": "TEXT"}

def ensure() -> sqlite3.Connection:
    conn = store.db()
    have_doc = {r[1] for r in conn.execute("PRAGMA table_info(documents)")}
    ready = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='spend_snapshots'").fetchone()
    if not ready or not set(DOC_COLUMNS) <= have_doc:
        conn.executescript(DDL)
        have = {r[1] for r in conn.execute("PRAGMA table_info(documents)")}
        for col, decl in DOC_COLUMNS.items():
            if col not in have:
                conn.execute(f"ALTER TABLE documents ADD COLUMN {col} {decl}")
        conn.commit()
    return conn


def q(sql, params=()):
    ensure()
    return store.q(sql, params)


def one(sql, params=()):
    ensure()
    return store.one(sql, params)


def run(sql, params=()):
    ensure()
    return store.run(sql, params)
