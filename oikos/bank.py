"""Bank statement import (CSV from any bank, any country) and what it tells us.

- Columns are found by header names in several languages; delimiter, decimal convention, sign style
  ("-12,34", "12.34-", "(12.34)", separate debit/credit columns) and date order are detected.
- Privacy: descriptions and account columns are masked with extract.mask_numbers() (IBANs, card and account
  numbers keep only their last 4). The uploaded file is parsed in memory and never written to disk.
- Outgoing transactions are matched to bills and deadlines (vendor words + amount + date window) and logged
  as payments, which marks the deadline done.
- Charges that recur monthly or yearly but have no document behind them are reported as "unknown subscriptions".
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from datetime import date, timedelta
from statistics import median
from typing import Any

from . import extract, featdb as fdb, fmt, insights, planner, store
from . import locale as loc
from .fmt import money, norm_name

HEADERS = {
    "date": ["booking date", "transaction date", "posting date", "posted", "date", "buchungstag", "buchungsdatum",
             "datum", "valutadatum", "wertstellung", "date d'operation", "date operation", "date de valeur",
             "fecha operacion", "fecha valor", "fecha", "data operazione", "data contabile", "data valuta", "data",
             "boekdatum", "transactiedatum", "datum transactie"],
    "description": ["description", "details", "payee", "merchant", "name", "narrative", "memo", "reference",
                    "verwendungszweck", "beschreibung", "buchungstext", "empfanger", "auftraggeber", "zahlungsempfanger",
                    "libelle", "libelle operation", "description operation", "beneficiaire", "concepto", "descripcion",
                    "beneficiario", "descrizione", "causale", "omschrijving", "naam", "tegenpartij", "mededelingen"],
    "amount": ["amount", "transaction amount", "value", "betrag", "umsatz", "montant", "importe", "importo", "bedrag",
               "valor", "amount (eur)", "amount (usd)", "amount (gbp)"],
    "debit": ["debit", "withdrawal", "withdrawals", "paid out", "money out", "out", "soll", "lastschrift", "debit amount",
              "montant debit", "cargo", "cargos", "addebito", "addebiti", "uscite", "af", "debet"],
    "credit": ["credit", "deposit", "deposits", "paid in", "money in", "in", "haben", "gutschrift", "credit amount",
               "montant credit", "abono", "abonos", "accredito", "accrediti", "entrate", "bij", "credit"],
    "currency": ["currency", "currency code", "ccy", "wahrung", "devise", "moneda", "divisa", "valuta code"],
    "account": ["account", "account number", "iban", "konto", "kontonummer", "compte", "cuenta", "conto", "rekening"],
}


# ------------------------------------------------------------------ parsing

def _decode(raw: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _dialect(text: str) -> str:
    sample = "\n".join(text.splitlines()[:20])
    counts = {d: sum(line.count(d) for line in sample.splitlines()) for d in (";", ",", "\t", "|")}
    return max(counts, key=counts.get) if any(counts.values()) else ","


def _header_map(row: list[str]) -> dict[str, int]:
    folded = [loc.fold(c).strip().strip('"').replace("_", " ") for c in row]
    out: dict[str, int] = {}
    for field, names in HEADERS.items():
        for name in names:
            if name in folded and folded.index(name) not in out.values():
                out[field] = folded.index(name)
                break
        if field not in out:  # "Betrag (EUR)", "Amount in USD"
            for i, c in enumerate(folded):
                if i not in out.values() and any(c.startswith(n + " ") or c.startswith(n + "(") for n in names):
                    out[field] = i
                    break
    return out


def parse_amount(s: str) -> float | None:
    """'-1.234,56' / '1,234.56-' / '(12.34)' / '€ -9,99' / 'CHF 12.50' -> signed float."""
    t = (s or "").strip().replace("−", "-").replace("\xa0", " ")
    if not t:
        return None
    neg = t.startswith("-") or t.endswith("-") or (t.startswith("(") and t.endswith(")")) or \
        bool(re.match(r"^[^\d-]*-", t))
    num = re.sub(r"[^\d.,' ]", "", t).replace("'", "").strip()
    v = fmt.parse_number(num)
    if v is None:
        return None
    return -v if neg else v


def _date_order(values: list[str]) -> str | None:
    """DMY or MDY from the data itself (any first part > 12 means day first)."""
    first, second = False, False
    for v in values:
        m = re.match(r"^\s*(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})", v)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            first |= a > 12
            second |= b > 12
    if first and not second:
        return "DMY"
    if second and not first:
        return "MDY"
    return None


def _parse_day(v: str, order: str | None) -> date | None:
    v = v.strip()
    m = re.match(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})", v)
    if m and order in ("DMY", "MDY"):
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        y = y + 2000 if y < 100 else y
        d, mo = (a, b) if order == "DMY" else (b, a)
        try:
            return date(y, mo, d)
        except ValueError:
            return None
    try:
        return extract.parse_date(v, order=order) if order else extract.parse_date(v)
    except TypeError:
        return extract.parse_date(v)


def parse_csv(raw: bytes, default_currency: str | None = None) -> dict[str, Any]:
    """Rows of {posted_on, description, amount, currency, account}. Masked; nothing is written anywhere."""
    text = _decode(raw)
    delim = _dialect(text)
    rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    head_i, cols = None, {}
    for i, r in enumerate(rows[:15]):  # banks often put a few lines of account info above the header
        m = _header_map(r)
        if "date" in m and ("amount" in m or "debit" in m or "credit" in m):
            head_i, cols = i, m
            break
    if head_i is None:
        raise ValueError("couldn't find the header row: need a date column and an amount (or debit/credit) column")
    body = [r for r in rows[head_i + 1:] if any(c.strip() for c in r)]
    p = loc.profile()
    order = _date_order([r[cols["date"]] for r in body if len(r) > cols["date"]]) or \
        (loc.configured_date_order() if loc.configured_date_order() != "auto" else (p.date_order if p else None))
    cur_default = (default_currency or loc.home_currency()).upper()
    out, skipped = [], 0
    for r in body:
        def cell(f: str) -> str:
            i = cols.get(f)
            return r[i].strip() if i is not None and i < len(r) else ""
        d = _parse_day(cell("date"), order)
        if "amount" in cols:
            amt = parse_amount(cell("amount"))
        else:
            deb, cre = parse_amount(cell("debit")), parse_amount(cell("credit"))
            amt = (cre or 0) - abs(deb or 0) if (deb is not None or cre is not None) else None
        if d is None or amt is None:
            skipped += 1
            continue
        found = fmt.find_money(cell("amount")) if "amount" in cols else []
        cur = cell("currency").upper()[:3] or (found[0][0] if found else cur_default)
        desc = extract.mask_numbers(re.sub(r"\s+", " ", cell("description")))[:300] or "(no description)"
        acct = re.sub(r"\D", "", cell("account"))
        out.append({"posted_on": d, "description": desc, "amount": round(amt, 2), "currency": cur,
                    "account": f"••••{acct[-4:]}" if len(acct) >= 4 else None})
    return {"rows": out, "skipped": skipped, "delimiter": delim, "date_order": order, "columns": sorted(cols)}


def import_csv(raw: bytes, filename: str = "", default_currency: str | None = None, match: bool = True) -> dict[str, Any]:
    parsed = parse_csv(raw, default_currency)
    iid = fdb.run("INSERT INTO imports(filename, rows, added, matched, info, created_at) VALUES (?,?,?,?,?,?)",
                  ((filename or "statement.csv")[-120:], len(parsed["rows"]), 0, 0,
                   json.dumps({k: parsed[k] for k in ("skipped", "delimiter", "date_order", "columns")}), store.now()))
    added, seen = 0, {}
    for t in parsed["rows"]:
        base = f"{t['posted_on']}|{t['description']}|{t['amount']}|{t['currency']}|{t['account']}"
        seen[base] = seen.get(base, 0) + 1  # two identical coffees on the same day are two transactions
        h = hashlib.sha1(f"{base}|{seen[base]}".encode()).hexdigest()
        if fdb.one("SELECT 1 FROM transactions WHERE hash=?", (h,)):
            continue
        fdb.run("""INSERT INTO transactions(posted_on, description, amount, currency, account, import_id, hash, created_at)
                   VALUES (?,?,?,?,?,?,?,?)""", (t["posted_on"].isoformat(), t["description"], t["amount"], t["currency"],
                                                 t["account"], iid, h, store.now()))
        added += 1
    matched = match_payments()["matched"] if match else 0
    fdb.run("UPDATE imports SET added=?, matched=? WHERE id=?", (added, matched, iid))
    store.event("bank", f"imported {added} new transaction(s) from {filename or 'a statement'}, matched {matched}")
    return {"id": iid, "rows": len(parsed["rows"]), "added": added, "duplicates": len(parsed["rows"]) - added,
            "skipped": parsed["skipped"], "matched": matched, "date_order": parsed["date_order"],
            "delimiter": parsed["delimiter"]}


def transactions(limit: int = 500, unmatched_only: bool = False) -> list[dict[str, Any]]:
    sql = "SELECT * FROM transactions" + (" WHERE payment_id IS NULL" if unmatched_only else "") + \
          " ORDER BY posted_on DESC, id DESC LIMIT ?"
    return [dict(r) for r in fdb.q(sql, (limit,))]


def imports() -> list[dict[str, Any]]:
    return [dict(r) | {"info": json.loads(r["info"] or "{}")} for r in fdb.q("SELECT * FROM imports ORDER BY id DESC")]


def delete_import(iid: int) -> int:
    """Undo an import: its transactions go, and the payments they created are removed too."""
    n = 0
    for t in fdb.q("SELECT id, payment_id FROM transactions WHERE import_id=?", (iid,)):
        if t["payment_id"]:
            planner.delete_payment(t["payment_id"])
        n += 1
    fdb.run("DELETE FROM transactions WHERE import_id=?", (iid,))
    fdb.run("DELETE FROM imports WHERE id=?", (iid,))
    return n


# ------------------------------------------------------------------ matching

_NOISE = re.compile(r"\b(sepa|direct debit|lastschrift|dd|card|karte|pos|payment|zahlung|paiement|prelevement|pago|"
                    r"recibo|addebito|incasso|ref|mandate|mandat|online|www|com|inc|ltd|gmbh)\b")


def _words(s: str) -> set[str]:
    s = _NOISE.sub(" ", norm_name(loc.fold(s)))
    return {w for w in s.split() if len(w) >= 3 and not w.isdigit()}


def vendor_hit(vendor: str, description: str) -> bool:
    v, d = _words(vendor), _words(description)
    return bool(v) and (v <= d or len(v & d) >= max(1, min(2, len(v))))


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= max(0.01, abs(b) * 0.01)


def match_payments(window_before: int = 10, window_after: int = 25) -> dict[str, Any]:
    """Link outgoing transactions to open deadlines (or known recurring vendors) and log the payments."""
    open_rows = [d for d in planner.table(include_past=True, hide_done=True)
                 if d.amount is not None and d.kind in ("due", "renewal", "reminder")]
    rec = insights.recurring()
    matched, used = 0, set()
    for t in transactions(limit=5000, unmatched_only=True):
        if t["amount"] >= 0:
            continue
        paid = -t["amount"]
        when = date.fromisoformat(t["posted_on"])
        best = None
        for d in open_rows:
            if d.key in used or d.currency.upper() != t["currency"].upper() or not _close(paid, d.amount):
                continue
            if not (-window_before <= (when - d.date).days <= window_after):
                continue
            if not vendor_hit(d.vendor or d.label, t["description"]):
                continue
            gap = abs((when - d.date).days)
            if best is None or gap < best[0]:
                best = (gap, d)
        doc_id, key, vendor = None, None, None
        if best:
            d = best[1]
            used.add(d.key)
            key, vendor = d.key, d.vendor or d.label
            doc_id = None if getattr(d, "manual", False) or str(d.doc_id).startswith(("manual-", "asset-", "maint-", "trial-")) else d.doc_id
        else:
            r = next((r for r in rec if r["currency"].upper() == t["currency"].upper() and _close(paid, r["amount"])
                      and vendor_hit(r["vendor"], t["description"])), None)
            if r is None:
                continue
            doc_id, vendor = r["doc_id"], r["vendor"]
        pid = planner.record_payment(vendor, paid, when, currency=t["currency"], doc_id=doc_id, deadline_key=key,
                                     method="bank", note=t["description"][:120])
        fdb.run("UPDATE transactions SET payment_id=? WHERE id=?", (pid, t["id"]))
        matched += 1
    return {"matched": matched}


# ------------------------------------------------------------------ recurring charges without documents

def _merchant_key(desc: str) -> str:
    s = loc.fold(desc)
    s = re.sub(r"•+\d{4}|\d[\d/.\-: ]*\d|\d", " ", s)   # masked numbers, dates, refs
    s = _NOISE.sub(" ", s)
    s = re.sub(r"[^a-z ]+", " ", s)
    words = [w for w in s.split() if len(w) >= 3][:3]
    return " ".join(words)


def recurring_charges(min_count: int = 2) -> list[dict[str, Any]]:
    """Outgoing charges that repeat at a steady rhythm. `covered` says whether a document explains them."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for t in fdb.q("SELECT * FROM transactions WHERE amount < 0 ORDER BY posted_on"):
        k = _merchant_key(t["description"])
        if k:
            groups.setdefault((k, t["currency"]), []).append(dict(t))
    vendors = [r["vendor"] for r in insights.recurring()] + [v["vendor"] for v in insights.vendors()]
    out = []
    for (k, cur), ts in groups.items():
        if len(ts) < min_count:
            continue
        days = [date.fromisoformat(t["posted_on"]) for t in ts]
        gaps = [(b - a).days for a, b in zip(days, days[1:])]
        g = median(gaps) if gaps else 0
        rhythm = "monthly" if 25 <= g <= 35 else "yearly" if 350 <= g <= 380 else "weekly" if 6 <= g <= 8 else None
        if not rhythm:
            continue
        amounts = [-t["amount"] for t in ts]
        typical = median(amounts)
        if any(abs(a - typical) > typical * 0.15 for a in amounts[-3:]):
            continue  # a groceries shop that happens to be monthly is not a subscription
        monthly = typical * {"monthly": 1, "yearly": 1 / 12, "weekly": 52 / 12}[rhythm]
        covered = any(vendor_hit(v, ts[-1]["description"]) for v in vendors)
        out.append({"merchant": k, "example": ts[-1]["description"], "currency": cur, "count": len(ts),
                    "rhythm": rhythm, "typical": round(typical, 2), "monthly": round(monthly, 2),
                    "monthly_base": insights.to_base(monthly, cur), "last": ts[-1]["posted_on"],
                    "next_expected": (days[-1] + timedelta(days=round(g))).isoformat(), "covered": covered})
    return sorted(out, key=lambda r: (r["covered"], -(r["monthly_base"] or r["monthly"])))


def unknown_subscriptions() -> list[dict[str, Any]]:
    return [r for r in recurring_charges() if not r["covered"]]


# ------------------------------------------------------------------ expected vs actual

def actual_vs_expected(months: int = 3, today: date | None = None) -> list[dict[str, Any]]:
    """Per recurring vendor: what the documents say it costs vs. what left the account (own currency)."""
    today = today or date.today()
    since = (today - timedelta(days=round(months * 30.44))).isoformat()
    txs = [dict(t) for t in fdb.q("SELECT * FROM transactions WHERE amount < 0 AND posted_on >= ?", (since,))]
    out = []
    for r in insights.recurring():
        hits = [t for t in txs if t["currency"].upper() == r["currency"].upper() and vendor_hit(r["vendor"], t["description"])]
        actual = round(sum(-t["amount"] for t in hits), 2)
        expected = round(r["monthly"] * months, 2)
        out.append({"vendor": r["vendor"], "currency": r["currency"], "expected": expected, "actual": actual,
                    "diff": round(actual - expected, 2), "transactions": len(hits),
                    "flag": ("not seen in the bank" if not hits else
                             "paying more than documented" if actual > expected * 1.05 + 0.01 else "")})
    return out


def summary() -> dict[str, Any]:
    out_by: dict[str, float] = {}
    in_by: dict[str, float] = {}
    for t in fdb.q("SELECT amount, currency FROM transactions"):
        (out_by if t["amount"] < 0 else in_by)[t["currency"]] = round(
            (out_by if t["amount"] < 0 else in_by).get(t["currency"], 0) + abs(t["amount"]), 2)
    n = fdb.one("SELECT COUNT(*) n, SUM(payment_id IS NOT NULL) m FROM transactions")
    return {"transactions": n["n"], "matched": n["m"] or 0, "out": out_by, "in": in_by,
            "out_text": " + ".join(money(v, c) for c, v in sorted(out_by.items())) or "—",
            "in_text": " + ".join(money(v, c) for c, v in sorted(in_by.items())) or "—"}
