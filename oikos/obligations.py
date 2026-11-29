"""The calendar of obligations: due dates, renewals, notice cut-offs, warranty expiries.

Recurring obligations (a monthly bill, a monthly subscription renewal and its cancel-by date,
a yearly policy) are rolled forward: once a stored date has passed, the table also shows the
next occurrence, clearly marked as *projected*. A newer document from the same vendor replaces
the projection. Past-due bills stay visible for a grace period with a "check it was paid" note.
The ICS export uses one RRULE event per recurring obligation instead of copies.

Done/snooze state, manual reminders, assignees and archive filtering live in planner.py, which
wraps this table.
"""

from __future__ import annotations

import calendar as _cal
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from . import config, store
from .extract import Extraction
from .fmt import norm_name

KIND_LABEL = {
    "due": "Payment due",
    "notice_deadline": "Cancel by (notice deadline)",
    "renewal": "Renews",
    "end": "Term ends",
    "warranty_end": "Warranty ends",
    "reminder": "Reminder",
}
KIND_ORDER = ["notice_deadline", "due", "renewal", "end", "warranty_end", "reminder"]
DOC_KINDS = KIND_ORDER[:5]


def rows_for(doc_id: str, x: Extraction) -> list[dict[str, Any]]:
    out = []
    what = x.item or x.doc_type
    amount = x.amount.value
    for kind in DOC_KINDS:
        d = getattr(x.dates, kind, None)
        if d is None:
            continue
        # Avoid duplicate rows: a term end on the renewal date, or a renewal that *is* the cancel-by date.
        if kind == "end" and d == x.dates.renewal:
            continue
        if kind == "renewal" and d == x.dates.notice_deadline:
            continue
        if kind == "notice_deadline":
            label = f"Cancel {x.vendor} {what} by this date or it auto-renews" if x.auto_renew else \
                    f"Last day to give notice to {x.vendor} ({x.notice_period_days} days before renewal)"
        elif kind == "due":
            label = f"Pay {x.vendor}"
        elif kind == "renewal":
            label = f"{x.vendor} {what} " + ("auto-renews" if x.auto_renew else "renews")
        elif kind == "end":
            label = f"{x.vendor} {what} term ends"
        else:
            label = f"Warranty on {x.item or 'item'} ({x.vendor}) expires"
        out.append({"kind": kind, "date": d.isoformat(), "vendor": x.vendor,
                    "amount": amount if kind in ("due", "renewal") or (kind == "notice_deadline"
                                                                     and d == x.dates.renewal) else None,
                    "currency": x.amount.currency, "label": label})
    return out


def replace_for(doc_id: str, x: Extraction) -> int:
    conn = store.db()
    conn.execute("DELETE FROM obligations WHERE doc_id=?", (doc_id,))
    rows = rows_for(doc_id, x)
    for r in rows:
        conn.execute("INSERT INTO obligations(doc_id, kind, date, vendor, amount, currency, label) VALUES (?,?,?,?,?,?,?)",
                     (doc_id, r["kind"], r["date"], r["vendor"], r["amount"], r["currency"], r["label"]))
    conn.commit()
    return len(rows)


# ------------------------------------------------------------------ recurrence

def add_months(d: date, n: int) -> date:
    """d + n calendar months, clamped to the month's last day (Jan 31 + 1 -> Feb 28)."""
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, _cal.monthrange(y, m)[1]))


def months_between(a: date, b: date) -> int:
    """Whole months from a to b, rounded to the nearest (Jun 1 -> May 31 next year = 12)."""
    n = (b.year - a.year) * 12 + (b.month - a.month)
    if b.day - a.day >= 15:
        n += 1
    elif a.day - b.day >= 15:
        n -= 1
    return n


def interval_months(x: Extraction | None, kind: str) -> int:
    """How often this obligation repeats, in months (0 = one-off)."""
    if x is None or kind in ("warranty_end", "end"):
        return 0
    if kind == "due":
        if x.period == "monthly" or (x.period == "unknown" and x.doc_type == "bill"):
            return 1
        return 12 if x.period == "yearly" else 0
    # renewal / notice_deadline repeat only when the thing auto-renews.
    if not x.auto_renew:
        return 0
    if x.dates.issued and x.dates.renewal and x.dates.issued < x.dates.renewal:
        term = months_between(x.dates.issued, x.dates.renewal)
        if 1 <= term <= 60:
            return term
    if x.period == "monthly" and x.doc_type == "subscription":
        return 1
    return 12


def recurrence_name(n: int) -> str | None:
    return {0: None, 1: "monthly", 12: "yearly"}.get(n, f"every {n} months")


def cycle_name(n: int) -> str:
    return {1: "monthly", 12: "yearly"}.get(n, f"{n}-month")


def next_occurrence(base: date, n: int, today: date) -> date:
    """First base + k*n months that is on/after today (computed from the base, so no day drift)."""
    if n <= 0 or base >= today:
        return base
    k = max(1, months_between(base, today) // n)
    while add_months(base, k * n) < today:
        k += 1
    while k > 1 and add_months(base, (k - 1) * n) >= today:
        k -= 1
    return add_months(base, k * n)


@dataclass
class Deadline:
    id: int
    doc_id: str
    doc_name: str
    link: str
    kind: str
    kind_label: str
    date: date
    days_left: int
    vendor: str
    amount: float | None
    currency: str
    label: str
    needs_review: bool
    projected: bool = False              # rolled forward from a past date, not read from a document
    recurrence: str | None = None        # monthly | yearly | every N months | None
    interval_months: int = 0
    base_date: date | None = None        # the date actually in the document
    base_label: str = ""
    key: str = ""                        # stable key "doc_id|kind|YYYY-MM-DD" (planner state)
    manual: bool = False                 # a hand-made reminder (set by planner)
    status: str | None = None            # None | done | snoozed (set by planner)
    snooze_until: date | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def urgency(self) -> str:
        if self.days_left < 0:
            return "past"
        if self.days_left <= 7:
            return "urgent"
        if self.days_left <= 30:
            return "soon"
        return "later"

    @property
    def overdue(self) -> bool:
        return self.kind == "due" and self.days_left < 0 and not self.projected


def _extractions(doc_ids: set[str]) -> dict[str, Extraction | None]:
    out: dict[str, Extraction | None] = {}
    if not doc_ids:
        return out
    marks = ",".join("?" * len(doc_ids))
    for r in store.q(f"SELECT id, extraction FROM documents WHERE id IN ({marks})", tuple(doc_ids)):
        try:
            out[r["id"]] = Extraction.model_validate_json(r["extraction"]) if r["extraction"] else None
        except Exception:
            out[r["id"]] = None
    return out


def make_key(doc_id: str, kind: str, d: date) -> str:
    return f"{doc_id}|{kind}|{d.isoformat()}"


# ------------------------------------------------------------------ the table

def table(today: date | None = None, horizon_days: int | None = None, include_past: bool = False,
          include_projected: bool = False) -> list[Deadline]:
    """The deadline table from documents (household state, reminders and archive filtering: planner.table).

    include_past      also rows older than the grace period (obligations.past_grace_days, default 14)
    include_projected roll recurring obligations whose date passed forward to their next occurrence
    """
    today = today or date.today()
    grace = int(config.get("obligations.past_grace_days", 14))
    try:
        rows = store.q("""SELECT o.*, d.name AS doc_name, d.link, d.needs_review FROM obligations o
                          JOIN documents d ON d.id = o.doc_id
                          WHERE COALESCE(d.archived, 0) = 0 AND d.duplicate_of IS NULL ORDER BY o.date, o.id""")
    except Exception:   # an older database without the archive/duplicate columns
        rows = store.q("""SELECT o.*, d.name AS doc_name, d.link, d.needs_review FROM obligations o
                          JOIN documents d ON d.id = o.doc_id ORDER BY o.date, o.id""")
    xs = _extractions({r["doc_id"] for r in rows})
    # Latest real date per (vendor, kind): a newer document supersedes projections from older ones.
    latest: dict[tuple[str, str], date] = {}
    for r in rows:
        key = (norm_name(r["vendor"] or ""), r["kind"])
        d = date.fromisoformat(r["date"])
        latest[key] = max(latest.get(key, d), d)

    out: list[Deadline] = []
    for r in rows:
        base = date.fromisoformat(r["date"])
        n = interval_months(xs.get(r["doc_id"]), r["kind"])
        rec = recurrence_name(n)
        vk = (norm_name(r["vendor"] or ""), r["kind"])
        superseded = latest.get(vk, base) > base

        def mk(d: date, projected: bool, label: str) -> Deadline:
            return Deadline(r["id"], r["doc_id"], r["doc_name"], r["link"] or "", r["kind"],
                            KIND_LABEL.get(r["kind"], r["kind"]), d, (d - today).days, r["vendor"] or "",
                            r["amount"], r["currency"] or "", label, bool(r["needs_review"]),
                            projected=projected, recurrence=rec, interval_months=n, base_date=base,
                            base_label=r["label"], key=make_key(r["doc_id"], r["kind"], d))

        left = (base - today).days
        if left >= 0 or include_past or (left >= -grace and not superseded):
            label = r["label"]
            if r["kind"] == "due" and left < 0:
                label += " (past due: check it was paid)"
            out.append(mk(base, False, label))
        if include_projected and n and left < 0 and not superseded:
            nxt = next_occurrence(base, n, today)
            out.append(mk(nxt, True, f"{r['label']} (projected: next {cycle_name(n)} cycle)"))

    out = [d for d in out if horizon_days is None or d.days_left <= horizon_days]
    out.sort(key=lambda d: (d.date, KIND_ORDER.index(d.kind) if d.kind in KIND_ORDER else 9, d.id))
    return out


# ------------------------------------------------------------------ iCalendar

def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")


def _fold(line: str) -> list[str]:
    """RFC 5545 line folding at 75 octets."""
    out, cur = [], b""
    for ch in line:
        b = ch.encode()
        if len(cur) + len(b) > (75 if not out else 74):
            out.append(cur.decode())
            cur = b""
        cur += b
    out.append(cur.decode())
    return [out[0]] + [" " + p for p in out[1:]]


def _interval(d: Deadline) -> int:
    return d.interval_months or {"monthly": 1, "yearly": 12}.get(getattr(d, "repeat", None) or "", 0)


def rrule(d: Deadline) -> str | None:
    n = _interval(d)
    if not n:
        return None
    base = d.base_date or d.date
    if n % 12 == 0:
        rule = f"FREQ=YEARLY;INTERVAL={n // 12}" if n > 12 else "FREQ=YEARLY"
        if base.month == 2 and base.day == 29:
            rule += ";BYMONTH=2;BYMONTHDAY=28,29;BYSETPOS=-1"
        return rule
    rule = "FREQ=MONTHLY" + (f";INTERVAL={n}" if n > 1 else "")
    if base.day > 28:   # "the 31st, or the month's last day": earliest of {day, last day}
        rule += f";BYMONTHDAY={base.day},-1;BYSETPOS=1"
    return rule


def to_ics(deadlines: list[Deadline]) -> str:
    """iCalendar export so the deadlines land in any calendar app (one RRULE event per recurring obligation)."""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Oikos//Household obligations//EN", "CALSCALE:GREGORIAN",
             "X-WR-CALNAME:Oikos deadlines"]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    seen: set[tuple[str, str, str]] = set()
    for d in deadlines:
        start = (d.base_date or d.date) if _interval(d) else d.date
        key = (d.doc_id, d.kind, start.isoformat())
        if key in seen:
            continue
        seen.add(key)
        rule = rrule(d)
        summary = d.base_label or d.label
        desc = f"{d.kind_label} · source: {d.doc_name}"
        if d.link:
            desc += f" · {config.self_url() + d.link if d.link.startswith('/') else d.link}"
        if rule:
            desc += f" · repeats {d.recurrence}" + ("" if d.manual else " (projected from the document)")
        ev = ["BEGIN:VEVENT", f"UID:oikos-{d.doc_id}-{d.kind}-{start.strftime('%Y%m%d')}@oikos", f"DTSTAMP:{stamp}",
              f"DTSTART;VALUE=DATE:{start.strftime('%Y%m%d')}",
              f"DTEND;VALUE=DATE:{(start + timedelta(days=1)).strftime('%Y%m%d')}"]
        if rule:
            ev.append(f"RRULE:{rule}")
        ev += [f"SUMMARY:{_esc(summary)}", f"DESCRIPTION:{_esc(desc)}"]
        if d.kind in ("notice_deadline", "due"):
            ev += ["BEGIN:VALARM", "ACTION:DISPLAY", "TRIGGER:-P3D", f"DESCRIPTION:{_esc(summary)}", "END:VALARM"]
        ev.append("END:VEVENT")
        for ln in ev:
            lines += _fold(ln)
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"
