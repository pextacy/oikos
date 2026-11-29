"""Money views computed from the documents: categories, budgets, a 12-month forecast, savings, anomalies.

All arithmetic happens here, in code, on extracted (and corrected) amounts. Nothing is asked of an LLM.

Currencies are global: every figure is shown in the household's home currency (`locale.home_currency`,
or the country's currency). Other currencies are converted with oikos/fx.py (live reference rates)
when it is installed, else with rates the household set in config `fx` ({"EUR": 1.08} = 1 EUR in home
currency). An amount that can't be converted is never silently summed as if it were home currency:
it is reported separately, per currency ("unconverted").
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from typing import Any

from . import config, docmeta, extract, featdb as fdb, planner, store
from . import locale as loc
from .fmt import money


# ------------------------------------------------------------------ currency

def base_currency() -> str:
    return loc.home_currency()


def manual_rates() -> dict[str, float]:
    """Household-set rates: units of home currency per 1 unit of the currency."""
    out = {}
    for k, v in (config.get("fx") or {}).items():
        try:
            out[str(k).upper()] = float(v)
        except (TypeError, ValueError):
            continue
    return out


def _fx_module():
    try:
        from . import fx  # home-currency conversion with live rates, when that module is installed
        return fx
    except ImportError:
        return None


def to_base(amount: float | None, currency: str | None) -> float | None:
    """Amount in home currency, or None when no rate is known for `currency`."""
    if amount is None:
        return None
    base = base_currency()
    cur = (currency or base).upper()
    if cur == base:
        return round(float(amount), 2)
    fx = _fx_module()
    if fx is not None:
        for name in ("to_home", "convert"):
            fn = getattr(fx, name, None)
            if fn is None:
                continue
            try:
                v = fn(amount, cur) if name == "to_home" else fn(amount, cur, base)
                if isinstance(v, tuple):
                    v = v[0]
                if isinstance(v, (int, float)):
                    return round(float(v), 2)
            except Exception:
                pass
    r = manual_rates()
    if cur in r:
        return round(amount * r[cur] / r.get(base, 1.0), 2)
    return None


def add_unconverted(bucket: dict[str, float], amount: float | None, currency: str | None) -> None:
    if amount is not None:
        cur = (currency or base_currency()).upper()
        bucket[cur] = round(bucket.get(cur, 0.0) + amount, 2)


def money_list(bucket: dict[str, float]) -> str:
    """{'JPY': 1200, 'CHF': 12.5} -> '¥1,200 + CHF 12.50'."""
    return " + ".join(money(v, c) for c, v in sorted(bucket.items()))


def monthly_equivalent(x: extract.Extraction) -> float | None:
    """Monthly cost in the document's own currency."""
    if x.amount.value is None:
        return None
    if x.period == "monthly":
        return x.amount.value
    if x.period == "yearly":
        return x.amount.value / 12
    if x.period == "unknown" and x.doc_type == "bill":
        return x.amount.value  # utility bills without a stated period are almost always monthly
    return None


# ------------------------------------------------------------------ recurring costs

def active_documents() -> list[tuple[dict[str, Any], extract.Extraction]]:
    out = []
    for r in fdb.q("""SELECT * FROM documents WHERE status='ingested' AND extraction IS NOT NULL
                        AND COALESCE(archived,0)=0 AND duplicate_of IS NULL ORDER BY name"""):
        out.append((dict(r), extract.Extraction.model_validate_json(r["extraction"])))
    return out


def recurring() -> list[dict[str, Any]]:
    """One row per document that costs money every month or year, latest bill per vendor only."""
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for r, x in active_documents():
        if x.doc_type not in ("bill", "subscription", "contract", "policy"):
            continue
        m = monthly_equivalent(x)
        if m is None:
            continue
        key = (x.vendor.lower(), x.doc_type if x.doc_type != "bill" else "bill")
        when = (x.dates.issued or x.dates.due or date.min).isoformat()
        row = {"doc_id": r["id"], "name": r["name"], "vendor": x.vendor, "item": x.item, "doc_type": x.doc_type,
               "category": r["category"] or docmeta.categorize(x, r["text"] or ""), "period": x.period,
               "amount": x.amount.value, "currency": x.amount.currency, "monthly": round(m, 2),
               "monthly_base": to_base(m, x.amount.currency), "when": when, "x": x}
        # Several bills from the same vendor are the same cost at different times: keep the latest.
        if key not in rows or when > rows[key]["when"]:
            rows[key] = row
    return sorted(rows.values(), key=lambda r: (-(r["monthly_base"] or 0), r["vendor"]))


def by_category() -> list[dict[str, Any]]:
    cats: dict[str, dict[str, Any]] = {}
    for r in recurring():
        c = cats.setdefault(r["category"], {"category": r["category"], "monthly": 0.0, "items": [], "unconverted": {}})
        if r["monthly_base"] is None:
            add_unconverted(c["unconverted"], r["monthly"], r["currency"])
        else:
            c["monthly"] = round(c["monthly"] + r["monthly_base"], 2)
        c["items"].append(r)
    total = sum(c["monthly"] for c in cats.values()) or 1.0
    out = sorted(cats.values(), key=lambda c: -c["monthly"])
    for c in out:
        c["share"] = round(c["monthly"] / total, 3)
        c["yearly"] = round(c["monthly"] * 12, 2)
    return out


def total_monthly() -> float:
    """Recurring monthly cost in home currency (convertible amounts only; see unconverted_monthly)."""
    return round(sum(r["monthly_base"] or 0 for r in recurring()), 2)


def unconverted_monthly() -> dict[str, float]:
    out: dict[str, float] = {}
    for r in recurring():
        if r["monthly_base"] is None:
            add_unconverted(out, r["monthly"], r["currency"])
    return out


# ------------------------------------------------------------------ budgets

def set_budget(category: str, monthly_limit: float | None) -> None:
    if category not in docmeta.CATEGORIES:
        raise ValueError(f"unknown category '{category}'")
    if monthly_limit is None:
        fdb.run("DELETE FROM budgets WHERE category=?", (category,))
        return
    if monthly_limit < 0:
        raise ValueError("a budget can't be negative")
    fdb.run("INSERT INTO budgets(category, monthly_limit) VALUES (?,?) ON CONFLICT(category) DO UPDATE SET "
              "monthly_limit=excluded.monthly_limit", (category, float(monthly_limit)))
    store.event("budget", f"budget for {category}: {money(monthly_limit, base_currency())} a month")


def budgets() -> dict[str, float]:
    return {r["category"]: r["monthly_limit"] for r in fdb.q("SELECT * FROM budgets")}


def budget_status() -> list[dict[str, Any]]:
    cats = by_category()
    spent = {c["category"]: c["monthly"] for c in cats}
    unc = {c["category"]: c["unconverted"] for c in cats}
    out = []
    for cat, limit in sorted(budgets().items()):
        s = round(spent.get(cat, 0.0), 2)
        out.append({"category": cat, "limit": limit, "spent": s, "left": round(limit - s, 2), "over": s > limit + 0.004,
                    "unconverted": unc.get(cat, {}),
                    "pct": round(s / limit, 3) if limit else None})
    return out


def check_budgets() -> list[str]:
    """Raise an alert per category over budget (de-duplicated while the overspend stays the same)."""
    from . import watch

    raised = []
    cur = base_currency()
    for b in budget_status():
        if b["over"]:
            msg = (f"Your {b['category']} costs {money(b['spent'], cur)} a month, over the "
                   f"{money(b['limit'], cur)} budget by {money(b['spent'] - b['limit'], cur)}.")
            if watch._alert("over_budget", b["category"], msg, {"sig": f"{b['spent']:.2f}/{b['limit']:.2f}",
                                                                "spent": b["spent"], "limit": b["limit"]}):
                raised.append(b["category"])
    return raised


# ------------------------------------------------------------------ forecast

def _anniversary_month(x: extract.Extraction) -> int | None:
    for d in (x.dates.renewal, x.dates.due, x.dates.end, x.dates.issued):
        if d:
            return d.month
    return None


def forecast(months: int = 12, today: date | None = None) -> list[dict[str, Any]]:
    """Expected outgoings per calendar month, from recurring documents plus reminders with an amount."""
    today = today or date.today()
    first = today.replace(day=1)
    slots = []
    for i in range(months):
        m = planner.add_months(first, i)
        slots.append({"month": m.strftime("%Y-%m"), "label": m.strftime("%b %Y"), "total": 0.0, "items": [],
                      "unconverted": {}})
    index = {s["month"]: s for s in slots}
    for r in recurring():
        x: extract.Extraction = r["x"]
        if r["period"] == "yearly":
            am = _anniversary_month(x)
            amount = to_base(x.amount.value, x.amount.currency)
            for s in slots:
                if am and int(s["month"][5:]) == am:
                    s["items"].append({"vendor": r["vendor"], "amount": amount, "why": "yearly",
                                       "original": (x.amount.value, x.amount.currency)})
        else:
            for s in slots:
                s["items"].append({"vendor": r["vendor"], "amount": r["monthly_base"], "why": "monthly",
                                   "original": (r["monthly"], r["currency"])})
    last = planner.add_months(first, months) - timedelta(days=1)
    for rem in planner.reminders():
        if rem["amount"] is None:
            continue
        for d in planner.occurrences(date.fromisoformat(rem["date"]), rem["repeat"], first, last):
            s = index.get(d.strftime("%Y-%m"))
            if s:
                s["items"].append({"vendor": rem["vendor"] or rem["title"], "amount": to_base(rem["amount"], rem["currency"]),
                                   "why": "reminder", "original": (rem["amount"], rem["currency"])})
    for s in slots:
        s["total"] = round(sum(i["amount"] for i in s["items"] if i["amount"] is not None), 2)
        for i in s["items"]:
            if i["amount"] is None:
                add_unconverted(s["unconverted"], *i["original"])
    return slots


# ------------------------------------------------------------------ savings

def record_cancellation(doc_id: str, when: date | None = None) -> dict[str, Any]:
    """'I cancelled this.' Logs the monthly saving, archives the document and clears its open deadlines."""
    row = docmeta.get_row(doc_id)
    if not row.get("extraction"):
        raise ValueError("this document has no extracted amount")
    x = extract.Extraction.model_validate_json(row["extraction"])
    m = monthly_equivalent(x)
    if m is None:
        raise ValueError("no monthly or yearly amount on this document, so there's no saving to record")
    when = when or date.today()
    sid = fdb.run("INSERT INTO savings(doc_id, vendor, item, monthly, currency, cancelled_on) VALUES (?,?,?,?,?,?)",
                    (doc_id, x.vendor, x.item, round(m, 2), x.amount.currency, when.isoformat()))
    for o in fdb.q("SELECT kind, date FROM obligations WHERE doc_id=?", (doc_id,)):
        planner.set_state(planner.make_key(doc_id, o["kind"], date.fromisoformat(o["date"])), "done",
                              note="cancelled")
    docmeta.set_archived(doc_id, True)
    store.event("savings", f"cancelled {x.vendor}: saving {money(m, x.amount.currency)} a month")
    return {"id": sid, "vendor": x.vendor, "monthly": round(m, 2), "currency": x.amount.currency}


def undo_cancellation(saving_id: int) -> None:
    r = fdb.one("SELECT * FROM savings WHERE id=?", (saving_id,))
    if not r:
        raise KeyError(saving_id)
    fdb.run("DELETE FROM savings WHERE id=?", (saving_id,))
    if r["doc_id"]:
        fdb.run("DELETE FROM deadline_state WHERE key LIKE ? AND note='cancelled'", (f"{r['doc_id']}|%",))
        try:
            docmeta.set_archived(r["doc_id"], False)
        except KeyError:
            pass


def savings_summary(today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    items, monthly, so_far = [], 0.0, 0.0
    unconverted: dict[str, float] = {}
    for r in fdb.q("SELECT * FROM savings ORDER BY cancelled_on DESC, id DESC"):
        mb = to_base(r["monthly"], r["currency"])
        days = max(0, (today - date.fromisoformat(r["cancelled_on"])).days)
        own_saved = round(r["monthly"] * days / 30.44, 2)
        saved = round(mb * days / 30.44, 2) if mb is not None else None
        items.append({**dict(r), "monthly_base": mb, "saved": saved, "saved_own": own_saved, "days": days})
        if mb is None:
            add_unconverted(unconverted, own_saved, r["currency"])
            continue
        monthly += mb
        so_far += saved
    return {"items": items, "monthly": round(monthly, 2), "yearly": round(monthly * 12, 2), "so_far": round(so_far, 2),
            "currency": base_currency(), "unconverted_so_far": unconverted}


# ------------------------------------------------------------------ anomalies

def check_bill_anomaly(doc_id: str) -> dict[str, Any] | None:
    """Alert when a bill is much higher than this vendor's earlier bills on file."""
    from . import watch

    row = docmeta.get_row(doc_id)
    if not row.get("extraction") or row.get("duplicate_of"):
        return None
    x = extract.Extraction.model_validate_json(row["extraction"])
    if x.doc_type != "bill" or x.amount.value is None or not x.vendor:
        return None
    mine = x.dates.issued or x.dates.due
    previous = []
    for r in fdb.q("""SELECT id, extraction FROM documents WHERE id != ? AND status='ingested' AND extraction IS NOT NULL
                        AND duplicate_of IS NULL""", (doc_id,)):
        y = extract.Extraction.model_validate_json(r["extraction"])
        if y.doc_type != "bill" or y.vendor.lower() != x.vendor.lower() or y.amount.value is None:
            continue
        theirs = y.dates.issued or y.dates.due
        if mine and theirs and theirs >= mine:
            continue  # only compare against earlier bills
        # Compare in the bill's own currency; convert only when the earlier bill used another one.
        if y.amount.currency == x.amount.currency:
            previous.append(y.amount.value)
        else:
            a, b = to_base(y.amount.value, y.amount.currency), to_base(1.0, x.amount.currency)
            if a is not None and b:
                previous.append(a / b)
    if not previous:
        return None
    avg = sum(previous) / len(previous)
    pct = float(config.get("insights.anomaly_pct", 20) or 20)
    now = x.amount.value
    if avg > 0 and now > avg * (1 + pct / 100):
        up = (now - avg) / avg * 100
        msg = (f"{x.vendor} billed {money(x.amount.value, x.amount.currency)} on {row['name']}, {up:.0f}% above your "
               f"average of {money(avg, x.amount.currency)} over {len(previous)} earlier bill(s).")
        watch._alert("bill_spike", x.vendor, msg, {"sig": f"{doc_id}:{x.amount.value}", "doc_id": doc_id,
                                                   "avg": round(avg, 2), "amount": x.amount.value})
        return {"vendor": x.vendor, "amount": x.amount.value, "average": round(avg, 2), "pct": round(up, 1)}
    return None


# ------------------------------------------------------------------ vendors

def vendors() -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for r, x in active_documents():
        if not x.vendor:
            continue
        v = seen.setdefault(x.vendor.lower(), {"vendor": x.vendor, "documents": 0, "monthly": 0.0})
        v["documents"] += 1
    for r in recurring():
        seen.setdefault(r["vendor"].lower(), {"vendor": r["vendor"], "documents": 0, "monthly": 0.0})
        seen[r["vendor"].lower()]["monthly"] = round(seen[r["vendor"].lower()]["monthly"] + (r["monthly_base"] or 0), 2)
    return sorted(seen.values(), key=lambda v: v["vendor"].lower())


def price_history(vendor: str) -> list[dict[str, Any]]:
    return [dict(r) for r in fdb.q("""SELECT plan, price, currency, via, fetched_at FROM price_snapshots
                                        WHERE lower(vendor)=lower(?) AND price IS NOT NULL ORDER BY id""", (vendor,))]


def sparkline_svg(points: list[float], width: int = 260, height: int = 56) -> str:
    """A tiny inline SVG line of prices; empty string when there's nothing to draw."""
    if not points:
        return ""
    lo, hi = min(points), max(points)
    span = (hi - lo) or 1.0
    pad = 6
    n = len(points)
    xs = [pad + (width - 2 * pad) * (i / (n - 1) if n > 1 else 0.5) for i in range(n)]
    ys = [height - pad - (height - 2 * pad) * ((p - lo) / span if hi != lo else 0.5) for p in points]
    path = " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, ys))
    dots = "".join(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.5"><title>{p:.2f}</title></circle>'
                   for x, y, p in zip(xs, ys, points))
    return (f'<svg class="spark" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" '
            f'aria-label="price history from {points[0]:.2f} to {points[-1]:.2f}">'
            f'<polyline fill="none" stroke="currentColor" stroke-width="2" points="{path}"/>{dots}</svg>')


def vendor_overview(vendor: str, today: date | None = None) -> dict[str, Any]:
    docs = [(r, x) for r, x in active_documents() if x.vendor.lower() == vendor.lower()]
    deadlines = [d for d in planner.table(today=today) if d.vendor.lower() == vendor.lower()]
    alerts = [dict(a) | {"data": json.loads(a["data"] or "{}")}
              for a in fdb.q("SELECT * FROM alerts WHERE lower(vendor)=lower(?) ORDER BY id DESC LIMIT 30", (vendor,))]
    hist = price_history(vendor)
    by_plan: dict[str, list[dict[str, Any]]] = {}
    for h in hist:
        by_plan.setdefault(h["plan"] or "", []).append(h)
    charts = [{"plan": p, "points": hs, "svg": sparkline_svg([h["price"] for h in hs]),
               "first": hs[0]["price"], "last": hs[-1]["price"], "currency": hs[-1]["currency"]}
              for p, hs in by_plan.items()]
    rec = [r for r in recurring() if r["vendor"].lower() == vendor.lower()]
    name = docs[0][1].vendor if docs else (rec[0]["vendor"] if rec else vendor)
    return {"vendor": name, "documents": [{"id": r["id"], "name": r["name"], "x": x, "category": r["category"]}
                                          for r, x in docs],
            "deadlines": deadlines, "alerts": alerts, "charts": charts,
            "monthly": round(sum(r["monthly_base"] or 0 for r in rec), 2), "currency": base_currency(),
            "unconverted": {c: v for r in rec if r["monthly_base"] is None for c, v in [(r["currency"], r["monthly"])]}}


# ------------------------------------------------------------------ warranty vault

def warranty_vault(today: date | None = None) -> list[dict[str, Any]]:
    """Every warranty with how much cover is left. Expired ones stay visible (greyed) for reference."""
    today = today or date.today()
    out = []
    for r, x in active_documents():
        if x.doc_type != "warranty" or not x.dates.warranty_end:
            continue
        start, end = x.dates.issued, x.dates.warranty_end
        total = (end - start).days if start and end > start else None
        left = (end - today).days
        pct = max(0.0, min(1.0, left / total)) if total else None
        state = "expired" if left < 0 else ("ending" if left <= 60 else "active")
        out.append({"doc_id": r["id"], "name": r["name"], "link": r["link"], "vendor": x.vendor, "item": x.item,
                    "price": x.amount.value, "currency": x.amount.currency, "start": start, "end": end,
                    "days_left": left, "pct_left": round(pct, 3) if pct is not None else None, "state": state})
    return sorted(out, key=lambda w: (w["state"] == "expired", w["end"]))


# ------------------------------------------------------------------ subscription audit

# Usage lines in several languages (matched on folded text): "Hours streamed: 0", "Besuche in den letzten
# 60 Tagen: 2", "Visites ce mois-ci : 3", "Horas reproducidas: 12", "Ore di ascolto: 5".
_USAGE = re.compile(
    r"(?P<what>hours? (?:streamed|used|listened|watched)|minutes? (?:used|streamed)|visits?|sessions?|logins?|"
    r"check-?ins?|stunden(?: gestreamt| genutzt)?|besuche|heures(?: de visionnage| regardees)?|visites|seances|"
    r"horas(?: reproducidas| vistas)?|visitas|sesiones|ore(?: di ascolto| di visione)?|visite|accessi|uren|bezoeken)"
    r"(?P<span>[^\n:]*)?\s*:\s*(?P<n>\d+(?:[.,]\d+)?)", re.I)
_SPAN_DAYS = re.compile(r"(\d+)\s*(?:days?|tage?n?|jours?|dias?|giorni|dagen)")


def usage_of(text: str) -> dict[str, Any] | None:
    folded = loc.fold(text or "")
    m = _USAGE.search(folded)
    if not m:
        return None
    span = (m.group("span") or "").strip()
    days = 30
    dm = _SPAN_DAYS.search(span)
    if dm:
        days = int(dm.group(1))
    unit = m.group("what").lower()
    return {"unit": unit, "count": float(m.group("n").replace(",", ".")), "days": days,
            "evidence": m.group(0).strip()}


def subscription_audit() -> list[dict[str, Any]]:
    """Cost per use for subscriptions that report usage; ranked from worst value (cancel first) to best."""
    out = []
    for r in recurring():
        if r["doc_type"] != "subscription":
            continue
        row = docmeta.get_row(r["doc_id"])
        u = usage_of(row.get("text") or "")
        # Cost per use in home currency when convertible, else in the subscription's own currency.
        monthly = r["monthly_base"] if r["monthly_base"] is not None else r["monthly"]
        cur = base_currency() if r["monthly_base"] is not None else r["currency"]
        if u is None:
            out.append({**{k: v for k, v in r.items() if k != "x"}, "usage": None, "per_use": None,
                        "verdict": "no usage data", "per_use_currency": cur})
            continue
        per_month = u["count"] * 30 / u["days"] if u["days"] else u["count"]
        per_use = round(monthly / per_month, 2) if per_month > 0 else None
        # Value bands relative to the monthly price, so they mean the same in any currency:
        # more than a sixth of the price per use is poor, more than a thirtieth is fair.
        share = (per_use / monthly) if per_use is not None and monthly else None
        verdict = ("unused: cancel" if per_month == 0 else "poor value" if share and share > 1 / 6 else
                   "fair" if share and share > 1 / 30 else "good value")
        out.append({**{k: v for k, v in r.items() if k != "x"}, "usage": u, "uses_per_month": round(per_month, 1),
                    "per_use": per_use, "per_use_currency": cur, "verdict": verdict})
    rank = {"unused: cancel": 0, "poor value": 1, "fair": 2, "good value": 3, "no usage data": 4}
    return sorted(out, key=lambda a: (rank[a["verdict"]], -(a["per_use"] or 0), -(a["monthly_base"] or 0)))


# ------------------------------------------------------------------ year in review

def year_in_review(year: int) -> dict[str, Any]:
    """Bills dated in a year, the recurring run-rate, warranties and savings: one page per year."""
    bills, by_vendor, unconverted = [], {}, {}
    for r, x in active_documents() + [(dict(a), extract.Extraction.model_validate_json(a["extraction"]))
                                      for a in fdb.q("SELECT * FROM documents WHERE archived=1 AND extraction IS NOT NULL")]:
        when = x.dates.issued or x.dates.due
        if x.doc_type == "bill" and x.amount.value is not None and when and when.year == year:
            amt = to_base(x.amount.value, x.amount.currency)
            bills.append({"doc_id": r["id"], "name": r["name"], "vendor": x.vendor, "date": when, "amount": amt,
                          "original": money(x.amount.value, x.amount.currency)})
            if amt is None:
                add_unconverted(unconverted, x.amount.value, x.amount.currency)
            else:
                by_vendor[x.vendor] = round(by_vendor.get(x.vendor, 0) + amt, 2)
    docs_added = fdb.one("SELECT COUNT(*) n FROM documents WHERE substr(ingested_at,1,4)=?", (str(year),))["n"]
    saved = [s for s in savings_summary(date(year, 12, 31))["items"] if s["cancelled_on"][:4] <= str(year)]
    warranties_ending = [w for w in warranty_vault() if w["end"].year == year]
    cats = by_category()
    return {"year": year, "bills": sorted(bills, key=lambda b: b["date"]), "bills_total": round(sum(b["amount"] for b in bills if b["amount"] is not None), 2),
            "unconverted": unconverted,
            "by_vendor": sorted(by_vendor.items(), key=lambda kv: -kv[1]), "run_rate_monthly": total_monthly(),
            "run_rate_yearly": round(total_monthly() * 12, 2), "categories": cats, "documents_added": docs_added,
            "warranties_ending": warranties_ending, "cancelled": saved, "currency": base_currency()}
