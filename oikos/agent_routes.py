"""Web routes for the Oikos agent (oikos/agent.py). A plain APIRouter; web.py includes it:

    from .agent_routes import router as agent_router
    app.include_router(agent_router, dependencies=[Depends(csrf_guard)])

POST /agent/ask   form: q, session (optional), persona (optional), csrf_token -> HTML partial
                  (agent_answer.html: answer, sources, collapsible steps trace). Send the header
                  `X-Requested-With: fetch` for the bare fragment; a plain form post gets a small page.
POST /api/agent   JSON {q, session?, persona?, history?} -> run() result (+ session)

Auth and CSRF come from web.py (its middleware and csrf_guard). The session id names a stored
conversation (table agent_turns); without one a new id is issued and returned.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Body, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from . import __version__, agent, config, store
from .fmt import day, days_left, money

log = logging.getLogger("oikos.agent_routes")

HERE = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(HERE / "templates"))

MAX_Q = 500


def _safe_url(u: Any) -> str:
    try:
        from .web import safe_url   # lazy: web imports this module
        return safe_url(u)
    except ImportError:
        s = str(u or "").strip()
        if s.startswith("/") and not s.startswith("//") and "\\" not in s:
            return s
        p = urlsplit(s)
        return s if p.scheme in ("http", "https") and p.netloc else "#"


def _csrf_field(request: Request) -> Markup:
    tok = getattr(request.state, "csrf_token", "")
    return Markup('<input type="hidden" name="csrf_token" value="%s">') % tok


templates.env.globals.update(money=money, day=day, days_left=days_left, version=__version__, csrf_field=_csrf_field)
templates.env.filters["safe_url"] = _safe_url

router = APIRouter()


def _persona(request: Request, explicit: str | None = None) -> str:
    p = explicit or request.query_params.get("persona") or request.cookies.get("persona") or config.get("persona", "normal")
    return "uncle" if p == "uncle" else "normal"


def _session(raw: str | None) -> str:
    s = (raw or "").strip()
    if not s:
        return agent.new_session_id()
    if not agent.valid_session_id(s):
        raise HTTPException(400, "invalid session id")
    return s


def _answer(q: str, session: str, persona: str, history: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    q = (q or "").strip()[:MAX_Q]
    try:
        if history is not None:   # caller-managed history (API): don't mix it with the stored session
            res = agent.run(q, persona=persona, history=history)
            res["session"] = session
            return res
        return agent.ask_in_session(session, q, persona=persona)
    except Exception as exc:
        log.exception("agent ask failed")
        store.event("error", f"agent ask failed: {type(exc).__name__}")
        return {"answer": "Sorry, I couldn't answer that just now. Try again in a moment.", "sources": [],
                "steps": [], "method": "error", "parity": None, "persona": persona, "agent": False,
                "session": session}


@router.post("/agent/ask", response_class=HTMLResponse)
def agent_ask(request: Request, q: str = Form(...), session: str = Form(""), persona: str = Form("")):
    p = _persona(request, persona or None)
    sid = _session(session)
    res = _answer(q, sid, p)
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse(res)
    full = request.headers.get("x-requested-with") != "fetch"
    return templates.TemplateResponse(request, "agent_answer.html", {
        "q": q[:MAX_Q], "r": res, "session": sid, "persona": p, "full": full})


@router.post("/api/agent")
def agent_api(request: Request, payload: dict[str, Any] = Body(...)):
    q = str(payload.get("q") or payload.get("question") or "")
    if not q.strip():
        raise HTTPException(400, "q is required")
    p = _persona(request, str(payload.get("persona") or "") or None)
    sid = _session(str(payload.get("session") or ""))
    hist = payload.get("history")
    if hist is not None and not isinstance(hist, list):
        raise HTTPException(400, "history must be a list of {role, content}")
    return _answer(q, sid, p, hist)


@router.get("/api/agent/session/{session_id}")
def agent_session(session_id: str):
    if not agent.valid_session_id(session_id):
        raise HTTPException(400, "invalid session id")
    return {"session": session_id, "turns": agent.chat_session(session_id).turns()}


@router.post("/api/agent/session/{session_id}/clear")
def agent_session_clear(session_id: str):
    if not agent.valid_session_id(session_id):
        raise HTTPException(400, "invalid session id")
    agent.chat_session(session_id).clear()
    return {"session": session_id, "cleared": True}
