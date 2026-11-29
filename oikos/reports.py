"""Reports and checks across everything Oikos knows. All computed in code; totals go through insights.to_base."""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import date, timedelta
from typing import Any

from . import config, docmeta, extract, featdb as fdb, household, insights, planner, store, watch
from . import locale as loc
from .fmt import day, money, norm_name

# Common guidance for how long to keep paperwork (years after the document's last date). Overridable per type in
# config `retention` ({"bill": 2}). Tax rules differ by country, so tax-tagged documents are never suggested.
RETENTION_YEARS = {"bill": 2, "subscription": 1, "contract": 3, "policy": 3, "warranty": 1, "other": 3}


# ------------------------------------------------------------------ 16 missing bills

def missing_bills(today: date | None = None, grace_days: int = 15) -> list[dict[str, Any]]:
    """Monthly bills whose next one should have arrived by now (last issue + 1 month + grace)."""
    today = today or date.today()
    latest: dict[str, tuple[date, dict[str, Any], extract.Extraction]] = {}
    for r, x in insights.active_documents():
        if x.doc_type != "bill" or not x.vendor:
            continue
        if x.period not in ("monthly", "unknown"):
            continue
        when = x.dates.issued or x.dates.due
        if when and (norm_name(x.vendor) not in latest or when > latest[norm_name(x.vendor)][0]):
            latest[norm_name(x.vendor)] = (when, r, x)
    out = []
    for when, r, x in latest.values():
        expected = planner.add_months(when, 1)
        late = (today - expected).days
        if late > grace_days:
            out.append({"vendor": x.vendor, "last_bill": when, "expected": expected, "days_late": late,
                        "doc_id": r["id"], "name": r["name"]})
    return sorted(out, key=lambda m: -m["days_late"])


def check_missing_bills(today: date | None = None) -> list[str]:
    raised = []
    for m in missing_bills(today):
        msg = (f"No new {m['vendor']} bill since {day(m['last_bill'])}: the next one was expected around "
               f"{day(m['expected'])}. Upload it, or archive the old one if you've switched.")
        if watch._alert("missing_bill", m["vendor"], msg, {"sig": m["expected"].isoformat(), "doc_id": m["doc_id"]}):
            raised.append(m["vendor"])
    return raised


# ------------------------------------------------------------------ 17 price creep from documents

def price_creep() -> list[dict[str, Any]]:
    """First vs latest amount per vendor across its documents (same currency), largest increase first."""
    series: dict[tuple[str, str], list[tuple[date, float, str]]] = {}
    for r in fdb.q("SELECT * FROM documents WHERE status='ingested' AND extraction IS NOT NULL AND duplicate_of IS NULL"):
        x = extract.Extraction.model_validate_json(r["extraction"])
        when = x.dates.issued or x.dates.due or x.dates.renewal
        if not x.vendor or x.amount.value is None or not when or x.doc_type == "warranty":
            continue
        series.setdefault((norm_name(x.vendor), x.amount.currency), []).append((when, x.amount.value, x.vendor))
    out = []
    for (_, cur), pts in series.items():
        if len(pts) < 2:
            continue
        pts.sort()
        first, last = pts[0], pts[-1]
        if first[1] <= 0:
            continue
        change = (last[1] - first[1]) / first[1]
        years = max((last[0] - first[0]).days / 365.25, 1 / 12)
        out.append({"vendor": last[2], "currency": cur, "first": first[1], "first_date": first[0], "last": last[1],
                    "last_date": last[0], "change_pct": round(change * 100, 1),
                    "per_year_pct": round(((last[1] / first[1]) ** (1 / years) - 1) * 100, 1), "points": len(pts)})
    return sorted(out, key=lambda p: -p["change_pct"])


# ------------------------------------------------------------------ 18 free trials

def add_trial(vendor: str, ends_on: Any, item: str = "", price_after: float | None = None,
              currency: str | None = None) -> int:
    if not vendor.strip():
        raise ValueError("which service is the trial for?")
    end = household._day(ends_on, "trial ends")
    if not end:
        raise ValueError("when does the trial end?")
    return fdb.run("INSERT INTO trials(vendor, item, ends_on, price_after, currency, created_at) VALUES (?,?,?,?,?,?)",
                   (vendor.strip()[:80], item.strip()[:80] or None, end, price_after,
                    household._cur(currency), store.now()))


def set_trial_status(tid: int, status: str) -> None:
    if status not in ("open", "cancelled", "kept"):
        raise ValueError("status must be open, cancelled or kept")
    fdb.run("UPDATE trials SET status=? WHERE id=?", (status, tid))


def trials(today: date | None = None) -> list[dict[str, Any]]:
    today = today or date.today()
    out = []
    for r in fdb.q("SELECT * FROM trials WHERE deleted_at IS NULL ORDER BY ends_on"):
        t = dict(r)
        t["days_left"] = (date.fromisoformat(t["ends_on"]) - today).days
        out.append(t)
    return out


# ------------------------------------------------------------------ 19 renegotiation candidates

def renegotiation(today: date | None = None, within_days: int = 90) -> list[dict[str, Any]]:
    """Contracts and policies renewing soon where you have leverage: a price rise, a cheaper listed plan, or an offer."""
    today = today or date.today()
    alerts = [a for a in watch.open_alerts() if a["kind"] in ("price_increase", "cheaper_plan")]
    creep = {norm_name(p["vendor"]): p for p in price_creep()}
    offers_by_cat: dict[str, list[dict[str, Any]]] = {}
    for o in offers():
        offers_by_cat.setdefault(o["category"], []).append(o)
    out = []
    for r, x in insights.active_documents():
        if x.doc_type not in ("contract", "policy", "subscription"):
            continue
        end = x.dates.renewal or x.dates.end
        if not end or not 0 <= (end - today).days <= within_days:
            continue
        reasons = []
        for a in alerts:
            if norm_name(a["vendor"] or "") == norm_name(x.vendor):
                reasons.append(a["message"])
        c = creep.get(norm_name(x.vendor))
        if c and c["change_pct"] > 0:
            reasons.append(f"Up {c['change_pct']}% since {day(c['first_date'])} on your own documents.")
        m = insights.monthly_equivalent(x)
        mine = insights.to_base(m, x.amount.currency) if m is not None else None
        for o in offers_by_cat.get(r["category"] or "", []):
            if mine is not None and o["monthly_base"] is not None and o["monthly_base"] < mine - 0.004:
                reasons.append(f"{o['vendor']} {o['plan'] or ''} offers {money(o['monthly'], o['currency'])} a month.")
        if reasons:
            out.append({"doc_id": r["id"], "vendor": x.vendor, "item": x.item, "renews": end,
                        "days_left": (end - today).days, "notice_deadline": x.dates.notice_deadline, "reasons": reasons})
    return sorted(out, key=lambda c: c["days_left"])


# ------------------------------------------------------------------ 20 alternative offers

def add_offer(category: str, vendor: str, monthly: float, currency: str | None = None, plan: str = "", url: str = "",
              note: str = "") -> int:
    if category not in docmeta.CATEGORIES:
        raise ValueError("unknown category")
    if not vendor.strip() or monthly is None or monthly < 0:
        raise ValueError("an offer needs a vendor and a monthly price")
    if url and not re.match(r"^https?://", url.strip()):
        raise ValueError("the link must start with http:// or https://")
    return fdb.run("INSERT INTO offers(category, vendor, plan, monthly, currency, url, note, created_at) VALUES (?,?,?,?,?,?,?,?)",
                   (category, vendor.strip()[:80], plan.strip()[:80] or None, float(monthly), household._cur(currency),
                    url.strip()[:300] or None, note.strip()[:300] or None, store.now()))


def offers() -> list[dict[str, Any]]:
    out = []
    for r in fdb.q("SELECT * FROM offers WHERE deleted_at IS NULL ORDER BY category, monthly"):
        o = dict(r)
        o["monthly_base"] = insights.to_base(o["monthly"], o["currency"])
        out.append(o)
    return out


def offer_savings() -> list[dict[str, Any]]:
    """Best offer per category vs. what that category costs you now (home currency)."""
    cats = {c["category"]: c for c in insights.by_category()}
    out = []
    for cat, lst in _group(offers(), "category").items():
        best = min((o for o in lst if o["monthly_base"] is not None), key=lambda o: o["monthly_base"], default=None)
        now = cats.get(cat)
        if not best or not now or not now["items"]:
            continue
        # Compare against the most expensive single item in the category (an offer replaces one contract).
        top = max(now["items"], key=lambda i: i["monthly_base"] or 0)
        if top["monthly_base"] is None:
            continue
        saving = round(top["monthly_base"] - best["monthly_base"], 2)
        out.append({"category": cat, "current_vendor": top["vendor"], "current": top["monthly_base"], "offer": best,
                    "saving_monthly": saving, "saving_yearly": round(saving * 12, 2)})
    return sorted(out, key=lambda s: -s["saving_monthly"])


def _group(rows: list[dict[str, Any]], key: str) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r[key], []).append(r)
    return out


# ------------------------------------------------------------------ 22 data quality

def data_quality() -> dict[str, Any]:
    issues = []
    for d in fdb.q("SELECT * FROM documents WHERE COALESCE(archived,0)=0"):
        if d["status"] == "error":
            issues.append({"doc_id": d["id"], "name": d["name"], "issue": f"could not be read: {d['error'] or ''}"[:160]})
            continue
        if not d["extraction"] or d["status"] != "ingested":
            continue
        x = extract.Extraction.model_validate_json(d["extraction"])
        if x.amount.value is None and x.doc_type != "other":
            issues.append({"doc_id": d["id"], "name": d["name"], "issue": "no amount"})
        if x.doc_type == "other":
            issues.append({"doc_id": d["id"], "name": d["name"], "issue": "type unknown"})
        if (d["category"] or "other") == "other":
            issues.append({"doc_id": d["id"], "name": d["name"], "issue": "no spending category"})
        if x.period == "unknown" and x.doc_type in ("subscription", "contract", "policy"):
            issues.append({"doc_id": d["id"], "name": d["name"], "issue": "billing period unknown"})
        if x.auto_renew and x.notice_period_days is None:
            issues.append({"doc_id": d["id"], "name": d["name"], "issue": "auto-renews, notice period unknown"})
        if d["needs_review"]:
            issues.append({"doc_id": d["id"], "name": d["name"], "issue": "needs review"})
    total = fdb.one("SELECT COUNT(*) n FROM documents WHERE COALESCE(archived,0)=0 AND status IN ('ingested','error')")["n"]
    bad_docs = len({i["doc_id"] for i in issues})
    return {"issues": issues, "documents": total, "clean": total - bad_docs,
            "score": round((total - bad_docs) / total, 3) if total else 1.0}


# ------------------------------------------------------------------ 21 household health score

def health(today: date | None = None) -> dict[str, Any]:
    """0-100 from five checks. Each check says what to do to improve it."""
    today = today or date.today()
    checks = []

    dq = data_quality()
    checks.append(("Documents read cleanly", dq["score"], f"{dq['clean']}/{dq['documents']} without issues",
                   "/documents?show=review"))

    urgent = [d for d in planner.table(today=today, horizon_days=14) if d.kind == "notice_deadline"]
    handled = 1.0 if not urgent else 0.0
    checks.append(("No cancel-by date in the next 14 days left open", handled,
                   f"{len(urgent)} open" if urgent else "all clear", "/planner?kind=notice_deadline"))

    b = insights.budget_status()
    checks.append(("Within budget", (sum(1 for x in b if not x["over"]) / len(b)) if b else 0.5,
                   f"{sum(1 for x in b if x['over'])} over of {len(b)}" if b else "no budgets set", "/money#budgets"))

    audit = insights.subscription_audit()
    unused = [a for a in audit if a["verdict"].startswith("unused")]
    checks.append(("No subscriptions you don't use", 1.0 if not unused else max(0.0, 1 - len(unused) / max(1, len(audit))),
                   ", ".join(a["vendor"] for a in unused) or "none unused", "/money#audit"))

    owned = household.assets()
    linked = sum(1 for a in owned if a["warranty"])
    vault = insights.warranty_vault(today)
    checks.append(("Warranties on file for what you own", (linked / len(owned)) if owned else (1.0 if vault else 0.5),
                   f"{linked}/{len(owned)} items linked" if owned else f"{len(vault)} warranties, no inventory yet",
                   "/assets"))
    score = round(sum(c[1] for c in checks) / len(checks) * 100)
    return {"score": score, "checks": [{"label": l, "value": round(v, 3), "detail": d, "href": h} for l, v, d, h in checks]}


# ------------------------------------------------------------------ 23 retention

def retention(today: date | None = None) -> list[dict[str, Any]]:
    """Documents that are past the usual keep-for period and could be shredded/archived. Never tax-tagged ones."""
    today = today or date.today()
    years = {**RETENTION_YEARS, **(config.get("retention") or {})}
    out = []
    for r in fdb.q("SELECT * FROM documents WHERE status='ingested' AND extraction IS NOT NULL"):
        tags = json.loads(r["tags"] or "[]")
        if "tax" in tags or "keep" in tags:
            continue
        x = extract.Extraction.model_validate_json(r["extraction"])
        last = max([d for d in (x.dates.issued, x.dates.due, x.dates.renewal, x.dates.end, x.dates.warranty_end) if d],
                   default=None)
        if not last:
            continue
        keep = int(years.get(x.doc_type, 3))
        until = date(last.year + keep, last.month, min(last.day, 28))
        if until < today:
            out.append({"doc_id": r["id"], "name": r["name"], "doc_type": x.doc_type, "last_date": last,
                        "keep_until": until, "archived": bool(r["archived"])})
    return sorted(out, key=lambda d: d["keep_until"])


# ------------------------------------------------------------------ 24 global search

def search(q: str, limit: int = 60) -> list[dict[str, Any]]:
    words = [loc.fold(w) for w in q.split() if w.strip()]
    if not words:
        return []

    def hit(*parts: Any) -> bool:
        hay = loc.fold(" ".join(str(p) for p in parts if p))
        return all(w in hay for w in words)

    out: list[dict[str, Any]] = []
    for d in fdb.q("SELECT id, name, text, notes, tags, category, extraction FROM documents WHERE status='ingested'"):
        x = extract.Extraction.model_validate_json(d["extraction"]) if d["extraction"] else None
        if hit(d["name"], d["notes"], d["tags"], d["category"], x.vendor if x else "", x.item if x else "", d["text"]):
            out.append({"type": "document", "title": d["name"], "href": f"/doc/{d['id']}",
                        "detail": f"{x.doc_type} · {x.vendor}" if x else ""})
    for r in planner.reminders():
        if hit(r["title"], r["vendor"]):
            out.append({"type": "reminder", "title": r["title"], "href": "/planner#reminders", "detail": r["date"]})
    for a in household.assets():
        if hit(a["name"], a["vendor"], a["location"], a["notes"], a["category"]):
            out.append({"type": "item", "title": a["name"], "href": "/assets", "detail": a["location"] or a["category"]})
    for c in fdb.q("SELECT * FROM contacts"):
        if hit(c["vendor"], c["notes"], c["email"], c["phone"]):
            out.append({"type": "contact", "title": c["vendor"], "href": f"/vendor/{c['vendor']}",
                        "detail": c["phone"] or c["email"] or ""})
    for n in household.board():
        if hit(n["text"], n["author"]):
            out.append({"type": "note", "title": n["text"][:80], "href": "/assets#board", "detail": n["author"] or ""})
    for p in planner.payments():
        if hit(p["vendor"], p["note"], p["method"]):
            out.append({"type": "payment", "title": f"{p['vendor']} {money(p['amount'], p['currency'])}",
                        "href": "/money#payments", "detail": p["paid_on"]})
    for t in fdb.q("SELECT * FROM transactions ORDER BY posted_on DESC LIMIT 2000"):
        if hit(t["description"]):
            out.append({"type": "bank", "title": t["description"][:80], "href": "/bank",
                        "detail": f"{t['posted_on']} · {money(t['amount'], t['currency'])}"})
    for qq in fdb.q("SELECT * FROM questions ORDER BY id DESC LIMIT 200"):
        if hit(qq["q"], qq["answer"]):
            out.append({"type": "question", "title": qq["q"], "href": "/history#questions", "detail": qq["answer"][:80]})
    return out[:limit]


# ------------------------------------------------------------------ 32 tax report

def tax_report(year: int) -> dict[str, Any]:
    """Documents tagged 'tax' plus payments in the year, per category, in home currency. Not tax advice."""
    rows, by_cat, unconverted = [], {}, {}
    for r in fdb.q("SELECT * FROM documents WHERE status='ingested' AND extraction IS NOT NULL"):
        if "tax" not in json.loads(r["tags"] or "[]"):
            continue
        x = extract.Extraction.model_validate_json(r["extraction"])
        when = x.dates.issued or x.dates.due
        if not when or when.year != year or x.amount.value is None:
            continue
        v = insights.to_base(x.amount.value, x.amount.currency)
        cat = r["category"] or "other"
        rows.append({"doc_id": r["id"], "name": r["name"], "date": when, "vendor": x.vendor, "category": cat,
                     "amount": x.amount.value, "currency": x.amount.currency, "amount_base": v})
        if v is None:
            insights.add_unconverted(unconverted, x.amount.value, x.amount.currency)
        else:
            by_cat[cat] = round(by_cat.get(cat, 0) + v, 2)
    return {"year": year, "rows": sorted(rows, key=lambda r: r["date"]), "by_category": sorted(by_cat.items()),
            "total": round(sum(by_cat.values()), 2), "unconverted": unconverted, "currency": insights.base_currency()}


def tax_csv(year: int) -> str:
    rep = tax_report(year)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date", "vendor", "category", "amount", "currency", f"amount_{rep['currency']}", "document"])
    for r in rep["rows"]:
        w.writerow([r["date"].isoformat(), r["vendor"], r["category"], f"{r['amount']:.2f}", r["currency"],
                    "" if r["amount_base"] is None else f"{r['amount_base']:.2f}", r["name"]])
    return buf.getvalue()


# ------------------------------------------------------------------ 31 spend history snapshots

def snapshot(month: str | None = None) -> dict[str, Any]:
    """Record this month's recurring cost (once per month; re-running updates it)."""
    month = month or date.today().strftime("%Y-%m")
    cats = {c["category"]: c["monthly"] for c in insights.by_category()}
    total = insights.total_monthly()
    cur = insights.base_currency()
    fdb.run("INSERT INTO spend_snapshots(month, total, currency, by_category, created_at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(month) DO UPDATE SET total=excluded.total, currency=excluded.currency, "
            "by_category=excluded.by_category, created_at=excluded.created_at",
            (month, total, cur, json.dumps(cats), store.now()))
    return {"month": month, "total": total, "currency": cur}


def spend_history() -> list[dict[str, Any]]:
    rows = [dict(r) | {"by_category": json.loads(r["by_category"])}
            for r in fdb.q("SELECT * FROM spend_snapshots ORDER BY month")]
    for prev, cur in zip(rows, rows[1:]):
        if prev["currency"] == cur["currency"]:
            cur["change"] = round(cur["total"] - prev["total"], 2)
    return rows


# ------------------------------------------------------------------ 40 onboarding checklist

def onboarding() -> list[dict[str, Any]]:
    docs = fdb.one("SELECT COUNT(*) n FROM documents WHERE status='ingested'")["n"]
    steps = [
        ("Add your first documents", docs > 0, "/#documents"),
        ("Set your country (dates, currency, week start)", bool(config.get("locale.country", None)), "/settings"),
        ("Add the people in your household", bool(planner.members()), "/settings#members"),
        ("Set a budget", bool(insights.budgets()), "/money#budgets"),
        ("Watch a vendor's price page", bool(watch.entries()), "/watchers"),
        ("List what you own (for warranties and insurance)", bool(household.assets()), "/assets"),
        ("Import a bank statement", bool(fdb.one("SELECT 1 FROM transactions LIMIT 1")), "/bank"),
        ("Add your income (for the cash-flow view)", bool(household.income()), "/assets#income"),
    ]
    return [{"label": l, "done": d, "href": h} for l, d, h in steps]


# ------------------------------------------------------------------ 25, 27 agenda (household / per member)

def agenda(days: int = 7, member: str | None = None, today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    rows = planner.table(today=today, horizon_days=days)
    if member:
        rows = [d for d in rows if getattr(d, "assignee", None) == member]
    by_day: dict[date, list[Any]] = {}
    for d in rows:
        if d.days_left >= 0:
            by_day.setdefault(d.date, []).append(d)
    out_money: dict[str, float] = {}
    for d in rows:
        if d.amount is not None and d.kind in ("due", "renewal", "reminder", "trial_end") and d.days_left >= 0:
            v = insights.to_base(d.amount, d.currency)
            c = insights.base_currency() if v is not None else d.currency
            out_money[c] = round(out_money.get(c, 0) + (v if v is not None else d.amount), 2)
    return {"days": [{"date": k, "items": v} for k, v in sorted(by_day.items())], "member": member, "until":
            today + timedelta(days=days), "money": out_money, "overdue": [d for d in rows if d.days_left < 0]}


# ------------------------------------------------------------------ 26 emergency info sheet

def emergency_sheet() -> dict[str, Any]:
    """Who to call and what you hold: policies, contracts, warranties, contacts. Numbers are last-4 only."""
    policies, contracts = [], []
    for r, x in insights.active_documents():
        entry = {"vendor": x.vendor, "item": x.item, "last4": x.account_last4, "renews": x.dates.renewal or x.dates.end,
                 "contact": household.contact(x.vendor), "doc_id": r["id"]}
        if x.doc_type == "policy":
            policies.append(entry)
        elif x.doc_type in ("contract", "subscription"):
            contracts.append(entry)
    return {"household": config.get("household.name") or "", "address": config.get("household.address") or "",
            "members": planner.members(), "policies": policies, "contracts": contracts,
            "warranties": insights.warranty_vault(), "notes": [n for n in household.board() if n["pinned"]],
            "generated": date.today()}


# ------------------------------------------------------------------ 30 vendor timeline

def vendor_timeline(vendor: str) -> list[dict[str, Any]]:
    """Everything that happened with one vendor, newest first: documents, price checks, alerts, payments, bank."""
    v = norm_name(vendor)
    ev = []
    for r in fdb.q("SELECT id, name, ingested_at, extraction FROM documents WHERE extraction IS NOT NULL"):
        x = extract.Extraction.model_validate_json(r["extraction"])
        if norm_name(x.vendor) == v:
            when = (x.dates.issued or date.fromisoformat(r["ingested_at"][:10])).isoformat()
            ev.append({"when": when, "type": "document", "text": f"{x.doc_type}: {r['name']}"
                       + (f" · {money(x.amount.value, x.amount.currency)}" if x.amount.value is not None else ""),
                       "href": f"/doc/{r['id']}"})
    for a in fdb.q("SELECT * FROM alerts"):
        if norm_name(a["vendor"] or "") == v:
            ev.append({"when": a["created_at"][:10], "type": a["kind"], "text": a["message"], "href": "/watchers?show=all"})
    for p in fdb.q("SELECT * FROM price_snapshots WHERE price IS NOT NULL"):
        if norm_name(p["vendor"]) == v:
            ev.append({"when": p["fetched_at"][:10], "type": "price check",
                       "text": f"{p['plan']}: {money(p['price'], p['currency'] or loc.home_currency())}", "href": None})
    for p in planner.payments():
        if norm_name(p["vendor"]) == v:
            ev.append({"when": p["paid_on"], "type": "payment", "text": money(p["amount"], p["currency"]), "href": None})
    from . import bank

    for t in fdb.q("SELECT * FROM transactions"):
        if bank.vendor_hit(vendor, t["description"]):
            ev.append({"when": t["posted_on"], "type": "bank", "text": f"{t['description'][:60]} "
                       f"{money(t['amount'], t['currency'])}", "href": "/bank"})
    return sorted(ev, key=lambda e: e["when"], reverse=True)


# ------------------------------------------------------------------ 37 reminder preview

def nudge_preview(days: int = 7, today: date | None = None) -> list[dict[str, Any]]:
    """Which daily reminders will go out over the next `days` days (and to whom)."""
    today = today or date.today()
    out = []
    for i in range(days):
        d = today + timedelta(days=i)
        for row in planner.due_nudges(d):
            out.append({"send_on": d, "deadline": row.date, "label": row.label, "days_before": row.days_left,
                        "assignee": getattr(row, "assignee", None)})
    return out
