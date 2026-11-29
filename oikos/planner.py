"""The household planner on top of the deadline table (obligations.table).

Adds what a person does with a deadline: mark it done, snooze it, assign it to someone in the house,
log a payment against it, and add reminders that no document mentions. Archived and duplicate
documents drop out. Exports to CSV and a month grid for the calendar page.

Keys are stable across re-reads: "<doc_id>|<kind>|<YYYY-MM-DD>", or "manual-<id>|reminder|<date>".
"""

from __future__ import annotations

import calendar
import csv
import io
import inspect
from datetime import date, timedelta
from typing import Any

from . import config, featdb as fdb, obligations, store
from . import locale as loc
from .fmt import money

REMINDER_LABEL = "Reminder"


def add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    year, month = d.year + y, m + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def make_key(doc_id: str, kind: str, d: date) -> str:
    return f"{doc_id}|{kind}|{d.isoformat()}"


def key_of(d: Any) -> str:
    return getattr(d, "key", None) or make_key(d.doc_id, d.kind, d.date)


# ------------------------------------------------------------------ done / snoozed

def states() -> dict[str, dict[str, Any]]:
    """Done/snoozed marks, merged with the home page's quick "done" list (kv `deadlines_done`)."""
    out: dict[str, dict[str, Any]] = {}
    quick = store.kv_get("deadlines_done", {})
    if isinstance(quick, dict):
        for k, when in quick.items():
            out[k] = {"key": k, "status": "done", "snooze_until": None, "note": None, "updated_at": when}
    for r in fdb.q("SELECT * FROM deadline_state"):
        out[r["key"]] = dict(r)
    return out


def set_state(key: str, status: str | None, snooze_until: date | None = None, note: str | None = None) -> None:
    """status: done | snoozed | None (back on the list)."""
    if status is None:
        fdb.run("DELETE FROM deadline_state WHERE key=?", (key,))
        quick = store.kv_get("deadlines_done", {})
        if isinstance(quick, dict) and key in quick:
            quick.pop(key)
            store.kv_set("deadlines_done", quick)
        store.event("deadline", f"{key}: back on the list")
        return
    if status not in ("done", "snoozed"):
        raise ValueError("status must be done or snoozed")
    if status == "snoozed":
        if snooze_until is None:
            raise ValueError("snoozing needs a date")
        if snooze_until <= date.today():
            raise ValueError("snooze until a date after today")
    fdb.run("""INSERT INTO deadline_state(key, status, snooze_until, note, updated_at) VALUES (?,?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET status=excluded.status, snooze_until=excluded.snooze_until,
                 note=excluded.note, updated_at=excluded.updated_at""",
            (key, status, snooze_until.isoformat() if snooze_until else None, note, store.now()))
    store.event("deadline", f"{key}: {status}" + (f" until {snooze_until.isoformat()}" if snooze_until else ""))


# ------------------------------------------------------------------ manual reminders

def add_reminder(title: str, when: date, vendor: str = "", amount: float | None = None, currency: str | None = None,
                 repeat: str = "none") -> int:
    if not title.strip():
        raise ValueError("a reminder needs a title")
    if repeat not in ("none", "monthly", "yearly"):
        raise ValueError("repeat must be none, monthly or yearly")
    if amount is not None and amount < 0:
        raise ValueError("amount can't be negative")
    rid = fdb.run("INSERT INTO reminders(title, date, vendor, amount, currency, repeat, created_at) VALUES (?,?,?,?,?,?,?)",
                  (title.strip()[:200], when.isoformat(), vendor.strip()[:80] or None, amount,
                   (currency or loc.home_currency()).upper()[:3], repeat, store.now()))
    store.event("reminder", f"added reminder '{title.strip()}' on {when.isoformat()} ({repeat})")
    return rid


def delete_reminder(rid: int) -> None:
    fdb.run("DELETE FROM reminders WHERE id=?", (rid,))
    fdb.run("DELETE FROM deadline_state WHERE key LIKE ?", (f"manual-{rid}|%",))


def reminders() -> list[dict[str, Any]]:
    return [dict(r) for r in fdb.q("SELECT * FROM reminders ORDER BY date, id")]


def occurrences(start: date, repeat: str, lo: date, hi: date, limit: int = 36) -> list[date]:
    if repeat == "none":
        return [start] if lo <= start <= hi else []
    step = 1 if repeat == "monthly" else 12
    out, i = [], 0
    while len(out) < limit and i < 1200:
        d = add_months(start, step * i)
        i += 1
        if d > hi:
            break
        if d >= lo:
            out.append(d)
    return out


# ------------------------------------------------------------------ members & assignments

def members() -> list[str]:
    return [r["name"] for r in fdb.q("SELECT name FROM members ORDER BY name")]


def add_member(name: str) -> str:
    n = " ".join(name.split())[:40]
    if not n:
        raise ValueError("a household member needs a name")
    fdb.run("INSERT OR IGNORE INTO members(name, created_at) VALUES (?,?)", (n, store.now()))
    return n


def remove_member(name: str) -> None:
    fdb.ensure()
    store.db().execute("PRAGMA foreign_keys = ON")
    fdb.run("DELETE FROM assignments WHERE member=?", (name,))
    fdb.run("DELETE FROM members WHERE name=?", (name,))


def assign(target: str, member: str | None) -> None:
    """target: 'doc:<doc_id>' (all of a document's deadlines) or a deadline key."""
    if not member:
        fdb.run("DELETE FROM assignments WHERE target=?", (target,))
        return
    if member not in members():
        raise ValueError(f"'{member}' is not a household member yet")
    fdb.run("INSERT INTO assignments(target, member, updated_at) VALUES (?,?,?) ON CONFLICT(target) DO UPDATE SET "
            "member=excluded.member, updated_at=excluded.updated_at", (target, member, store.now()))


def assignments() -> dict[str, str]:
    return {r["target"]: r["member"] for r in fdb.q("SELECT * FROM assignments")}


# ------------------------------------------------------------------ payments

def record_payment(vendor: str, amount: float, paid_on: date, currency: str | None = None, doc_id: str | None = None,
                   deadline_key: str | None = None, method: str = "", note: str = "", mark_done: bool = True) -> int:
    if amount is None or amount <= 0:
        raise ValueError("a payment needs a positive amount")
    if not vendor.strip():
        raise ValueError("who was paid?")
    pid = fdb.run("""INSERT INTO payments(doc_id, deadline_key, vendor, amount, currency, paid_on, method, note, created_at)
                     VALUES (?,?,?,?,?,?,?,?,?)""",
                  (doc_id, deadline_key, vendor.strip()[:80], round(float(amount), 2),
                   (currency or loc.home_currency()).upper()[:3], paid_on.isoformat(), method.strip()[:40] or None,
                   note.strip()[:300] or None, store.now()))
    if deadline_key and mark_done:
        set_state(deadline_key, "done", note=f"paid {money(amount, currency or loc.home_currency())}")
    store.event("payment", f"paid {vendor.strip()} {money(amount, currency or loc.home_currency())} on "
                f"{paid_on.isoformat()}")
    return pid


def delete_payment(pid: int) -> None:
    r = fdb.one("SELECT deadline_key FROM payments WHERE id=?", (pid,))
    fdb.run("DELETE FROM payments WHERE id=?", (pid,))
    if r and r["deadline_key"]:
        st = fdb.one("SELECT note FROM deadline_state WHERE key=?", (r["deadline_key"],))
        if st and (st["note"] or "").startswith("paid "):
            set_state(r["deadline_key"], None)


def payments(vendor: str = "", year: int | None = None) -> list[dict[str, Any]]:
    sql, p = "SELECT * FROM payments WHERE 1=1", []
    if vendor:
        sql += " AND lower(vendor)=lower(?)"
        p.append(vendor)
    if year:
        sql += " AND substr(paid_on,1,4)=?"
        p.append(str(year))
    return [dict(r) for r in fdb.q(sql + " ORDER BY paid_on DESC, id DESC", p)]


def payment_totals(year: int | None = None) -> dict[str, Any]:
    from . import insights

    by_month: dict[str, float] = {}
    by_vendor: dict[str, float] = {}
    for r in payments(year=year):
        amt = insights.to_base(r["amount"], r["currency"]) or 0
        by_month[r["paid_on"][:7]] = round(by_month.get(r["paid_on"][:7], 0) + amt, 2)
        by_vendor[r["vendor"]] = round(by_vendor.get(r["vendor"], 0) + amt, 2)
    return {"by_month": sorted(by_month.items()), "by_vendor": sorted(by_vendor.items(), key=lambda kv: -kv[1]),
            "total": round(sum(by_month.values()), 2), "currency": insights.base_currency()}


# ------------------------------------------------------------------ the planner table

def _base_rows(today: date, horizon_days: int | None, include_past: bool, projected: bool) -> list[Any]:
    params = inspect.signature(obligations.table).parameters
    kw: dict[str, Any] = {"today": today, "horizon_days": horizon_days, "include_past": include_past}
    if "project" in params:
        kw["project"] = projected
    elif "include_projected" in params:
        kw["include_projected"] = projected
    rows = obligations.table(**kw)
    if not projected:
        rows = [d for d in rows if not getattr(d, "projected", False)]
    return rows


def _hidden_docs() -> set[str]:
    return {r["id"] for r in fdb.q("SELECT id FROM documents WHERE COALESCE(archived,0)=1 OR duplicate_of IS NOT NULL")}


def _manual_rows(today: date, lo: date, hi: date) -> list[Any]:
    out = []
    for m in reminders():
        for d in occurrences(date.fromisoformat(m["date"]), m["repeat"], lo, hi):
            dl = obligations.Deadline(-m["id"], f"manual-{m['id']}", "Your reminder", "", "reminder", REMINDER_LABEL, d,
                                      (d - today).days, m["vendor"] or "", m["amount"], m["currency"] or "",
                                      m["title"], False)
            dl.key = f"manual-{m['id']}|reminder|{d.isoformat()}"
            dl.manual = True
            dl.repeat = m["repeat"]
            dl.reminder_id = m["id"]
            out.append(dl)
    return out


EXTRA_KINDS = {"return_by": "Return by", "maintenance": "Maintenance", "trial_end": "Free trial ends"}


def _household_rows(today: date, lo: date, hi: date) -> list[Any]:
    """Return windows, maintenance and free-trial ends from the household register."""
    from . import household

    out = []
    for h in household.planner_rows(today, lo, hi):
        dl = obligations.Deadline(0, h["key"].split("|")[0], h["doc_name"], "", h["kind"], EXTRA_KINDS[h["kind"]],
                                  h["date"], (h["date"] - today).days, h["vendor"], h["amount"], h["currency"],
                                  h["label"], False)
        dl.key = h["key"]
        dl.manual = True
        dl.source = h["source"]
        out.append(dl)
    return out


def table(today: date | None = None, horizon_days: int | None = None, include_past: bool = False,
          projected: bool = True, hide_done: bool = True, manual: bool = True) -> list[Any]:
    """Deadlines with household state attached: key, status, snooze_until, note, assignee, manual."""
    today = today or date.today()
    hidden_docs = _hidden_docs()
    rows = [d for d in _base_rows(today, horizon_days, include_past, projected) if d.doc_id not in hidden_docs]
    if manual:
        lo = date(1900, 1, 1) if include_past else today - timedelta(days=14)
        hi = today + timedelta(days=horizon_days if horizon_days is not None else 400)
        rows += _manual_rows(today, lo, hi)
        rows += _household_rows(today, lo, hi)
    st, asg = states(), assignments()
    out = []
    for d in rows:
        d.key = key_of(d)
        d.manual = getattr(d, "manual", False)
        d.status, d.snooze_until, d.note = None, None, None
        s = st.get(d.key)
        if s:
            d.note = s.get("note")
            until = date.fromisoformat(s["snooze_until"]) if s.get("snooze_until") else None
            if s["status"] == "done":
                d.status = "done"
            elif s["status"] == "snoozed" and until and until > today:
                d.status, d.snooze_until = "snoozed", until
        d.assignee = asg.get(d.key) or asg.get(f"doc:{d.doc_id}")
        if hide_done and d.status:
            continue
        out.append(d)
    order = obligations.KIND_ORDER + ["reminder", "return_by", "trial_end", "maintenance"]
    out.sort(key=lambda d: (d.date, order.index(d.kind) if d.kind in order else 99, d.key))
    return out


def find(key: str, today: date | None = None) -> Any | None:
    return next((d for d in table(today=today, include_past=True, hide_done=False) if d.key == key), None)


def filter_rows(rows: list[Any], kind: str = "", urgency: str = "", q: str = "", assignee: str = "") -> list[Any]:
    words = [w for w in q.lower().split() if w]
    out = []
    for d in rows:
        if kind and d.kind != kind:
            continue
        if urgency and d.urgency != urgency:
            continue
        if assignee and (getattr(d, "assignee", None) or "") != assignee:
            continue
        if words and not all(w in f"{d.label} {d.vendor} {d.doc_name} {d.kind_label}".lower() for w in words):
            continue
        out.append(d)
    return out


# ------------------------------------------------------------------ exports

def to_csv(rows: list[Any]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date", "days_left", "kind", "vendor", "amount", "currency", "label", "source", "status", "assignee",
                "projected", "key"])
    for d in rows:
        w.writerow([d.date.isoformat(), d.days_left, d.kind, d.vendor, "" if d.amount is None else f"{d.amount:.2f}",
                    d.currency, d.label, d.doc_name, getattr(d, "status", "") or "", getattr(d, "assignee", "") or "",
                    "yes" if getattr(d, "projected", False) else "", key_of(d)])
    return buf.getvalue()


def documents_csv(docs: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["name", "type", "vendor", "item", "category", "amount", "currency", "period", "issued", "due",
                "renewal", "end", "warranty_end", "notice_deadline", "auto_renew", "tags", "archived", "needs_review",
                "link"])
    for d in docs:
        x = d.get("x")
        dt = x.dates if x else None
        w.writerow([d["name"], x.doc_type if x else "", x.vendor if x else "", x.item if x else "", d.get("category") or "",
                    "" if not x or x.amount.value is None else f"{x.amount.value:.2f}", x.amount.currency if x else "",
                    x.period if x else ""] +
                   [(getattr(dt, f).isoformat() if dt and getattr(dt, f) else "")
                    for f in ("issued", "due", "renewal", "end", "warranty_end", "notice_deadline")] +
                   [{True: "yes", False: "no"}.get(x.auto_renew, "") if x else "", ";".join(d.get("tag_list") or []),
                    "yes" if d.get("archived") else "", "yes" if d.get("needs_review") else "", d.get("link") or ""])
    return buf.getvalue()


# Countries whose calendars usually start the week on Sunday (or Saturday); the rest use Monday (ISO 8601).
SUNDAY_FIRST = {"US", "CA", "MX", "BR", "JP", "KR", "TW", "CN", "HK", "PH", "IN", "IL", "ZA", "AR", "CO", "PE",
                "TH", "SA", "SG", "KE"}
SATURDAY_FIRST = {"AE", "EG", "QA"}


def week_start() -> int:
    """0 = Monday ... 6 = Sunday (Python's calendar numbering)."""
    pinned = str(config.get("locale.week_start", "") or "").lower()[:3]
    if pinned in ("mon", "sun", "sat"):
        return {"mon": 0, "sun": 6, "sat": 5}[pinned]
    p = loc.profile()
    if p and p.country in SATURDAY_FIRST:
        return 5
    if p and p.country in SUNDAY_FIRST:
        return 6
    return 0


def weekday_names() -> list[str]:
    first = week_start()
    return [calendar.day_abbr[(first + i) % 7] for i in range(7)]


def month_grid(year: int, month: int, rows: list[Any]) -> list[list[dict[str, Any]]]:
    """Weeks of a month (starting on the household's first weekday), each day with its deadlines."""
    by_day: dict[date, list[Any]] = {}
    for d in rows:
        by_day.setdefault(d.date, []).append(d)
    return [[{"date": d, "in_month": d.month == month, "items": by_day.get(d, [])} for d in week]
            for week in calendar.Calendar(firstweekday=week_start()).monthdatescalendar(year, month)]


# ------------------------------------------------------------------ daily reminders

def due_nudges(today: date | None = None) -> list[Any]:
    today = today or date.today()
    days = {int(d) for d in (config.get("reminders.days") or [7, 1, 0])}
    out = []
    for d in table(today=today, horizon_days=max(days) if days else 7):
        if d.days_left in days and d.kind in ("notice_deadline", "due", "warranty_end", "reminder", "renewal",
                                              "return_by", "trial_end", "maintenance"):
            if not fdb.one("SELECT 1 FROM notifications WHERE key=?", (f"remind:{d.key}:{d.days_left}",)):
                out.append(d)
    return out


def send_nudges(today: date | None = None, persona_name: str | None = None) -> dict[str, Any]:
    """Once a day: a nudge about deadlines exactly N days away (reminders.days, default 7, 1, 0). Sent once each."""
    from . import digest
    from .fmt import day, days_left

    today = today or date.today()
    if not config.get("reminders.enabled", True):
        return {"sent": 0, "skipped": "reminders are off", "text": ""}
    items = due_nudges(today)
    if not items:
        return {"sent": 0, "channel": None, "text": ""}
    lines = []
    for d in items:
        amt = f" {money(d.amount, d.currency)}" if d.amount is not None else ""
        who = f" ({d.assignee})" if getattr(d, "assignee", None) else ""
        lines.append(f"- {day(d.date)} ({days_left(d.days_left)}): {d.label}{amt}{who}. Source: {d.doc_name}")
    text = "Heads up, these are close:\n" + "\n".join(lines)
    if (persona_name or config.get("persona", "normal")) == "uncle":
        text = "Kiddo, the calendar called. " + text + "\nDon't say I didn't warn you."
    channel = config.get("digest.channel", "web")
    delivered = "web"
    if channel != "web":
        sender = getattr(digest, "send", None)
        delivered = sender(channel, "Oikos reminder", text) if sender else None
    if delivered:
        for d in items:
            fdb.run("INSERT OR IGNORE INTO notifications(key, channel, sent_at) VALUES (?,?,?)",
                    (f"remind:{d.key}:{d.days_left}", delivered, store.now()))
        store.kv_set("last_reminder", {"at": store.now(), "text": text, "count": len(items)})
        store.event("remind", f"{len(items)} reminder(s) via {delivered}")
    return {"sent": len(items) if delivered else 0, "channel": delivered, "text": text}
