"""The household register: things you own, their upkeep, who to call, shared notes, goals, income, and who pays what.

All amounts keep their own currency and are converted to the home currency only for totals (insights.to_base);
an amount without a known rate is reported per currency, never mixed in.
Deleting anything here moves it to the trash (deleted_at); it can be restored or purged.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from typing import Any

from . import docmeta, extract, featdb as fdb, insights, planner, store
from . import locale as loc
from .fmt import money, norm_name

ASSET_CATEGORIES = ["appliance", "electronics", "vehicle", "furniture", "home", "tools", "jewellery", "other"]
PERIODS = {"weekly": 52 / 12, "fortnightly": 26 / 12, "monthly": 1.0, "quarterly": 1 / 3, "yearly": 1 / 12}
TRASHABLE = {"assets": "name", "maintenance": "task", "board": "text", "goals": "name", "income": "name",
             "trials": "vendor", "offers": "vendor"}


def _cur(c: str | None) -> str:
    c = (c or "").strip()
    if not c:
        return loc.home_currency()
    return docmeta.clean_override_value("amount.currency", c)


def _day(s: Any, field: str) -> str | None:
    if s in (None, ""):
        return None
    if isinstance(s, date):
        return s.isoformat()
    try:
        return date.fromisoformat(str(s).strip()).isoformat()
    except ValueError:
        raise ValueError(f"{field}: use YYYY-MM-DD")


def _last4(s: str | None) -> str | None:
    digits = re.sub(r"[^0-9A-Za-z]", "", s or "")
    return digits[-4:] if len(digits) >= 4 else (digits or None)


def _alive(table: str) -> str:
    return f"SELECT * FROM {table} WHERE deleted_at IS NULL"


# ------------------------------------------------------------------ 1-3 assets, warranty link, return window

def add_asset(name: str, category: str = "other", vendor: str = "", purchased_on: Any = None, price: float | None = None,
              currency: str | None = None, serial: str = "", location: str = "", warranty_doc_id: str | None = None,
              return_days: int | None = None, return_by: Any = None, notes: str = "") -> int:
    if not name.strip():
        raise ValueError("an item needs a name")
    if category not in ASSET_CATEGORIES:
        raise ValueError(f"category must be one of {', '.join(ASSET_CATEGORIES)}")
    if price is not None and price < 0:
        raise ValueError("price can't be negative")
    bought = _day(purchased_on, "purchased on")
    rb = _day(return_by, "return by")
    if rb is None and return_days and bought:
        rb = (date.fromisoformat(bought) + timedelta(days=int(return_days))).isoformat()
    if warranty_doc_id:
        docmeta.get_row(warranty_doc_id)
    aid = fdb.run("""INSERT INTO assets(name, category, vendor, purchased_on, price, currency, serial_last4, location,
                     warranty_doc_id, return_by, notes, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (name.strip()[:120], category, vendor.strip()[:80] or None, bought, price, _cur(currency),
                   _last4(serial), location.strip()[:80] or None, warranty_doc_id, rb, notes.strip()[:2000] or None,
                   store.now()))
    store.event("asset", f"added {name.strip()}")
    return aid


def update_asset(aid: int, **fields: Any) -> None:
    allowed = {"name", "category", "vendor", "purchased_on", "price", "currency", "location", "warranty_doc_id",
               "return_by", "notes"}
    sets, vals = [], []
    for k, v in fields.items():
        if k not in allowed:
            raise KeyError(k)
        if k in ("purchased_on", "return_by"):
            v = _day(v, k)
        if k == "currency":
            v = _cur(v)
        if k == "category" and v not in ASSET_CATEGORIES:
            raise ValueError("unknown category")
        if k == "warranty_doc_id" and v:
            docmeta.get_row(v)
        sets.append(f"{k}=?")
        vals.append(v if v != "" else None)
    if sets:
        fdb.run(f"UPDATE assets SET {', '.join(sets)} WHERE id=?", (*vals, aid))


def assets(include_deleted: bool = False, today: date | None = None) -> list[dict[str, Any]]:
    today = today or date.today()
    out = []
    for r in fdb.q("SELECT * FROM assets" + ("" if include_deleted else " WHERE deleted_at IS NULL") + " ORDER BY name"):
        a = dict(r)
        a["warranty"] = None
        if a["warranty_doc_id"]:
            try:
                row = docmeta.get_row(a["warranty_doc_id"])
                x = extract.Extraction.model_validate_json(row["extraction"]) if row.get("extraction") else None
                end = x.dates.warranty_end if x else None
                a["warranty"] = {"doc_id": row["id"], "name": row["name"], "end": end,
                                 "days_left": (end - today).days if end else None}
            except KeyError:
                pass
        rb = date.fromisoformat(a["return_by"]) if a["return_by"] else None
        a["return_days_left"] = (rb - today).days if rb else None
        out.append(a)
    return out


def suggest_warranties(aid: int) -> list[dict[str, Any]]:
    """Warranty documents that look like this item (same vendor, or item words in common), best first."""
    a = fdb.one("SELECT * FROM assets WHERE id=?", (aid,))
    if not a:
        raise KeyError(aid)
    want = set(norm_name(f"{a['name']} {a['vendor'] or ''}").split()) - {"the", "and"}
    out = []
    for r, x in insights.active_documents():
        if x.doc_type != "warranty":
            continue
        have = set(norm_name(f"{x.item} {x.vendor}").split())
        score = len(want & have) + (2 if a["vendor"] and norm_name(a["vendor"]) == norm_name(x.vendor) else 0)
        if score:
            out.append({"doc_id": r["id"], "name": r["name"], "vendor": x.vendor, "item": x.item, "score": score,
                        "end": x.dates.warranty_end})
    return sorted(out, key=lambda s: -s["score"])


def auto_link_warranty(aid: int) -> str | None:
    s = suggest_warranties(aid)
    if s and s[0]["score"] >= 2:
        update_asset(aid, warranty_doc_id=s[0]["doc_id"])
        return s[0]["doc_id"]
    return None


def inventory_value() -> dict[str, Any]:
    """Purchase value of everything you own (home currency), per category. For insurance and moving."""
    by_cat: dict[str, float] = {}
    unconverted: dict[str, float] = {}
    for a in assets():
        if a["price"] is None:
            continue
        v = insights.to_base(a["price"], a["currency"])
        if v is None:
            insights.add_unconverted(unconverted, a["price"], a["currency"])
        else:
            by_cat[a["category"]] = round(by_cat.get(a["category"], 0) + v, 2)
    return {"total": round(sum(by_cat.values()), 2), "by_category": sorted(by_cat.items(), key=lambda kv: -kv[1]),
            "unconverted": unconverted, "currency": insights.base_currency()}


# ------------------------------------------------------------------ 4-5 maintenance schedules and log

def add_maintenance(task: str, interval_months: int, asset_id: int | None = None, last_done: Any = None,
                    notes: str = "") -> int:
    if not task.strip():
        raise ValueError("a maintenance task needs a name")
    if not 1 <= int(interval_months) <= 240:
        raise ValueError("interval must be 1-240 months")
    if asset_id is not None and not fdb.one("SELECT 1 FROM assets WHERE id=?", (asset_id,)):
        raise KeyError(asset_id)
    return fdb.run("INSERT INTO maintenance(asset_id, task, interval_months, last_done, notes, created_at) VALUES (?,?,?,?,?,?)",
                   (asset_id, task.strip()[:120], int(interval_months), _day(last_done, "last done"),
                    notes.strip()[:500] or None, store.now()))


def maintenance(today: date | None = None) -> list[dict[str, Any]]:
    today = today or date.today()
    names = {r["id"]: r["name"] for r in fdb.q("SELECT id, name FROM assets")}
    out = []
    for r in fdb.q(_alive("maintenance") + " ORDER BY task"):
        m = dict(r)
        base = date.fromisoformat(m["last_done"]) if m["last_done"] else None
        m["next_due"] = planner.add_months(base, m["interval_months"]) if base else today
        m["days_left"] = (m["next_due"] - today).days
        m["asset"] = names.get(m["asset_id"])
        m["log"] = [dict(x) for x in fdb.q("SELECT * FROM maintenance_log WHERE maintenance_id=? ORDER BY done_on DESC",
                                          (m["id"],))]
        out.append(m)
    return sorted(out, key=lambda m: m["next_due"])


def log_maintenance(mid: int, done_on: Any = None, cost: float | None = None, currency: str | None = None,
                    note: str = "") -> int:
    if not fdb.one("SELECT 1 FROM maintenance WHERE id=?", (mid,)):
        raise KeyError(mid)
    when = _day(done_on, "done on") or date.today().isoformat()
    lid = fdb.run("INSERT INTO maintenance_log(maintenance_id, done_on, cost, currency, note, created_at) VALUES (?,?,?,?,?,?)",
                  (mid, when, cost, _cur(currency) if cost is not None else None, note.strip()[:300] or None, store.now()))
    last = fdb.one("SELECT MAX(done_on) d FROM maintenance_log WHERE maintenance_id=?", (mid,))["d"]
    fdb.run("UPDATE maintenance SET last_done=? WHERE id=?", (last, mid))
    store.event("maintenance", f"maintenance #{mid} done on {when}")
    return lid


def maintenance_costs(year: int | None = None) -> dict[str, Any]:
    total, unconverted = 0.0, {}
    for r in fdb.q("SELECT * FROM maintenance_log WHERE cost IS NOT NULL"):
        if year and not r["done_on"].startswith(str(year)):
            continue
        v = insights.to_base(r["cost"], r["currency"])
        if v is None:
            insights.add_unconverted(unconverted, r["cost"], r["currency"])
        else:
            total += v
    return {"total": round(total, 2), "unconverted": unconverted, "currency": insights.base_currency()}


# ------------------------------------------------------------------ 29 vendor contact book

def set_contact(vendor: str, phone: str = "", email: str = "", website: str = "", portal: str = "",
                customer_no: str = "", notes: str = "") -> None:
    v = vendor.strip()
    if not v:
        raise ValueError("which vendor?")
    for label, url in (("website", website), ("portal", portal)):
        if url and not re.match(r"^https?://", url.strip()):
            raise ValueError(f"{label} must start with http:// or https://")
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email.strip()):
        raise ValueError("that email address doesn't look right")
    fdb.run("""INSERT INTO contacts(vendor, phone, email, website, portal, customer_last4, notes, updated_at)
               VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(vendor) DO UPDATE SET phone=excluded.phone, email=excluded.email,
               website=excluded.website, portal=excluded.portal, customer_last4=excluded.customer_last4,
               notes=excluded.notes, updated_at=excluded.updated_at""",
            (v[:80], phone.strip()[:40] or None, email.strip()[:120] or None, website.strip()[:300] or None,
             portal.strip()[:300] or None, _last4(customer_no), notes.strip()[:1000] or None, store.now()))


def contact(vendor: str) -> dict[str, Any] | None:
    for r in fdb.q("SELECT * FROM contacts"):
        if norm_name(r["vendor"]) == norm_name(vendor):
            return dict(r)
    return None


def contacts() -> list[dict[str, Any]]:
    """Every vendor you deal with, with whatever contact details are on file (account numbers: last 4 only)."""
    have = {norm_name(r["vendor"]): dict(r) for r in fdb.q("SELECT * FROM contacts")}
    out = []
    for v in insights.vendors():
        c = have.pop(norm_name(v["vendor"]), None) or {"vendor": v["vendor"]}
        out.append({**c, "vendor": v["vendor"], "documents": v["documents"]})
    out += list(have.values())
    return sorted(out, key=lambda c: c["vendor"].lower())


def delete_contact(vendor: str) -> None:
    fdb.run("DELETE FROM contacts WHERE vendor=?", (vendor,))


# ------------------------------------------------------------------ 35 notes board

def post_note(text: str, author: str = "", pinned: bool = False) -> int:
    if not text.strip():
        raise ValueError("empty note")
    return fdb.run("INSERT INTO board(text, pinned, author, created_at) VALUES (?,?,?,?)",
                   (text.strip()[:2000], int(pinned), author.strip()[:40] or None, store.now()))


def pin_note(nid: int, pinned: bool = True) -> None:
    fdb.run("UPDATE board SET pinned=? WHERE id=?", (int(pinned), nid))


def board() -> list[dict[str, Any]]:
    return [dict(r) for r in fdb.q(_alive("board") + " ORDER BY pinned DESC, id DESC")]


# ------------------------------------------------------------------ 10-11 savings goals

def add_goal(name: str, target: float, currency: str | None = None, target_date: Any = None) -> int:
    if not name.strip():
        raise ValueError("a goal needs a name")
    if target is None or target <= 0:
        raise ValueError("a goal needs a positive target")
    return fdb.run("INSERT INTO goals(name, target, currency, target_date, created_at) VALUES (?,?,?,?,?)",
                   (name.strip()[:80], float(target), _cur(currency), _day(target_date, "target date"), store.now()))


def contribute(goal_id: int, amount: float, on_date: Any = None, member: str = "", note: str = "") -> int:
    if not fdb.one("SELECT 1 FROM goals WHERE id=? AND deleted_at IS NULL", (goal_id,)):
        raise KeyError(goal_id)
    if amount is None or amount == 0:
        raise ValueError("amount can't be zero")
    return fdb.run("INSERT INTO goal_contributions(goal_id, amount, on_date, member, note, created_at) VALUES (?,?,?,?,?,?)",
                   (goal_id, float(amount), _day(on_date, "date") or date.today().isoformat(), member.strip()[:40] or None,
                    note.strip()[:200] or None, store.now()))


def goals(today: date | None = None) -> list[dict[str, Any]]:
    """Progress per goal and what's needed per month to arrive on time (in the goal's own currency)."""
    today = today or date.today()
    out = []
    for r in fdb.q(_alive("goals") + " ORDER BY COALESCE(target_date, '9999'), name"):
        g = dict(r)
        g["saved"] = round(fdb.one("SELECT COALESCE(SUM(amount),0) s FROM goal_contributions WHERE goal_id=?",
                                   (g["id"],))["s"], 2)
        g["left"] = round(max(0.0, g["target"] - g["saved"]), 2)
        g["pct"] = round(min(1.0, g["saved"] / g["target"]), 3)
        g["monthly_needed"] = None
        g["months_left"] = None
        if g["target_date"]:
            td = date.fromisoformat(g["target_date"])
            months = max(0, (td.year - today.year) * 12 + td.month - today.month)
            g["months_left"] = months
            g["monthly_needed"] = round(g["left"] / months, 2) if months else g["left"]
            g["late"] = td < today and g["left"] > 0
        g["contributions"] = [dict(x) for x in fdb.q("SELECT * FROM goal_contributions WHERE goal_id=? ORDER BY on_date DESC",
                                                     (g["id"],))]
        out.append(g)
    return out


# ------------------------------------------------------------------ 6-7 income and net cash flow

def add_income(name: str, amount: float, period: str = "monthly", currency: str | None = None, member: str = "",
               next_date: Any = None) -> int:
    if not name.strip():
        raise ValueError("an income source needs a name")
    if amount is None or amount <= 0:
        raise ValueError("income must be positive")
    if period not in PERIODS:
        raise ValueError(f"period must be one of {', '.join(PERIODS)}")
    return fdb.run("INSERT INTO income(name, amount, currency, period, member, next_date, created_at) VALUES (?,?,?,?,?,?,?)",
                   (name.strip()[:80], float(amount), _cur(currency), period, member.strip()[:40] or None,
                    _day(next_date, "next date"), store.now()))


def income() -> list[dict[str, Any]]:
    out = []
    for r in fdb.q(_alive("income") + " ORDER BY name"):
        i = dict(r)
        i["monthly"] = round(i["amount"] * PERIODS[i["period"]], 2)
        i["monthly_base"] = insights.to_base(i["monthly"], i["currency"])
        out.append(i)
    return out


def cash_flow() -> dict[str, Any]:
    """Monthly income minus recurring costs and savings-goal needs, in home currency."""
    inc = income()
    income_total = round(sum(i["monthly_base"] for i in inc if i["monthly_base"] is not None), 2)
    unconverted: dict[str, float] = {}
    for i in inc:
        if i["monthly_base"] is None:
            insights.add_unconverted(unconverted, i["monthly"], i["currency"])
    costs = insights.total_monthly()
    goal_need = 0.0
    for g in goals():
        if g["monthly_needed"]:
            v = insights.to_base(g["monthly_needed"], g["currency"])
            goal_need += v or 0
    left = round(income_total - costs - goal_need, 2)
    return {"income": income_total, "costs": costs, "goals": round(goal_need, 2), "left": left,
            "savings_rate": round(left / income_total, 3) if income_total else None,
            "unconverted_income": unconverted, "unconverted_costs": insights.unconverted_monthly(),
            "currency": insights.base_currency()}


# ------------------------------------------------------------------ 8-9 cost sharing and settle-up

def set_share(target: str, split: dict[str, float]) -> None:
    """target: '*' (default), 'category:<name>' or 'doc:<id>'. split: member -> percent (sums to 100)."""
    if target != "*" and not re.match(r"^(category|doc):.+", target):
        raise ValueError("target must be *, category:<name> or doc:<id>")
    if target.startswith("category:") and target[9:] not in docmeta.CATEGORIES:
        raise ValueError("unknown category")
    if not split:
        fdb.run("DELETE FROM shares WHERE target=?", (target,))
        return
    known = set(planner.members())
    bad = [m for m in split if m not in known]
    if bad:
        raise ValueError(f"not household members: {', '.join(bad)}")
    total = sum(float(v) for v in split.values())
    if abs(total - 100) > 0.01 or any(float(v) < 0 for v in split.values()):
        raise ValueError(f"shares must be non-negative and add up to 100 (they add up to {total:g})")
    fdb.run("INSERT INTO shares(target, split, updated_at) VALUES (?,?,?) ON CONFLICT(target) DO UPDATE SET "
            "split=excluded.split, updated_at=excluded.updated_at",
            (target, json.dumps({k: float(v) for k, v in split.items()}), store.now()))


def shares() -> dict[str, dict[str, float]]:
    return {r["target"]: json.loads(r["split"]) for r in fdb.q("SELECT * FROM shares")}


def split_for(doc_id: str, category: str) -> dict[str, float]:
    s = shares()
    if f"doc:{doc_id}" in s:
        return s[f"doc:{doc_id}"]
    if f"category:{category}" in s:
        return s[f"category:{category}"]
    if "*" in s:
        return s["*"]
    m = planner.members()
    return {x: 100 / len(m) for x in m} if m else {}


def who_pays() -> dict[str, Any]:
    """Each member's monthly share of the recurring costs (home currency)."""
    per: dict[str, float] = {}
    lines = []
    for r in insights.recurring():
        if r["monthly_base"] is None:
            continue
        split = split_for(r["doc_id"], r["category"])
        for m, pct in split.items():
            per[m] = round(per.get(m, 0) + r["monthly_base"] * pct / 100, 2)
        lines.append({"vendor": r["vendor"], "monthly": r["monthly_base"], "split": split})
    return {"per_member": dict(sorted(per.items())), "lines": lines, "currency": insights.base_currency()}


def settle_up(year: int | None = None) -> dict[str, Any]:
    """Who paid what (payments with a 'paid by' member in method/note) vs. their share: net balances.

    A payment is attributed to a member when its method is 'member:<name>'. Positive balance = is owed money.
    """
    paid: dict[str, float] = {}
    owed: dict[str, float] = {}
    for p in planner.payments(year=year):
        m = re.match(r"^member:(.+)$", p.get("method") or "")
        v = insights.to_base(p["amount"], p["currency"])
        if not m or v is None:
            continue
        payer = m.group(1).strip()
        paid[payer] = round(paid.get(payer, 0) + v, 2)
        cat = ""
        if p["doc_id"]:
            try:
                cat = docmeta.get_row(p["doc_id"]).get("category") or ""
            except KeyError:
                pass
        for who, pct in split_for(p["doc_id"] or "", cat).items():
            owed[who] = round(owed.get(who, 0) + v * pct / 100, 2)
    people = sorted(set(paid) | set(owed))
    bal = {m: round(paid.get(m, 0) - owed.get(m, 0), 2) for m in people}
    # Greedy transfers: biggest debtor pays biggest creditor.
    debtors = sorted([[m, -b] for m, b in bal.items() if b < -0.004], key=lambda x: -x[1])
    creditors = sorted([[m, b] for m, b in bal.items() if b > 0.004], key=lambda x: -x[1])
    transfers = []
    while debtors and creditors:
        d, c = debtors[0], creditors[0]
        amt = round(min(d[1], c[1]), 2)
        transfers.append({"from": d[0], "to": c[0], "amount": amt})
        d[1] -= amt
        c[1] -= amt
        if d[1] < 0.005:
            debtors.pop(0)
        if c[1] < 0.005:
            creditors.pop(0)
    return {"paid": paid, "share": owed, "balance": bal, "transfers": transfers, "currency": insights.base_currency()}


# ------------------------------------------------------------------ 36 trash

def trash(table: str, rid: int) -> None:
    if table not in TRASHABLE:
        raise KeyError(table)
    fdb.run(f"UPDATE {table} SET deleted_at=? WHERE id=?", (store.now(), rid))


def restore(table: str, rid: int) -> None:
    if table not in TRASHABLE:
        raise KeyError(table)
    fdb.run(f"UPDATE {table} SET deleted_at=NULL WHERE id=?", (rid,))


def purge(table: str, rid: int) -> None:
    if table not in TRASHABLE:
        raise KeyError(table)
    if table == "goals":
        fdb.run("DELETE FROM goal_contributions WHERE goal_id=?", (rid,))
    if table == "maintenance":
        fdb.run("DELETE FROM maintenance_log WHERE maintenance_id=?", (rid,))
    fdb.run(f"DELETE FROM {table} WHERE id=? AND deleted_at IS NOT NULL", (rid,))


def trash_items() -> list[dict[str, Any]]:
    out = []
    for t, label in TRASHABLE.items():
        for r in fdb.q(f"SELECT id, {label} AS label, deleted_at FROM {t} WHERE deleted_at IS NOT NULL"):
            out.append({"table": t, "id": r["id"], "label": r["label"], "deleted_at": r["deleted_at"]})
    return sorted(out, key=lambda x: x["deleted_at"], reverse=True)


def empty_trash(older_than_days: int = 30) -> int:
    cutoff = (date.today() - timedelta(days=older_than_days)).isoformat()
    n = 0
    for item in trash_items():
        if item["deleted_at"][:10] <= cutoff:
            purge(item["table"], item["id"])
            n += 1
    return n


# ------------------------------------------------------------------ deadlines for the planner

def planner_rows(today: date, lo: date, hi: date) -> list[dict[str, Any]]:
    """Return windows, maintenance due dates and trial ends, as plain dicts the planner turns into rows."""
    out = []
    for a in assets(today=today):
        if a["return_by"]:
            d = date.fromisoformat(a["return_by"])
            if lo <= d <= hi:
                out.append({"key": f"asset-{a['id']}|return_by|{d.isoformat()}", "kind": "return_by",
                            "label": f"Last day to return {a['name']}" + (f" to {a['vendor']}" if a["vendor"] else ""),
                            "date": d, "vendor": a["vendor"] or "", "amount": a["price"], "currency": a["currency"] or "",
                            "source": "asset", "doc_name": "Your inventory"})
    for m in maintenance(today):
        d = m["next_due"]
        if lo <= d <= hi:
            out.append({"key": f"maint-{m['id']}|maintenance|{d.isoformat()}", "kind": "maintenance",
                        "label": m["task"] + (f" ({m['asset']})" if m["asset"] else ""), "date": d, "vendor": "",
                        "amount": None, "currency": "", "source": "maintenance", "doc_name": "Maintenance"})
    for t in fdb.q(_alive("trials") + " AND status='open'"):
        d = date.fromisoformat(t["ends_on"])
        if lo <= d <= hi:
            after = f", then {money(t['price_after'], t['currency'])}" if t["price_after"] is not None else ""
            out.append({"key": f"trial-{t['id']}|trial_end|{d.isoformat()}", "kind": "trial_end",
                        "label": f"Free trial of {t['vendor']}{' ' + t['item'] if t['item'] else ''} ends{after}",
                        "date": d, "vendor": t["vendor"], "amount": t["price_after"], "currency": t["currency"] or "",
                        "source": "trial", "doc_name": "Free trials"})
    return out
