"""Export everything Oikos knows to one JSON file, and restore from it."""

from __future__ import annotations

import json
from typing import Any

from . import __version__, config, featdb as fdb, store

# Order matters on restore: documents before the rows that reference them.
TABLES = ["documents", "obligations", "chunks", "price_snapshots", "alerts", "digests", "events", "kv",
          "deadline_state", "reminders", "budgets", "savings", "watchers", "questions", "notifications", "payments",
          "members", "assignments", "letters", "assets", "maintenance", "maintenance_log", "contacts", "board",
          "goals", "goal_contributions", "income", "shares", "imports", "transactions", "trials", "offers",
          "spend_snapshots"]
FORMAT = "oikos-backup-v1"


def export(include_chunks: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {"format": FORMAT, "version": __version__, "exported_at": store.now(),
                           "settings": config.overlay(), "tables": {}}
    fdb.ensure()
    existing = {r["name"] for r in store.q("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in TABLES:
        if (t == "chunks" and not include_chunks) or t not in existing:
            continue
        out["tables"][t] = [dict(r) for r in fdb.q(f"SELECT * FROM {t}")]
    return out


def restore(data: dict[str, Any], replace: bool = True) -> dict[str, int]:
    """Load a backup. With replace=True, existing rows in each table in the backup are deleted first."""
    if data.get("format") != FORMAT:
        raise ValueError("not an Oikos backup file")
    tables = data.get("tables") or {}
    unknown = set(tables) - set(TABLES)
    if unknown:
        raise ValueError(f"unknown tables in backup: {sorted(unknown)}")
    conn = fdb.ensure()
    existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    counts: dict[str, int] = {}
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.commit()
        conn.execute("BEGIN")
        for t in TABLES:
            if t not in tables or t not in existing:
                continue
            have = {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}
            if replace:
                conn.execute(f"DELETE FROM {t}")
            n = 0
            for row in tables[t]:
                cols = [c for c in row if c in have]
                if not cols:
                    continue
                conn.execute(f"INSERT OR REPLACE INTO {t} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                             [row[c] for c in cols])
                n += 1
            counts[t] = n
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    if data.get("settings"):
        config.save_settings({k: v for k, v in data["settings"].items() if k in config.SETTABLE})
    store.event("restore", "restored backup: " + ", ".join(f"{t} {n}" for t, n in counts.items() if n))
    return counts


def dumps(include_chunks: bool = True) -> str:
    return json.dumps(export(include_chunks), indent=1, default=str)
