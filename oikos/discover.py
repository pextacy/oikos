"""Price-page discovery: find a vendor's public pricing page with Apify, so nobody has to paste a URL.

Flow, per vendor from the household's documents (subscriptions, contracts and bills with no watcher yet):

1. Build search queries: "<vendor> <plan> <pricing words>" in the household's / document's language,
   plus an English one, targeted at the document's country (Google `gl` / `hl`).
2. Run `apify~google-search-scraper` through the Sprites Apify connector (one run, newline-separated queries).
3. Pick the best few organic results and read them with ONE `apify~website-content-crawler` run
   (several startUrls, depth 0, raw-HTTP crawler).
4. Score each page with `watch.parse_plans`: plans and prices found, vendor named on the page / in the
   domain, the plan from our documents matched, the document's currency used, the price close to our bill.
5. Store the ranked candidates in `discover_suggestions` (status suggested / accepted / rejected).
   `accept(id)` adds the watcher with `watch.add_watcher`; nothing is added automatically unless
   `discover.auto_accept` is true.

Apify API (https://docs.apify.com/api/v2):
- POST v2/actors/<user>~<actor>/runs (the Sprites Apify connector rejects the v2/acts alias)?timeout=&memory=&maxItems=&maxTotalChargeUsd=&waitForFinish=60
  starts a run and returns {"data": {"id", "status", "defaultDatasetId"}}; we log the run id.
- GET v2/actor-runs/<runId>?waitForFinish=60 until the status is terminal; past our deadline we
  POST v2/actor-runs/<runId>/abort so a stuck run stops costing money.
- GET v2/datasets/<datasetId>/items?clean=true&limit=N reads the results.
We use the async run endpoints rather than run-sync-get-dataset-items because the sync endpoint does not
return the run id (needed for the log and for aborting) and drops all run info if the connection breaks.

Safety: fetched page text is data. It is only ever fed to regexes (`watch.parse_plans`); nothing in it is
executed, followed, sent to an LLM or stored beyond the parsed plans and a truncated title. Links found on
pages are never followed (maxCrawlDepth 0). Without the Apify connector discovery reports
"needs the Apify connector": there is deliberately no fallback that scrapes a search engine directly.

Config (all optional, defaults in code): discover.max_per_run, discover.auto_accept,
discover.auto_accept_min_score, discover.min_score, discover.top_n, discover.results_per_query,
discover.keep_per_vendor, discover.revisit_days, discover.search_actor, discover.crawl_actor,
discover.search_timeout_s, discover.crawl_timeout_s, discover.search_memory_mb, discover.crawl_memory_mb,
discover.max_charge_usd, discover.api_prefix, discover.day, discover.hour, discover.max_text_chars.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable
from urllib.parse import urlsplit, urlunsplit

import httpx

from . import config, gateway, store, watch
from . import locale as loc
from .fmt import norm_name, same_vendor

log = logging.getLogger("oikos.discover")

DDL = """
CREATE TABLE IF NOT EXISTS discover_suggestions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, vendor TEXT NOT NULL, doc_plan TEXT, url TEXT NOT NULL, title TEXT,
    score REAL NOT NULL, plans TEXT, matched_plan TEXT, price REAL, currency TEXT, period TEXT,
    reasons TEXT, status TEXT NOT NULL DEFAULT 'suggested', note TEXT, watcher_id INTEGER, run_ids TEXT,
    created_at TEXT NOT NULL, decided_at TEXT);
CREATE INDEX IF NOT EXISTS discover_suggestions_vendor ON discover_suggestions(vendor, status);
CREATE TABLE IF NOT EXISTS discover_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, vendor TEXT, purpose TEXT NOT NULL, actor TEXT NOT NULL, run_id TEXT,
    status TEXT NOT NULL, items INTEGER, usage_usd REAL, error TEXT, started_at TEXT NOT NULL, finished_at TEXT);
CREATE INDEX IF NOT EXISTS discover_runs_vendor ON discover_runs(vendor, started_at);
"""

STATUSES = ("suggested", "accepted", "rejected")
DOC_TYPES = ("subscription", "contract", "bill")
NEEDS_CONNECTOR = ("Finding price pages needs the Apify connector. Connect Apify on the Sprites ecosystem page "
                   "and allow this Sprite; Oikos never scrapes search engines directly.")

def ensure() -> None:
    """Create this module's tables if they are missing (idempotent; cheap check first)."""
    conn = store.db()
    have = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('discover_suggestions','discover_runs')")}
    if len(have) < 2:
        conn.executescript(DDL)
        conn.commit()


def _cfg(key: str, default: Any) -> Any:
    v = config.get(f"discover.{key}", None)
    if v is None:
        return default
    try:
        return type(default)(v) if not isinstance(default, bool) else (
            v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on"))
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------ localized search words

# "pricing" in the household's language, for the query and for spotting price-page URLs.
PRICING_WORDS: dict[str, list[str]] = {
    "en": ["pricing", "plans", "prices"], "de": ["preise", "tarife"], "fr": ["tarifs", "prix", "offres"],
    "es": ["precios", "planes", "tarifas"], "it": ["prezzi", "piani", "tariffe"], "pt": ["preços", "planos"],
    "nl": ["prijzen", "abonnementen"], "sv": ["priser", "abonnemang"], "da": ["priser", "abonnementer"],
    "no": ["priser", "abonnement"], "fi": ["hinnat", "hinnasto"], "is": ["verð"], "pl": ["cennik", "ceny"],
    "cs": ["ceník", "tarify"], "hu": ["árak", "díjcsomagok"], "ro": ["prețuri", "abonamente"],
    "bg": ["цени", "планове"], "el": ["τιμές", "πακέτα"], "tr": ["fiyatlar", "tarifeler"],
    "uk": ["ціни", "тарифи"], "he": ["מחירים", "מסלולים"], "ar": ["الأسعار", "الباقات"],
    "ja": ["料金", "料金プラン"], "zh": ["价格", "套餐"], "ko": ["요금제", "가격"], "th": ["ราคา", "แพ็กเกจ"],
    "id": ["harga", "paket"], "vi": ["bảng giá", "gói cước"],
}
# Folded URL fragments that usually mean "this is the price page".
_URL_HINTS = ("pricing", "price", "plans", "plan", "tarif", "preise", "prix", "precio", "prezzi", "preco", "prijs",
              "priser", "hinnat", "cennik", "cenik", "arak", "pret", "fiyat", "ryokin", "price-list", "abonnement",
              "offres", "packages", "subscribe", "membership", "rates")
# Sites that are never the vendor's own price page.
_NOT_VENDOR_SITES = ("youtube.", "facebook.", "instagram.", "tiktok.", "twitter.", "x.com", "linkedin.", "reddit.",
                     "wikipedia.", "pinterest.", "quora.", "trustpilot.", "google.", "apify.")
# "$" and "¥" are read as USD and JPY by fmt.find_money; a page in CAD/AUD/CNY... prints the same symbol.
_SAME_SYMBOL = {"USD": {"CAD", "AUD", "NZD", "SGD", "HKD", "MXN", "ARS", "CLP", "COP", "TWD"}, "JPY": {"CNY"}}


def pricing_words(language: str | None) -> list[str]:
    return PRICING_WORDS.get((language or "en").lower()[:2], PRICING_WORDS["en"])


_LEGAL = re.compile(r"[,\s]+(?:inc|llc|llp|ltd|limited|corp|corporation|co|company|gmbh|ag|plc|s\.?a|sas|sarl|"
                    r"s\.?r\.?l|s\.?p\.?a|b\.?v|n\.?v|pty|pte|k\.?k|oy|ab|as|a/s|kg)\.?$", re.I)


def query_vendor(vendor: str) -> str:
    """'Funkwelle Mobilfunk GmbH' -> 'Funkwelle Mobilfunk'; 'Sakuraflix K.K.' -> 'Sakuraflix'."""
    v = re.sub(r"\s+", " ", vendor or "").strip()[:80]
    for _ in range(2):
        v2 = _LEGAL.sub("", v).strip(" ,")
        if not v2 or v2 == v:
            break
        v = v2
    return v


def query_languages(language: str | None, country: str | None) -> list[str]:
    """Search languages, local first: the document's language, the country's main language, then English."""
    prof = loc.profile(country) if country else None
    out: list[str] = []
    for lang in (language, prof.language if prof else None, "en"):
        lang = (lang or "").lower()[:2]
        if lang and lang not in out:
            out.append(lang)
    local = [x for x in out if x != "en"]
    return (local[:1] + ["en"]) if local else ["en"]


def plan_key(plan: str | None, vendor: str = "") -> str:
    """The plan name as a price page would print it: 'Sakuraflix Premium (4K, 4 screens)' -> 'Premium',
    'Unlimited 5G, 24-month contract' -> 'Unlimited 5G', 'Funkwelle Allnet 40 GB' -> 'Allnet 40 GB'."""
    if not plan:
        return ""
    p = re.sub(r"\s*[(\[][^)\]]*[)\]]", " ", plan)
    p = re.split(r"\s*[,;:|•·]\s*|\s+[-–—]\s+", p)[0]
    vwords = set(norm_name(query_vendor(vendor)).split()) if vendor else set()
    words = [w for w in p.split() if not (norm_name(w) and norm_name(w) in vwords)]
    p = re.sub(r"\s+", " ", " ".join(words)).strip()[:40]
    return p if norm_name(p) or (p and not p.isascii()) else ""


def build_queries(vendor: str, plan: str | None = None, language: str | None = None,
                  country: str | None = None) -> list[str]:
    """One query per search language (local first, then English; at most two). Short (Google: < 32 words)."""
    v = query_vendor(vendor)
    p = plan_key(plan, vendor)
    plan_part = f" {p}" if p else ""
    out: list[str] = []
    for i, lang in enumerate(query_languages(language, country)):
        words = pricing_words(lang)
        q = f"{v}{plan_part if i == 0 else ''} {' '.join(words[:2])}".replace("\n", " ").strip()
        if q not in out:
            out.append(q)
    return out


# ------------------------------------------------------------------ Apify through the gateway

class NeedsConnector(RuntimeError):
    """Raised internally when there is no Apify connector; surfaced to callers as a status, not an error."""


class ApifyError(RuntimeError):
    def __init__(self, message: str, run_id: str | None = None) -> None:
        super().__init__(message + (f" (run {run_id})" if run_id else ""))
        self.run_id = run_id


def connector_status() -> dict[str, Any]:
    """{"ok": bool, "status": "ready" | "needs_connector" | "off", "message": str}"""
    mode = str(config.get("apify.mode", "auto") or "auto").lower()
    if mode in ("off", "local"):
        return {"ok": False, "status": "off",
                "message": f"Apify is turned off (apify.mode={mode}). " + NEEDS_CONNECTOR}
    if not gateway.base_url("apify"):
        return {"ok": False, "status": "needs_connector", "message": NEEDS_CONNECTOR}
    return {"ok": True, "status": "ready", "message": "Apify connector ready."}


def _client(timeout: float) -> httpx.Client | None:
    """The gateway client (overridable for offline verification)."""
    return gateway.client("apify", timeout=timeout)


_TERMINAL = {"SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED"}


def _log_run(vendor: str | None, purpose: str, actor: str) -> int:
    ensure()
    return store.run("INSERT INTO discover_runs(vendor, purpose, actor, status, started_at) VALUES (?,?,?,?,?)",
                     (vendor, purpose, actor, "starting", store.now()))


def _log_update(rid: int, **kw: Any) -> None:
    if not kw:
        return
    cols = ", ".join(f"{k}=?" for k in kw)
    store.run(f"UPDATE discover_runs SET {cols} WHERE id=?", (*kw.values(), rid))


def _check(r: httpx.Response, what: str, run_id: str | None = None) -> Any:
    if r.status_code >= 400:
        body = r.text[:300]
        try:
            err = r.json().get("error") or {}
            body = f"{err.get('type', '')}: {err.get('message', '')}".strip(": ") or body
        except Exception:
            pass
        raise ApifyError(f"{what}: {gateway.GatewayError('apify', r.status_code, body)}", run_id)
    try:
        return r.json()
    except ValueError:
        raise ApifyError(f"{what}: the response was not JSON", run_id)


def run_actor(actor: str, body: dict[str, Any], *, purpose: str, vendor: str | None = None,
              timeout_s: int = 90, memory_mb: int = 1024, max_items: int = 20) -> list[dict[str, Any]]:
    """Start an actor run with capped timeout / memory / items / charge, wait for it, return its dataset items.

    The run id is logged (log + discover_runs). A run still going past timeout_s + 30 s is aborted.
    """
    prefix = str(_cfg("api_prefix", "v2/actors")).strip("/")   # the Sprites connector serves /v2/actors only
    c = _client(timeout=75.0)
    if c is None:
        raise NeedsConnector(NEEDS_CONNECTOR)
    rid = _log_run(vendor, purpose, actor)
    run_id: str | None = None
    params = {"timeout": int(timeout_s), "memory": int(memory_mb), "maxItems": int(max_items),
              "maxTotalChargeUsd": float(_cfg("max_charge_usd", 0.25)), "waitForFinish": max(0, min(60, int(timeout_s)))}
    try:
        with c:
            # A start POST is retried only on 429 (nothing was started); a 5xx might have started a run.
            r = c.post(f"{prefix}/{actor}/runs", params=params, json=body)
            if r.status_code == 429:
                ra = r.headers.get("retry-after", "")
                time.sleep(min(10.0, float(ra)) if ra.isdigit() else 3.0)
                r = c.post(f"{prefix}/{actor}/runs", params=params, json=body)
            run = (_check(r, f"starting {actor}") or {}).get("data") or {}
            run_id = run.get("id")
            if not run_id:
                raise ApifyError(f"starting {actor}: no run id in the response")
            log.info("apify run %s started: %s for %s (%s)", run_id, actor, vendor or "-", purpose)
            _log_update(rid, run_id=run_id, status=str(run.get("status") or "READY"))
            deadline = time.monotonic() + timeout_s + 30
            while str(run.get("status")) not in _TERMINAL:
                if time.monotonic() > deadline:
                    try:
                        c.post(f"v2/actor-runs/{run_id}/abort")
                        log.warning("apify run %s aborted after %ss", run_id, timeout_s + 30)
                    except httpx.HTTPError as exc:
                        log.warning("apify run %s: abort failed: %s", run_id, exc)
                    run["status"] = "ABORTED"
                    break
                rr = gateway.send(c, "GET", f"v2/actor-runs/{run_id}", params={"waitForFinish": 60})
                run = (_check(rr, "waiting for the run", run_id) or {}).get("data") or run
            status = str(run.get("status"))
            ds = run.get("defaultDatasetId") or ((run.get("storageIds") or {}).get("datasets") or {}).get("default")
            items: list[dict[str, Any]] = []
            if ds and status in ("SUCCEEDED", "TIMED-OUT", "ABORTED"):   # partial results are still useful
                ri = gateway.send(c, "GET", f"v2/datasets/{ds}/items",
                                  params={"clean": "true", "limit": int(max_items), "format": "json"})
                data = _check(ri, "reading results", run_id)
                if isinstance(data, dict):
                    data = data.get("items") or (data.get("data") or {}).get("items") or []
                items = [i for i in (data or []) if isinstance(i, dict)][:max_items]
            usage = run.get("usageTotalUsd")
            _log_update(rid, status=status, items=len(items), finished_at=store.now(),
                        usage_usd=float(usage) if isinstance(usage, (int, float)) else None)
            log.info("apify run %s %s: %d items%s", run_id, status, len(items),
                     f", ${usage:.4f}" if isinstance(usage, (int, float)) else "")
            if status == "FAILED" or (status != "SUCCEEDED" and not items):
                raise ApifyError(f"{actor} run ended {status}", run_id)
            return items
    except NeedsConnector:
        raise
    except ApifyError as exc:
        _log_update(rid, status="error", error=str(exc)[:300], finished_at=store.now())
        raise
    except httpx.HTTPError as exc:
        _log_update(rid, status="error", error=f"{type(exc).__name__}: {exc}"[:300], finished_at=store.now())
        raise ApifyError(f"{actor}: {type(exc).__name__}: {exc}", run_id)


# ------------------------------------------------------------------ search + crawl

def _safe_public_url(u: Any) -> str | None:
    """http(s) URLs on public hostnames only: no IP literals, localhost or internal names (a watcher may later
    be fetched directly from the Sprite, so a page must never point it at the private network)."""
    if not isinstance(u, str) or len(u) > 500:
        return None
    try:
        p = urlsplit(u.strip())
    except ValueError:
        return None
    host = (p.hostname or "").lower().rstrip(".")
    if p.scheme not in ("http", "https") or not host or "." not in host or p.username or p.password:
        return None
    try:
        ipaddress.ip_address(host.strip("[]"))
        return None
    except ValueError:
        pass
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".lan", ".home", ".arpa")):
        return None
    return urlunsplit((p.scheme, p.netloc.lower(), p.path or "/", p.query, ""))


def _vendor_tokens(vendor: str) -> list[str]:
    n = norm_name(vendor)
    toks = [t for t in n.split() if len(t) >= 4]
    if n.replace(" ", ""):
        toks.insert(0, n.replace(" ", ""))
    return toks


def _domain_matches(url: str, vendor: str) -> bool:
    host = (urlsplit(url).hostname or "").lower().replace("-", "")
    return any(t in host for t in _vendor_tokens(vendor))


def _url_hint(url: str) -> bool:
    path = loc.fold(urlsplit(url).path + "?" + urlsplit(url).query)
    return any(h in path for h in _URL_HINTS)


def search(vendor: str, plan: str | None = None, country: str | None = None,
           language: str | None = None) -> list[dict[str, Any]]:
    """Organic Google results for the vendor's price page: [{url, title, description, position, query}]."""
    queries = build_queries(vendor, plan, language, country)
    per = max(1, min(int(_cfg("results_per_query", 10)), 20))
    body: dict[str, Any] = {"queries": "\n".join(queries), "maxPagesPerQuery": 1, "resultsPerPage": per,
                            "mobileResults": False, "saveHtml": False, "saveHtmlToKeyValueStore": False,
                            "includeUnfilteredResults": False}
    if country and re.fullmatch(r"[A-Za-z]{2}", country):
        body["countryCode"] = country.lower()
    body["languageCode"] = query_languages(language, country)[0]
    items = run_actor(str(_cfg("search_actor", "apify~google-search-scraper")), body, purpose="search",
                      vendor=vendor, timeout_s=int(_cfg("search_timeout_s", 90)),
                      memory_mb=int(_cfg("search_memory_mb", 1024)), max_items=len(queries) + 2)
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in items:
        term = ((item.get("searchQuery") or {}).get("term") or "") if isinstance(item.get("searchQuery"), dict) else ""
        for res in item.get("organicResults") or []:
            if not isinstance(res, dict):
                continue
            url = _safe_public_url(res.get("url"))
            if not url or url in seen:
                continue
            host = (urlsplit(url).hostname or "")
            if any(s in host for s in _NOT_VENDOR_SITES):
                continue
            seen.add(url)
            out.append({"url": url, "title": str(res.get("title") or "")[:200],
                        "description": str(res.get("description") or "")[:400],
                        "position": int(res.get("position") or len(out) + 1), "query": term[:200]})
    return out


def shortlist(results: list[dict[str, Any]], vendor: str, n: int) -> list[dict[str, Any]]:
    """The results worth crawling: the vendor's own domain first, then price-looking URLs, then Google's order."""
    def key(r: dict[str, Any]) -> tuple:
        return (not _domain_matches(r["url"], vendor), not _url_hint(r["url"]), r["position"])
    return sorted(results, key=key)[:max(1, n)]


def crawl(urls: list[str], vendor: str | None = None) -> dict[str, dict[str, Any]]:
    """One website-content-crawler run over all the URLs (depth 0, raw HTTP): {url: {text, title, loaded_url}}."""
    urls = [u for u in (_safe_public_url(u) for u in urls) if u]
    if not urls:
        return {}
    body = {"startUrls": [{"url": u} for u in urls], "maxCrawlDepth": 0, "maxCrawlPages": len(urls),
            "maxResults": len(urls), "crawlerType": "cheerio", "saveMarkdown": True, "saveHtml": False,
            "saveScreenshots": False, "removeCookieWarnings": True, "useSitemaps": False,
            "proxyConfiguration": {"useApifyProxy": True}}
    items = run_actor(str(_cfg("crawl_actor", "apify~website-content-crawler")), body, purpose="crawl",
                      vendor=vendor, timeout_s=int(_cfg("crawl_timeout_s", 120)),
                      memory_mb=int(_cfg("crawl_memory_mb", 1024)), max_items=len(urls))
    cap = int(_cfg("max_text_chars", 200_000))
    out: dict[str, dict[str, Any]] = {}
    for item in items:
        md = item.get("markdown")
        text = (watch._clean_markdown(md) if isinstance(md, str) and md.strip() else "") or watch._item_text(item)
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text or "")[:cap]
        meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        crawl_info = item.get("crawl") if isinstance(item.get("crawl"), dict) else {}
        key = _safe_public_url(item.get("url")) or _safe_public_url(crawl_info.get("loadedUrl"))
        if not key:
            continue
        out[key] = {"text": text, "title": str(meta.get("title") or "")[:200],
                    "language": str(meta.get("languageCode") or "")[:8],
                    "loaded_url": _safe_public_url(crawl_info.get("loadedUrl")) or key}
    return out


# ------------------------------------------------------------------ scoring

@dataclass
class Candidate:
    url: str
    title: str
    score: float
    plans: list[dict[str, Any]] = field(default_factory=list)
    matched_plan: str | None = None
    price: float | None = None
    currency: str | None = None
    period: str | None = None
    vendor_on_page: bool = False
    domain_match: bool = False
    currency_match: bool | None = None
    reasons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class Candidates(list):
    """A list of Candidate that also says why it may be empty: status ok | needs_connector | off | error."""

    def __init__(self, items: Iterable[Candidate] = (), status: str = "ok", message: str = "",
                 run_ids: list[str] | None = None) -> None:
        super().__init__(items)
        self.status, self.message, self.run_ids = status, message, run_ids or []


def _currency_ok(page_cur: str, doc_cur: str | None) -> bool | None:
    if not doc_cur:
        return None
    a, b = page_cur.upper(), doc_cur.upper()
    return a == b or b in _SAME_SYMBOL.get(a, set())


def score_page(text: str, url: str, vendor: str, plan: str | None = None, currency: str | None = None,
               paying_monthly: float | None = None, title: str = "") -> Candidate:
    """0-100. Plans+prices found (35), vendor on the page (15) / in the domain (10), our plan matched (20),
    the document's currency (10), the plan's price near what we pay (5), a price-page URL (5)."""
    plans = watch.parse_plans(text or "")
    reasons: list[str] = []
    s = 0.0
    if plans:
        s += min(len(plans), 5) / 5 * 30 + 5
        reasons.append(f"{len(plans)} plan{'s' if len(plans) != 1 else ''} with prices")
    else:
        reasons.append("no plans or prices found")
    folded = loc.fold(text or "")
    nv = loc.fold(vendor).strip()
    nn = norm_name(vendor)
    on_page = bool(nv) and (nv in folded or (bool(nn) and f" {nn} " in f" {norm_name(text[:100_000])} "))
    if on_page:
        s += 15
        reasons.append("vendor named on the page")
    dom = _domain_matches(url, vendor)
    if dom:
        s += 10
        reasons.append("vendor's own domain")
    else:
        s -= 15
        reasons.append("not the vendor's own site")
    if _url_hint(url):
        s += 5
    matched = None
    if plans and plan:
        matched = watch._match_plan(plans, plan) or (watch._match_plan(plans, plan_key(plan, vendor))
                                                     if plan_key(plan, vendor) else None)
    if matched:
        s += 20
        reasons.append(f"lists your plan as '{matched.name}'")
    elif plan and plans:
        reasons.append(f"your plan '{plan}' not found")
    cur_ok = None
    if plans and currency:
        hits = [_currency_ok(p.currency, currency) for p in plans]
        cur_ok = any(hits)
        if matched is not None:
            cur_ok = _currency_ok(matched.currency, currency)
        if cur_ok:
            s += 10
            reasons.append(f"prices in {currency.upper()}")
        else:
            s -= 10
            reasons.append(f"prices not in {currency.upper()} (another country's page?)")
    if matched and cur_ok and paying_monthly:
        if abs(matched.monthly - paying_monthly) <= 0.3 * paying_monthly:
            s += 5
            reasons.append("price close to your bill")
    s = round(max(0.0, min(100.0, s)), 1)
    best = matched or (plans[0] if plans else None)
    best_cur = best.currency if best else None
    if best_cur and currency and best_cur.upper() != currency.upper() and _currency_ok(best_cur, currency):
        reasons.append(f"'{'$' if best_cur == 'USD' else '¥'}' read as {currency.upper()}")
        best_cur = currency.upper()
    return Candidate(url=url, title=title[:200], score=s, plans=[p.__dict__ for p in plans[:20]],
                     matched_plan=matched.name if matched else None,
                     price=best.price if best else None, currency=best_cur,
                     period=best.period if best else None, vendor_on_page=on_page, domain_match=dom,
                     currency_match=cur_ok, reasons=reasons)


# ------------------------------------------------------------------ the public API

def _paying_monthly(vendor: str, plan: str | None) -> tuple[float | None, str | None]:
    try:
        d = watch.what_we_pay_detail(vendor, plan or "")
    except Exception:
        return None, None
    return (d["monthly"], d["currency"]) if d else (None, None)


def find_pricing_page(vendor: str, plan: str | None = None, country: str | None = None,
                      language: str | None = None, currency: str | None = None) -> Candidates:
    """Ranked candidate price pages for a vendor (best first). Never raises for a missing connector:
    the returned list then is empty with .status == "needs_connector" and a .message to show."""
    vendor = (vendor or "").strip()
    if not vendor:
        raise ValueError("a vendor name is needed")
    st = connector_status()
    if not st["ok"]:
        return Candidates(status=st["status"], message=st["message"])
    prof = loc.profile(country) if country else loc.profile()
    country = (country or (prof.country if prof else None) or "").upper() or None
    language = (language or (prof.language if prof else None) or "en").lower()
    paying, pay_cur = _paying_monthly(vendor, plan)
    currency = currency or pay_cur or (prof.currency if prof else None)
    runs_before = _last_run_id()
    try:
        results = search(vendor, plan, country, language)
        short = shortlist(results, vendor, int(_cfg("top_n", 4)))
        pages = crawl([r["url"] for r in short], vendor) if short else {}
    except NeedsConnector:
        return Candidates(status="needs_connector", message=NEEDS_CONNECTOR)
    except ApifyError as exc:
        log.warning("discovery for %s failed: %s", vendor, exc)
        return Candidates(status="error", message=str(exc)[:300], run_ids=_run_ids_since(runs_before))
    cands: list[Candidate] = []
    for r in short:
        page = pages.get(r["url"])
        if page is None:   # redirects: match on the loaded URL
            page = next((p for p in pages.values() if p["loaded_url"] == r["url"]), None)
        if page is None:
            continue
        c = score_page(page["text"], page.get("loaded_url") or r["url"], vendor, plan, currency, paying,
                       page["title"] or r["title"])
        cands.append(c)
    cands.sort(key=lambda c: (-c.score, c.url))
    msg = "" if cands else ("No search results for this vendor." if not results else "None of the pages could be read.")
    return Candidates(cands, status="ok", message=msg, run_ids=_run_ids_since(runs_before))


def _last_run_id() -> int:
    ensure()
    r = store.one("SELECT MAX(id) m FROM discover_runs")
    return int(r["m"] or 0) if r else 0


def _run_ids_since(row_id: int) -> list[str]:
    return [r["run_id"] for r in store.q("SELECT run_id FROM discover_runs WHERE id>? AND run_id IS NOT NULL",
                                         (row_id,))]


def vendors_without_watcher() -> list[dict[str, Any]]:
    """Subscription / contract / bill vendors from active documents with no watcher (config or UI) yet.
    One row per vendor: the latest document's plan (item), currency, country and language."""
    from . import insights

    watched = [e["vendor"] for e in watch.entries(include_disabled=True)]
    best: dict[str, dict[str, Any]] = {}
    for r, x in insights.active_documents():
        if x.doc_type not in DOC_TYPES or not x.vendor.strip():
            continue
        if any(same_vendor(x.vendor, w) for w in watched):
            continue
        key = norm_name(x.vendor) or x.vendor.lower()
        when = (x.dates.issued or x.dates.due or x.dates.renewal)
        row = {"vendor": x.vendor.strip(), "plan": (x.item or "").strip()[:80] or None,
               "currency": x.amount.currency if x.amount.value is not None else None,
               "country": x.country, "language": x.language, "doc": r["name"], "doc_type": x.doc_type,
               "when": when.isoformat() if when else ""}
        if key not in best or row["when"] > best[key]["when"]:
            best[key] = row
    rank = {"subscription": 0, "contract": 1, "bill": 2}
    return sorted(best.values(), key=lambda v: (v["plan"] is None, rank.get(v["doc_type"], 3), v["vendor"].lower()))


def _recently_tried(vendor: str, days: float) -> bool:
    """suggest_watchers searched this vendor less than `days` ago (manual find_pricing_page calls don't count)."""
    if days <= 0:
        return False
    when = (store.kv_get("discover_tried", {}) or {}).get(vendor.lower())
    if not when:
        return False
    from datetime import datetime, timezone
    return (datetime.now(timezone.utc) - datetime.fromisoformat(when)).total_seconds() < days * 86400


def _mark_tried(vendor: str) -> None:
    tried = dict(store.kv_get("discover_tried", {}) or {})
    tried[vendor.lower()] = store.now()
    store.kv_set("discover_tried", tried)


def _store_candidates(v: dict[str, Any], cands: Candidates) -> list[int]:
    keep = int(_cfg("keep_per_vendor", 3))
    min_score = float(_cfg("min_score", 35))
    rejected = {r["url"] for r in store.q("SELECT url FROM discover_suggestions WHERE vendor=? AND status='rejected'",
                                          (v["vendor"],))}
    pending = {r["url"] for r in store.q("SELECT url FROM discover_suggestions WHERE vendor=? AND status='suggested'",
                                         (v["vendor"],))}
    ids = []
    for c in cands:
        if len(ids) >= keep:
            break
        if c.score < min_score or not c.plans or c.url in rejected or c.url in pending:
            continue
        ids.append(store.run(
            "INSERT INTO discover_suggestions(vendor, doc_plan, url, title, score, plans, matched_plan, price, "
            "currency, period, reasons, status, run_ids, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (v["vendor"], v.get("plan"), c.url, c.title, c.score, json.dumps(c.plans), c.matched_plan, c.price,
             c.currency, c.period, json.dumps(c.reasons), "suggested", json.dumps(cands.run_ids), store.now())))
    return ids


def suggest_watchers(vendor: str | None = None, force: bool = False,
                     max_vendors: int | None = None) -> dict[str, Any]:
    """Run discovery for vendors with no watcher yet (at most discover.max_per_run per call) and store suggestions.

    Skips vendors that already have pending suggestions or were searched in the last discover.revisit_days
    (unless force). Only accepts automatically when discover.auto_accept is true.
    """
    ensure()
    st = connector_status()
    todo = vendors_without_watcher()
    if vendor:
        todo = [v for v in todo if same_vendor(v["vendor"], vendor)] or [
            {"vendor": vendor.strip(), "plan": None, "currency": None, "country": None, "language": None,
             "doc": None, "doc_type": None, "when": ""}]
    if not st["ok"]:
        return {"status": st["status"], "message": st["message"], "vendors": [v["vendor"] for v in todo],
                "searched": [], "skipped": [], "suggested": 0, "accepted": []}
    limit = int(max_vendors if max_vendors is not None else _cfg("max_per_run", 3))
    revisit = float(_cfg("revisit_days", 30))
    searched, skipped, errors, accepted = [], [], [], []
    n_new = 0
    for v in todo:
        has_pending = store.one("SELECT 1 FROM discover_suggestions WHERE vendor=? AND status='suggested' LIMIT 1",
                                (v["vendor"],))
        if not force and has_pending:
            skipped.append({"vendor": v["vendor"], "why": "suggestions waiting for you"})
            continue
        if not force and _recently_tried(v["vendor"], revisit):
            skipped.append({"vendor": v["vendor"], "why": f"searched in the last {revisit:g} days"})
            continue
        if len(searched) >= limit:
            skipped.append({"vendor": v["vendor"], "why": f"over this run's limit ({limit})"})
            continue
        cands = find_pricing_page(v["vendor"], v.get("plan"), v.get("country"), v.get("language"), v.get("currency"))
        if cands.status in ("ok", "error"):
            _mark_tried(v["vendor"])
        if cands.status == "needs_connector":
            return {"status": "needs_connector", "message": cands.message, "vendors": [x["vendor"] for x in todo],
                    "searched": searched, "skipped": skipped, "suggested": n_new, "accepted": accepted}
        searched.append({"vendor": v["vendor"], "candidates": len(cands), "status": cands.status,
                         "message": cands.message, "run_ids": cands.run_ids})
        if cands.status == "error":
            errors.append(f"{v['vendor']}: {cands.message}")
            continue
        ids = _store_candidates(v, cands)
        n_new += len(ids)
        if ids and _cfg("auto_accept", False):
            top = get(ids[0])
            if top and top["matched_plan"] and top["score"] >= float(_cfg("auto_accept_min_score", 70)):
                try:
                    accepted.append(accept(ids[0], note="accepted automatically (discover.auto_accept)"))
                except ValueError as exc:
                    log.info("auto-accept skipped for %s: %s", v["vendor"], exc)
    if searched:
        store.event("discover", f"price-page discovery: {len(searched)} vendor(s) searched, {n_new} suggestion(s)")
    store.kv_set("discover_last", {"at": store.now(), "searched": len(searched), "suggested": n_new,
                                   "errors": errors[:5]})
    return {"status": "error" if searched and len(errors) == len(searched) else "ok",
            "message": "; ".join(errors[:3]), "vendors": [v["vendor"] for v in todo], "searched": searched,
            "skipped": skipped, "suggested": n_new, "accepted": accepted}


def _row(r: Any) -> dict[str, Any]:
    d = dict(r)
    for k in ("plans", "reasons", "run_ids"):
        try:
            d[k] = json.loads(d.get(k) or "[]")
        except ValueError:
            d[k] = []
    return d


def get(sid: int) -> dict[str, Any] | None:
    ensure()
    r = store.one("SELECT * FROM discover_suggestions WHERE id=?", (sid,))
    return _row(r) if r else None


def suggestions(status: str | None = None, vendor: str | None = None) -> list[dict[str, Any]]:
    ensure()
    sql, params = "SELECT * FROM discover_suggestions WHERE 1=1", []
    if status:
        if status not in STATUSES:
            raise ValueError(f"status must be one of {', '.join(STATUSES)}")
        sql += " AND status=?"
        params.append(status)
    if vendor:
        sql += " AND lower(vendor)=lower(?)"
        params.append(vendor)
    sql += " ORDER BY vendor COLLATE NOCASE, status, score DESC, id"
    return [_row(r) for r in store.q(sql, params)]


def by_vendor(status: str | None = None) -> list[dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for s in suggestions(status):
        out.setdefault(s["vendor"].lower(), {"vendor": s["vendor"], "doc_plan": s["doc_plan"], "items": []})["items"].append(s)
    return list(out.values())


def accept(sid: int, plan: str | None = None, note: str | None = None) -> dict[str, Any]:
    """Add the watcher for a suggestion (watch.add_watcher). `plan` overrides the matched plan name."""
    s = get(sid)
    if not s:
        raise KeyError(sid)
    if s["status"] == "accepted":
        return s
    plan_name = (plan or s["matched_plan"] or "").strip()
    if not plan_name:
        names = [p.get("name") for p in s["plans"] if p.get("name")]
        raise ValueError("pick the plan to watch on this page" + (f" (it lists: {', '.join(names[:6])})" if names else ""))
    if plan and s["plans"] and not watch._match_plan([watch.Plan(**p) for p in s["plans"]], plan_name):
        raise ValueError(f"'{plan_name}' is not one of the plans on this page")
    url = _safe_public_url(s["url"])
    if not url:
        raise ValueError("this suggestion's URL is not a public http(s) page")
    try:
        wid = watch.add_watcher(s["vendor"], url, plan_name)
    except ValueError as exc:
        if "already watching" not in str(exc):
            raise
        wid = None
    now = store.now()
    store.run("UPDATE discover_suggestions SET status='accepted', watcher_id=?, decided_at=?, note=?, matched_plan=? "
              "WHERE id=?", (wid, now, note or "accepted", plan_name, sid))
    store.run("UPDATE discover_suggestions SET status='rejected', decided_at=?, note=? "
              "WHERE vendor=? AND status='suggested' AND id<>?", (now, "another page was accepted", s["vendor"], sid))
    store.event("discover", f"accepted price page for {s['vendor']} {plan_name}: {url}")
    return get(sid) or s


def reject(sid: int, note: str | None = None) -> dict[str, Any]:
    s = get(sid)
    if not s:
        raise KeyError(sid)
    if s["status"] == "accepted":
        raise ValueError("already accepted; remove the watcher on the Watchers page instead")
    store.run("UPDATE discover_suggestions SET status='rejected', decided_at=?, note=? WHERE id=?",
              (store.now(), note or "rejected", sid))
    return get(sid) or s


def runs(limit: int = 30) -> list[dict[str, Any]]:
    ensure()
    return [dict(r) for r in store.q("SELECT * FROM discover_runs ORDER BY id DESC LIMIT ?", (limit,))]


# ------------------------------------------------------------------ scheduler

def _weekly() -> None:
    try:
        suggest_watchers()
    except Exception as exc:  # a scheduled job must never take the scheduler down
        log.exception("weekly discovery failed")
        store.event("error", f"price-page discovery failed: {exc}")


def register_jobs(scheduler: Any) -> None:
    """Weekly discovery (discover.day, discover.hour). Does nothing useful without the Apify connector."""
    scheduler.add_job(_weekly, "cron", day_of_week=str(_cfg("day", "sat")), hour=int(_cfg("hour", 4)), minute=20,
                      id="oikos-discover-weekly", replace_existing=True)
