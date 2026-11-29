"""Weekly digest: what's due, what to cancel, what changed. Normal or Uncle Oikos, same facts."""

from __future__ import annotations

import html
import json
import logging
import os
import re
import smtplib
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from typing import Any

import httpx

from . import config, extract, insights, obligations, persona, store, watch
from .fmt import day, days_left, money, norm_name, same_vendor


def _home() -> str:
    from . import locale as _loc
    return _loc.home_currency()


log = logging.getLogger("oikos.digest")

USAGE_ZERO = re.compile(r"(hours streamed|visits|sessions|logins|hours used|minutes used)[^\n:]*:\s*0\b", re.I)
USAGE_ANY = re.compile(r"(hours streamed|visits|sessions|logins|hours used|minutes used)[^\n:]*:\s*(\d+)", re.I)
STREAMING_HINT = re.compile(r"stream|hours streamed|watch", re.I)
SECTIONS = ("cancel", "missed", "due", "warranty", "alerts", "recommend", "renew", "reminders")


def monthly_equivalent(x: extract.Extraction) -> float | None:
    if x.amount.value is None:
        return None
    if x.period == "monthly":
        return x.amount.value
    if x.period == "yearly":
        return x.amount.value / 12
    if x.period == "unknown" and x.doc_type == "bill":
        return x.amount.value  # utility bills without a stated period are almost always monthly
    return None


def latest_per_service(rows: list[tuple[Any, extract.Extraction]]) -> list[tuple[Any, extract.Extraction]]:
    """One document per (vendor, item): the November and December bill from the same vendor count once."""
    best: dict[tuple[str, str], tuple[Any, extract.Extraction]] = {}
    for r, x in rows:
        key = (norm_name(x.vendor), norm_name(x.item) if x.doc_type != "bill" else "bill")
        k2 = (x.dates.issued or date.min, r["id"])
        cur = best.get(key)
        if cur is None or k2 > (cur[1].dates.issued or date.min, cur[0]["id"]):
            best[key] = (r, x)
    return list(best.values())


def _sum_by_currency(pairs: list[tuple[float, str]]) -> dict[str, float]:
    out: dict[str, float] = {}
    for v, c in pairs:
        out[c] = round(out.get(c, 0.0) + v, 2)
    return out


def _money_list(d: dict[str, float]) -> str:
    return " + ".join(money(v, c) for c, v in sorted(d.items(), key=lambda kv: -kv[1])) or money(0, _home())


def _active_documents() -> dict[str, tuple[Any, extract.Extraction]]:
    """Ingested documents, minus archived ones and duplicates (via insights when available)."""
    xs: dict[str, tuple[Any, extract.Extraction]] = {}
    try:
        from . import insights
        for r, x in insights.active_documents():
            xs[r["id"]] = (r, x)
        return xs
    except Exception as exc:
        log.debug("insights.active_documents unavailable: %s", exc)
    for r in store.q("SELECT * FROM documents WHERE status='ingested' AND extraction IS NOT NULL"):
        try:
            xs[r["id"]] = (r, extract.Extraction.model_validate_json(r["extraction"]))
        except Exception:
            log.warning("bad extraction JSON for %s", r["name"])
    return xs


def _to_base(amount: float | None, currency: str | None) -> float | None:
    """Home-currency conversion (insights/fx). Falls back to the amount unchanged."""
    try:
        from . import insights
        return insights.to_base(amount, currency)
    except Exception:
        return amount


def _changes(today: date, items: list[dict[str, Any]], alerts: list[dict[str, Any]], ndocs: int,
             persona_name: str | None) -> dict[str, Any]:
    """What is new since the previous digest: deadlines, price alerts, documents."""
    prev = store.one("SELECT facts, created_at FROM digests ORDER BY id DESC LIMIT 1")
    if not prev:
        return {"since": None, "new_items": [], "new_alerts": 0, "new_documents": 0}
    try:
        pf = json.loads(prev["facts"] or "{}")
    except ValueError:
        pf = {}
    seen = set()
    for sec in ("cancel", "missed", "due", "warranty", "renew", "reminders"):
        for it in pf.get(sec) or []:
            seen.add(it.get("key") or f"{it.get('doc_id')}|{it.get('kind')}|{it.get('date')}")
    old_alerts = {a.get("message") for a in pf.get("alerts") or []}
    new_items = [it for it in items if it["key"] not in seen] if pf else []
    return {"since": (pf.get("today") or prev["created_at"][:10]),
            "new_items": [{k: it[k] for k in ("date", "days_left", "label", "kind", "key")} for it in new_items],
            "new_alerts": sum(1 for a in alerts if a["message"] not in old_alerts) if pf else 0,
            "new_documents": max(0, ndocs - int(pf.get("documents") or 0)) if pf else 0}


def _table(today: date) -> list[obligations.Deadline]:
    """Projected deadlines with household state (done/snoozed hidden, reminders added) via planner."""
    try:
        from . import planner
        return planner.table(today=today)
    except ImportError:
        return obligations.table(today=today, include_projected=True)


def facts(today: date | None = None, persona_name: str | None = None) -> dict[str, Any]:
    today = today or date.today()
    horizon = int(config.get("digest.horizon_days", 45))
    full = _table(today)
    table = [d for d in full if d.days_left <= horizon]
    xs = _active_documents()

    def item(d: obligations.Deadline, **extra: Any) -> dict[str, Any]:
        return {"date": d.date.isoformat(), "days_left": d.days_left, "vendor": d.vendor, "label": d.label,
                "amount": d.amount, "currency": d.currency, "doc": d.doc_name, "link": d.link, "kind": d.kind,
                "doc_id": d.doc_id, "projected": d.projected, "overdue": d.overdue, "key": d.key, **extra}

    def renewal_after(d: obligations.Deadline) -> obligations.Deadline | None:
        cands = [o for o in full if o.doc_id == d.doc_id and o.kind in ("renewal", "end") and o.date >= d.date]
        return min(cands, key=lambda o: o.date) if cands else None

    def with_renewal(d: obligations.Deadline) -> dict[str, Any]:
        rn = renewal_after(d)
        x = xs.get(d.doc_id, (None, None))[1]
        extra = {"renews": rn.date.isoformat() if rn and rn.date != d.date else None,
                 "renew_amount": rn.amount if rn else (x.amount.value if x else None),
                 "renew_currency": (rn.currency if rn else (x.amount.currency if x else d.currency)) or d.currency}
        return item(d, **extra)

    future = [d for d in table if d.days_left >= 0]
    cancel = [with_renewal(d) for d in future if d.kind == "notice_deadline"]
    # Cancel-by date already passed, but the renewal it protects is still ahead: say so.
    missed = []
    for d in table:
        if d.kind == "notice_deadline" and d.days_left < 0 and not d.projected:
            rn = renewal_after(d)
            if rn and rn.days_left >= 0:
                missed.append(with_renewal(d))
    handled = {c["doc_id"] for c in cancel + missed}
    due = [item(d) for d in table if d.kind == "due" and (d.days_left >= 0 or d.overdue)]
    due.sort(key=lambda it: (not it["overdue"], it["date"]))
    wdays = int(config.get("digest.warranty_days", 60))
    warranty = [item(d) for d in full if d.kind == "warranty_end" and -7 <= d.days_left <= max(wdays, 0)]
    renew = [item(d) for d in future if d.kind in ("renewal", "end") and d.doc_id not in handled]
    reminders = [item(d) for d in future if d.kind == "reminder"]

    # ---- recurring costs (one document per service), unused and duplicate subscriptions
    recurring = []
    unused, streaming = [], []
    for r, x in latest_per_service(list(xs.values())):
        m = monthly_equivalent(x)
        if m is not None and x.doc_type in ("bill", "subscription", "contract", "policy"):
            recurring.append((m, x.amount.currency))
        text = r["text"] or ""
        if x.doc_type == "subscription":
            z = USAGE_ZERO.search(text)
            u = USAGE_ANY.search(text)
            if z:
                unused.append({"vendor": x.vendor, "item": x.item, "amount": x.amount.value, "monthly": m,
                               "currency": x.amount.currency, "evidence": z.group(0), "doc": r["name"],
                               "link": r["link"], "doc_id": r["id"]})
            if STREAMING_HINT.search(text):
                streaming.append({"vendor": x.vendor, "item": x.item, "amount": x.amount.value, "monthly": m,
                                  "currency": x.amount.currency, "usage": int(u.group(2)) if u else None,
                                  "usage_text": u.group(0) if u else None, "doc": r["name"], "link": r["link"],
                                  "doc_id": r["id"]})
    by_cur = _sum_by_currency(recurring)
    base_cur = _home()
    recurring_base = round(sum(_to_base(v, c) or 0 for v, c in recurring), 2)

    alerts = [{"kind": a["kind"], "vendor": a["vendor"], "message": a["message"], "data": a.get("data") or {}}
              for a in watch.open_alerts() if a["kind"] in ("price_increase", "cheaper_plan", "price_decrease")]
    recommend = recommendations(today, full, unused, streaming, alerts, xs)
    potential = round(sum(_to_base(r["saving_yearly"], r["currency"]) or 0 for r in recommend if r["saving_yearly"]), 2)
    try:
        from . import insights
        savings = insights.savings_summary(today)
    except Exception:
        savings = {"items": [], "monthly": 0.0, "yearly": 0.0, "so_far": 0.0, "currency": base_cur}

    vendors = sorted({i["vendor"] for sec in (cancel, missed, due, warranty, renew, unused, streaming) for i in sec
                      if i.get("vendor")} | {a["vendor"] for a in alerts if a.get("vendor")}
                     | {r["vendor"] for r in recommend})
    plain_alerts = [{k: v for k, v in a.items() if k != "data"} for a in alerts]
    changes = _changes(today, cancel + missed + due + warranty + renew + reminders, plain_alerts, len(xs), persona_name)
    return {"today": today.isoformat(), "horizon_days": horizon, "cancel": cancel, "missed": missed, "due": due,
            "warranty": warranty, "renew": renew, "reminders": reminders, "alerts": plain_alerts,
            "unused": unused, "streaming": streaming, "recommend": recommend,
            "potential_savings_yearly": potential, "savings": savings, "changes": changes,
            "recurring_monthly": recurring_base, "recurring_by_currency": by_cur,
            "currency": base_cur, "documents": len(xs), "vendors": vendors}


def recommendations(today: date, full: list[obligations.Deadline], unused: list[dict], streaming: list[dict],
                    alerts: list[dict], xs: dict[str, tuple[Any, extract.Extraction]]) -> list[dict[str, Any]]:
    """What to cancel or change: unused subscriptions, too many streaming services, price hikes, cheaper plans.

    One recommendation per vendor, with every reason, the vendor's next cancel-by date and a yearly saving.
    """
    recs: dict[str, dict[str, Any]] = {}

    def next_notice(vendor: str) -> obligations.Deadline | None:
        c = [d for d in full if d.kind == "notice_deadline" and d.days_left >= 0 and same_vendor(d.vendor, vendor)]
        return min(c, key=lambda d: d.date) if c else None

    def rec_for(vendor: str, item: str = "", currency: str | None = None, doc: str = "", link: str = "") -> dict:
        key = norm_name(vendor)
        r = recs.get(key)
        if r is None:
            nd = next_notice(vendor)
            r = recs[key] = {"vendor": vendor, "item": item, "action": "review", "reasons": [], "hike": None,
                             "by": nd.date.isoformat() if nd else None, "saving_yearly": 0.0,
                             "currency": currency or _home(), "doc": doc, "link": link,
                             "monthly": None}
        return r

    for u in unused:
        r = rec_for(u["vendor"], u["item"], u["currency"], u["doc"], u["link"])
        r.update(action="cancel", monthly=u["monthly"])
        r["reasons"].append(f"no use recorded (\"{u['evidence']}\")")
        r["saving_yearly"] = max(r["saving_yearly"], round((u["monthly"] or 0) * 12, 2))

    keep = int(config.get("digest.max_streaming", 2))
    if len(streaming) > keep:
        excess = len(streaming) - keep
        # Drop the least-watched first (unknown usage counts as low), then the dearest.
        order = sorted(streaming, key=lambda s: (s["usage"] if s["usage"] is not None else -1, -(s["monthly"] or 0)))
        for s in order[:excess]:
            r = rec_for(s["vendor"], s["item"], s["currency"], s["doc"], s["link"])
            r.update(action="cancel", monthly=s["monthly"])
            already = any(rs.startswith("no use recorded") for rs in r["reasons"])
            ut = s.get("usage_text") or ""
            usage = f" ({ut[0].lower() + ut[1:]})" if ut and not already else ""
            r["reasons"].append(f"one of {len(streaming)} streaming services{usage}")
            r["saving_yearly"] = max(r["saving_yearly"], round((s["monthly"] or 0) * 12, 2))

    for a in alerts:
        d = a.get("data") or {}
        if a["kind"] == "price_increase" and d.get("new") is not None:
            cur = d.get("currency") or _home()
            r = rec_for(a["vendor"], d.get("plan", ""), cur)
            r["hike"] = {"plan": d.get("plan", ""), "old": d.get("old"), "new": d.get("new"), "currency": cur}
            if d.get("old") is not None:
                r["saving_yearly"] = max(r["saving_yearly"], round((d["new"] - d["old"]) * 12, 2))
        elif a["kind"] == "cheaper_plan" and d.get("price") is not None:
            cur = d.get("currency") or _home()
            r = rec_for(a["vendor"], d.get("plan", ""), cur)
            if r["action"] != "cancel":
                r["action"] = "switch"
            saving = d.get("saving_yearly")
            if saving is None and d.get("ref") is not None:
                saving = (d["ref"] - d["price"]) * 12
            r["reasons"].append(f"'{d.get('plan')}' is listed at {money(d['price'], cur)}")
            if saving:
                r["saving_yearly"] = max(r["saving_yearly"], round(saving, 2))

    out = list(recs.values())
    order = {"cancel": 0, "review": 1, "switch": 2}
    out.sort(key=lambda r: (r["by"] or "9999", order.get(r["action"], 3), -r["saving_yearly"]))
    return out


def _rec_line(r: dict[str, Any]) -> str:
    by = f" by {day(date.fromisoformat(r['by']))}" if r["by"] else ""
    parts = []
    if r["hike"]:
        h = r["hike"]
        frm = f" (from {money(h['old'], h['currency'])})" if h.get("old") is not None else ""
        parts.append(f"{r['vendor']} raises {h['plan'] or 'its price'} to {money(h['new'], h['currency'])}{frm}")
    if r["action"] == "cancel":
        cost = f" ({money(r['monthly'], r['currency'])} a month)" if r.get("monthly") else ""
        what = f" {r['item']}" if r.get("item") and not r["hike"] else ""
        head = f"Cancel {r['vendor']}{what}{cost}{by}"
        line = head + ": " + "; ".join(parts + r["reasons"])
    elif r["hike"] and not r["reasons"]:
        line = parts[0] + (f": cancel or downgrade{by} to avoid it" if by else ": decide before your next cycle")
    elif r["action"] == "switch":
        line = f"Switch plans at {r['vendor']}{by}: " + "; ".join(parts + r["reasons"])
    else:
        line = f"Review {r['vendor']}{by}: " + "; ".join(parts + r["reasons"])
    if r["saving_yearly"]:
        verb = "Avoids" if r["hike"] and r["action"] == "review" else "Saves"
        line += f". {verb} about {money(r['saving_yearly'], r['currency'])} a year"
    src = f" Source: {r['doc']}" if r.get("doc") else ""
    return f"- {line}.{src}"


def render_normal(f: dict[str, Any]) -> str:
    """Plain text. Lines starting with [section] are section headers (the persona swaps them)."""
    today = date.fromisoformat(f["today"])
    L: list[str] = [f"Oikos weekly digest for the week of {day(today)}.", ""]

    if not f.get("documents"):
        L.append(f"[empty] Oikos has no documents yet. Drop bills, contracts and warranties into the Box folder "
                 f"{config.get('box.folder', 'Oikos/Inbox')} and check the inbox.")
        return "\n".join(L).strip()

    def when(it: dict) -> str:
        d = date.fromisoformat(it["date"])
        return f"{day(d)} ({days_left(it['days_left'])})"

    def renew_note(it: dict) -> str:
        if not it.get("renews"):
            return ""
        amt = f" at {money(it['renew_amount'], it['renew_currency'])}" if it.get("renew_amount") else ""
        return f" Renews {day(date.fromisoformat(it['renews']))}{amt}."

    ch = f.get("changes") or {}
    if ch.get("since") and (ch.get("new_items") or ch.get("new_alerts") or ch.get("new_documents")):
        L.append(f"[changes] New since the last digest ({day(date.fromisoformat(ch['since']))}):")
        if ch.get("new_documents"):
            L.append(f"- {ch['new_documents']} new document(s) read.")
        if ch.get("new_alerts"):
            L.append(f"- {ch['new_alerts']} new price alert(s), listed below.")
        for it in ch.get("new_items", [])[:10]:
            L.append(f"- {when(it)}: {it['label']}.")
        L.append("")
    if f["cancel"]:
        L.append("[cancel] Cancel-by dates (notice deadlines):")
        for it in f["cancel"]:
            L.append(f"- {when(it)}: {it['label']}.{renew_note(it)} Source: {it['doc']}")
        L.append("")
    if f.get("missed"):
        L.append("[missed] Cancel-by dates that already passed (ask the vendor anyway):")
        for it in f["missed"]:
            L.append(f"- {when(it)}: {it['label']}.{renew_note(it)} Source: {it['doc']}")
        L.append("")
    if f["due"]:
        L.append("[due] Bills due:")
        for it in f["due"]:
            amt = money(it["amount"], it["currency"]) if it["amount"] is not None else "amount unknown"
            note = " (past due: check it was paid)" if it.get("overdue") else \
                   " (projected from your last bill)" if it.get("projected") else ""
            L.append(f"- {when(it)}: {it['vendor']} {amt}{note}. Source: {it['doc']}")
        L.append("")
    if f.get("reminders"):
        L.append("[reminders] Your reminders:")
        for it in f["reminders"]:
            amt = f" ({money(it['amount'], it['currency'])})" if it.get("amount") is not None else ""
            L.append(f"- {when(it)}: {it['label']}{amt}.")
        L.append("")
    if f["warranty"]:
        L.append("[warranty] Warranties ending soon:")
        for it in f["warranty"]:
            L.append(f"- {when(it)}: {it['label']}. Source: {it['doc']}")
        L.append("")
    if f["alerts"]:
        L.append("[alerts] Price changes spotted on vendor pages:")
        for a in f["alerts"]:
            L.append(f"- {a['message']}")
        L.append("")
    if f.get("recommend"):
        L.append("[recommend] What to cancel or change:")
        for r in f["recommend"]:
            L.append(_rec_line(r))
        if f.get("potential_savings_yearly"):
            L.append(f"Doing all of this would save about {money(f['potential_savings_yearly'], f['currency'])} a year.")
        L.append("")
    elif f["unused"]:
        L.append("[unused] Paying for something you don't use:")
        for u in f["unused"]:
            L.append(f"- {u['vendor']} costs {money(u['amount'], u['currency'])} a month and shows \"{u['evidence']}\". "
                     f"Consider cancelling. Source: {u['doc']}")
        L.append("")
    if f["renew"]:
        L.append("[renew] Coming renewals and term ends:")
        for it in f["renew"]:
            amt = f" at {money(it['amount'], it['currency'])}" if it["amount"] else ""
            L.append(f"- {when(it)}: {it['label']}{amt}.")
        L.append("")
    if len(f["streaming"]) >= 2:
        tot = _sum_by_currency([(s["monthly"] or 0, s["currency"]) for s in f["streaming"]])
        names = ", ".join(s["vendor"] for s in f["streaming"])
        L.append(f"You have {len(f['streaming'])} streaming subscriptions ({names}) costing "
                 f"{_money_list(tot)} a month in total.")
    sv = f.get("savings") or {}
    if sv.get("items"):
        L.append(f"[savings] Cancellations you recorded save about {money(sv['monthly'], sv.get('currency') or f['currency'])} "
                 f"a month ({money(sv['so_far'], sv.get('currency') or f['currency'])} saved so far).")
    if f["recurring_monthly"]:
        conv = len(f.get("recurring_by_currency") or {}) > 1 or any(
            c != f["currency"] for c in (f.get("recurring_by_currency") or {}))
        note = f" (converted to {f['currency']})" if conv else ""
        L.append(f"[total] Recurring costs found in your documents: about {money(f['recurring_monthly'], f['currency'])} "
                 f"a month{note}.")
    if not any(f.get(k) for k in SECTIONS):
        L.append(f"Nothing needs your attention in the next {f['horizon_days']} days.")
    return "\n".join(L).strip()


# ------------------------------------------------------------------ HTML (email)

def to_html(text: str, f: dict[str, Any] | None = None, title: str = "Oikos weekly digest") -> str:
    """Render digest text (normal or uncle) as simple, email-safe HTML. Source names become links."""
    links: dict[str, str] = {}
    if f:
        base = config.self_url()
        for sec in ("cancel", "missed", "due", "warranty", "renew", "unused", "streaming", "recommend"):
            for it in f.get(sec) or []:
                if it.get("doc") and it.get("link"):
                    links[it["doc"]] = base + it["link"] if it["link"].startswith("/") else it["link"]

    def inline(s: str) -> str:
        out = html.escape(s)
        for name, url in links.items():
            out = out.replace(html.escape(name), f'<a href="{html.escape(url, quote=True)}">{html.escape(name)}</a>')
        return out

    parts = [f'<div style="font:15px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;color:#222;max-width:640px">'
             f'<h2 style="margin:0 0 12px">{html.escape(title)}</h2>']
    in_list = False
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith(("- ", "• ", "* ")):
            if not in_list:
                parts.append('<ul style="padding-left:20px;margin:4px 0 12px">')
                in_list = True
            parts.append(f"<li>{inline(s[2:])}</li>")
            continue
        if in_list:
            parts.append("</ul>")
            in_list = False
        if not s:
            continue
        if s.endswith(":") and len(s) < 140:
            parts.append(f'<h3 style="margin:16px 0 4px;font-size:16px">{inline(s)}</h3>')
        else:
            parts.append(f'<p style="margin:6px 0">{inline(s)}</p>')
    if in_list:
        parts.append("</ul>")
    parts.append("</div>")
    return "\n".join(parts)


def split_message(text: str, limit: int = 4096) -> list[str]:
    """Split on paragraph, then line boundaries, so each chunk fits Telegram's 4096-character limit."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    cur = ""
    for line in text.split("\n"):
        while len(line) > limit:                        # a single huge line: hard wrap
            if cur:
                chunks.append(cur.rstrip("\n"))
                cur = ""
            cut = line.rfind(" ", 0, limit)
            cut = cut if cut > limit // 2 else limit
            chunks.append(line[:cut])
            line = line[cut:].lstrip()
        add = line + "\n"
        if len(cur) + len(add) > limit:
            # Prefer to break at a blank line (section boundary) within the current chunk.
            para = cur.rfind("\n\n")
            if para > limit // 2:
                chunks.append(cur[:para].rstrip("\n"))
                cur = cur[para + 2:]
            else:
                chunks.append(cur.rstrip("\n"))
                cur = ""
        cur += add
    if cur.strip():
        chunks.append(cur.rstrip("\n"))
    return [c for c in chunks if c.strip()]


def build(persona_name: str | None = None, today: date | None = None, deliver: bool = False) -> dict[str, Any]:
    persona_name = persona_name or config.get("persona", "normal")
    f = facts(today, persona_name)
    normal = render_normal(f)
    if persona_name == "uncle":
        text, writer, report = persona.uncle(normal, seed=f["today"], vendors=f.get("vendors", []))
    else:
        text, writer = persona.strip_markers(normal), "template"
        report = persona.parity_report(text, text, f.get("vendors", []))
    did = store.run("INSERT INTO digests(persona, facts, text, parity_ok, parity, writer, delivered, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (persona_name, json.dumps(f), text, int(bool(report.get("ok"))), json.dumps(report), writer, None, store.now()))
    html_text = to_html(text, f, _subject(persona_name))
    delivered = deliver_digest(text, persona_name, html=html_text) if deliver else None
    if delivered:
        store.run("UPDATE digests SET delivered=? WHERE id=?", (delivered, did))
    store.event("digest", f"{persona_name} digest #{did} ({writer}, parity {'ok' if report.get('ok') else 'FAILED'})"
                + (f", sent via {delivered}" if delivered else ""))
    return {"id": did, "persona": persona_name, "text": text, "html": html_text, "writer": writer, "parity": report,
            "facts": f, "delivered": delivered}


# ------------------------------------------------------------------ delivery
# Secrets (bot token, SMTP password) come from the environment at runtime. Never from files.

def _subject(persona_name: str) -> str:
    return "Uncle Oikos has notes" if persona_name == "uncle" else "Oikos weekly digest"


def deliver_digest(text: str, persona_name: str, subject: str | None = None, html: str | None = None) -> str | None:
    channel = config.get("digest.channel", "web")
    subject = subject or _subject(persona_name)
    return send(channel, subject, text, html=html)


def webhook_payload(subject: str, text: str, fmt: str) -> tuple[dict[str, Any] | None, bytes | None]:
    """Slack (`text`), Discord (`content`), ntfy (plain body) or generic JSON."""
    body = f"{subject}\n\n{text}"
    if fmt == "slack":
        return {"text": body[:39000]}, None
    if fmt == "discord":
        return {"content": body[:1990]}, None
    if fmt == "ntfy":
        return None, text[:4000].encode()
    return {"subject": subject, "text": text}, None


def send(channel: str, subject: str, text: str, html: str | None = None) -> str | None:
    """Deliver a message. Returns the channel name on success, None on failure (logged as an event)."""
    try:
        if channel == "webhook":
            url = os.environ.get("OIKOS_WEBHOOK_URL")
            if not url:
                raise RuntimeError("set OIKOS_WEBHOOK_URL in the shell")
            fmt = config.get("digest.webhook_format", "slack")
            js, raw = webhook_payload(subject, text, fmt)
            if raw is not None:
                r = httpx.post(url, content=raw, headers={"Title": subject}, timeout=20)
            else:
                r = httpx.post(url, json=js, timeout=20)
            r.raise_for_status()
            return "webhook"
        if channel == "telegram":
            token = os.environ.get("OIKOS_TELEGRAM_TOKEN")
            chat = os.environ.get("OIKOS_TELEGRAM_CHAT_ID") or config.get("digest.telegram_chat_id")
            if not token or not chat:
                raise RuntimeError("set OIKOS_TELEGRAM_TOKEN and OIKOS_TELEGRAM_CHAT_ID in the shell")
            # Telegram caps a message at 4096 characters: send the digest in line-aligned parts.
            for part in split_message(f"{subject}\n\n{text}", int(config.get("digest.telegram_limit", 4096))):
                r = httpx.post(f"https://api.telegram.org/bot{token}/sendMessage",
                               json={"chat_id": chat, "text": part, "disable_web_page_preview": True}, timeout=20)
                r.raise_for_status()
            return "telegram"
        if channel == "email":
            host = os.environ.get("OIKOS_SMTP_HOST")
            user = os.environ.get("OIKOS_SMTP_USER")
            pwd = os.environ.get("OIKOS_SMTP_PASSWORD")
            to = os.environ.get("OIKOS_DIGEST_TO") or config.get("digest.email_to")
            if not (host and user and pwd and to):
                raise RuntimeError("set OIKOS_SMTP_HOST/USER/PASSWORD and OIKOS_DIGEST_TO in the shell")
            msg = EmailMessage()
            msg["Subject"], msg["From"], msg["To"] = subject, user, to
            msg.set_content(text)
            msg.add_alternative(html or to_html(text, None, subject), subtype="html")
            with smtplib.SMTP(host, int(os.environ.get("OIKOS_SMTP_PORT", "587")), timeout=30) as s:
                s.starttls()
                s.login(user, pwd)
                s.send_message(msg)
            return "email"
    except Exception as exc:
        log.warning("digest delivery failed: %s", exc)
        msg = str(exc)
        for secret in ("OIKOS_TELEGRAM_TOKEN", "OIKOS_WEBHOOK_URL", "OIKOS_SMTP_PASSWORD"):
            if os.environ.get(secret):
                msg = msg.replace(os.environ[secret], "***")
        store.event("error", f"delivery via {channel} failed: {msg}")
        return None
    return "web"


def latest(persona_name: str | None = None) -> dict[str, Any] | None:
    sql = "SELECT * FROM digests " + ("WHERE persona=? " if persona_name else "") + "ORDER BY id DESC LIMIT 1"
    r = store.one(sql, (persona_name,) if persona_name else ())
    if not r:
        return None
    d = dict(r)
    d["parity"] = json.loads(r["parity"] or "{}")
    try:
        d["html"] = to_html(r["text"], json.loads(r["facts"] or "{}"), _subject(r["persona"]))
    except Exception:
        d["html"] = to_html(r["text"], None, _subject(r["persona"]))
    return d


def history(limit: int = 50) -> list[dict[str, Any]]:
    out = []
    for r in store.q("SELECT id, persona, writer, parity_ok, delivered, created_at, substr(text, 1, 160) AS preview "
                     "FROM digests ORDER BY id DESC LIMIT ?", (limit,)):
        out.append(dict(r))
    return out


def get(did: int) -> dict[str, Any] | None:
    r = store.one("SELECT * FROM digests WHERE id=?", (did,))
    if not r:
        return None
    d = dict(r)
    d["parity"] = json.loads(r["parity"] or "{}")
    d["facts"] = json.loads(r["facts"] or "{}")
    return d


def next_run_hint(now: datetime | None = None) -> str:
    """When the scheduled digest runs next (today counts only if its hour hasn't passed)."""
    days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    now = now or datetime.now()
    want = str(config.get("digest.day", "sun") or "sun").lower()[:3]
    target = days.index(want) if want in days else 6
    hour = int(config.get("digest.hour", 9) or 0)
    delta = (target - now.weekday()) % 7
    if delta == 0 and now.hour >= hour:
        delta = 7
    return f"{day((now + timedelta(days=delta)).date())} at {hour:02d}:00"
