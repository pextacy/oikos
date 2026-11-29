"""Fly.io Sprites connector gateway.

Each connector is an HTTPS proxy at
    https://api.sprites.dev/v1/gateway/<provider>/<connection_id>/<path>
The gateway attaches the stored credential server-side and identifies the calling Sprite
from Fly.io's request signature, so no API key ever exists on this machine.

Base URLs come from (in order): env OIKOS_GATEWAY_<PROVIDER>, config gateway.base_urls,
then discovery via GET /v1/gateway/list (works only from inside a Sprite).

The exact JSON shape of /v1/gateway/list is not documented verbatim (docs name the fields
`gateway_base_url`, `usage_snippet`, `setup_url`, `request_scopes_url`; the management API's
Connection object has `id`, `provider`, `usage_snippet`, `transport`). The parser below
accepts any nesting and derives a base URL from, in order: `gateway_base_url`/`base_url`,
a gateway URL inside `usage_snippet`, or `provider` + `id`.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Any

import httpx

from . import config

log = logging.getLogger("oikos.gateway")

_lock = threading.Lock()
_discovered: dict[str, str] | None = None
_discovered_at: float | None = None   # None + a dict in _discovered = set by hand (tests): never expires
_snippets: dict[str, str] = {}
_last_error: str | None = None

PROVIDERS = ("box", "pinecone", "ollama", "apify")
DEFAULT_ORIGIN = "https://api.sprites.dev/v1/gateway"

# Provider keys we accept for each connector. Exact token match only, so "dropbox" never maps to box.
ALIASES = {
    "box": {"box", "box_com", "boxcom"},
    "pinecone": {"pinecone"},
    "ollama": {"ollama", "ollama_cloud", "ollamacloud"},
    "apify": {"apify"},
}

_GW_URL = re.compile(r"https://[A-Za-z0-9.\-]+(?::\d+)?/v1/gateway/([A-Za-z0-9_\-]+)/([A-Za-z0-9_\-]+)")
_GW_URL_SUB = re.compile(r"https://gateway\.sprites\.dev/v1/([A-Za-z0-9_\-]+)/([A-Za-z0-9_\-]+)")


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def _provider_of(name: str) -> str | None:
    n = _norm(name)
    for p, names in ALIASES.items():
        if n in names:
            return p
    return None


def _from_url(url: str) -> tuple[str | None, str | None]:
    """(provider, base) parsed out of a gateway URL or a snippet containing one."""
    m = _GW_URL.search(url) or _GW_URL_SUB.search(url)
    if not m:
        return None, None
    prov = _provider_of(m.group(1))
    if m.re is _GW_URL_SUB:   # old dashboard links used gateway.sprites.dev; the API origin is canonical
        base = f"{DEFAULT_ORIGIN}/{m.group(1)}/{m.group(2)}"
    else:
        base = url[m.start():m.end()]
    return prov, base


def _walk(node: Any, out: dict[str, str], snippets: dict[str, str] | None = None,
          hint: str | None = None) -> None:
    """Collect provider -> gateway base URL from whatever shape the list endpoint returns."""
    if isinstance(node, dict):
        # Name of the provider this node describes, if any (a parent key like {"box": {...}} is a hint).
        name = hint
        for key in ("provider", "provider_slug", "slug", "provider_key", "type", "service", "name"):
            val = node.get(key)
            if isinstance(val, str) and _provider_of(val):
                name = _provider_of(val)
                break
        snippet = node.get("usage_snippet") if isinstance(node.get("usage_snippet"), str) else None
        base = node.get("gateway_base_url") or node.get("base_url") or node.get("gateway_url")
        prov_from_url = None
        if isinstance(base, str) and base.startswith("http"):
            prov_from_url, parsed = _from_url(base)
            base = base.rstrip("/")
        elif snippet:
            prov_from_url, base = _from_url(snippet)
        else:
            base = None
        if base is None and name and isinstance(node.get("id"), str) and node["id"].startswith("conn"):
            if node.get("transport", "http") == "http":
                origin = str(config.get("gateway.origin", DEFAULT_ORIGIN)).rstrip("/")
                base = f"{origin}/{_norm(str(node.get('provider') or name))}/{node['id']}"
        prov = name or prov_from_url
        if base and prov and prov not in out:
            out[prov] = base
            if snippet and snippets is not None:
                snippets.setdefault(prov, snippet)
        for key, val in node.items():
            if isinstance(val, (dict, list)):
                _walk(val, out, snippets, _provider_of(key) if isinstance(key, str) else None)
    elif isinstance(node, list):
        for item in node:
            _walk(item, out, snippets, hint)


def _ttl(ok: bool) -> float:
    if ok:
        return float(config.get("gateway.discover_ttl_s", 600))
    return float(config.get("gateway.retry_s", 60))


def discover(force: bool = False) -> dict[str, str]:
    """Return {provider: base_url}. Successful results are cached for gateway.discover_ttl_s,
    failures are retried after gateway.retry_s (a Sprite can wake before its network is up)."""
    global _discovered, _discovered_at, _last_error
    with _lock:
        if _discovered is not None and not force:
            if _discovered_at is None or time.monotonic() - _discovered_at < _ttl(bool(_discovered)):
                return _discovered
        found: dict[str, str] = {}
        snippets: dict[str, str] = {}
        url = config.get("gateway.list_url", f"{DEFAULT_ORIGIN}/list")
        try:
            r = httpx.get(url, timeout=float(config.get("gateway.list_timeout_s", 8)),
                          headers={"Accept": "application/json"})
            if r.status_code == 200:
                _walk(r.json(), found, snippets)
                _last_error = None if found else "gateway list returned no usable connectors"
                log.info("gateway list: %s", sorted(found))
            else:
                _last_error = f"gateway list HTTP {r.status_code}: {explain(r.status_code)}"
                log.info("%s", _last_error)
        except Exception as exc:  # network down, not in a Sprite, bad JSON, etc.
            _last_error = f"gateway list unreachable: {type(exc).__name__}: {exc}"
            log.info("%s", _last_error)
        # Keep the last good answer through a transient failure.
        if not found and _discovered and not force:
            found = _discovered
        _discovered = found
        _discovered_at = time.monotonic()
        if snippets:
            _snippets.clear()
            _snippets.update(snippets)
        return found


def base_url(provider: str) -> str | None:
    env = os.environ.get(f"OIKOS_GATEWAY_{provider.upper()}")
    if env:
        return env.rstrip("/")
    configured = (config.get("gateway.base_urls") or {}).get(provider)
    if configured:
        return configured.rstrip("/")
    return discover().get(provider)


def usage_snippet(provider: str) -> str | None:
    """The provider's example call from /gateway/list (shows the expected path shape)."""
    base_url(provider)
    return _snippets.get(provider)


def last_error() -> str | None:
    return _last_error


def explain(status: int) -> str:
    """Human hint for gateway-level HTTP errors (from docs.fly.io/sprites/concepts/connectors)."""
    return {
        401: "unauthorized: calls must come from a running Sprite (Fly.io identity headers missing)",
        403: "forbidden: the connection's access policy does not allow this Sprite or endpoint "
             "(connections deny all Sprites by default; allow it in the Sprites dashboard)",
        404: "not found: wrong connection id or provider path",
        429: "rate limited",
        502: "bad gateway: the provider could not be reached",
    }.get(status, "")


class GatewayError(RuntimeError):
    def __init__(self, provider: str, status: int, body: str = "") -> None:
        hint = explain(status)
        super().__init__(f"{provider} connector HTTP {status}{': ' + hint if hint else ''}"
                         f"{' — ' + body[:200] if body else ''}")
        self.provider = provider
        self.status = status


def client(provider: str, timeout: float = 60) -> httpx.Client | None:
    base = base_url(provider)
    if not base:
        return None
    # retries= retries only failed connects (safe for POSTs); HTTP-level retries are the caller's call.
    transport = httpx.HTTPTransport(retries=int(config.get("gateway.connect_retries", 2)))
    return httpx.Client(base_url=base + "/", timeout=httpx.Timeout(timeout, connect=10.0),
                        follow_redirects=True, transport=transport,
                        headers={"User-Agent": "oikos/0.1 (+sprites)"})


RETRY_STATUS = {429, 502, 503, 504}


def send(c: httpx.Client, method: str, path: str, *, retries: int | None = None, **kw: Any) -> httpx.Response:
    """c.request with exponential backoff on 429/5xx-gateway errors and transport errors."""
    tries = int(config.get("gateway.retries", 2)) if retries is None else retries
    delay = float(config.get("gateway.backoff_s", 1.0))
    for attempt in range(tries + 1):
        try:
            r = c.request(method, path, **kw)
        except (httpx.ConnectError, httpx.RemoteProtocolError, httpx.ReadError) as exc:
            if attempt >= tries:
                raise
            log.info("%s %s failed (%s), retrying", method, path, exc)
        else:
            if r.status_code not in RETRY_STATUS or attempt >= tries:
                return r
            ra = r.headers.get("retry-after", "")
            if ra.isdigit():
                delay = max(delay, min(float(ra), 30.0))
        time.sleep(delay)
        delay *= 2
    raise AssertionError("unreachable")


def status() -> dict[str, str | None]:
    return {p: base_url(p) for p in PROVIDERS}
