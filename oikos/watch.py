"""Price watchers: Apify reads vendors' public price pages; we diff against history and the bills."""

from __future__ import annotations

import html
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx

from . import config, extract, featdb, gateway, store
from .fmt import find_money, money, norm_name, same_vendor

log = logging.getLogger("oikos.watch")

# Prices preceded by these words are old/struck prices, not the current one.
_OLD_PRICE = re.compile(r"\b(was|previously|regular(?:ly)?|reg\.?|before|old price|list price|instead of|normally)\s*:?\s*$", re.I)
_NOW = re.compile(r"\b(now|today|new price|sale)\b\s*:?\s*$", re.I)
_PERIOD_AFTER = re.compile(r"^\s*(?:/\s*|per\s+|a\s+|an\s+|each\s+|every\s+)?"
                           r"(mo|mon|mth|month|monthly|yr|year|yearly|annum|annual|annually|wk|week|weekly)\b", re.I)
_YEARLY_HINT = re.compile(r"\b(billed (?:annually|yearly)|per year|a year|/\s*yr|/\s*year|annual plan|paid annually)\b", re.I)
_NAME_TRAIL = re.compile(r"(?:\s+|^)(?:from|starting at|starts at|only|just|now|for|at|was|price:?)\s*$", re.I)
_NOT_A_PLAN = {"total", "price", "prices", "from", "only", "now", "save", "you save", "discount", "off", "tax", "vat",
               "subtotal", "was", "regular", "per month", "month", "monthly", "year"}
_NAME_OK = re.compile(r"^[^\W\d_][\w .+&/'()\-]{1,60}$")


@dataclass
class Plan:
    name: str
    price: float
    currency: str
    period: str | None = None      # monthly | yearly | weekly | None (not stated)
    from_price: bool = False       # "from $X": a starting price

    @property
    def monthly(self) -> float:
        if self.period == "yearly":
            return round(self.price / 12, 4)
        if self.period == "weekly":
            return round(self.price * 52 / 12, 4)
        return self.price


def html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw)
    # Struck-through old prices ("<s>$22.99</s> $24.99") are history, not the current price.
    raw = re.sub(r"(?is)<(del|s|strike)\b[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h\d|tr|section|article|dd|dt|header|footer)>", "\n", raw)
    raw = re.sub(r"(?i)</t[dh]>", " ", raw)
    raw = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(raw)
    return "\n".join(re.sub(r"[ \t ]+", " ", ln).strip() for ln in text.splitlines() if ln.strip())


def _clean_markdown(text: str) -> str:
    text = re.sub(r"~~.*?~~", " ", text)                       # struck prices in markdown
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)          # images
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)       # links -> their text
    text = re.sub(r"[*_`#>]+", " ", text)
    return text


def _clean_name(s: str) -> str:
    s = re.sub(r"\s+", " ", s).strip(" -–—:|•·*#\t")
    for _ in range(3):
        s2 = _NAME_TRAIL.sub("", s).strip(" -–—:|•·*#\t")
        if s2 == s:
            break
        s = s2
    return s


def _plan_name_ok(name: str) -> bool:
    return bool(name) and len(name) >= 2 and name.lower() not in _NOT_A_PLAN and bool(_NAME_OK.match(name)) \
        and len(name.split()) <= 8 and not find_money(name)


def _period(after: str, line: str, next_line: str = "") -> str | None:
    m = _PERIOD_AFTER.match(after) or _PERIOD_AFTER.match(next_line)
    if m:
        w = m.group(1).lower()
        return "yearly" if w.startswith(("y", "ann")) else "weekly" if w.startswith("w") else "monthly"
    if _YEARLY_HINT.search(line):
        return "yearly"
    return None


def parse_plans(text: str) -> list[Plan]:
    """Plans and prices from a price page's text (or markdown).

    Handles "Plan — $9.99 / month", "Plan: 9,99 € per month", two-line cards (name, then price),
    "from $X", "was $22.99 now $24.99", struck-through old prices, annual prices ("$99 / year"),
    any currency symbol or ISO code and both 1,234.56 / 1.234,56 conventions.
    """
    plans: dict[str, Plan] = {}
    lines = [ln.strip() for ln in _clean_markdown(text).splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        hits = find_money(ln)
        if not hits:
            continue
        cands = [h for h in hits if not _OLD_PRICE.search(ln[:h[2]])]
        after_now = [h for h in cands if _NOW.search(ln[:h[2]])]
        chosen = (after_now or cands or hits[-1:])[0]
        if len(hits) > 1 and not after_now and len(cands) == len(hits):
            # "Premium $22.99 $24.99" (an unmarked strikethrough lost in text extraction): the last is current.
            between = ln[hits[0][3]:hits[1][2]]
            if not re.search(r"[A-Za-z]{3,}", between):
                chosen = hits[-1]
        cur, price, start, end = chosen
        name = _clean_name(ln[:hits[0][2]])
        from_price = bool(re.search(r"\b(from|starting at|starts at)\s*$", ln[:start], re.I))
        if not _plan_name_ok(name):
            prev = _clean_name(lines[i - 1]) if i > 0 else ""
            if not (name == "" or not re.search(r"[A-Za-z]", name)) or not _plan_name_ok(prev):
                continue
            name = prev
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        plans.setdefault(name, Plan(name, price, cur, _period(ln[end:], ln, nxt), from_price))
    return list(plans.values())


def _match_plan(plans: list[Plan], plan_name: str) -> Plan | None:
    want = norm_name(plan_name)
    if not want:
        return None
    exact = [p for p in plans if norm_name(p.name) == want]
    if exact:
        return exact[0]
    contains = [p for p in plans if f" {want} " in f" {norm_name(p.name)} "]
    if contains:
        return min(contains, key=lambda p: len(p.name))
    wt = set(want.split())
    best, score = None, 0.0
    for p in plans:
        pt = set(norm_name(p.name).split())
        s = len(wt & pt) / max(len(wt | pt), 1)
        if s > score:
            best, score = p, s
    return best if score >= 0.6 else None


# ------------------------------------------------------------------ fetching

def _item_text(item: Any) -> str:
    if isinstance(item, str):
        return item
    if not isinstance(item, dict):
        return ""
    for k in ("text", "markdown", "content", "pageContent", "body", "pageText"):
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            return _clean_markdown(v) if k == "markdown" else v
    for k in ("html", "pageHtml", "rawHtml"):
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            return html_to_text(v)
    return ""


def apify_items_text(data: Any) -> str:
    """Text from any Apify result shape: a dataset list, {"items": [...]}, {"data": {"items": [...]}}, one item."""
    if isinstance(data, dict):
        if isinstance(data.get("error"), (dict, str)):
            err = data["error"]
            raise RuntimeError(f"Apify error: {err.get('message') if isinstance(err, dict) else err}")
        inner = data.get("data") if isinstance(data.get("data"), (dict, list)) else None
        items = data.get("items") or (inner.get("items") if isinstance(inner, dict) else inner) or [data]
    elif isinstance(data, list):
        items = data
    else:
        items = []
    texts = [t for t in (_item_text(i) for i in items) if t.strip()]
    if not texts:
        raise RuntimeError("Apify returned no page text")
    return "\n".join(texts)


def _post_with_retry(c: httpx.Client, path: str, **kw: Any) -> httpx.Response:
    """POST, retrying once on 429/503 (honouring Retry-After up to 10 s)."""
    for attempt in range(2):
        r = c.post(path, **kw)
        if r.status_code in (429, 503) and attempt == 0:
            try:
                wait = min(10.0, float(r.headers.get("retry-after", "3")))
            except ValueError:
                wait = 3.0
            time.sleep(wait)
            continue
        r.raise_for_status()
        return r
    return r


def fetch_via_apify(url: str) -> str:
    c = gateway.client("apify", timeout=float(config.get("apify.timeout_s", 120)) + 30)
    if c is None:
        raise RuntimeError("Apify connector not available")
    actor = config.get("apify.actor", "apify~website-content-crawler")
    body = {"startUrls": [{"url": url}], "maxCrawlPages": 1, "maxCrawlDepth": 0, "crawlerType": "cheerio",
            "saveMarkdown": True, "saveHtml": False, "removeCookieWarnings": True}
    c.close()
    # The Sprites Apify connector only proxies the async run API (start, poll, read the dataset),
    # not run-sync-get-dataset-items; discover.run_actor does exactly that, with cost caps and logging.
    from . import discover
    items = discover.run_actor(actor, body, purpose="watch", timeout_s=int(config.get("apify.timeout_s", 120)),
                               memory_mb=1024, max_items=1)
    return apify_items_text(items)


def fetch_direct(url: str) -> str:
    r = httpx.get(url, timeout=30, follow_redirects=True, headers={"User-Agent": "Oikos price watcher"})
    r.raise_for_status()
    ctype = r.headers.get("content-type", "")
    return html_to_text(r.text) if "html" in ctype or "<" in r.text[:200] else r.text


def fetch(url: str) -> tuple[str, str]:
    mode = config.get("apify.mode", "auto")
    if mode in ("auto", "gateway") and gateway.base_url("apify"):
        try:
            return fetch_via_apify(url), "apify"
        except Exception as exc:
            log.warning("apify fetch failed for %s: %s", url, exc)
            if mode == "gateway":
                raise
    return fetch_direct(url), "direct"


# ------------------------------------------------------------------ what we pay

def what_we_pay_detail(vendor: str, plan: str = "") -> dict[str, Any] | None:
    """The most recent recurring document from this vendor (fuzzy vendor match), preferring the watched plan."""
    from .digest import monthly_equivalent

    best = None
    for r in store.q("SELECT name, extraction, ingested_at FROM documents WHERE status='ingested' AND extraction IS NOT NULL"):
        try:
            x = extract.Extraction.model_validate_json(r["extraction"])
        except Exception:
            continue
        if not same_vendor(x.vendor, vendor) or x.amount.value is None:
            continue
        m = monthly_equivalent(x)
        plan_hit = bool(plan) and norm_name(plan) in norm_name(x.item)
        key = (m is not None, plan_hit, x.dates.issued.isoformat() if x.dates.issued else "", r["ingested_at"])
        if best is None or key > best[0]:
            best = (key, {"amount": x.amount.value, "currency": x.amount.currency, "doc": r["name"],
                          "period": x.period, "monthly": m if m is not None else x.amount.value, "item": x.item})
    return best[1] if best else None


def what_we_pay(vendor: str) -> tuple[float | None, str, str | None]:
    """Amount on the most recent document from this vendor: (amount, currency, doc_name)."""
    d = what_we_pay_detail(vendor)
    return (d["amount"], d["currency"], d["doc"]) if d else (None, config.get("currency", "USD"), None)


# ------------------------------------------------------------------ alerts

def _alert(kind: str, vendor: str, message: str, data: dict[str, Any]) -> bool:
    """Insert an alert unless the same one is already open."""
    sig = json.dumps({"kind": kind, "vendor": vendor, "sig": data.get("sig")}, sort_keys=True)
    for r in store.q("SELECT data FROM alerts WHERE vendor=? AND kind=? AND dismissed=0", (vendor, kind)):
        if json.loads(r["data"] or "{}").get("_sig") == sig:
            return False
    data = {**data, "_sig": sig}
    store.run("INSERT INTO alerts(kind, vendor, message, data, created_at) VALUES (?,?,?,?,?)",
              (kind, vendor, message, json.dumps(data), store.now()))
    store.event("alert", message)
    return True


RESOLVED = 2   # alerts.dismissed: 0 open, 1 dismissed by a person, 2 resolved automatically


def _resolve_where(vendor: str, kind: str, pred, reason: str) -> int:
    n = 0
    for r in store.q("SELECT id, data FROM alerts WHERE vendor=? AND kind=? AND dismissed=0", (vendor, kind)):
        data = json.loads(r["data"] or "{}")
        if pred(data):
            data["resolved"] = reason
            data["resolved_at"] = store.now()
            store.run("UPDATE alerts SET dismissed=?, data=? WHERE id=?", (RESOLVED, json.dumps(data), r["id"]))
            store.event("alert", f"resolved: {vendor} {kind.replace('_', ' ')} ({reason})")
            n += 1
    return n


def _same(a: float | None, b: float | None) -> bool:
    return a is not None and b is not None and abs(a - b) < 0.005


def _comparable(value: float, cur: str, ref_cur: str) -> float:
    if cur.upper() == (ref_cur or cur).upper():
        return value
    try:
        from . import insights
        return insights.to_base(value, cur) or value
    except Exception:
        return value


def check(entry: dict[str, Any], fetcher=None, cache: dict[str, tuple[str, str]] | None = None) -> dict[str, Any]:
    """Read one watched page, diff against the last snapshot and the bill, raise and resolve alerts.

    `fetcher(url) -> (text, via)` overrides how the page is read (the demo uses it); `cache` shares
    one fetch between entries that watch different plans on the same page.
    """
    vendor, plan_name = entry["vendor"], entry.get("plan", "")
    url = entry["url"].replace("{self}", config.self_url())
    try:
        if cache is not None and url in cache:
            text, via = cache[url]
        else:
            text, via = (fetcher or fetch)(url)
            if cache is not None:
                cache[url] = (text, via)
    except Exception as exc:
        msg = str(exc)[:200]
        _alert("watch_error", vendor, f"Couldn't read {vendor}'s price page: {msg}", {"sig": msg[:80], "url": url})
        return {"vendor": vendor, "error": msg, "alerts": []}
    # The page loaded: fetch errors for it are over.
    _resolve_where(vendor, "watch_error", lambda d: d.get("url") == url and d.get("sig") != "noplan", "page readable again")
    plans = parse_plans(text)
    current = _match_plan(plans, plan_name)
    prev = store.one("SELECT price, currency FROM price_snapshots WHERE vendor=? AND plan=? AND price IS NOT NULL "
                     "ORDER BY id DESC LIMIT 1", (vendor, plan_name))
    store.run("INSERT INTO price_snapshots(vendor, plan, url, price, currency, plans, via, fetched_at) VALUES (?,?,?,?,?,?,?,?)",
              (vendor, plan_name, url, current.price if current else None, current.currency if current else None,
               json.dumps([p.__dict__ for p in plans]), via, store.now()))
    new_alerts: list[str] = []
    pay = what_we_pay_detail(vendor, plan_name)
    paying = pay["amount"] if pay else None
    if current is None:
        if _alert("watch_error", vendor, f"Plan '{plan_name}' not found on {vendor}'s price page",
                  {"sig": "noplan", "url": url, "plan": plan_name}):
            new_alerts.append("watch_error")
        return {"vendor": vendor, "via": via, "plans": [p.__dict__ for p in plans], "current": None,
                "paying": paying, "alerts": new_alerts}
    _resolve_where(vendor, "watch_error", lambda d: d.get("sig") == "noplan" and d.get("url") == url, "plan found")

    cur = current.currency
    # Baseline: the last snapshot (same page, same period), else what the bill says (monthly terms).
    if prev and (prev["currency"] or cur) == cur:
        base, base_cur, now_v = prev["price"], cur, current.price
    elif pay:
        base, base_cur = pay["monthly"], pay["currency"]
        now_v = _comparable(current.monthly, cur, base_cur)
        base = _comparable(base, base_cur, cur) if base_cur != cur else base
    else:
        base, base_cur, now_v = None, cur, current.price

    # Auto-resolve: a hike that was reverted, a cut that was undone.
    _resolve_where(vendor, "price_increase",
                   lambda d: d.get("plan") == plan_name and d.get("old") is not None and current.price <= d["old"] + 0.004,
                   "price went back down")
    _resolve_where(vendor, "price_decrease",
                   lambda d: d.get("plan") == plan_name and d.get("new") is not None and current.price > d["new"] + 0.004,
                   "price went back up")

    if base is not None and now_v > base + 0.004:
        old_show = base if (prev and (prev["currency"] or cur) == cur) else (pay["monthly"] if pay else base)
        old_cur = cur if (prev and (prev["currency"] or cur) == cur) else (pay["currency"] if pay else cur)
        pct = (now_v - base) / base * 100 if base else 0.0
        per = {"yearly": " a year", "monthly": " a month", "weekly": " a week"}.get(current.period or "", "")
        msg = (f"{vendor} raised {plan_name} from {money(old_show, old_cur)} to {money(current.price, cur)}{per} "
               f"(+{pct:.0f}%).")
        if pay:
            msg += f" Your {pay['doc']} shows you pay {money(paying, pay['currency'])}; expect {money(current.price, cur)} next cycle."
        old_same_cur = old_show if old_cur == cur else None
        if _alert("price_increase", vendor, msg, {"sig": current.price, "old": old_same_cur if old_same_cur is not None else base,
                                                  "new": current.price, "currency": cur, "url": url, "plan": plan_name,
                                                  "period": current.period, "via": via}):
            new_alerts.append("price_increase")
    elif prev and (prev["currency"] or cur) == cur and current.price < prev["price"] - 0.004:
        if _alert("price_decrease", vendor, f"{vendor} cut {plan_name} to {money(current.price, cur)} "
                  f"(was {money(prev['price'], cur)}).", {"sig": current.price, "url": url, "plan": plan_name,
                                                         "old": prev["price"], "new": current.price, "currency": cur}):
            new_alerts.append("price_decrease")

    # Cheaper variants of the same plan ("Premium Annual Saver"), compared in monthly terms.
    ref_m = _comparable(pay["monthly"], pay["currency"], cur) if pay else current.monthly
    ref_show, ref_cur = (pay["amount"], pay["currency"]) if pay else (current.price, cur)
    still_cheaper: set[str] = set()
    want = norm_name(plan_name)
    for p in plans:
        if p is current or (want and f" {want} " not in f" {norm_name(p.name)} "):
            continue
        pm = _comparable(p.monthly, p.currency, cur)
        if pm < ref_m - 0.004:
            saving = round((ref_m - pm) * 12, 2)
            sig = f"{p.name}:{p.price}"
            still_cheaper.add(sig)
            per = {"yearly": " a year", "weekly": " a week"}.get(p.period or "", "")
            if _alert("cheaper_plan", vendor,
                      f"{vendor} now lists '{p.name}' at {money(p.price, p.currency)}{per}, cheaper than the "
                      f"{money(ref_show, ref_cur)} you pay for {plan_name}: about {money(saving, cur)} a year saved.",
                      {"sig": sig, "plan": p.name, "watch_plan": plan_name, "price": p.price, "currency": p.currency,
                       "period": p.period, "ref": ref_m, "saving_yearly": saving, "url": url}):
                new_alerts.append("cheaper_plan")
    _resolve_where(vendor, "cheaper_plan",
                   lambda d: d.get("url") == url and d.get("watch_plan", plan_name) == plan_name
                   and f"{d.get('plan')}:{d.get('price')}" not in still_cheaper, "no longer listed or no longer cheaper")
    return {"vendor": vendor, "via": via, "plans": [p.__dict__ for p in plans],
            "current": current.__dict__ if current else None, "paying": paying, "alerts": new_alerts}


def _last_checked(entry: dict[str, Any]) -> str | None:
    r = store.one("SELECT fetched_at FROM price_snapshots WHERE vendor=? AND plan=? ORDER BY id DESC LIMIT 1",
                  (entry["vendor"], entry.get("plan", "")))
    return r["fetched_at"] if r else None


def is_due(entry: dict[str, Any], now: datetime | None = None, min_minutes: float | None = None) -> bool:
    """Per-entry schedule: an entry runs every `every_hours` (entry, else apify.every_hours, default 6)."""
    last = _last_checked(entry)
    if not last:
        return True
    now = now or datetime.now(timezone.utc)
    age = (now - datetime.fromisoformat(last)).total_seconds() / 60
    if min_minutes is not None:
        return age >= min_minutes
    every = float(entry.get("every_hours") or config.get("apify.every_hours", 6))
    return age >= every * 60 - 1


def entries(include_disabled: bool = False) -> list[dict[str, Any]]:
    """Watched pages: the ones in config (fixed) plus the ones added in the UI (stored in SQLite)."""
    featdb.ensure()
    out = [{**e, "id": None, "origin": "config", "enabled": True} for e in config.get("watch", [])]
    sql = "SELECT * FROM watchers" + ("" if include_disabled else " WHERE enabled=1") + " ORDER BY id"
    for r in store.q(sql):
        out.append({"vendor": r["vendor"], "url": r["url"], "plan": r["plan"], "id": r["id"], "origin": "ui",
                    "enabled": bool(r["enabled"])})
    return out


def add_watcher(vendor: str, url: str, plan: str) -> int:
    featdb.ensure()
    vendor, url, plan = vendor.strip(), url.strip(), plan.strip()
    if not vendor or not plan:
        raise ValueError("a watcher needs a vendor and a plan name")
    if not re.match(r"^(https?://|\{self\}/)", url):
        raise ValueError("the price page URL must start with http:// or https://")
    if any(e["vendor"].lower() == vendor.lower() and e["plan"].lower() == plan.lower() and e["url"] == url
           for e in entries(include_disabled=True)):
        raise ValueError(f"already watching {vendor} {plan} on that page")
    wid = store.run("INSERT INTO watchers(vendor, url, plan, enabled, created_at) VALUES (?,?,?,1,?)",
                    (vendor[:80], url[:500], plan[:80], store.now()))
    store.event("watch", f"now watching {vendor} {plan} at {url}")
    return wid


def remove_watcher(wid: int) -> None:
    store.run("DELETE FROM watchers WHERE id=?", (wid,))


def set_watcher_enabled(wid: int, enabled: bool) -> None:
    store.run("UPDATE watchers SET enabled=? WHERE id=?", (int(enabled), wid))


def run_all(vendor: str | None = None, force: bool = True, due_only: bool = False, fetcher=None) -> list[dict[str, Any]]:
    """Check every watched page, or only one vendor's pages.

    due_only: only entries whose own schedule is due (`every_hours`), for a frequent scheduler tick.
    force=False: also skip entries checked less than apify.min_interval_minutes ago (rate limit).
    Pages shared by several entries are fetched once per run.
    """
    todo = [e for e in entries() if vendor is None or same_vendor(e["vendor"], vendor)]
    min_gap = float(config.get("apify.min_interval_minutes", 0) or 0)
    cache: dict[str, tuple[str, str]] = {}
    results = []
    for e in todo:
        if due_only and not is_due(e):
            results.append({"vendor": e["vendor"], "skipped": "not due yet", "alerts": []})
            continue
        if not force and min_gap and not is_due(e, min_minutes=min_gap):
            results.append({"vendor": e["vendor"], "skipped": f"checked less than {min_gap:g} min ago", "alerts": []})
            continue
        results.append(check(e, fetcher=fetcher, cache=cache))
    store.kv_set("last_watch", store.now())
    return results


def all_alerts(kind: str = "", include_dismissed: bool = True, limit: int = 200) -> list[dict[str, Any]]:
    sql, params = "SELECT * FROM alerts WHERE 1=1", []
    if kind:
        sql += " AND kind=?"
        params.append(kind)
    if not include_dismissed:
        sql += " AND dismissed=0"
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    out = []
    for r in store.q(sql, params):
        d = dict(r)
        d["data"] = json.loads(r["data"] or "{}")
        out.append(d)
    return out


def set_dismissed(aid: int, dismissed: bool) -> None:
    store.run("UPDATE alerts SET dismissed=? WHERE id=?", (int(dismissed), aid))


def dismiss_all() -> int:
    n = store.one("SELECT COUNT(*) n FROM alerts WHERE dismissed=0")["n"]
    store.run("UPDATE alerts SET dismissed=1 WHERE dismissed=0")
    return n


def open_alerts(limit: int = 50) -> list[dict[str, Any]]:
    out = []
    for r in store.q("SELECT * FROM alerts WHERE dismissed=0 ORDER BY id DESC LIMIT ?", (limit,)):
        d = dict(r)
        d["data"] = json.loads(r["data"] or "{}")
        out.append(d)
    return out
