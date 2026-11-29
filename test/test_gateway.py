import httpx

from oikos import config, gateway


def test_discovery_parses_varied_shapes():
    out = {}
    gateway._walk({"connections": [
        {"provider": "box", "gateway_base_url": "https://api.sprites.dev/v1/gateway/box/conn_1/"},
        {"provider_slug": "pinecone", "gateway_base_url": "https://api.sprites.dev/v1/gateway/pinecone/conn_2"},
        {"name": "x", "gateway_base_url": "https://api.sprites.dev/v1/gateway/apify/conn_3"},
        {"provider": "ollama", "setup_url": "https://fly.io/setup"},
    ]}, out)
    assert out == {"box": "https://api.sprites.dev/v1/gateway/box/conn_1",
                   "pinecone": "https://api.sprites.dev/v1/gateway/pinecone/conn_2",
                   "apify": "https://api.sprites.dev/v1/gateway/apify/conn_3"}


def test_discovery_from_snippet_id_and_parent_key():
    out, snippets = {}, {}
    gateway._walk({
        "connected": [
            # Management-API-like Connection objects: id + provider + usage_snippet, no base url.
            {"id": "conn_b", "provider": "box",
             "usage_snippet": "curl https://api.sprites.dev/v1/gateway/box/conn_b/2.0/users/me"},
            {"id": "conn_p", "provider": "pinecone", "transport": "http"},
        ],
        "ollama": {"gateway_base_url": "https://gw.example/ollama-custom"},
        "available": [{"provider": "apify", "setup_url": "https://sprites.dev/setup/apify"}],
    }, out, snippets)
    assert out == {"box": "https://api.sprites.dev/v1/gateway/box/conn_b",
                   "pinecone": "https://api.sprites.dev/v1/gateway/pinecone/conn_p",
                   "ollama": "https://gw.example/ollama-custom"}
    assert snippets["box"].endswith("/2.0/users/me")


def test_dropbox_is_not_box():
    out = {}
    gateway._walk([{"provider": "dropbox", "gateway_base_url": "https://api.sprites.dev/v1/gateway/dropbox/conn_9"},
                   {"provider": "ollama_cloud", "id": "conn_o"}], out)
    assert "box" not in out
    assert out["ollama"].endswith("/ollama_cloud/conn_o")


def test_old_gateway_subdomain_is_rewritten():
    assert gateway._from_url("https://gateway.sprites.dev/v1/apify/conn_x") == \
        ("apify", "https://api.sprites.dev/v1/gateway/apify/conn_x")


def test_env_override_wins(monkeypatch):
    monkeypatch.setenv("OIKOS_GATEWAY_BOX", "https://example.test/box/")
    assert gateway.base_url("box") == "https://example.test/box"


def _fake_get(responses, calls):
    def get(url, **kw):
        calls.append(url)
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    return get


def test_discover_retries_after_failure_and_keeps_last_good(monkeypatch):
    gateway._discovered, gateway._discovered_at = None, None
    calls = []
    ok = httpx.Response(200, json={"connections": [
        {"provider": "box", "gateway_base_url": "https://api.sprites.dev/v1/gateway/box/c1"}]})
    monkeypatch.setattr(gateway.httpx, "get", _fake_get(
        [httpx.ConnectError("down"), ok, httpx.Response(500)], calls))
    config.load()["gateway"]["retry_s"] = 0
    config.load()["gateway"]["discover_ttl_s"] = 0
    assert gateway.discover() == {}                       # network not up yet on wake
    assert "unreachable" in gateway.last_error()
    assert gateway.discover()["box"].endswith("/box/c1")  # retried, not cached forever
    assert gateway.discover()["box"].endswith("/box/c1")  # transient 500 keeps the last good answer
    assert "HTTP 500" in gateway.last_error()
    assert len(calls) == 3


def test_discover_caches_within_ttl(monkeypatch):
    gateway._discovered, gateway._discovered_at = None, None
    calls = []
    ok = httpx.Response(200, json=[{"provider": "apify", "id": "conn_a"}])
    monkeypatch.setattr(gateway.httpx, "get", _fake_get([ok], calls))
    assert "apify" in gateway.discover()
    assert "apify" in gateway.discover()
    assert len(calls) == 1


def test_send_retries_429_then_succeeds(monkeypatch):
    monkeypatch.setattr(gateway.time, "sleep", lambda s: None)
    seen = []

    def handler(req):
        seen.append(req.url.path)
        return httpx.Response(429 if len(seen) < 3 else 200, json={})

    c = httpx.Client(base_url="https://gw.test/", transport=httpx.MockTransport(handler))
    assert gateway.send(c, "GET", "x").status_code == 200
    assert len(seen) == 3
    # 403 is a policy problem, not transient: no retry, and the error explains it.
    c403 = httpx.Client(base_url="https://gw.test/", transport=httpx.MockTransport(lambda r: httpx.Response(403)))
    assert gateway.send(c403, "GET", "x").status_code == 403
    assert "access policy" in str(gateway.GatewayError("box", 403))
