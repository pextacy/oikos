"""Small web UI + webhook + scheduler. Served on the Sprite URL (sprite-env service on port 8080).

Security model (the Sprite URL may be made public so Apify can read the demo vendor pages):

* ``OIKOS_PASSCODE`` set (read from the shell at runtime, never stored): every household page and API
  needs a signed session cookie (from ``/login``) or ``Authorization: Bearer <passcode>``.
* no passcode: only requests from this machine (loopback, no proxy headers) are served; anything that
  arrives through the Sprite proxy gets a "locked" page explaining how to set a passcode.
  ``OIKOS_AUTH=off`` disables the check explicitly (e.g. when the Sprite URL itself is private).
* always public: ``/healthz``, ``GET /demo/vendors/*`` (for Apify), ``POST /webhook/box`` (signature
  checked when ``OIKOS_BOX_WEBHOOK_KEY`` is set, coalesced + rate-limited otherwise), static assets, login.
* POSTs from browsers must carry the CSRF token (double-submit cookie, form field ``csrf_token`` or
  header ``X-CSRF-Token``).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import unicodedata
from collections import deque
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlsplit

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__, ask as ask_mod, box, config, digest, gateway, ingest, llm, obligations, store, vectors, watch
from .fmt import day, days_left, money

log = logging.getLogger("oikos.web")
HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"
STATIC.mkdir(exist_ok=True)

SESSION_COOKIE = "oikos_session"
CSRF_COOKIE = "oikos_csrf"
FLASH_COOKIE = "oikos_flash"
LETTER_TYPES = ("contract", "subscription", "policy")
LOOPBACK = {"127.0.0.1", "::1", "localhost", "testclient"}
PROXY_HEADERS = ("x-forwarded-for", "forwarded", "x-real-ip", "fly-client-ip", "x-forwarded-host")
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


# ------------------------------------------------------------------ helpers for templates

def safe_url(u: Any) -> str:
    """Only http(s) or same-site relative links reach an href (no javascript:, data:, //evil)."""
    s = str(u or "").strip()
    if not s:
        return "#"
    if s.startswith("/") and not s.startswith("//") and "\\" not in s:
        return s
    parts = urlsplit(s)
    return s if parts.scheme in ("http", "https") and parts.netloc else "#"


def csrf_field(request: Request) -> Markup:
    tok = getattr(request.state, "csrf_token", "")
    return Markup('<input type="hidden" name="csrf_token" value="%s">') % tok


templates = Jinja2Templates(directory=str(HERE / "templates"))
templates.env.globals.update(money=money, day=day, days_left=days_left, version=__version__,
                             csrf_field=csrf_field, letters_enabled=False, features_enabled=False, feature_links=[],
                             LETTER_TYPES=LETTER_TYPES)
templates.env.filters["safe_url"] = safe_url

_scheduler = None


# ------------------------------------------------------------------ settings (non-secret, config.get)

def _cfg_num(key: str, default: float) -> float:
    try:
        return float(config.get(key, default))
    except (TypeError, ValueError):
        return default


def max_upload_bytes() -> int:
    return int(_cfg_num("web.max_upload_mb", 20) * 1024 * 1024)


def max_form_bytes() -> int:
    return int(_cfg_num("web.max_form_kb", 1024) * 1024)


# ------------------------------------------------------------------ auth

def passcode() -> str | None:
    """Read at runtime from the shell. Never written anywhere."""
    p = os.environ.get("OIKOS_PASSCODE", "")
    return p or None


def auth_mode() -> str:
    if passcode():
        return "passcode"
    if os.environ.get("OIKOS_AUTH", "").strip().lower() == "off":
        return "off"
    return "local"


_PROCESS_KEY = secrets.token_bytes(32)


@lru_cache(maxsize=4)
def _derive(p: str) -> bytes:
    # Stable across restarts (the Sprite scales to zero), costly to brute-force from a leaked cookie.
    return hashlib.pbkdf2_hmac("sha256", p.encode(), b"oikos-session-v1", 120_000)


def signing_key() -> bytes:
    p = passcode()
    return _derive(p) if p else _PROCESS_KEY


def _sign(msg: str) -> str:
    return base64.urlsafe_b64encode(hmac.new(signing_key(), msg.encode(), hashlib.sha256).digest()).decode().rstrip("=")


def make_session() -> str:
    issued = str(int(time.time()))
    return f"{issued}.{_sign('session|' + issued)}"


def valid_session(raw: str | None) -> bool:
    if not raw or "." not in raw or not passcode():
        return False
    issued, sig = raw.split(".", 1)
    if not issued.isdigit() or not hmac.compare_digest(sig, _sign("session|" + issued)):
        return False
    return time.time() - int(issued) < _cfg_num("web.session_days", 30) * 86400


def is_local(request: Request) -> bool:
    host = request.client.host if request.client else ""
    return host in LOOPBACK and not any(h in request.headers for h in PROXY_HEADERS)


def _bearer_ok(request: Request) -> bool:
    p = passcode()
    h = request.headers.get("authorization", "")
    return bool(p) and h.lower().startswith("bearer ") and hmac.compare_digest(h[7:].strip().encode(), p.encode())


def authorized(request: Request) -> bool:
    mode = auth_mode()
    if mode == "off":
        return True
    if mode == "local":
        return is_local(request)
    return valid_session(request.cookies.get(SESSION_COOKIE)) or _bearer_ok(request)


def is_public(request: Request) -> bool:
    path, method = request.url.path, request.method
    if path in ("/healthz", "/favicon.ico", "/robots.txt", "/login", "/logout") or path.startswith("/static/"):
        return True
    if path in ("/webhook/box", "/telegram/webhook") and method == "POST":
        return True   # each verifies its own signature / secret header
    if path.startswith("/demo/vendors/") and method in SAFE_METHODS:
        return True
    return False


def wants_json(request: Request) -> bool:
    return request.url.path.startswith("/api/") or "application/json" in request.headers.get("accept", "")


def safe_next(n: str | None) -> str:
    """Only same-site paths: blocks open redirects such as //evil.com, /\\evil.com, https://evil.com."""
    n = (n or "").strip()
    if not n.startswith("/") or n.startswith("//") or "\\" in n or any(ord(c) < 32 for c in n):
        return "/"
    return n


def _https(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "") == "https"


class _RateLimiter:
    def __init__(self) -> None:
        self.hits: dict[str, deque[float]] = {}
        self.lock = threading.Lock()

    def hit(self, key: str, limit: int, window: float) -> bool:
        """Record a hit; False when the key has exceeded `limit` hits inside `window` seconds."""
        now = time.monotonic()
        with self.lock:
            dq = self.hits.setdefault(key, deque())
            while dq and now - dq[0] > window:
                dq.popleft()
            if len(dq) >= limit:
                return False
            dq.append(now)
            return True

    def blocked(self, key: str, limit: int, window: float) -> bool:
        now = time.monotonic()
        with self.lock:
            dq = self.hits.get(key, deque())
            while dq and now - dq[0] > window:
                dq.popleft()
            return len(dq) >= limit


_login_failures = _RateLimiter()


# ------------------------------------------------------------------ flash messages (signed cookie)

def _flash_encode(items: list[list[str]]) -> str:
    body = base64.urlsafe_b64encode(json.dumps(items).encode()).decode()
    return f"{body}.{_sign('flash|' + body)}"


def _flash_decode(raw: str | None) -> list[list[str]]:
    if not raw or "." not in raw:
        return []
    body, sig = raw.rsplit(".", 1)
    if not hmac.compare_digest(sig, _sign("flash|" + body)):
        return []
    try:
        items = json.loads(base64.urlsafe_b64decode(body.encode()))
        return [[str(a), str(b)] for a, b in items][:5]
    except Exception:
        return []


def redirect(request: Request, url: str, flash: str | None = None, level: str = "ok") -> RedirectResponse:
    resp = RedirectResponse(safe_next(url), 303)
    if flash:
        items = _flash_decode(request.cookies.get(FLASH_COOKIE)) + [[level, flash[:300]]]
        resp.set_cookie(FLASH_COOKIE, _flash_encode(items[-5:]), max_age=120, httponly=True, samesite="lax",
                        secure=_https(request))
    return resp


# ------------------------------------------------------------------ background jobs (single-flight)

_jobs: dict[str, dict[str, Any]] = {}
_jobs_lock = threading.Lock()


def start_job(name: str, label: str, fn: Callable[[], Any], summarize: Callable[[Any], str] = lambda r: "done") -> bool:
    """Run fn in a thread. While one is running a second request only asks for a re-run afterwards."""
    with _jobs_lock:
        j = _jobs.get(name)
        if j and j["state"] == "running":
            j["rerun"] = True
            return False
        _jobs[name] = {"name": name, "label": label, "state": "running", "started": time.time(), "finished": None,
                       "summary": "", "rerun": False}

    def run() -> None:
        while True:
            try:
                res = fn()
                state, summary = "done", summarize(res)
            except Exception as exc:
                log.exception("job %s failed", name)
                store.event("error", f"{label} failed: {exc}")
                state, summary = "error", f"{label} failed: {exc}"
            with _jobs_lock:
                j = _jobs[name]
                if j.get("rerun"):
                    j["rerun"] = False
                    continue
                j.update(state=state, summary=summary, finished=time.time())
                return

    threading.Thread(target=run, daemon=True, name=f"oikos-{name}").start()
    return True


def jobs_snapshot(recent_s: float = 120) -> list[dict[str, Any]]:
    now = time.time()
    with _jobs_lock:
        return [dict(j) for j in _jobs.values()
                if j["state"] == "running" or (j["finished"] and now - j["finished"] < recent_s)]


def _safe(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except Exception as exc:
        log.exception("background job %s failed", getattr(fn, "__name__", fn))
        store.event("error", f"{getattr(fn, '__name__', 'job')} failed: {exc}")


def scheduled_poll() -> list[ingest.PollResult]:
    res = ingest.poll()
    ingest.reindex_if_needed()
    return res


def poll_summary(results: list[ingest.PollResult]) -> str:
    n = sum(len(r.ingested) for r in results)
    errs = sum(len(r.errors) for r in results)
    seen = sum(r.seen for r in results)
    msg = f"{n} document{'s' if n != 1 else ''} ingested" if n else f"No new documents ({seen} already read)"
    return msg + (f" · {errs} error{'s' if errs != 1 else ''} (see Activity)" if errs else "")


def watch_summary(results: list[dict[str, Any]]) -> str:
    n = len(watch.open_alerts())
    return f"Checked {len(results)} price page{'s' if len(results) != 1 else ''} · {n} open alert{'s' if n != 1 else ''}"


def start_poll(label: str = "Checking inbox") -> bool:
    return start_job("poll", label, scheduled_poll, poll_summary)


def start_scheduler() -> None:
    global _scheduler
    if os.environ.get("OIKOS_NO_SCHEDULER"):
        return
    from apscheduler.schedulers.background import BackgroundScheduler

    s = BackgroundScheduler(daemon=True)
    s.add_job(lambda: start_poll("Scheduled inbox check"), "interval", minutes=int(config.get("poll_minutes", 30)), id="poll")
    s.add_job(lambda: start_job("watch", "Running price watchers", watch.run_all, watch_summary), "interval", hours=6, id="watch")
    d = config.get("digest", {}) or {}
    s.add_job(lambda: _safe(digest.build, deliver=True), "cron", day_of_week=d.get("day", "sun"),
              hour=int(d.get("hour", 9)), id="digest")
    for modname in ("features_routes", "discover"):
        try:
            mod = __import__(f"oikos.{modname}", fromlist=["register_jobs"])
            if hasattr(mod, "register_jobs"):
                mod.register_jobs(s)
        except ImportError:
            pass
        except Exception:
            log.exception("%s.register_jobs failed", modname)
    try:  # Box: retry queued uploads (letters/digests) if the upload route was down
        from . import box_sync
        s.add_job(lambda: _safe(box_sync.flush_outbox), "interval", hours=1, id="box-outbox")
    except ImportError:
        pass
    s.start()
    _scheduler = s


@asynccontextmanager
async def lifespan(app: FastAPI):
    store.db()
    p = passcode()
    if p and len(p) < 8:
        log.warning("OIKOS_PASSCODE is shorter than 8 characters; use a longer one on a public URL")
    log.info("web auth mode: %s", auth_mode())
    start_scheduler()
    threading.Thread(target=llm.warm_up, name="ollama-warm-up", daemon=True).start()
    start_poll("Catching up on the inbox")  # anything dropped into Box while the Sprite slept
    _start_integrations()
    yield
    if _scheduler:
        _scheduler.shutdown(wait=False)
    try:
        from . import telegram_bot
        telegram_bot.stop()
    except Exception:
        pass


def _start_integrations() -> None:
    """Telegram bot (no-op without OIKOS_TELEGRAM_TOKEN) and Box webhook registration (no-op without
    the Box connector or a public https URL). Failures are logged, never fatal."""
    if os.environ.get("OIKOS_NO_SCHEDULER"):
        return
    try:
        from . import telegram_bot
        telegram_bot.start()
    except Exception:
        log.exception("Telegram bot failed to start")
    def _box_setup():
        from . import box_sync
        url = config.self_url()
        if url.startswith("https://"):
            box_sync.ensure_webhook(url)
    threading.Thread(target=lambda: _safe(_box_setup), daemon=True, name="box-webhook").start()


# ------------------------------------------------------------------ CSRF (app-wide dependency)

class CSRFError(Exception):
    pass


async def csrf_guard(request: Request) -> None:
    if request.method in SAFE_METHODS or request.url.path in ("/webhook/box", "/telegram/webhook"):
        return
    h = request.headers
    browser = "origin" in h or "sec-fetch-site" in h or SESSION_COOKIE in request.cookies
    if not browser:
        return  # curl / CLI / server-to-server: no ambient browser credentials to abuse
    cookie = request.cookies.get(CSRF_COOKIE, "")
    sent = h.get("x-csrf-token", "")
    if not sent and h.get("content-type", "").split(";")[0].strip() in (
            "application/x-www-form-urlencoded", "multipart/form-data"):
        try:
            form = await request.form()
            sent = str(form.get("csrf_token") or form.get("csrf") or "")
        except Exception:
            sent = ""
    if not cookie or not sent or not hmac.compare_digest(cookie, sent):
        raise CSRFError()


app = FastAPI(title="Oikos", version=__version__, lifespan=lifespan, dependencies=[Depends(csrf_guard)])
app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


# ------------------------------------------------------------------ middleware

CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
CSP_LETTERS = CSP.replace("script-src 'self'", "script-src 'self' 'unsafe-inline'")


@app.middleware("http")
async def guard(request: Request, call_next):
    new_csrf = None
    tok = request.cookies.get(CSRF_COOKIE, "")
    if not re.fullmatch(r"[A-Za-z0-9_\-]{20,64}", tok):
        tok = new_csrf = secrets.token_urlsafe(24)
    request.state.csrf_token = tok
    request.state.auth_mode = auth_mode()

    if is_public(request) or authorized(request):
        response = await call_next(request)
    else:
        response = deny(request)

    if new_csrf:
        response.set_cookie(CSRF_COOKIE, new_csrf, max_age=60 * 60 * 24 * 30, httponly=True, samesite="lax",
                            secure=_https(request))
    hd = response.headers
    hd.setdefault("X-Content-Type-Options", "nosniff")
    hd.setdefault("Referrer-Policy", "same-origin")
    hd.setdefault("X-Frame-Options", "DENY")
    if hd.get("content-type", "").startswith("text/html"):
        # The letters pages (separate module) still carry an inline <script>; everything else is strict.
        hd.setdefault("Content-Security-Policy", CSP_LETTERS if request.url.path.startswith("/letters") else CSP)
    if not is_public(request) and not request.url.path.startswith("/static/"):
        hd.setdefault("Cache-Control", "no-store")
    return response


class BodyLimit:
    """Reject oversized bodies with 413 before they fill the disk or memory (pure ASGI, outermost)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit = max_upload_bytes() if scope["path"] == "/upload" else max_form_bytes()
        headers = dict(scope.get("headers") or [])
        try:
            declared = int(headers.get(b"content-length", b"0") or 0)
        except ValueError:
            declared = 0
        if declared > limit:
            return await self._too_large(send, limit, headers)
        state = {"n": 0, "over": False, "started": False}

        async def limited_receive():
            msg = await receive()
            if msg["type"] == "http.request":
                state["n"] += len(msg.get("body", b""))
                if state["n"] > limit:
                    state["over"] = True
                    raise _TooLarge()
            return msg

        async def guarded_send(msg):
            if state["over"]:
                return  # swallow whatever error response the app produced; we send 413 below
            if msg["type"] == "http.response.start":
                state["started"] = True
            await send(msg)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except _TooLarge:
            pass
        except Exception:
            if not state["over"]:
                raise
        if state["over"] and not state["started"]:
            await self._too_large(send, limit, headers)

    @staticmethod
    async def _too_large(send, limit, headers):
        mb = limit / 1024 / 1024
        accept = headers.get(b"accept", b"").decode("latin-1")
        if "application/json" in accept:
            body = json.dumps({"error": "too_large", "detail": f"request is larger than {mb:.0f} MB"}).encode()
            ctype = b"application/json"
        else:
            body = (f"<!doctype html><meta charset=utf-8><title>Too large · Oikos</title>"
                    f"<p style='font:16px system-ui;margin:40px'>That upload is larger than {mb:.0f} MB. "
                    f"<a href='/'>Back to Oikos</a></p>").encode()
            ctype = b"text/html; charset=utf-8"
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", ctype), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


class _TooLarge(Exception):
    pass


app.add_middleware(BodyLimit)


# ------------------------------------------------------------------ errors → friendly pages

def error_response(request: Request, status: int, title: str, message: str, code: str | None = None) -> Response:
    if wants_json(request):
        return JSONResponse({"error": code or title.lower().replace(" ", "_"), "detail": message}, status)
    return templates.TemplateResponse(request, "error.html", {
        "status": status, "title": title, "message": message, "persona": _persona(request),
        "auth_mode": auth_mode()}, status_code=status)


def deny(request: Request) -> Response:
    mode = auth_mode()
    if mode == "passcode":
        if wants_json(request) or request.method not in SAFE_METHODS:
            return JSONResponse({"error": "unauthorized", "detail": "log in at /login or send Authorization: Bearer <passcode>"},
                                401, headers={"WWW-Authenticate": "Bearer"})
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/login?next={quote(target, safe='')}", 303)
    msg = ("Oikos keeps a household's bills, so it only answers this machine until a passcode is set. "
           "On the Sprite, export OIKOS_PASSCODE=<a long passphrase> for the oikos service and restart it. "
           "If the Sprite URL is private (sprite auth), you can instead export OIKOS_AUTH=off.")
    return error_response(request, 403, "Locked", msg, "locked")


_STATUS_TEXT = {400: ("Bad request", "That request didn't make sense to Oikos."),
                401: ("Log in", "Please log in."),
                403: ("Not allowed", "You can't do that here."),
                404: ("Not found", "There's nothing here. The document may have been forgotten."),
                405: ("Not allowed", "That action isn't available here."),
                413: ("Too large", "That upload is too large."),
                429: ("Slow down", "Too many attempts. Wait a few minutes and try again.")}


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    title, default = _STATUS_TEXT.get(exc.status_code, ("Something went wrong", "Oikos couldn't do that."))
    detail = exc.detail if isinstance(exc.detail, str) and exc.detail and exc.detail != title else default
    resp = error_response(request, exc.status_code, title, detail)
    for k, v in (exc.headers or {}).items():
        resp.headers[k] = v
    return resp


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    if wants_json(request):
        return JSONResponse({"error": "invalid_request", "detail": exc.errors()}, 422)
    fields = ", ".join(str(e.get("loc", ["?"])[-1]) for e in exc.errors())
    return error_response(request, 422, "Missing information", f"Please fill in: {fields}.")


@app.exception_handler(CSRFError)
async def csrf_error(request: Request, exc: CSRFError):
    return error_response(request, 403, "Page expired",
                          "This form came from an old or foreign page. Go back, reload Oikos and try again.", "csrf")


@app.exception_handler(Exception)
async def server_error(request: Request, exc: Exception):
    log.exception("unhandled error on %s %s", request.method, request.url.path)
    try:
        store.event("error", f"{request.method} {request.url.path} failed: {type(exc).__name__}")
    except Exception:
        pass
    return error_response(request, 500, "Something went wrong",
                          "Oikos hit an error doing that. Nothing was lost; details are in the server log.", "server_error")


# ------------------------------------------------------------------ status

def connector_status() -> list[dict[str, Any]]:
    gw = gateway.status()
    b = llm.backend()
    src = box.primary_source()
    pc = None
    try:
        pc = vectors.pinecone()
    except RuntimeError:
        pass
    ollama_detail = ("not reachable: heuristic extraction + hashed embeddings" if b is None
                     else f"{'on this Sprite' if b.kind == 'local' else 'Ollama Cloud via connector'} · {b.model_extract}")
    return [
        {"name": "Box", "on": src.name == "box", "detail": (f"connector · folder {config.get('box.folder')}" if src.name == "box"
                                                            else f"local folder fallback ({config.get('box.local_dir')})")},
        {"name": "Ollama", "on": b is not None, "detail": ollama_detail},
        {"name": "Pinecone", "on": pc is not None, "detail": (f"connector · index {config.get('pinecone.index')}" if pc
                                                              else "local SQLite vector fallback")},
        {"name": "Apify", "on": bool(gw.get("apify")) and config.get("apify.mode") != "local",
         "detail": (f"connector · {config.get('apify.actor')}" if gw.get("apify") else "direct HTTP fetch fallback")},
    ]


def _persona(request: Request) -> str:
    p = request.query_params.get("persona") or request.cookies.get("persona") or config.get("persona", "normal")
    return "uncle" if p == "uncle" else "normal"


def render(request: Request, name: str, ctx: dict[str, Any], status_code: int = 200) -> Response:
    """TemplateResponse + flash messages + persona persistence (?persona= on any page sticks)."""
    flashes = _flash_decode(request.cookies.get(FLASH_COOKIE))
    persona = ctx.setdefault("persona", _persona(request))
    ctx.setdefault("flashes", flashes)
    ctx.setdefault("auth_mode", auth_mode())
    resp = templates.TemplateResponse(request, name, ctx, status_code=status_code)
    if flashes:
        resp.delete_cookie(FLASH_COOKIE)
    if request.query_params.get("persona"):
        resp.set_cookie("persona", persona, max_age=60 * 60 * 24 * 365, samesite="lax", secure=_https(request))
    return resp


# ------------------------------------------------------------------ deadlines: done / filters

def deadline_key(d: obligations.Deadline) -> str:
    # Obligation ids change on re-ingest, so key by what the deadline *is* (same shape as obligations' key).
    k = getattr(d, "key", None)
    return k if isinstance(k, str) and k else f"{d.doc_id}|{d.kind}|{d.date.isoformat()}"


def _is_done(v: Any) -> bool:
    if isinstance(v, dict):
        v = v.get("status") or v.get("state")
    return isinstance(v, str) and (v == "done" or v.startswith("done"))


def _state_mod() -> Any:
    """Deadline done/snooze state is owned by planner.py (peer module); older trees had it in obligations."""
    try:
        from . import planner
        if hasattr(planner, "states") and hasattr(planner, "set_state"):
            return planner
    except ImportError:
        pass
    return obligations if hasattr(obligations, "states") and hasattr(obligations, "set_state") else None


def done_keys() -> dict[str, str]:
    """Keys of deadlines marked done (planner/obligations state when available, else a kv fallback)."""
    mod = _state_mod()
    if mod is not None:
        try:
            return {k: "done" for k, v in (mod.states() or {}).items() if _is_done(v)}
        except Exception:
            log.exception("deadline states() failed")
            return {}
    v = store.kv_get("deadlines_done", {})
    return v if isinstance(v, dict) else {}


def set_done(key: str, done: bool) -> None:
    mod = _state_mod()
    if mod is not None:
        mod.set_state(key, "done" if done else None)
        return
    cur = done_keys()
    if done:
        cur[key] = date.today().isoformat()
    else:
        cur.pop(key, None)
    store.kv_set("deadlines_done", cur)


FILTERS = {"urgent": ("Urgent", 7), "30": ("Next 30 days", 30), "all": ("All upcoming", None), "done": ("Done", None)}


def filtered_deadlines(show: str) -> tuple[list[obligations.Deadline], dict[str, int]]:
    done = done_keys()
    upcoming = obligations.table()
    active = [d for d in upcoming if deadline_key(d) not in done]
    counts = {"urgent": sum(1 for d in active if d.days_left <= 7), "30": sum(1 for d in active if d.days_left <= 30),
              "all": len(active), "done": 0}
    done_rows = [d for d in obligations.table(include_past=True) if deadline_key(d) in done]
    counts["done"] = len(done_rows)
    if show == "done":
        return done_rows, counts
    horizon = FILTERS.get(show, FILTERS["all"])[1]
    return [d for d in active if horizon is None or d.days_left <= horizon], counts


# ------------------------------------------------------------------ pages

@app.get("/", response_class=HTMLResponse)
def home(request: Request, show: str = "all"):
    show = show if show in FILTERS else "all"
    deadlines, counts = filtered_deadlines(show)
    docs = ingest.documents()
    persona = _persona(request)
    return render(request, "index.html", {
        "persona": persona, "deadlines": deadlines, "show": show, "filters": FILTERS, "counts": counts,
        "done": done_keys(), "deadline_key": deadline_key,
        "doc_types": {d["id"]: (d["x"].doc_type if d["x"] else None) for d in docs},
        "docs": docs, "alerts": watch.open_alerts(),
        "connectors": connector_status(), "digest": digest.latest(persona),
        "events": store.q("SELECT * FROM events ORDER BY id DESC LIMIT 12"),
        "last_poll": store.kv_get("last_poll"), "last_watch": store.kv_get("last_watch"),
        "next_digest": digest.next_run_hint(), "today": date.today(),
        "review_count": sum(1 for d in docs if d["needs_review"]),
        "watch": config.get("watch", []), "self_url": config.self_url(), "jobs": jobs_snapshot(),
        "supported": ",".join(box.SUPPORTED), "max_upload_mb": int(max_upload_bytes() / 1024 / 1024),
    })


@app.get("/doc/{doc_id}", response_class=HTMLResponse)
def doc_page(request: Request, doc_id: str):
    d = next((x for x in ingest.documents() if x["id"] == doc_id), None)
    if not d:
        raise HTTPException(404)
    rows = [o for o in obligations.table(include_past=True) if o.doc_id == doc_id]
    return render(request, "doc.html", {"d": d, "rows": rows, "done": done_keys(), "deadline_key": deadline_key})


@app.get("/files/{source}/{name}")
def local_file(source: str, name: str):
    p = box.local_file_path(source, name)
    if p is None:
        raise HTTPException(404)
    return FileResponse(p, content_disposition_type="inline")


@app.get("/prefs/persona")
def set_persona(request: Request, set: str = "normal", next: str = "/"):
    p = "uncle" if set == "uncle" else "normal"
    resp = RedirectResponse(safe_next(next), 303)
    resp.set_cookie("persona", p, max_age=60 * 60 * 24 * 365, samesite="lax", secure=_https(request))
    return resp


# ------------------------------------------------------------------ login

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    if auth_mode() != "passcode" or valid_session(request.cookies.get(SESSION_COOKIE)):
        return RedirectResponse(safe_next(next), 303)
    return render(request, "login.html", {"next": safe_next(next), "error": None})


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "?"


@app.post("/login")
def login(request: Request, passcode_: str = Form("", alias="passcode"), next: str = Form("/")):
    p = passcode()
    if not p:
        return RedirectResponse(safe_next(next), 303)
    who = _client_key(request)
    max_tries = int(_cfg_num("web.login_max_attempts", 5))
    if _login_failures.blocked(who, max_tries, 300) or _login_failures.blocked("*", max_tries * 4, 300):
        return render(request, "login.html", {"next": safe_next(next),
                                              "error": "Too many wrong passcodes. Wait 5 minutes."}, 429)
    if not hmac.compare_digest(passcode_.encode(), p.encode()):
        _login_failures.hit(who, 10_000, 300)
        _login_failures.hit("*", 10_000, 300)
        store.event("auth", f"failed login from {who}")
        return render(request, "login.html", {"next": safe_next(next), "error": "That passcode isn't right."}, 401)
    resp = redirect(request, safe_next(next), "Welcome back.")
    resp.set_cookie(SESSION_COOKIE, make_session(), max_age=int(_cfg_num("web.session_days", 30) * 86400),
                    httponly=True, samesite="lax", secure=_https(request))
    return resp


@app.post("/logout")
def logout(request: Request):
    resp = RedirectResponse("/login" if auth_mode() == "passcode" else "/", 303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp


# ------------------------------------------------------------------ actions

@app.post("/poll")
def poll(request: Request, force: bool = False, wait: bool = False):
    """JSON clients (and ?wait=1) get the synchronous result; the browser gets a background job + status."""
    if wants_json(request) or wait:
        results = ingest.poll(force=force)
        ingest.reindex_if_needed()
        if wants_json(request):
            return JSONResponse([r.__dict__ for r in results])
        return redirect(request, "/#deadlines", poll_summary(results))
    started = start_job("poll", "Checking inbox", lambda: (ingest.poll(force=force), ingest.reindex_if_needed())[0],
                        poll_summary)
    return redirect(request, "/#inbox", "Checking the inbox…" if started else "Already checking the inbox; it will look again when done.",
                    "info")


@app.post("/watch/run")
def run_watch(request: Request, wait: bool = False):
    if wants_json(request) or wait:
        res = watch.run_all()
        return JSONResponse(res) if wants_json(request) else redirect(request, "/#alerts", watch_summary(res))
    started = start_job("watch", "Running price watchers", watch.run_all, watch_summary)
    return redirect(request, "/#alerts", "Reading the price pages…" if started else "The watchers are already running.", "info")


@app.post("/alerts/{aid}/dismiss")
def dismiss(request: Request, aid: int):
    n = store.run("UPDATE alerts SET dismissed=1 WHERE id=?", (aid,))
    if wants_json(request):
        return {"ok": bool(n)}
    return redirect(request, "/#alerts", "Alert dismissed." if n else "That alert was already gone.")


@app.post("/deadlines/done")
def deadline_done(request: Request, key: str = Form(...), undo: bool = Form(False), show: str = Form("all")):
    if not re.fullmatch(r"[\w\-]{1,80}\|[a-z_]{1,30}\|\d{4}-\d{2}-\d{2}", key):
        raise HTTPException(400, "unknown deadline")
    set_done(key, not undo)
    if wants_json(request):
        return {"ok": True, "key": key, "done": not undo}
    show = show if show in FILTERS else "all"
    return redirect(request, f"/?show={show}#deadlines", "Moved back to upcoming." if undo else "Marked as done.")


@app.post("/digest")
def make_digest(request: Request, persona: str = Form(None), deliver: bool = Form(False)):
    p = "uncle" if (persona or _persona(request)) == "uncle" else "normal"
    if wants_json(request):
        res = digest.build(p, deliver=deliver)
        return JSONResponse({k: v for k, v in res.items() if k != "facts"})
    started = start_job("digest", "Writing the digest", lambda: digest.build(p, deliver=deliver),
                        lambda r: f"{'Uncle' if p == 'uncle' else 'Normal'} digest ready · parity "
                                  f"{'✓' if r['parity'].get('ok') else '✗'}")
    return redirect(request, f"/?persona={p}#digest", "Writing the digest…" if started else "Already writing a digest.", "info")


MAX_Q = 500


def _ask(q: str, persona: str) -> dict[str, Any]:
    q = (q or "").strip()[:MAX_Q]
    try:
        return ask_mod.ask(q, persona)
    except Exception as exc:
        log.exception("ask failed")
        store.event("error", f"ask failed: {type(exc).__name__}")
        return {"answer": "Sorry, I couldn't answer that just now. Try again in a moment.", "sources": [],
                "method": "error"}


@app.post("/ask", response_class=HTMLResponse)
def ask_form(request: Request, q: str = Form(...)):
    persona = _persona(request)
    res = _ask(q, persona)
    if wants_json(request):
        return JSONResponse(res)
    ctx = {"q": q[:MAX_Q], "r": res, "persona": persona}
    if request.headers.get("x-requested-with") == "fetch":
        return templates.TemplateResponse(request, "_answer.html", ctx)
    return render(request, "answer_page.html", ctx)  # no-JS fallback: a whole page, not a bare fragment


@app.get("/api/ask")
def ask_api(request: Request, q: str, persona: str = ""):
    return _ask(q, "uncle" if (persona or _persona(request)) == "uncle" else "normal")


# ------------------------------------------------------------------ uploads

MAGIC = {".pdf": (b"%PDF",), ".png": (b"\x89PNG\r\n\x1a\n",), ".jpg": (b"\xff\xd8\xff",), ".jpeg": (b"\xff\xd8\xff",)}


def safe_filename(raw: str | None) -> str | None:
    """Basename only, no control/odd characters, no hidden files, sane length, supported extension."""
    name = unicodedata.normalize("NFKC", (raw or "").replace("\\", "/").split("/")[-1])
    name = re.sub(r"[^\w.\- ()]+", "_", name).strip(" ._")
    stem, ext = os.path.splitext(name)
    ext = ext.lower()
    if ext not in box.SUPPORTED:
        return None
    stem = re.sub(r"_{2,}", "_", stem).strip(" ._")[:100] or "upload"
    return stem + ext


def content_ok(name: str, data: bytes) -> bool:
    ext = os.path.splitext(name)[1].lower()
    if not data:
        return False
    if ext in MAGIC:
        return data.startswith(MAGIC[ext])
    if ext == ".webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if ext in (".txt", ".md"):
        if b"\x00" in data[:4096]:
            return False
        try:
            data.decode("utf-8")
            return True
        except UnicodeDecodeError:
            return False
    return False


def _unique_local(directory: Path, name: str, data: bytes) -> Path | None:
    """Same name + same bytes → None (already there). Same name + different bytes → 'name (2).pdf'."""
    p = directory / name
    stem, ext = os.path.splitext(name)
    i = 2
    while p.exists():
        if p.read_bytes() == data:
            return None
        p = directory / f"{stem} ({i}){ext}"
        i += 1
    return p


@app.post("/upload")
async def upload(request: Request, files: list[UploadFile] = File(...)):
    """Upload into Box when the connector is on (so Box stays the source of truth), else to local storage."""
    src = box.primary_source()
    saved, rejected, dupes = [], [], []
    max_files = int(_cfg_num("web.max_upload_files", 20))
    for i, f in enumerate(files):
        shown = (f.filename or "file")[:80]
        if i >= max_files:
            rejected.append(f"{shown} (more than {max_files} files at once)")
            continue
        name = safe_filename(f.filename)
        if not name:
            rejected.append(f"{shown} (only {', '.join(box.SUPPORTED)})")
            continue
        data = await f.read()
        if not content_ok(name, data):
            rejected.append(f"{shown} (empty or not really a {os.path.splitext(name)[1]} file)")
            continue
        if isinstance(src, box.BoxSource):
            try:
                src.upload(name, data)
                saved.append(name)
                continue
            except Exception as exc:
                store.event("error", f"Box upload failed for {name}, keeping it locally: {exc}")
        target = _unique_local(box.uploads_source().dir, name, data)
        if target is None:
            dupes.append(name)
            continue
        target.write_bytes(data)
        saved.append(target.name)
    if saved:
        store.event("upload", f"uploaded {len(saved)} file(s): {', '.join(saved)[:200]}")
    if wants_json(request):
        results = ingest.poll() if saved else []
        return JSONResponse({"saved": saved, "rejected": rejected, "duplicates": dupes,
                             "ingested": sum(len(r.ingested) for r in results)}, 200 if saved or dupes else 400)
    if saved:
        start_poll("Reading your upload")
    resp = redirect(request, "/#inbox", (f"Uploaded {len(saved)} file{'s' if len(saved) != 1 else ''}; reading now…"
                                         if saved else None), "info")
    if dupes:
        resp = _add_flash(request, resp, f"Already have: {', '.join(dupes)[:200]}", "info")
    if rejected:
        resp = _add_flash(request, resp, f"Not accepted: {'; '.join(rejected)[:250]}", "bad")
    return resp


def _add_flash(request: Request, resp: Response, msg: str, level: str) -> Response:
    # Merge with a flash already set on this same response.
    raw = None
    for k, v in resp.raw_headers:
        if k == b"set-cookie" and v.startswith(FLASH_COOKIE.encode() + b"="):
            raw = v.split(b";")[0].split(b"=", 1)[1].decode().strip('"')
    items = _flash_decode(raw) if raw else _flash_decode(request.cookies.get(FLASH_COOKIE))
    resp.raw_headers = [(k, v) for k, v in resp.raw_headers
                        if not (k == b"set-cookie" and v.startswith(FLASH_COOKIE.encode() + b"="))]
    resp.set_cookie(FLASH_COOKIE, _flash_encode((items + [[level, msg]])[-5:]), max_age=120, httponly=True,
                    samesite="lax", secure=_https(request))
    return resp


@app.post("/doc/{doc_id}/delete")
def delete_doc(request: Request, doc_id: str):
    row = store.one("SELECT name FROM documents WHERE id=?", (doc_id,))
    if not row:
        raise HTTPException(404)
    ingest.delete_document(doc_id)
    if wants_json(request):
        return {"ok": True}
    return redirect(request, "/#documents", f"Forgot {row['name']}. The file in Box is untouched.")


# ------------------------------------------------------------------ api

@app.get("/api/status")
def api_status():
    return {"version": __version__, "connectors": connector_status(), "gateway": gateway.status(),
            "last_poll": store.kv_get("last_poll"), "last_watch": store.kv_get("last_watch"),
            "documents": store.one("SELECT COUNT(*) n FROM documents")["n"], "auth": auth_mode(),
            "jobs": jobs_snapshot()}


@app.get("/api/jobs")
def api_jobs():
    return {"jobs": jobs_snapshot(), "running": any(j["state"] == "running" for j in jobs_snapshot())}


@app.get("/api/deadlines")
def api_deadlines(horizon: int | None = None, include_done: bool = False):
    done = done_keys()
    out = []
    for d in obligations.table(horizon_days=horizon):
        k = deadline_key(d)
        if k in done and not include_done:
            continue
        out.append({**d.__dict__, "date": d.date.isoformat(), "urgency": d.urgency, "key": k, "done": k in done})
    return out


@app.get("/api/documents")
def api_documents():
    out = []
    for d in ingest.documents():
        out.append({k: v for k, v in d.items() if k not in ("text", "x", "extraction")}
                   | {"extraction": d["x"].model_dump(mode="json") if d["x"] else None})
    return out


@app.get("/api/digest/facts")
def api_facts():
    return digest.facts()


@app.get("/calendar.ics")
def calendar():
    done = done_keys()
    rows = [d for d in obligations.table(include_past=True) if deadline_key(d) not in done]
    return PlainTextResponse(obligations.to_ics(rows), media_type="text/calendar",
                             headers={"Content-Disposition": 'attachment; filename="oikos.ics"'})


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/robots.txt")
def robots():
    return PlainTextResponse("User-agent: *\nAllow: /demo/vendors/\nDisallow: /\n")


@app.get("/favicon.ico")
def favicon():
    return FileResponse(STATIC / "favicon.svg", media_type="image/svg+xml")


# ------------------------------------------------------------------ Box webhook

_webhook_last = {"t": 0.0}


def _box_signature_ok(body: bytes, request: Request, key: str, key2: str | None) -> bool:
    ts = request.headers.get("box-delivery-timestamp", "")
    try:
        sent = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if sent.tzinfo is None:
            sent = sent.replace(tzinfo=timezone.utc)
        if abs((datetime.now(timezone.utc) - sent).total_seconds()) > 600:
            return False  # replayed or badly clocked delivery
    except ValueError:
        return False
    for k, header in ((key, "box-signature-primary"), (key2, "box-signature-secondary")):
        if not k:
            continue
        expect = base64.b64encode(hmac.new(k.encode(), body + ts.encode(), hashlib.sha256).digest()).decode()
        if hmac.compare_digest(request.headers.get(header, ""), expect):
            return True
    return False


@app.post("/webhook/box")
async def box_webhook(request: Request):
    """Box webhook (FILE.UPLOADED on the inbox folder).

    With OIKOS_BOX_WEBHOOK_KEY (and optional OIKOS_BOX_WEBHOOK_KEY2) set, the signature and timestamp are
    verified. Without a key the call is still accepted (a poll is idempotent and only reads our own Box
    folder) but rate-limited, and polls are coalesced so a burst can't pile up work.
    """
    body = await request.body()
    key, key2 = os.environ.get("OIKOS_BOX_WEBHOOK_KEY"), os.environ.get("OIKOS_BOX_WEBHOOK_KEY2")
    if key or key2:
        if not _box_signature_ok(body, request, key or "", key2):
            raise HTTPException(401, "bad signature")
    else:
        now = time.monotonic()
        if now - _webhook_last["t"] < _cfg_num("web.webhook_min_interval_s", 30):
            return {"ok": True, "throttled": True}
        _webhook_last["t"] = now
    start_poll("Box webhook: checking inbox")
    store.event("webhook", "Box webhook received: polling inbox")
    return {"ok": True}


# ------------------------------------------- synthetic vendor pages (demo)
# Clearly fictional vendors so the Apify watcher has something to watch in the demo.

DEMO_VENDORS = {
    "streamly": {"title": "Streamly plans", "path": "pricing", "plans": [
        ("Basic with ads", 7.99, 7.99), ("Standard", 15.49, 15.49), ("Premium", 22.99, 24.99)]},
    "nimbus-fiber": {"title": "Nimbus Fiber home internet", "path": "plans", "plans": [
        ("Fiber 300", 49.99, 49.99), ("Fiber 500", 64.99, 64.99), ("Fiber 1 Gig", 79.99, 79.99)],
        "after_extra": [("Fiber 500 Online Exclusive", 54.99)]},
}


@app.get("/demo/vendors/{slug}/{page}", response_class=HTMLResponse)
def demo_vendor(request: Request, slug: str, page: str):
    v = DEMO_VENDORS.get(slug)
    if not v or page != v["path"]:
        raise HTTPException(404)
    changed = bool(store.kv_get("demo_prices_changed", False))
    plans = [(n, after if changed else before) for n, before, after in v["plans"]]
    if changed:
        plans += v.get("after_extra", [])
    return templates.TemplateResponse(request, "vendor.html", {"v": v, "plans": plans, "changed": changed})


@app.post("/demo/vendors/toggle")
def demo_toggle(request: Request):
    changed = not bool(store.kv_get("demo_prices_changed", False))
    store.kv_set("demo_prices_changed", changed)
    return redirect(request, "/#alerts", ("Demo vendors now show the new prices. Press “Run watchers”."
                                          if changed else "Demo vendors are back to the old prices."), "info")


# ------------------------------------------- optional cancellation-letter feature (separate module)

# Auth (the `guard` middleware), CSRF (the app-level `csrf_guard` dependency), the body limit and the
# friendly error pages apply to every included router too; the explicit dependency is belt and braces.

def _share_jinja(mod: Any) -> None:
    """Give a router module's own Jinja env the globals that base.html needs."""
    env = getattr(getattr(mod, "templates", None), "env", None)
    if env is not None and env is not templates.env:
        env.globals.update({k: v for k, v in templates.env.globals.items()})
        env.filters.setdefault("safe_url", safe_url)


_routers: list[Any] = []

try:
    from . import letters_routes as _letters_mod

    app.include_router(_letters_mod.router, dependencies=[Depends(csrf_guard)])
    templates.env.globals["letters_enabled"] = True
    _routers.append(_letters_mod)
except ImportError:
    pass

try:
    from . import features_routes as _features_mod

    app.include_router(_features_mod.router, dependencies=[Depends(csrf_guard)])
    templates.env.globals["features_enabled"] = True
    templates.env.globals["feature_links"] = list(getattr(_features_mod, "NAV_LINKS", []) or [])
    _routers.append(_features_mod)
except ImportError:
    pass

for _modname, _label in (("agent_routes", None), ("discover_routes", ("/discover", "Find prices")),
                         ("telegram_routes", ("/telegram", "Telegram"))):
    try:
        _mod = __import__(f"oikos.{_modname}", fromlist=["router"])
    except ImportError:
        continue
    app.include_router(_mod.router, dependencies=[Depends(csrf_guard)])
    if _modname == "agent_routes":
        templates.env.globals["agent_enabled"] = True
    if _label:
        templates.env.globals.setdefault("feature_links", [])
        templates.env.globals["feature_links"] = list(templates.env.globals["feature_links"]) + [_label]
    _routers.append(_mod)

for _m in _routers:
    _share_jinja(_m)


def serve() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    uvicorn.run(app, host=os.environ.get("OIKOS_HOST", "0.0.0.0"), port=int(config.get("port", 8080)),
                proxy_headers=True)
