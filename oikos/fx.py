"""Currency conversion into the household's home currency, with free, keyless ECB reference rates.

Source: https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml (EUR base, ~30 currencies,
updated on TARGET working days around 16:00 CET). No key, no account, no cost.

Resolution order for rates:
1. the SQLite kv cache (`fx.ecb`), if younger than `fx.ttl_hours` (default 24);
2. a fresh ECB download (skipped when `fx.online` is false), stored in the cache;
3. the stale cache, if any;
4. `SNAPSHOT` below: a bundled, clearly dated, approximate offline fallback.
Currencies the ECB does not publish can be given in config `fx` as USD per unit
(e.g. "fx": {"AED": 0.2723}); those are used only for currencies missing from the ECB set.

Public API (stable; used by digest/ask/insights):
    home_currency() -> str
    rates(refresh: bool = False) -> Rates
    convert(value, from_cur, to_cur=None) -> float | None
    total_in_home(items, home=None) -> dict
"""

from __future__ import annotations

import logging
import os
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from . import config
from . import locale as loc

log = logging.getLogger("oikos.fx")

ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
KV_KEY = "fx.ecb"

# Offline fallback: approximate ECB reference rates (units per 1 EUR), snapshot of 2025-10-01.
# Only used when the ECB cannot be reached and nothing is cached. Good enough for "about how much",
# not for accounting.
SNAPSHOT_DATE = "2025-10-01"
SNAPSHOT: dict[str, float] = {
    "USD": 1.17, "JPY": 174.0, "BGN": 1.9558, "CZK": 24.3, "DKK": 7.46, "GBP": 0.87, "HUF": 390.0,
    "PLN": 4.26, "RON": 5.08, "SEK": 11.0, "CHF": 0.935, "ISK": 143.0, "NOK": 11.7, "TRY": 48.7,
    "AUD": 1.78, "BRL": 6.25, "CAD": 1.63, "CNY": 8.35, "HKD": 9.13, "IDR": 19500.0, "ILS": 3.88,
    "INR": 104.0, "KRW": 1645.0, "MXN": 21.5, "MYR": 4.94, "NZD": 2.01, "PHP": 68.0, "SGD": 1.51,
    "THB": 38.0, "ZAR": 20.3,
}

_FAIL_BACKOFF_S = 900.0
_last_fail = 0.0


@dataclass
class Rates:
    """Units of each currency per 1 EUR."""
    rates: dict[str, float]
    date: str
    source: str                      # ecb | cache | stale-cache | snapshot
    extra_usd: dict[str, float] = field(default_factory=dict)   # config `fx`: USD per unit

    def per_eur(self, cur: str) -> float | None:
        cur = cur.upper()
        if cur == "EUR":
            return 1.0
        if cur in self.rates:
            return self.rates[cur]
        if cur in self.extra_usd and self.extra_usd[cur] > 0 and "USD" in self.rates:
            return self.rates["USD"] / self.extra_usd[cur]
        return None


def home_currency() -> str:
    """locale.home_currency, else the legacy `currency` key, else the household country's currency, else USD."""
    return loc.home_currency()


# ------------------------------------------------------------------ ECB

def parse_ecb_xml(xml: str | bytes) -> tuple[str, dict[str, float]]:
    """(date, {currency: units per EUR}) from the ECB daily XML."""
    root = ET.fromstring(xml)
    day, out = "", {}
    for el in root.iter():
        if not el.tag.endswith("Cube"):
            continue
        if el.get("time"):
            day = el.get("time") or ""
        cur, rate = el.get("currency"), el.get("rate")
        if cur and rate:
            try:
                out[cur.upper()] = float(rate)
            except ValueError:
                continue
    if not out:
        raise ValueError("no rates in ECB response")
    return day, out


def _fetch_xml() -> bytes:
    """Download the ECB file. Tests monkeypatch this; under pytest the real network is refused."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise RuntimeError("network disabled under pytest (monkeypatch oikos.fx._fetch_xml)")
    import httpx

    r = httpx.get(str(config.get("fx.url", ECB_URL)), timeout=10.0, follow_redirects=True,
                  headers={"User-Agent": "oikos-household-agent"})
    r.raise_for_status()
    return r.content


def _extra_usd() -> dict[str, float]:
    raw = config.get("fx", None)
    out: dict[str, float] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(k, str) and len(k) == 3 and k.isalpha() and isinstance(v, (int, float)) \
                    and not isinstance(v, bool) and v > 0:
                out[k.upper()] = float(v)
    return out


def _now() -> float:
    return time.time()


def rates(refresh: bool = False) -> Rates:
    """Current reference rates (see the module docstring for the fallback order). Never raises."""
    global _last_fail
    from . import store

    extra = _extra_usd()
    ttl = float(config.get("fx.ttl_hours", 24)) * 3600
    cached = None
    try:
        cached = store.kv_get(KV_KEY)
    except Exception:  # no database yet (e.g. called from a script): run on the snapshot
        log.debug("fx cache unavailable", exc_info=True)
    if cached and not refresh and _now() - float(cached.get("fetched_at", 0)) < ttl:
        return Rates(dict(cached["rates"]), cached.get("date", ""), "cache", extra)
    online = bool(config.get("fx.online", True))
    if online and (refresh or _now() - _last_fail > _FAIL_BACKOFF_S):
        try:
            day, fresh = parse_ecb_xml(_fetch_xml())
            try:
                store.kv_set(KV_KEY, {"date": day, "rates": fresh, "fetched_at": _now(),
                                      "fetched": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            except Exception:
                log.debug("fx cache write failed", exc_info=True)
            return Rates(fresh, day, "ecb", extra)
        except Exception as exc:
            _last_fail = _now()
            log.info("ECB rates unavailable (%s); using %s", exc, "cache" if cached else "snapshot")
    if cached:
        return Rates(dict(cached["rates"]), cached.get("date", ""), "stale-cache", extra)
    return Rates(dict(SNAPSHOT), SNAPSHOT_DATE, "snapshot", extra)


# ------------------------------------------------------------------ conversion

def convert(value: float | None, from_cur: str | None, to_cur: str | None = None,
            r: Rates | None = None) -> float | None:
    """`value` in `from_cur` expressed in `to_cur` (default: home currency), rounded to 2 decimals.
    None when value is None or either currency is unknown."""
    if value is None:
        return None
    to = (to_cur or home_currency()).upper()
    frm = (from_cur or to).upper()
    if frm == to:
        return round(float(value), 2)
    r = r or rates()
    a, b = r.per_eur(frm), r.per_eur(to)
    if not a or not b:
        return None
    return round(float(value) / a * b, 2)


def _item(it: Any) -> tuple[float | None, str | None]:
    if it is None:
        return None, None
    if isinstance(it, (tuple, list)) and len(it) == 2:
        return it[0], it[1]
    if isinstance(it, dict):
        if isinstance(it.get("amount"), dict):
            return _item(it["amount"])
        return it.get("value", it.get("amount")), it.get("currency")
    amt = getattr(it, "amount", None)            # an Extraction
    if amt is not None and hasattr(amt, "value"):
        return amt.value, getattr(amt, "currency", None)
    return getattr(it, "value", None), getattr(it, "currency", None)


def total_in_home(items: Iterable[Any], home: str | None = None) -> dict[str, Any]:
    """Sum amounts in mixed currencies into the home currency.

    `items` may hold (value, currency) tuples, {"value"|"amount", "currency"} dicts, Amount objects or
    Extractions. Returns {"total", "currency", "count", "converted", "missing": [currencies that could
    not be converted, their amounts left out], "by_currency": {cur: original sum}, "rates_date", "source"}.
    """
    home = (home or home_currency()).upper()
    r = rates()
    total, count, converted = 0.0, 0, 0
    missing: list[str] = []
    by_cur: dict[str, float] = {}
    for it in items:
        v, cur = _item(it)
        if v is None:
            continue
        cur = (cur or home).upper()
        by_cur[cur] = round(by_cur.get(cur, 0.0) + float(v), 2)
        c = convert(v, cur, home, r)
        if c is None:
            if cur not in missing:
                missing.append(cur)
            continue
        total += c
        count += 1
        converted += cur != home
    return {"total": round(total, 2), "currency": home, "count": count, "converted": converted,
            "missing": missing, "by_currency": by_cur, "rates_date": r.date, "source": r.source}
