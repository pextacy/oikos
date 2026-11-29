"""Letters: Oikos acts on what it finds.

Drafts a polite, firm letter/email to a vendor:
- "cancel"          stop the auto-renewal, effective at the end of the current term;
- "warranty_claim"  ask for a repair under warranty before it expires;
- "price_hike"      ask to keep the old price (or move to the cheaper plan), using open price alerts.

Global and currency-agnostic: letters are in English, amounts use fmt.money with the document's
own currency, and legal points are phrased generically ("in accordance with the notice terms of
my contract"). No country's law is cited.

The facts (vendor, item, masked account, dates, amounts) come from the stored Extraction, never
from the model. A deterministic template always works. If Ollama is available it may polish the
wording, but only if every fact survives unchanged (persona.parity + required strings); otherwise
the template is used. Personal data is never invented: the sender comes from the request or
config ("household.name" / "household.address"), else a visible placeholder like "[Your name]".

Uncle mode adds a grumpy P.S. in a *separate* field (`ps`) for the UI. It is never part of the
letter body that goes to the vendor.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, timedelta
from typing import Any

from . import config, llm, store
from .extract import Extraction
from .fmt import day, money
from .persona import parity, tokens

KINDS = ("cancel", "warranty_claim", "price_hike")
CANCELLABLE = ("contract", "subscription", "policy")

SCHEMA = """
CREATE TABLE IF NOT EXISTS letters (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id      TEXT NOT NULL,
    doc_name    TEXT,
    kind        TEXT NOT NULL,            -- cancel | warranty_claim | price_hike
    vendor      TEXT,
    to_email    TEXT,
    subject     TEXT NOT NULL,
    body        TEXT NOT NULL,
    ps          TEXT,                     -- uncle P.S., UI only, never sent
    persona     TEXT NOT NULL DEFAULT 'normal',
    writer      TEXT,                     -- llm | template | edited
    facts       TEXT,                     -- JSON
    fact_check  TEXT,                     -- JSON
    status      TEXT NOT NULL DEFAULT 'draft',   -- draft | sent
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    sent_at     TEXT
);
CREATE INDEX IF NOT EXISTS letters_doc ON letters(doc_id);
"""

PLACEHOLDER_NAME = "[Your name]"
PLACEHOLDER_ADDRESS = "[Your address]"

LETTER_SYSTEM = """You polish formal customer letters. Rewrite the letter you are given so it reads
naturally, politely and firmly, in plain English. HARD RULES: keep EVERY date (like Dec 16, 2026), EVERY
amount (like $45.00 or €45.00), the vendor name, the plan/item name, the account reference (like •••• 6619)
and the sender lines EXACTLY as written, character for character. Do not add any new date, amount,
number, name, address, phone number or account number. Do not cite any law. Do not add a P.S.
Keep the subject out of the body. Output only the letter body."""

UNCLE_PS = [
    "P.S. from Uncle Oikos: In my day you cancelled things by not paying. Send the letter, kiddo.",
    "P.S. from Uncle Oikos: They'll offer you a 'special retention deal'. It's a trap. Hold the line.",
    "P.S. from Uncle Oikos: Keep the confirmation. Write it down. Frame it if you have to.",
    "P.S. from Uncle Oikos: Auto-renewal is how they get you. Not this time.",
]
UNCLE_PS_WARRANTY = "P.S. from Uncle Oikos: Free repair is the only kind of free I believe in. Call before it runs out."
UNCLE_PS_PRICE = "P.S. from Uncle Oikos: They raise the price and call it an 'update'. Make them earn it."

_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SERIAL = re.compile(r"^\s*Serial(?: number)?\s*[:#]\s*([A-Za-z0-9-]{4,40})\s*$", re.I | re.M)
_LONG_DIGITS = re.compile(r"\d{7,}")


def _doc_word(doc_type: str) -> str:
    return {"policy": "policy", "subscription": "subscription"}.get(doc_type, "contract")


# ------------------------------------------------------------------ storage

def _db():
    conn = store.db()
    conn.executescript(SCHEMA)
    return conn


def _row(r: Any) -> dict[str, Any]:
    d = dict(r)
    for k in ("facts", "fact_check"):
        try:
            d[k] = json.loads(d.get(k) or "{}")
        except (TypeError, json.JSONDecodeError):
            d[k] = {}
    return d


def get(letter_id: int) -> dict[str, Any] | None:
    r = _db().execute("SELECT * FROM letters WHERE id=?", (letter_id,)).fetchone()
    return _row(r) if r else None


def list_letters(status: str | None = None, doc_id: str | None = None) -> list[dict[str, Any]]:
    sql, params = "SELECT * FROM letters WHERE 1=1", []
    if status:
        sql += " AND status=?"
        params.append(status)
    if doc_id:
        sql += " AND doc_id=?"
        params.append(doc_id)
    return [_row(r) for r in _db().execute(sql + " ORDER BY id DESC", params).fetchall()]


def mask_numbers(text: str) -> str:
    """Belt and braces: any run of 7+ digits (an account/card number) is cut down to •••• last4."""
    return _LONG_DIGITS.sub(lambda m: "•••• " + m.group(0)[-4:], text or "")


def save(letter: dict[str, Any], letter_id: int | None = None) -> int:
    """Insert (or update) a draft. Returns its id. Long digit runs in subject/body are masked."""
    conn = _db()
    now = store.now()
    subject = mask_numbers(str(letter.get("subject") or "").strip())[:300]
    body = mask_numbers(str(letter.get("body") or "").replace("\r\n", "\n").strip())
    if not subject or not body:
        raise ValueError("subject and body are required")
    kind = letter.get("kind") or "cancel"
    if kind not in KINDS:
        raise ValueError(f"unknown letter kind: {kind}")
    fields = {
        "doc_id": str(letter.get("doc_id") or ""), "doc_name": letter.get("doc_name"), "kind": kind,
        "vendor": letter.get("vendor"), "to_email": (letter.get("to_email") or "").strip() or None,
        "subject": subject, "body": body, "ps": letter.get("ps") or None,
        "persona": "uncle" if letter.get("persona") == "uncle" else "normal",
        "writer": letter.get("writer") or "edited",
        "facts": json.dumps(letter.get("facts") or {}, default=str),
        "fact_check": json.dumps(letter.get("fact_check") or {}, default=str),
    }
    if letter_id is not None and get(letter_id):
        sets = ", ".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE letters SET {sets}, updated_at=? WHERE id=?", (*fields.values(), now, letter_id))
        conn.commit()
        return letter_id
    if not fields["doc_id"]:
        raise ValueError("doc_id is required")
    cols = ", ".join(fields) + ", status, created_at, updated_at"
    marks = ", ".join("?" for _ in range(len(fields) + 3))
    cur = conn.execute(f"INSERT INTO letters({cols}) VALUES ({marks})", (*fields.values(), "draft", now, now))
    conn.commit()
    store.event("letter", f"Drafted {kind} letter to {fields['vendor'] or 'vendor'}")
    return int(cur.lastrowid)


def mark_sent(letter_id: int, when: str | None = None) -> dict[str, Any]:
    if not get(letter_id):
        raise KeyError(letter_id)
    conn = _db()
    when = when or store.now()
    conn.execute("UPDATE letters SET status='sent', sent_at=?, updated_at=? WHERE id=?", (when, store.now(), letter_id))
    conn.commit()
    d = get(letter_id)
    store.event("letter", f"Marked {d['kind']} letter to {d['vendor'] or 'vendor'} as sent")
    return d


def delete(letter_id: int) -> None:
    conn = _db()
    conn.execute("DELETE FROM letters WHERE id=?", (letter_id,))
    conn.commit()


# ------------------------------------------------------------------ facts

def _document(doc_id: str) -> tuple[dict[str, Any], Extraction]:
    r = store.one("SELECT id, name, link, text, extraction FROM documents WHERE id=?", (doc_id,))
    if not r:
        raise LookupError(f"no document {doc_id}")
    if not r["extraction"]:
        raise ValueError(f"document {r['name']} has no extraction yet")
    return dict(r), Extraction.model_validate_json(r["extraction"])


def vendor_email(vendor: str, text: str = "") -> str:
    """A vendor email we actually know (config 'vendor_contacts' or printed in the document), else ''."""
    contacts = config.get("vendor_contacts", {}) or {}
    for k, v in contacts.items():
        if k.lower() == (vendor or "").lower():
            e = v.get("email") if isinstance(v, dict) else v
            if e:
                return str(e)
    m = _EMAIL.search(text or "")
    return m.group(0) if m else ""


def sender_info(sender: dict[str, Any] | None = None) -> dict[str, str]:
    s = {k: str(v).strip() for k, v in (sender or {}).items() if v and str(v).strip()}
    return {
        "name": s.get("name") or str(config.get("household.name") or "").strip() or PLACEHOLDER_NAME,
        "address": s.get("address") or str(config.get("household.address") or "").strip() or PLACEHOLDER_ADDRESS,
        "email": s.get("email", ""),
    }


def price_alerts(vendor: str) -> list[dict[str, Any]]:
    out = []
    for r in store.q("SELECT * FROM alerts WHERE dismissed=0 AND lower(vendor)=lower(?) "
                     "AND kind IN ('price_increase','cheaper_plan') ORDER BY id DESC", (vendor or "",)):
        d = dict(r)
        try:
            d["data"] = json.loads(r["data"] or "{}")
        except json.JSONDecodeError:
            d["data"] = {}
        out.append(d)
    return out


def facts_for(doc_id: str, kind: str = "cancel") -> dict[str, Any]:
    if kind not in KINDS:
        raise ValueError(f"unknown letter kind: {kind} (use one of {', '.join(KINDS)})")
    doc, x = _document(doc_id)
    cur = x.amount.currency
    period = {"monthly": "per month", "yearly": "per year"}.get(x.period, "")
    f: dict[str, Any] = {
        "doc_id": doc_id, "doc_name": doc["name"], "link": doc.get("link") or "", "kind": kind,
        "doc_type": x.doc_type, "vendor": x.vendor or "the provider", "item": x.item or "",
        "account": f"•••• {x.account_last4}" if x.account_last4 else "",
        "amount": money(x.amount.value, cur) if x.amount.value is not None else "",
        "period": period, "currency": cur, "auto_renew": x.auto_renew,
        "notice_period_days": x.notice_period_days,
        "renewal": day(x.dates.renewal) if x.dates.renewal else "",
        "end": day(x.dates.end) if x.dates.end else "",
        "notice_deadline": day(x.dates.notice_deadline) if x.dates.notice_deadline else "",
        "notice_deadline_iso": x.dates.notice_deadline.isoformat() if x.dates.notice_deadline else "",
        "warranty_end": day(x.dates.warranty_end) if x.dates.warranty_end else "",
        "warranty_end_iso": x.dates.warranty_end.isoformat() if x.dates.warranty_end else "",
        "issued": day(x.dates.issued) if x.dates.issued else "",
        "to_email": vendor_email(x.vendor, doc.get("text") or ""),
    }
    if kind == "cancel":
        if x.doc_type not in CANCELLABLE and not x.dates.renewal:
            raise ValueError(f"{doc['name']} is a {x.doc_type}, not something that renews")
    elif kind == "warranty_claim":
        if not x.dates.warranty_end:
            raise ValueError(f"{doc['name']} has no warranty end date")
        m = _SERIAL.search(doc.get("text") or "")
        f["serial"] = m.group(1) if m else ""
        f["purchase_date"] = f["issued"]
    elif kind == "price_hike":
        alerts = price_alerts(x.vendor)
        inc = next((a for a in alerts if a["kind"] == "price_increase"), None)
        cheap = next((a for a in alerts if a["kind"] == "cheaper_plan"), None)
        if not inc and not cheap:
            raise ValueError(f"no open price alert for {x.vendor}; run the price watchers first")
        if inc:
            d = inc["data"]
            f["plan"] = d.get("plan") or x.item
            f["old_price"] = money(d.get("old"), cur) if d.get("old") is not None else f["amount"]
            f["new_price"] = money(d.get("new"), cur) if d.get("new") is not None else ""
        else:
            f["plan"], f["old_price"], f["new_price"] = x.item, f["amount"], ""
        if cheap:
            f["cheaper_plan"] = cheap["data"].get("plan", "")
            f["cheaper_price"] = money(cheap["data"].get("price"), cur) if cheap["data"].get("price") is not None else ""
        f["alert_ids"] = [a["id"] for a in alerts]
    return f


# ------------------------------------------------------------------ template

def _signoff(s: dict[str, str]) -> list[str]:
    lines = ["", "Kind regards,", s["name"], s["address"]]
    if s.get("email"):
        lines.append(s["email"])
    return lines


def template(f: dict[str, Any], s: dict[str, str]) -> tuple[str, str]:
    """(subject, body) built only from the facts. Deterministic."""
    kind = f["kind"]
    doc_word = _doc_word(f["doc_type"])
    what = f["item"] or doc_word
    acct = f" (account {f['account']})" if f.get("account") else ""
    lines = [f"Dear {f['vendor']} customer service,", ""]
    if kind == "cancel":
        term_end = f["renewal"] or f["end"]
        subject = f"Notice of cancellation / non-renewal: {what}{acct}"
        lines.append(f"I am writing to give formal notice that I wish to cancel my {what}{acct} "
                     f"and that it must not renew automatically.")
        if term_end:
            lines.append(f"Please end the service effective at the end of the current term, on {term_end}, "
                         f"and do not charge me for any renewal period after that date.")
        else:
            lines.append("Please end the service effective at the end of the current term, "
                         "and do not charge me for any renewal period.")
        if f["notice_deadline"]:
            days = f.get("notice_period_days")
            period = f" ({days} days before renewal)" if days else ""
            lines.append(f"I am giving this notice in accordance with the notice terms of my {doc_word}{period}, "
                         f"before the notice deadline of {f['notice_deadline']}.")
        else:
            lines.append(f"I am giving this notice in accordance with the notice terms of my {doc_word}.")
        lines += ["", "Please confirm in writing (email is fine) that the cancellation has been processed, "
                      "the date the service will end, and that no further payments will be taken."]
    elif kind == "warranty_claim":
        subject = f"Warranty repair request: {what}" + (f" (serial {f['serial']})" if f.get("serial") else "")
        lines.append(f"I am writing to make a claim under the warranty for my {what}"
                     + (f", serial number {f['serial']}" if f.get("serial") else "")
                     + (f", purchased on {f['purchase_date']}" if f.get("purchase_date") else "")
                     + (f" for {f['amount']}" if f.get("amount") else "") + ".")
        lines.append(f"The warranty is valid until {f['warranty_end']}, and I am raising this claim before that date, "
                     f"in accordance with the terms of the warranty.")
        lines.append("The product has developed a fault: [describe the problem and when it started].")
        lines += ["", "Please arrange a repair (or a replacement) under the warranty and confirm in writing that the "
                      "claim was received before the warranty end date, together with the claim reference."]
    else:  # price_hike
        plan = f.get("plan") or what
        subject = f"Price increase on my {plan}{acct}"
        if f.get("new_price"):
            lines.append(f"I have seen that the price of my {plan} plan{acct} is going up from "
                         f"{f['old_price']} to {f['new_price']}.")
        else:
            lines.append(f"I am reviewing what I pay for my {plan} plan{acct}, currently {f['old_price']}.")
        ask = f"I would like to keep my current price of {f['old_price']}"
        if f.get("cheaper_plan") and f.get("cheaper_price"):
            ask += f", or to be moved to the {f['cheaper_plan']} plan at {f['cheaper_price']}"
        lines.append(ask + ".")
        if f["renewal"]:
            lines.append(f"If neither is possible, please treat this as notice, in accordance with the notice terms "
                         f"of my {doc_word}, that I will cancel before my next renewal on {f['renewal']}, "
                         f"effective at the end of the current term.")
        lines += ["", "Please confirm in writing which option you can offer, and the price I will be charged."]
    lines += _signoff(s)
    return subject, "\n".join(lines)


def _uncle_ps(f: dict[str, Any]) -> str:
    if f["kind"] == "warranty_claim":
        return UNCLE_PS_WARRANTY
    if f["kind"] == "price_hike":
        return UNCLE_PS_PRICE
    seed = int(hashlib.md5(f["doc_id"].encode()).hexdigest(), 16)
    return UNCLE_PS[seed % len(UNCLE_PS)]


# ------------------------------------------------------------------ fact check

def required(f: dict[str, Any], s: dict[str, str]) -> list[str]:
    """Strings that must appear verbatim in any version of the letter body."""
    req = [f["vendor"], s["name"], s["address"]]
    for k in ("item", "account", "serial", "cheaper_plan"):
        if k == "item" and f["kind"] == "price_hike":
            continue  # the letter names the watched plan instead
        if f.get(k):
            req.append(f[k])
    if f["kind"] == "cancel":
        req.append("end of the current term")
    if f["kind"] == "price_hike" and f.get("plan"):
        req.append(f["plan"])
    return [r for r in req if r]


def check(reference: str, candidate: str, f: dict[str, Any], s: dict[str, str]) -> dict[str, Any]:
    """Every date/amount in the reference unchanged, nothing invented, required strings present
    verbatim, no long digit runs (full account numbers), no P.S. in the body."""
    ok, missing, invented = parity(reference, candidate, [f["vendor"]])
    absent = [r for r in required(f, s) if r not in candidate]
    # Exact-form check on top of the (normalising) parity check: the canonical tokens must be verbatim.
    absent += [t for t in tokens(reference) if t not in candidate and t not in absent]
    long_digits = _LONG_DIGITS.findall(candidate)
    has_ps = bool(re.search(r"(?mi)^\s*P\.?\s?S\b", candidate))
    return {"ok": ok and not absent and not long_digits and not has_ps,
            "missing": missing, "invented": invented, "absent": absent,
            "long_digits": long_digits, "has_ps": has_ps, "checked": len(tokens(reference)) + len(required(f, s))}


# ------------------------------------------------------------------ draft

def draft(doc_id: str, kind: str = "cancel", persona: str = "normal", sender: dict | None = None) -> dict:
    """Draft (but do not store) a letter for a document. Use save() to persist it."""
    f = facts_for(doc_id, kind)
    s = sender_info(sender)
    subject, body = template(f, s)
    report = check(body, body, f, s)
    writer = "template"
    polished = llm.chat([{"role": "system", "content": LETTER_SYSTEM},
                         {"role": "user", "content": body}], temperature=0.3)
    if polished and polished.strip():
        cand = polished.strip()
        r = check(body, cand, f, s)
        if r["ok"]:
            body, writer, report = cand, "llm", r
        else:
            report = {**report, "rejected_llm": True,
                      "llm_problems": {k: v for k, v in r.items() if v and k not in ("ok", "checked")}}
    persona = "uncle" if persona == "uncle" else "normal"
    warnings = []
    today = date.today()
    if kind == "warranty_claim":
        deadline_iso, deadline_label = f.get("warranty_end_iso"), f.get("warranty_end")
    else:
        deadline_iso, deadline_label = f.get("notice_deadline_iso"), f.get("notice_deadline")
    if deadline_iso:
        left = (date.fromisoformat(deadline_iso) - today).days
        if left < 0:
            warnings.append(f"The deadline ({deadline_label}) has passed; the vendor may refuse. Send it anyway and ask.")
        elif left <= 7:
            warnings.append(f"Only {left} day(s) left before the deadline. Send it today.")
    if PLACEHOLDER_NAME in body or PLACEHOLDER_ADDRESS in body:
        warnings.append("Fill in your name and address before sending.")
    if kind == "warranty_claim":
        warnings.append("Describe the fault where the letter says [describe the problem ...].")
    return {
        "doc_id": doc_id, "doc_name": f["doc_name"], "kind": kind, "vendor": f["vendor"],
        "to_email": f["to_email"], "subject": subject, "body": body,
        "ps": _uncle_ps(f) if persona == "uncle" else "", "persona": persona, "writer": writer,
        "facts": f, "fact_check": report, "sender": s, "warnings": warnings,
    }


def text_file(letter: dict[str, Any]) -> str:
    """Plain-text export of a letter (subject + body). The uncle P.S. is never included."""
    return f"Subject: {letter['subject']}\n\n{letter['body'].strip()}\n"


# ------------------------------------------------------------------ suggestions (digest hook)

def suggestions(today: date | None = None, within_days: int = 30) -> list[dict[str, Any]]:
    """Contracts/subscriptions/policies whose notice deadline falls in [today, today+within_days]
    and that have no letter marked sent yet. Sorted by deadline."""
    today = today or date.today()
    sent = {r["doc_id"] for r in list_letters(status="sent")}
    drafted = {r["doc_id"]: r["id"] for r in reversed(list_letters(status="draft"))}
    out, seen = [], set()
    rows = store.q("""SELECT o.doc_id, o.date, o.vendor, d.name, d.extraction FROM obligations o
                      JOIN documents d ON d.id = o.doc_id WHERE o.kind='notice_deadline' ORDER BY o.date""")
    for r in rows:
        d = date.fromisoformat(r["date"])
        left = (d - today).days
        if left < 0 or left > within_days or r["doc_id"] in sent or r["doc_id"] in seen:
            continue
        try:
            x = Extraction.model_validate_json(r["extraction"]) if r["extraction"] else None
        except Exception:
            x = None
        if x is not None and x.doc_type not in CANCELLABLE:
            continue
        seen.add(r["doc_id"])
        kind = "price_hike" if any(a["kind"] == "price_increase" for a in price_alerts(r["vendor"] or "")) else "cancel"
        out.append({"doc_id": r["doc_id"], "doc_name": r["name"], "vendor": r["vendor"] or "",
                    "item": x.item if x else "", "kind": kind, "notice_deadline": r["date"],
                    "notice_deadline_label": day(d), "days_left": left,
                    "draft_id": drafted.get(r["doc_id"]),
                    "url": f"/letters/new?doc_id={r['doc_id']}&kind={kind}"})
    return out


# ------------------------------------------------------------------ compatibility

def cancellation_letter(doc_id: str, today: date | None = None, name: str | None = None) -> dict[str, Any]:
    """Compatibility wrapper (earlier API): a cancel letter as plain text, with a late/ok status."""
    today = today or date.today()
    d = draft(doc_id, kind="cancel", sender={"name": name or ""})
    f = d["facts"]
    late = bool(f.get("notice_deadline_iso")) and date.fromisoformat(f["notice_deadline_iso"]) < today
    deadline = f.get("notice_deadline_iso") or None
    if not deadline:
        _, x = _document(doc_id)
        end = x.dates.renewal or x.dates.end
        if end and x.notice_period_days:
            deadline = (end - timedelta(days=x.notice_period_days)).isoformat()
    return {"text": text_file(d), "status": "late" if late else "ok", "vendor": d["vendor"], "deadline": deadline}
