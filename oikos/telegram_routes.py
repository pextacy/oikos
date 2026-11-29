"""Web routes for the Telegram bot. A plain APIRouter; web.py includes it with its auth/CSRF deps.

    POST /telegram/webhook          public; verified by the X-Telegram-Bot-Api-Secret-Token header
    GET  /telegram                  status page (bot username, mode, paired chats, pairing code button)
    POST /telegram/pair             new one-time pairing code (shown once, never stored in clear)
    POST /telegram/unpair/{chat}    remove a paired chat from the allow-list

Browser forms post `csrf_token` (checked by web.py's csrf_guard dependency).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import __version__, config, telegram_bot
from .fmt import day, days_left, money

HERE = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(HERE / "templates"))
templates.env.globals.update(money=money, day=day, days_left=days_left, version=__version__)

router = APIRouter()

MAX_UPDATE_BYTES = 1024 * 1024


def _persona(request: Request) -> str:
    p = request.query_params.get("persona") or request.cookies.get("persona") or config.get("persona", "normal")
    return "uncle" if p == "uncle" else "normal"


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "")


def _page(request: Request, code: dict[str, Any] | None = None, notice: str | None = None, status: int = 200):
    return templates.TemplateResponse(request, "telegram.html", {
        "persona": _persona(request), "s": telegram_bot.status(), "code": code, "notice": notice,
        "csrf_token": str(getattr(request.state, "csrf_token", "") or "")}, status_code=status)


@router.post("/telegram/webhook")
async def telegram_webhook(request: Request, background: BackgroundTasks):
    if not telegram_bot.enabled() or not telegram_bot.verify_webhook(
            request.headers.get("x-telegram-bot-api-secret-token")):
        raise HTTPException(403, "forbidden")
    raw = await request.body()
    if len(raw) > MAX_UPDATE_BYTES:
        raise HTTPException(413, "too large")
    try:
        import json

        update = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(400, "bad json")
    if not isinstance(update, dict):
        raise HTTPException(400, "bad update")
    # Answer Telegram at once; slow work (LLM answers, document reads) runs after the response.
    background.add_task(telegram_bot.handle_webhook_update, update)
    return JSONResponse({"ok": True})


@router.get("/telegram", response_class=HTMLResponse)
def telegram_page(request: Request):
    if _wants_json(request):
        return JSONResponse(telegram_bot.status())
    return _page(request)


@router.post("/telegram/pair")
def telegram_pair(request: Request):
    if not telegram_bot.enabled():
        if _wants_json(request):
            raise HTTPException(400, "Telegram is not configured: export OIKOS_TELEGRAM_TOKEN")
        return _page(request, notice="Export OIKOS_TELEGRAM_TOKEN in the shell and restart Oikos first.", status=400)
    code = telegram_bot.new_pairing_code()
    if _wants_json(request):
        return JSONResponse(code)
    return _page(request, code=code)


@router.post("/telegram/unpair/{chat}")
def telegram_unpair(request: Request, chat: str):
    try:
        chat_id = int(chat)
    except ValueError:
        raise HTTPException(400, "bad chat id")
    found = telegram_bot.unpair(chat_id)
    if _wants_json(request):
        return JSONResponse({"unpaired": found, "chat_id": chat_id})
    return RedirectResponse("/telegram", status_code=303)
