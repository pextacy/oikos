"""Web routes for price-page discovery. A plain APIRouter; web.py includes it with its auth/CSRF deps:

    from .discover_routes import router as discover_router
    app.include_router(discover_router, dependencies=[Depends(csrf_guard)])

HTML: GET /discover, POST /discover/run, POST /discover/{id}/accept, POST /discover/{id}/reject.
JSON: GET /api/discover, GET /api/discover/runs, GET /api/discover/vendors, POST /api/discover/run,
      POST /api/discover/find, POST /api/discover/{id}/accept, POST /api/discover/{id}/reject.
Forms post `csrf_token` (read from request.state.csrf_token, which web.py's middleware sets).
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Body, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from . import __version__, config, discover
from .fmt import day, days_left, money

log = logging.getLogger("oikos.discover")

HERE = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(HERE / "templates"))
templates.env.globals.update(money=money, day=day, days_left=days_left, version=__version__)

router = APIRouter()

# ------------------------------------------------------------------ background job (single-flight)

_job_lock = threading.Lock()
_job: dict[str, Any] = {"state": "idle", "started": None, "finished": None, "summary": "", "vendor": None}


def _summary(res: dict[str, Any]) -> str:
    if res.get("status") in ("needs_connector", "off"):
        return res.get("message") or discover.NEEDS_CONNECTOR
    n = len(res.get("searched") or [])
    msg = f"Searched {n} vendor{'s' if n != 1 else ''}, {res.get('suggested', 0)} new suggestion(s)."
    if res.get("accepted"):
        msg += f" {len(res['accepted'])} accepted automatically."
    if res.get("message"):
        msg += f" Problems: {res['message']}"
    return msg


def start_discovery(vendor: str | None = None, force: bool = False) -> bool:
    """Run suggest_watchers in a background thread. False if one is already running."""
    with _job_lock:
        if _job["state"] == "running":
            return False
        _job.update(state="running", started=time.time(), finished=None, summary="", vendor=vendor)

    def run() -> None:
        try:
            res = discover.suggest_watchers(vendor=vendor, force=force)
            state, summary = ("done" if res.get("status") != "error" else "error"), _summary(res)
        except Exception as exc:  # never let the thread die silently
            log.exception("discovery job failed")
            state, summary = "error", f"Discovery failed: {exc}"
        with _job_lock:
            _job.update(state=state, summary=summary, finished=time.time())

    threading.Thread(target=run, daemon=True, name="oikos-discover").start()
    return True


def job_status() -> dict[str, Any]:
    with _job_lock:
        return dict(_job)


# ------------------------------------------------------------------ helpers

def _persona(request: Request) -> str:
    p = request.query_params.get("persona") or request.cookies.get("persona") or config.get("persona", "normal")
    return "uncle" if p == "uncle" else "normal"


def _csrf(request: Request) -> str:
    return str(getattr(request.state, "csrf_token", "") or "")


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "")


def _web():
    try:
        from . import web
        return web
    except Exception:  # running without web.py (scripts, verification)
        return None


def _render(request: Request, name: str, ctx: dict[str, Any]) -> Response:
    web = _web()
    flashes: list = []
    if web is not None:
        # The same globals base.html gets elsewhere (nav links, csrf_field, ...), without overriding ours.
        for k, v in getattr(web, "templates").env.globals.items():
            templates.env.globals.setdefault(k, v)
        if hasattr(web, "safe_url"):
            templates.env.filters.setdefault("safe_url", web.safe_url)
        try:
            flashes = web._flash_decode(request.cookies.get(web.FLASH_COOKIE))
        except Exception:
            flashes = []
    templates.env.filters.setdefault("safe_url", lambda u: u if str(u).startswith(("http://", "https://", "/")) else "#")
    ctx.setdefault("persona", _persona(request))
    ctx.setdefault("csrf_token", _csrf(request))
    ctx.setdefault("flashes", flashes)
    ctx.setdefault("auth_mode", getattr(request.state, "auth_mode", None))
    resp = templates.TemplateResponse(request, name, ctx)
    if flashes and web is not None:
        resp.delete_cookie(web.FLASH_COOKIE)
    return resp


def _back(request: Request, msg: str, level: str = "ok") -> Response:
    web = _web()
    if web is not None and hasattr(web, "redirect"):
        return web.redirect(request, "/discover", msg, level)
    return RedirectResponse("/discover?msg=" + quote(msg[:200]), status_code=303)


def _accept_or_http(sid: int, plan: str | None) -> dict[str, Any]:
    try:
        return discover.accept(sid, plan=plan or None)
    except KeyError:
        raise HTTPException(404, "no such suggestion")
    except ValueError as exc:
        raise HTTPException(400, str(exc))


def _reject_or_http(sid: int) -> dict[str, Any]:
    try:
        return discover.reject(sid)
    except KeyError:
        raise HTTPException(404, "no such suggestion")
    except ValueError as exc:
        raise HTTPException(400, str(exc))


def _overview() -> dict[str, Any]:
    pending = discover.by_vendor("suggested")
    pending_names = {g["vendor"].lower() for g in pending}
    return {
        "connector": discover.connector_status(),
        "job": job_status(),
        "pending": pending,
        "decided": [s for s in discover.suggestions() if s["status"] != "suggested"][:50],
        "unwatched": [v for v in discover.vendors_without_watcher() if v["vendor"].lower() not in pending_names],
        "runs": discover.runs(15),
        "max_per_run": discover._cfg("max_per_run", 3),
        "auto_accept": discover._cfg("auto_accept", False),
    }


# ------------------------------------------------------------------ HTML

@router.get("/discover", response_class=HTMLResponse)
def discover_page(request: Request):
    return _render(request, "discover.html", {**_overview(), "msg": request.query_params.get("msg", "")[:200]})


@router.post("/discover/run")
def discover_run(request: Request, vendor: str = Form(""), force: str = Form(""), csrf_token: str = Form("")):
    st = discover.connector_status()
    if not st["ok"]:
        if _wants_json(request):
            return JSONResponse({"ok": False, "status": st["status"], "message": st["message"]})
        return _back(request, st["message"], "info")
    started = start_discovery(vendor.strip() or None, force=bool(force))
    msg = ("Looking for price pages in the background. Reload this page in a minute."
           if started else "Discovery is already running.")
    if _wants_json(request):
        return JSONResponse({"ok": True, "started": started, "job": job_status()})
    return _back(request, msg, "info")


@router.post("/discover/{sid}/accept")
def discover_accept(request: Request, sid: int, plan: str = Form(""), csrf_token: str = Form("")):
    try:
        s = discover.accept(sid, plan=plan.strip() or None)
    except KeyError:
        raise HTTPException(404)
    except ValueError as exc:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return _back(request, str(exc), "bad")
    if _wants_json(request):
        return JSONResponse({"ok": True, "suggestion": s})
    return _back(request, f"Now watching {s['vendor']} {s['matched_plan']}. See Watchers.")


@router.post("/discover/{sid}/reject")
def discover_reject(request: Request, sid: int, csrf_token: str = Form("")):
    try:
        s = discover.reject(sid)
    except KeyError:
        raise HTTPException(404)
    except ValueError as exc:
        return _back(request, str(exc), "bad")
    if _wants_json(request):
        return JSONResponse({"ok": True, "suggestion": s})
    return _back(request, f"Rejected {s['url'][:80]}.", "info")


# ------------------------------------------------------------------ JSON

@router.get("/api/discover")
def api_overview(status: str | None = None, vendor: str | None = None):
    try:
        items = discover.suggestions(status=status, vendor=vendor)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"connector": discover.connector_status(), "job": job_status(), "suggestions": items}


@router.get("/api/discover/vendors")
def api_vendors():
    return discover.vendors_without_watcher()


@router.get("/api/discover/runs")
def api_runs(limit: int = 30):
    return discover.runs(max(1, min(limit, 200)))


@router.post("/api/discover/run")
def api_run(payload: dict | None = Body(None)):
    p = payload or {}
    st = discover.connector_status()
    if not st["ok"]:
        return {"ok": False, "status": st["status"], "message": st["message"]}
    started = start_discovery((p.get("vendor") or "").strip() or None, force=bool(p.get("force")))
    return {"ok": True, "started": started, "job": job_status()}


@router.post("/api/discover/find")
def api_find(payload: dict = Body(...)):
    """Synchronous search for one vendor (spends Apify credit; candidates are returned, not stored)."""
    vendor = str(payload.get("vendor") or "").strip()
    if not vendor:
        raise HTTPException(400, "vendor is required")
    c = discover.find_pricing_page(vendor, payload.get("plan") or None, payload.get("country") or None,
                                   payload.get("language") or None, payload.get("currency") or None)
    return {"status": c.status, "message": c.message, "run_ids": c.run_ids, "candidates": [x.as_dict() for x in c]}


@router.post("/api/discover/{sid}/accept")
def api_accept(sid: int, payload: dict | None = Body(None)):
    return _accept_or_http(sid, (payload or {}).get("plan"))


@router.post("/api/discover/{sid}/reject")
def api_reject(sid: int):
    return _reject_or_http(sid)
