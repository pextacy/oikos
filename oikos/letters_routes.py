"""Web routes for letters. A plain APIRouter: web.py includes it, adding its own auth/CSRF deps:

    from .letters_routes import router as letters_router
    app.include_router(letters_router, dependencies=[...])   # same deps as the rest of the UI

Forms accept an optional `csrf` field (ignored here; validated by whatever dependency web.py adds).
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import __version__, config, letters
from .fmt import day, days_left, money

HERE = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(HERE / "templates"))
templates.env.globals.update(money=money, day=day, days_left=days_left, version=__version__)

router = APIRouter()


def _persona(request: Request, explicit: str | None = None) -> str:
    p = explicit or request.query_params.get("persona") or request.cookies.get("persona") or config.get("persona", "normal")
    return "uncle" if p == "uncle" else "normal"


def _csrf(request: Request) -> str:
    """Pass through a CSRF token if web.py's security layer put one on request.state (optional)."""
    return str(getattr(request.state, "csrf_token", "") or request.cookies.get("csrf", "") or "")


def _draft_or_http(doc_id: str, kind: str, persona: str, sender: dict | None = None) -> dict[str, Any]:
    try:
        return letters.draft(doc_id, kind=kind, persona=persona, sender=sender)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "")


# ------------------------------------------------------------------ HTML

@router.get("/letters", response_class=HTMLResponse)
def letters_page(request: Request):
    persona = _persona(request)
    return templates.TemplateResponse(request, "letters_list.html", {
        "persona": persona, "letters": letters.list_letters(),
        "suggestions": letters.suggestions(date.today(), within_days=45), "csrf": _csrf(request)})


@router.get("/letters/new", response_class=HTMLResponse)
def new_letter(request: Request, doc_id: str, kind: str = "cancel", name: str = "", address: str = "", email: str = ""):
    persona = _persona(request)
    d = _draft_or_http(doc_id, kind, persona, {"name": name, "address": address, "email": email})
    return templates.TemplateResponse(request, "letters_edit.html", {
        "persona": persona, "l": d, "letter_id": None, "status": "draft", "csrf": _csrf(request)})


@router.get("/letters/{letter_id}", response_class=HTMLResponse)
def show_letter(request: Request, letter_id: int):
    d = letters.get(letter_id)
    if not d:
        raise HTTPException(404)
    persona = _persona(request)
    d.setdefault("warnings", [])
    if not d.get("ps") and persona == "uncle":
        d["ps"] = letters._uncle_ps({"kind": d["kind"], "doc_id": d["doc_id"]})
    return templates.TemplateResponse(request, "letters_edit.html", {
        "persona": persona, "l": d, "letter_id": letter_id, "status": d["status"], "csrf": _csrf(request)})


@router.post("/letters")
def save_letter(request: Request, doc_id: str = Form(...), kind: str = Form("cancel"), subject: str = Form(...),
                body: str = Form(...), to_email: str = Form(""), persona: str = Form("normal"),
                letter_id: str = Form(""), writer: str = Form("edited"), csrf: str = Form("")):
    vendor = doc_name = None
    ps = ""
    try:
        f = letters.facts_for(doc_id, kind)
        vendor, doc_name = f["vendor"], f["doc_name"]
        if persona == "uncle":
            ps = letters._uncle_ps(f)
    except (LookupError, ValueError):
        pass
    lid = int(letter_id) if letter_id.strip().isdigit() else None
    try:
        new_id = letters.save({"doc_id": doc_id, "doc_name": doc_name, "kind": kind, "vendor": vendor,
                               "to_email": to_email, "subject": subject, "body": body, "ps": ps,
                               "persona": persona, "writer": writer}, letter_id=lid)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if _wants_json(request):
        return letters.get(new_id)
    return RedirectResponse(f"/letters/{new_id}", status_code=303)


@router.post("/letters/{letter_id}/sent")
def sent_letter(request: Request, letter_id: int, sent_on: str = Form(""), csrf: str = Form("")):
    try:
        d = letters.mark_sent(letter_id, sent_on.strip() or None)
    except KeyError:
        raise HTTPException(404)
    if _wants_json(request):
        return d
    return RedirectResponse(f"/letters/{letter_id}", status_code=303)


@router.get("/letters/{letter_id}/download")
def download_letter(letter_id: int):
    d = letters.get(letter_id)
    if not d:
        raise HTTPException(404)
    slug = "".join(c if c.isalnum() else "-" for c in (d["vendor"] or "letter").lower()).strip("-")
    return PlainTextResponse(letters.text_file(d), headers={
        "Content-Disposition": f'attachment; filename="oikos-{d["kind"]}-{slug}-{letter_id}.txt"'})


# ------------------------------------------------------------------ JSON

@router.get("/api/letters")
def api_list(status: str | None = None, doc_id: str | None = None):
    return letters.list_letters(status=status, doc_id=doc_id)


@router.get("/api/letters/suggestions")
def api_suggestions(within: int = 30):
    return letters.suggestions(date.today(), within_days=within)


@router.get("/api/letters/draft")
def api_draft(doc_id: str, kind: str = "cancel", persona: str = "normal", name: str = "", address: str = "", email: str = ""):
    return _draft_or_http(doc_id, kind, persona, {"name": name, "address": address, "email": email})


@router.post("/api/letters")
def api_save(payload: dict = Body(...)):
    """Body: either a full letter {doc_id, kind, subject, body, ...} or {doc_id, kind, persona, sender} to draft+save."""
    lid = payload.get("id")
    if not payload.get("body"):
        d = _draft_or_http(str(payload.get("doc_id") or ""), payload.get("kind", "cancel"),
                           payload.get("persona", "normal"), payload.get("sender"))
        payload = {**d, **{k: v for k, v in payload.items() if k in ("to_email",) and v}}
    try:
        new_id = letters.save(payload, letter_id=int(lid) if lid else None)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return letters.get(new_id)


@router.get("/api/letters/{letter_id}")
def api_get(letter_id: int):
    d = letters.get(letter_id)
    if not d:
        raise HTTPException(404)
    return d


@router.post("/api/letters/{letter_id}/sent")
def api_sent(letter_id: int, payload: dict | None = Body(None)):
    try:
        return letters.mark_sent(letter_id, (payload or {}).get("sent_on"))
    except KeyError:
        raise HTTPException(404)
