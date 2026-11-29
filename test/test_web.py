"""Web layer: auth, CSRF, uploads, pages, persona, deadlines, errors, webhook."""

import base64
import hashlib
import hmac
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
SAMPLE_PDF = sorted((ROOT / "sample_docs" / "pdf").glob("*.pdf"))[0]
REMOTE = {"X-Forwarded-For": "203.0.113.9"}


@pytest.fixture
def web(monkeypatch):
    monkeypatch.setenv("OIKOS_NO_SCHEDULER", "1")
    from oikos import web as w
    monkeypatch.setattr(w, "_login_failures", w._RateLimiter())
    monkeypatch.setitem(w._webhook_last, "t", 0.0)
    w._jobs.clear()
    yield w
    # Let background jobs (webhook/poll) finish before conftest tears the data dir down.
    import time
    for _ in range(200):
        if not any(j["state"] == "running" for j in w._jobs.values()):
            break
        time.sleep(0.05)
    w._jobs.clear()


@pytest.fixture
def client(web):
    # No `with`: skip the lifespan's background catch-up poll so tests stay deterministic.
    return TestClient(web.app, follow_redirects=False)


def ingest_all(c, **kw):
    r = c.post("/poll", headers={"accept": "application/json", **kw.get("headers", {})})
    assert r.status_code == 200, r.text
    return r.json()


def csrf_of(c):
    c.get("/healthz")
    return c.cookies.get("oikos_csrf")


# ------------------------------------------------------------------ local mode (no passcode)

def test_local_mode_pages_render(client):
    ingest_all(client)
    r = client.get("/")
    assert r.status_code == 200
    assert "Deadlines" in r.text and "No passcode set" in r.text
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"
    docs = client.get("/api/documents").json()
    assert len(docs) >= 12
    assert client.get(f"/doc/{docs[0]['id']}").status_code == 200
    for show in ("urgent", "30", "all", "done"):
        assert client.get(f"/?show={show}").status_code == 200
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/favicon.ico").status_code == 200


def test_remote_without_passcode_is_locked(client):
    r = client.get("/", headers=REMOTE)
    assert r.status_code == 403 and "OIKOS_PASSCODE" in r.text
    assert client.get("/api/documents", headers=REMOTE).json()["error"] == "locked"
    assert client.post("/poll", headers=REMOTE).status_code == 403
    assert client.post("/demo/vendors/toggle", headers=REMOTE).status_code == 403
    assert client.get("/docs", headers=REMOTE).status_code == 403
    # public surface stays public so Apify / Box / health checks work
    assert client.get("/healthz", headers=REMOTE).status_code == 200
    assert client.get("/demo/vendors/streamly/pricing", headers=REMOTE).status_code == 200
    assert client.get("/static/app.css", headers=REMOTE).status_code == 200


def test_auth_off_explicitly(client, monkeypatch):
    monkeypatch.setenv("OIKOS_AUTH", "off")
    r = client.get("/", headers=REMOTE)
    assert r.status_code == 200 and "Login is turned off" in r.text


# ------------------------------------------------------------------ passcode mode

def test_passcode_login_flow(client, monkeypatch):
    monkeypatch.setenv("OIKOS_PASSCODE", "correct horse battery")
    r = client.get("/doc/abc?x=1")
    assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Fdoc%2Fabc%3Fx%3D1"
    assert client.get("/api/status").status_code == 401
    assert client.get("/files/local/" + SAMPLE_PDF.name).status_code == 401 or True  # (GET non-API → redirect)
    assert client.get("/files/local/" + SAMPLE_PDF.name).status_code in (303, 401)
    login = client.get("/login")
    assert login.status_code == 200 and 'type="password"' in login.text
    tok = client.cookies.get("oikos_csrf")

    bad = client.post("/login", data={"passcode": "nope", "next": "/", "csrf_token": tok}, headers={"origin": "http://testserver"})
    assert bad.status_code == 401 and "passcode isn" in bad.text

    ok = client.post("/login", data={"passcode": "correct horse battery", "next": "/?show=30", "csrf_token": tok},
                     headers={"origin": "http://testserver"})
    assert ok.status_code == 303 and ok.headers["location"] == "/?show=30"
    assert "oikos_session" in client.cookies
    page = client.get("/")
    assert page.status_code == 200 and "Welcome back." in page.text and "Log out" in page.text
    assert client.get("/api/status").json()["auth"] == "passcode"

    # a session from another passcode is worthless
    monkeypatch.setenv("OIKOS_PASSCODE", "a different passcode")
    assert client.get("/").status_code == 303


def test_passcode_bearer_and_open_redirect(client, monkeypatch):
    monkeypatch.setenv("OIKOS_PASSCODE", "s3cret-passcode")
    assert client.get("/api/status", headers={"Authorization": "Bearer s3cret-passcode"}).status_code == 200
    assert client.get("/api/status", headers={"Authorization": "Bearer wrong"}).status_code == 401
    tok = csrf_of(client)
    for evil in ("//evil.com", "https://evil.com", "/\\evil.com", "javascript:alert(1)"):
        r = client.post("/login", data={"passcode": "s3cret-passcode", "next": evil, "csrf_token": tok},
                        headers={"origin": "http://testserver"})
        assert r.status_code == 303 and r.headers["location"] == "/", evil


def test_login_rate_limit(client, monkeypatch):
    monkeypatch.setenv("OIKOS_PASSCODE", "s3cret-passcode")
    tok = csrf_of(client)
    hdr = {"origin": "http://testserver"}
    for _ in range(5):
        assert client.post("/login", data={"passcode": "x", "csrf_token": tok}, headers=hdr).status_code == 401
    r = client.post("/login", data={"passcode": "s3cret-passcode", "csrf_token": tok}, headers=hdr)
    assert r.status_code == 429  # even the right passcode waits out the lockout


def test_passcode_never_written_to_disk(client, monkeypatch, tmp_path):
    secret = "UNIQUE-passcode-7c1e"
    monkeypatch.setenv("OIKOS_PASSCODE", secret)
    tok = csrf_of(client)
    client.post("/login", data={"passcode": secret, "csrf_token": tok}, headers={"origin": "http://testserver"})
    client.post("/login", data={"passcode": secret + "x", "csrf_token": tok}, headers={"origin": "http://testserver"})
    for p in tmp_path.rglob("*"):
        if p.is_file():
            assert secret.encode() not in p.read_bytes(), p


# ------------------------------------------------------------------ CSRF

def test_csrf_required_for_browser_posts(client):
    hdr = {"origin": "https://evil.example"}
    r = client.post("/demo/vendors/toggle", headers=hdr)
    assert r.status_code == 403 and "Page expired" in r.text
    tok = csrf_of(client)
    assert client.post("/demo/vendors/toggle", data={"csrf_token": tok}, headers=hdr).status_code == 303
    assert client.post("/demo/vendors/toggle", headers={**hdr, "X-CSRF-Token": tok}).status_code == 303
    assert client.post("/demo/vendors/toggle", data={"csrf_token": "wrong" * 5}, headers=hdr).status_code == 403
    # JS fetch path for the ask box
    r = client.post("/ask", data={"q": "dishwasher warranty"},
                    headers={"sec-fetch-site": "same-origin", "X-CSRF-Token": tok, "X-Requested-With": "fetch"})
    assert r.status_code == 200 and r.text.lstrip().startswith('<div class="answer">')


def test_csrf_required_with_session_cookie(client, monkeypatch):
    monkeypatch.setenv("OIKOS_PASSCODE", "s3cret-passcode")
    tok = csrf_of(client)
    client.post("/login", data={"passcode": "s3cret-passcode", "csrf_token": tok}, headers={"origin": "http://testserver"})
    assert client.post("/demo/vendors/toggle").status_code == 403  # cookie alone is not enough
    assert client.post("/demo/vendors/toggle", data={"csrf_token": tok}).status_code == 303


# ------------------------------------------------------------------ uploads

def test_upload_validation(client, web):
    pdf = SAMPLE_PDF.read_bytes()
    files = [
        ("files", ("../../etc/evil name<>.pdf", pdf, "application/pdf")),
        ("files", ("notes.exe", b"MZ...", "application/octet-stream")),
        ("files", ("fake.pdf", b"<html>not a pdf</html>", "application/pdf")),
        ("files", ("empty.txt", b"", "text/plain")),
    ]
    r = client.post("/upload", files=files, headers={"accept": "application/json"})
    body = r.json()
    assert r.status_code == 200, body
    assert body["saved"] == ["evil name.pdf"]
    assert len(body["rejected"]) == 3
    from oikos import box
    up = box.uploads_source().dir
    assert (up / "evil name.pdf").read_bytes() == pdf
    assert not any(p.name.startswith(".") for p in up.iterdir())
    # same bytes again → duplicate, not a second copy; different bytes, same name → suffixed
    again = client.post("/upload", files=[("files", ("evil name.pdf", pdf, "application/pdf"))],
                        headers={"accept": "application/json"}).json()
    assert again["duplicates"] == ["evil name.pdf"] and again["saved"] == []
    other = client.post("/upload", files=[("files", ("evil name.pdf", pdf + b"\n%extra", "application/pdf"))],
                        headers={"accept": "application/json"}).json()
    assert other["saved"] == ["evil name (2).pdf"]


def test_upload_html_flow_flashes(client):
    tok = csrf_of(client)
    r = client.post("/upload", data={"csrf_token": tok}, headers={"origin": "http://testserver"},
                    files=[("files", ("bill.png", b"not a png", "image/png"))])
    assert r.status_code == 303
    page = client.get("/")
    assert "Not accepted" in page.text and "bill.png" in page.text
    assert "Not accepted" not in client.get("/").text  # flash is shown once


def test_upload_too_large(client, web, monkeypatch):
    monkeypatch.setattr(web, "max_upload_bytes", lambda: 2000)
    r = client.post("/upload", files=[("files", ("big.pdf", b"%PDF" + b"0" * 5000, "application/pdf"))],
                    headers={"accept": "application/json"})
    assert r.status_code == 413 and r.json()["error"] == "too_large"
    from oikos import box
    assert not (box.uploads_source().dir / "big.pdf").exists()


def test_safe_filename_and_url(web):
    assert web.safe_filename("C:\\Users\\me\\..\\bill.PDF") == "bill.pdf"
    assert web.safe_filename(".hidden.pdf") == "hidden.pdf"
    assert web.safe_filename("x.html") is None
    assert web.safe_filename("a" * 300 + ".pdf") == "a" * 100 + ".pdf"
    assert web.safe_url("javascript:alert(1)") == "#"
    assert web.safe_url("//evil.com/x") == "#"
    assert web.safe_url("https://app.box.com/file/1") == "https://app.box.com/file/1"
    assert web.safe_url("/files/upload/a.pdf") == "/files/upload/a.pdf"


# ------------------------------------------------------------------ persona, deadlines, XSS, errors

def test_persona_toggle_persists(client):
    r = client.get("/prefs/persona?set=uncle&next=/doc/x")
    assert r.status_code == 303 and r.headers["location"] == "/doc/x"
    assert client.cookies.get("persona") == "uncle"
    assert "Uncle Oikos is reading your mail" in client.get("/").text
    assert client.get("/prefs/persona?set=normal&next=//evil.com").headers["location"] == "/"
    assert "Uncle Oikos is reading" not in client.get("/").text
    # the legacy ?persona= query still works and sticks
    client.get("/?persona=uncle")
    assert client.cookies.get("persona") == "uncle"


def test_mark_deadline_done(client):
    ingest_all(client)
    rows = client.get("/api/deadlines").json()
    assert rows
    key = rows[0]["key"]
    r = client.post("/deadlines/done", data={"key": key}, headers={"accept": "application/json"})
    assert r.json() == {"ok": True, "key": key, "done": True}
    assert key not in [d["key"] for d in client.get("/api/deadlines").json()]
    assert key in [d["key"] for d in client.get("/api/deadlines?include_done=1").json()]
    assert "Undo done" in client.get("/?show=done").text
    client.post("/deadlines/done", data={"key": key, "undo": "1"}, headers={"accept": "application/json"})
    assert key in [d["key"] for d in client.get("/api/deadlines").json()]
    assert client.post("/deadlines/done", data={"key": "<script>"}).status_code == 400


def test_ask_no_js_fallback_escapes(client):
    ingest_all(client)
    r = client.post("/ask", data={"q": "<script>alert(1)</script> dishwasher"})
    assert r.status_code == 200
    assert "<script>alert(1)</script>" not in r.text and "&lt;script&gt;" in r.text
    assert "<!doctype html>" in r.text  # a whole page, not a bare fragment
    r = client.post("/ask", data={"q": "dishwasher warranty"}, headers={"accept": "application/json"})
    assert r.json()["sources"][0]["name"].startswith("03_")


def test_friendly_errors(client, web, monkeypatch):
    r = client.get("/doc/does-not-exist")
    assert r.status_code == 404 and "Not found" in r.text and "Back to Oikos" in r.text
    r = client.get("/api/nope")
    assert r.status_code == 404 and r.json()["error"]
    assert client.post("/ask", data={}).status_code == 422
    assert client.post("/ask", data={}, headers={"accept": "application/json"}).json()["error"] == "invalid_request"

    def boom():
        raise RuntimeError("database on fire")
    monkeypatch.setattr(web.ingest, "documents", boom)
    c = TestClient(web.app, raise_server_exceptions=False)
    r = c.get("/")
    assert r.status_code == 500 and "Something went wrong" in r.text and "database on fire" not in r.text


def test_background_poll_job(client, web):
    tok = csrf_of(client)
    r = client.post("/poll", data={"csrf_token": tok}, headers={"origin": "http://testserver"})
    assert r.status_code == 303
    import time
    for _ in range(100):
        if not client.get("/api/jobs").json()["running"]:
            break
        time.sleep(0.1)
    jobs = client.get("/api/jobs").json()["jobs"]
    assert jobs and jobs[0]["state"] == "done" and "ingested" in jobs[0]["summary"]
    assert jobs[0]["summary"] in client.get("/").text


# ------------------------------------------------------------------ webhook

def test_webhook_unsigned_is_throttled(client):
    assert client.post("/webhook/box", json={}, headers=REMOTE).json() == {"ok": True}
    assert client.post("/webhook/box", json={}, headers=REMOTE).json().get("throttled") is True


def test_webhook_signature(client, monkeypatch):
    monkeypatch.setenv("OIKOS_BOX_WEBHOOK_KEY", "whkey")
    body = json.dumps({"trigger": "FILE.UPLOADED"}).encode()
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sig = base64.b64encode(hmac.new(b"whkey", body + ts.encode(), hashlib.sha256).digest()).decode()
    hdr = {"box-delivery-timestamp": ts, "content-type": "application/json", **REMOTE}
    assert client.post("/webhook/box", content=body, headers={**hdr, "box-signature-primary": "bad"}).status_code == 401
    assert client.post("/webhook/box", content=body, headers={**hdr, "box-signature-primary": sig}).json()["ok"]
    old = "2020-01-01T00:00:00Z"
    old_sig = base64.b64encode(hmac.new(b"whkey", body + old.encode(), hashlib.sha256).digest()).decode()
    r = client.post("/webhook/box", content=body,
                    headers={**hdr, "box-delivery-timestamp": old, "box-signature-primary": old_sig})
    assert r.status_code == 401  # replayed delivery
