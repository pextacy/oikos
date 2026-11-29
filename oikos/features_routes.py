"""Household feature pages: planner, calendar, money, vendors, documents, watchers, history, settings, backup.

A plain APIRouter. web.py includes it behind the same auth + CSRF guards as the rest of the UI and
calls register_jobs(scheduler) when it starts the scheduler. Pages extend base.html and use
web.render / web.redirect lazily (web imports this module).
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

from . import (ask as ask_mod, backup, config, digest, docmeta, featdb, ingest, insights, obligations, planner, store,
               watch)
from . import locale as loc

router = APIRouter()

NAV_LINKS = [("/planner", "Planner"), ("/calendar", "Calendar"), ("/money", "Money"), ("/vendors", "Vendors"),
             ("/documents", "Documents"), ("/watchers", "Watchers"), ("/history", "History"),
             ("/assets", "Household"), ("/bank", "Bank"), ("/reports", "Reports"), ("/search", "Search"),
             ("/settings", "Settings")]

KINDS = [("notice_deadline", "Cancel by"), ("due", "Payment due"), ("renewal", "Renews"), ("end", "Term ends"),
         ("warranty_end", "Warranty ends"), ("reminder", "Reminder"), ("return_by", "Return by"),
         ("maintenance", "Maintenance"), ("trial_end", "Free trial ends")]
URGENCY = [("urgent", "Within 7 days"), ("soon", "Within 30 days"), ("later", "Later"), ("past", "Past")]


# ------------------------------------------------------------------ helpers

def _web():
    from . import web

    return web


def page(request: Request, name: str, ctx: dict[str, Any]) -> Response:
    ctx.setdefault("today", date.today())
    ctx.setdefault("home_currency", insights.base_currency())
    ctx.setdefault("nav", NAV_LINKS)
    ctx.setdefault("money_list", insights.money_list)
    return _web().render(request, name, ctx)


def back(request: Request, url: str, msg: str | None = None, level: str = "ok") -> Response:
    return _web().redirect(request, url, msg, level)


def wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "")


def done_or_json(request: Request, url: str, msg: str, data: dict[str, Any] | None = None) -> Response:
    if wants_json(request):
        return JSONResponse({"ok": True, **(data or {})})
    return back(request, url, msg)


def fail(request: Request, url: str, exc: Exception) -> Response:
    msg = str(exc).strip("'\"") or exc.__class__.__name__
    if wants_json(request):
        return JSONResponse({"ok": False, "error": msg}, status_code=400)
    return back(request, url, msg, "bad")


def parse_day(s: str | None, field: str = "date") -> date | None:
    if not s:
        return None
    try:
        return date.fromisoformat(s.strip())
    except ValueError:
        raise ValueError(f"{field}: use YYYY-MM-DD")


def parse_amount(s: str | None) -> float | None:
    if s is None or not str(s).strip():
        return None
    v = docmeta.clean_override_value("amount.value", s)
    return float(v) if v is not None else None


def parse_currency(s: str | None) -> str:
    if not s or not s.strip():
        return insights.base_currency()
    return docmeta.clean_override_value("amount.currency", s)


def local_next(n: str | None, default: str) -> str:
    n = (n or "").strip()
    return n if n.startswith("/") and not n.startswith("//") else default


def deadline_json(d: Any) -> dict[str, Any]:
    return {"key": d.key, "date": d.date.isoformat(), "days_left": d.days_left, "kind": d.kind,
            "kind_label": d.kind_label, "vendor": d.vendor, "amount": d.amount, "currency": d.currency,
            "label": d.label, "doc_id": d.doc_id, "doc_name": d.doc_name, "urgency": d.urgency,
            "status": d.status, "snooze_until": d.snooze_until.isoformat() if d.snooze_until else None,
            "assignee": d.assignee, "projected": bool(getattr(d, "projected", False)), "manual": d.manual}


# ------------------------------------------------------------------ planner (deadlines)

@router.get("/planner", response_class=HTMLResponse)
def planner_page(request: Request, kind: str = "", urgency: str = "", q: str = "", who: str = "", show: str = "open",
                 horizon: int | None = None):
    rows = planner.table(horizon_days=horizon, hide_done=(show == "open"), include_past=(show == "all"))
    if show == "done":
        rows = [d for d in rows if d.status]
    rows = planner.filter_rows(rows, kind=kind, urgency=urgency, q=q, assignee=who)
    if wants_json(request):
        return JSONResponse([deadline_json(d) for d in rows])
    money_due = {}
    for d in rows:
        if d.amount is not None and d.kind in ("due", "reminder", "renewal") and not d.status:
            v = insights.to_base(d.amount, d.currency)
            cur = insights.base_currency() if v is not None else d.currency
            money_due[cur] = round(money_due.get(cur, 0) + (v if v is not None else d.amount), 2)
    return page(request, "f_planner.html", {
        "rows": rows, "kinds": KINDS, "urgencies": URGENCY, "kind": kind, "urgency": urgency, "q": q, "who": who,
        "show": show, "horizon": horizon, "members": planner.members(), "reminders": planner.reminders(),
        "money_due": money_due, "snooze_default": (date.today() + timedelta(days=7)).isoformat()})


@router.post("/planner/state")
def planner_state(request: Request, key: str = Form(...), action: str = Form(...), until: str = Form(""),
                  note: str = Form(""), next: str = Form("/planner")):
    url = local_next(next, "/planner")
    try:
        if action == "done":
            planner.set_state(key, "done", note=note or None)
            msg = "Marked as done."
        elif action == "snooze":
            when = parse_day(until, "snooze until") or date.today() + timedelta(days=7)
            planner.set_state(key, "snoozed", snooze_until=when, note=note or None)
            msg = f"Snoozed until {when.isoformat()}."
        elif action == "reopen":
            planner.set_state(key, None)
            msg = "Back on the list."
        else:
            raise ValueError("unknown action")
    except ValueError as exc:
        return fail(request, url, exc)
    return done_or_json(request, url, msg, {"key": key})


@router.post("/planner/assign")
def planner_assign(request: Request, target: str = Form(...), member: str = Form(""), next: str = Form("/planner")):
    url = local_next(next, "/planner")
    try:
        planner.assign(target, member or None)
    except ValueError as exc:
        return fail(request, url, exc)
    return done_or_json(request, url, f"Assigned to {member}." if member else "Unassigned.")


@router.post("/planner/pay")
def planner_pay(request: Request, key: str = Form(""), vendor: str = Form(...), amount: str = Form(...),
                currency: str = Form(""), paid_on: str = Form(""), method: str = Form(""), note: str = Form(""),
                doc_id: str = Form(""), next: str = Form("/planner")):
    url = local_next(next, "/planner")
    try:
        pid = planner.record_payment(vendor, parse_amount(amount), parse_day(paid_on, "paid on") or date.today(),
                                     currency=parse_currency(currency), doc_id=doc_id or None,
                                     deadline_key=key or None, method=method, note=note)
    except ValueError as exc:
        return fail(request, url, exc)
    return done_or_json(request, url, "Payment recorded.", {"id": pid})


@router.post("/payments/{pid}/delete")
def payment_delete(request: Request, pid: int, next: str = Form("/money#payments")):
    planner.delete_payment(pid)
    return done_or_json(request, local_next(next, "/money#payments"), "Payment removed.")


@router.post("/reminders")
def reminder_add(request: Request, title: str = Form(...), date_: str = Form(..., alias="date"), vendor: str = Form(""),
                 amount: str = Form(""), currency: str = Form(""), repeat: str = Form("none")):
    try:
        rid = planner.add_reminder(title, parse_day(date_) or date.today(), vendor=vendor, amount=parse_amount(amount),
                                   currency=parse_currency(currency), repeat=repeat)
    except ValueError as exc:
        return fail(request, "/planner#reminders", exc)
    return done_or_json(request, "/planner#reminders", "Reminder added.", {"id": rid})


@router.post("/reminders/{rid}/delete")
def reminder_delete(request: Request, rid: int):
    planner.delete_reminder(rid)
    return done_or_json(request, "/planner#reminders", "Reminder deleted.")


@router.get("/export/deadlines.csv")
def export_deadlines_csv(include_done: bool = False):
    rows = planner.table(include_past=True, hide_done=not include_done)
    return PlainTextResponse(planner.to_csv(rows), media_type="text/csv",
                             headers={"Content-Disposition": 'attachment; filename="oikos-deadlines.csv"'})


@router.get("/export/documents.csv")
def export_documents_csv():
    return PlainTextResponse(planner.documents_csv(ingest.documents()), media_type="text/csv",
                             headers={"Content-Disposition": 'attachment; filename="oikos-documents.csv"'})


@router.get("/planner.ics")
def planner_ics():
    """Calendar feed of open deadlines including the household's own reminders (done/snoozed left out)."""
    rows = planner.table(include_past=True)
    return PlainTextResponse(obligations.to_ics(rows), media_type="text/calendar",
                             headers={"Content-Disposition": 'attachment; filename="oikos-planner.ics"'})


@router.get("/deadline.ics")
def single_ics(key: str):
    d = planner.find(key)
    if not d:
        raise HTTPException(404, "unknown deadline")
    return PlainTextResponse(obligations.to_ics([d]), media_type="text/calendar",
                             headers={"Content-Disposition": 'attachment; filename="oikos-deadline.ics"'})


# ------------------------------------------------------------------ calendar

@router.get("/calendar", response_class=HTMLResponse)
def calendar_page(request: Request, month: str = ""):
    today = date.today()
    try:
        first = date.fromisoformat(month + "-01") if month else today.replace(day=1)
    except ValueError:
        first = today.replace(day=1)
    last = planner.add_months(first, 1) - timedelta(days=1)
    rows = [d for d in planner.table(include_past=True, horizon_days=max(0, (last - today).days))
            if first - timedelta(days=7) <= d.date <= last + timedelta(days=7)]
    return page(request, "f_calendar.html", {
        "weeks": planner.month_grid(first.year, first.month, rows), "first": first,
        "prev": planner.add_months(first, -1).strftime("%Y-%m"), "next": planner.add_months(first, 1).strftime("%Y-%m"),
        "weekdays": planner.weekday_names(), "count": sum(1 for d in rows if d.date.month == first.month)})


# ------------------------------------------------------------------ money

@router.get("/money", response_class=HTMLResponse)
def money_page(request: Request, year: int | None = None):
    year = year or date.today().year
    data = {"categories": insights.by_category(), "total": insights.total_monthly(),
            "unconverted": insights.unconverted_monthly(), "budgets": insights.budget_status(),
            "forecast": insights.forecast(12), "savings": insights.savings_summary(), "audit": insights.subscription_audit(),
            "vault": insights.warranty_vault(), "payments": planner.payments(year=year),
            "payment_totals": planner.payment_totals(year), "year": year, "all_categories": docmeta.CATEGORIES,
            "recurring": [{k: v for k, v in r.items() if k != "x"} for r in insights.recurring()]}
    if wants_json(request):
        return JSONResponse(json.loads(json.dumps(data, default=str)))
    peak = max((m["total"] for m in data["forecast"]), default=0) or 1
    return page(request, "f_money.html", {**data, "peak": peak})


@router.post("/budgets")
def budget_set(request: Request, category: str = Form(...), limit: str = Form("")):
    try:
        insights.set_budget(category, parse_amount(limit))
        raised = insights.check_budgets()
    except ValueError as exc:
        return fail(request, "/money#budgets", exc)
    msg = "Budget saved." + (f" Over budget: {', '.join(raised)}." if raised else "")
    return done_or_json(request, "/money#budgets", msg, {"over": raised})


@router.post("/doc/{doc_id}/cancelled")
def doc_cancelled(request: Request, doc_id: str, when: str = Form("")):
    try:
        r = insights.record_cancellation(doc_id, parse_day(when, "cancelled on"))
    except (ValueError, KeyError) as exc:
        return fail(request, f"/doc/{doc_id}/manage", exc)
    from .fmt import money

    return done_or_json(request, "/money#savings", f"Logged: cancelling {r['vendor']} saves "
                        f"{money(r['monthly'], r['currency'])} a month.", r)


@router.post("/savings/{sid}/undo")
def saving_undo(request: Request, sid: int):
    try:
        insights.undo_cancellation(sid)
    except KeyError as exc:
        return fail(request, "/money#savings", exc)
    return done_or_json(request, "/money#savings", "Cancellation undone; the document is back.")


@router.get("/year/{year}", response_class=HTMLResponse)
def year_page(request: Request, year: int):
    if not 1990 <= year <= 2100:
        raise HTTPException(404)
    data = insights.year_in_review(year)
    if wants_json(request):
        return JSONResponse(json.loads(json.dumps(data, default=str)))
    return page(request, "f_year.html", {"y": data, "payments": planner.payment_totals(year)})


# ------------------------------------------------------------------ vendors

@router.get("/vendors", response_class=HTMLResponse)
def vendors_page(request: Request):
    return page(request, "f_vendors.html", {"vendors": insights.vendors()})


@router.get("/vendor/{name}", response_class=HTMLResponse)
def vendor_page(request: Request, name: str):
    v = insights.vendor_overview(name)
    if not v["documents"] and not v["charts"] and not v["alerts"]:
        raise HTTPException(404, "no such vendor")
    return page(request, "f_vendor.html", {"v": v, "payments": planner.payments(vendor=v["vendor"]),
                                           "watchers": [w for w in watch.entries(True)
                                                        if w["vendor"].lower() == v["vendor"].lower()]})


# ------------------------------------------------------------------ documents

@router.get("/documents", response_class=HTMLResponse)
def documents_page(request: Request, q: str = "", type: str = "", tag: str = "", category: str = "",
                   show: str = "active"):
    featdb.ensure()
    docs = ingest.documents()
    for d in docs:
        d.setdefault("tag_list", json.loads(d.get("tags") or "[]"))
    rows = docmeta.search(docs, q=q, doc_type=type, tag=tag, category=category, show=show)
    if wants_json(request):
        return JSONResponse([{"id": d["id"], "name": d["name"], "category": d.get("category"), "tags": d["tag_list"],
                              "archived": bool(d.get("archived")), "needs_review": bool(d.get("needs_review")),
                              "vendor": d["x"].vendor if d.get("x") else None} for d in rows])
    return page(request, "f_documents.html", {
        "rows": rows, "q": q, "type": type, "tag": tag, "category": category, "show": show,
        "tags": docmeta.all_tags(), "categories": docmeta.CATEGORIES,
        "types": ["bill", "contract", "warranty", "policy", "subscription", "other"],
        "counts": {"active": sum(1 for d in docs if not d.get("archived")),
                   "archived": sum(1 for d in docs if d.get("archived")),
                   "review": sum(1 for d in docs if d.get("needs_review")), "all": len(docs)}})


def _doc_or_404(doc_id: str) -> dict[str, Any]:
    featdb.ensure()
    d = next((x for x in ingest.documents() if x["id"] == doc_id), None)
    if not d:
        raise HTTPException(404, "no such document")
    d.setdefault("tag_list", json.loads(d.get("tags") or "[]"))
    return d


@router.get("/doc/{doc_id}/manage", response_class=HTMLResponse)
def doc_manage(request: Request, doc_id: str):
    d = _doc_or_404(doc_id)
    dup = docmeta.get_row(d["duplicate_of"]) if d.get("duplicate_of") else None
    x = d.get("x")
    fields = []
    if x:
        dump = x.model_dump(mode="json")
        for path in docmeta.EDITABLE:
            node: Any = dump
            for p in path.split("."):
                node = node.get(p) if isinstance(node, dict) else None
            fields.append({"path": path, "value": "" if node is None else node,
                           "kind": "date" if path.startswith("dates.") else "text"})
    asg = planner.assignments()
    return page(request, "f_doc_manage.html", {
        "d": d, "fields": fields, "changes": docmeta.effective_changes(doc_id), "dup": dup,
        "categories": docmeta.CATEGORIES, "members": planner.members(), "assignee": asg.get(f"doc:{doc_id}"),
        "monthly": insights.monthly_equivalent(x) if x else None,
        "deadlines": [r for r in planner.table(include_past=True, hide_done=False) if r.doc_id == doc_id],
        "payments": [p for p in planner.payments() if p["doc_id"] == doc_id]})


@router.post("/doc/{doc_id}/correct")
async def doc_correct(request: Request, doc_id: str):
    form = await request.form()
    url = f"/doc/{doc_id}/manage"
    values = {k[2:]: str(v) for k, v in form.items() if k.startswith("f:")}
    try:
        row = docmeta.get_row(doc_id)
    except KeyError:
        raise HTTPException(404)
    # Only send fields that actually changed, so an untouched form doesn't pin the extractor's values.
    x = json.loads(row.get("extraction") or "{}")
    changed = {}
    for path, val in values.items():
        node: Any = x
        for p in path.split("."):
            node = node.get(p) if isinstance(node, dict) else None
        cur = "" if node is None else str(node)
        if path == "auto_renew":
            cur = {"True": "yes", "False": "no"}.get(cur, cur)
        if val.strip() != cur:
            changed[path] = val
    if "category" in form:
        cat = str(form["category"])
        if cat != (row.get("category") or ""):
            changed["category"] = cat
    if form.get("reset"):
        changed = {k: "" for k in docmeta.overrides_of(row)}
    try:
        docmeta.set_overrides(doc_id, changed)
    except (ValueError, KeyError) as exc:
        return fail(request, url, exc)
    return done_or_json(request, url, f"Saved {len(changed)} correction(s)." if changed else "Nothing changed.",
                        {"changed": sorted(changed)})


@router.post("/doc/{doc_id}/meta")
def doc_meta(request: Request, doc_id: str, action: str = Form(...), tag: str = Form(""), notes: str = Form("")):
    url = f"/doc/{doc_id}/manage"
    try:
        docmeta.get_row(doc_id)
        if action == "add_tag":
            for t in tag.split(","):
                docmeta.add_tag(doc_id, t)
            msg = "Tag added."
        elif action == "remove_tag":
            docmeta.remove_tag(doc_id, tag)
            msg = "Tag removed."
        elif action == "notes":
            docmeta.set_notes(doc_id, notes)
            msg = "Notes saved."
        elif action in ("archive", "unarchive"):
            docmeta.set_archived(doc_id, action == "archive")
            msg = "Archived: its deadlines are hidden." if action == "archive" else "Restored."
        elif action in ("reviewed", "unreviewed"):
            docmeta.mark_reviewed(doc_id, action == "reviewed")
            msg = "Marked as checked." if action == "reviewed" else "Back to needs review."
        elif action == "reread":
            ingest.reread(doc_id)
            msg = "Read the document again (your corrections, tags and notes were kept)."
        else:
            raise ValueError("unknown action")
    except KeyError:
        raise HTTPException(404)
    except Exception as exc:  # a re-read can fail on the source side; show it rather than 500
        return fail(request, url, exc)
    return done_or_json(request, url, msg)


# ------------------------------------------------------------------ watchers & alerts

@router.get("/watchers", response_class=HTMLResponse)
def watchers_page(request: Request, kind: str = "", show: str = "open"):
    alerts = watch.all_alerts(kind=kind, include_dismissed=(show == "all"))
    return page(request, "f_watchers.html", {
        "entries": watch.entries(include_disabled=True), "alerts": alerts, "kind": kind, "show": show,
        "kinds": sorted({a["kind"] for a in watch.all_alerts()}), "last_watch": store.kv_get("last_watch"),
        "self_url": config.self_url()})


@router.post("/watchers")
def watcher_add(request: Request, vendor: str = Form(...), url: str = Form(...), plan: str = Form(...)):
    try:
        wid = watch.add_watcher(vendor, url, plan)
    except ValueError as exc:
        return fail(request, "/watchers", exc)
    return done_or_json(request, "/watchers", f"Now watching {vendor} {plan}.", {"id": wid})


@router.post("/watchers/{wid}/{action}")
def watcher_action(request: Request, wid: int, action: str):
    if action == "delete":
        watch.remove_watcher(wid)
        msg = "Watcher removed."
    elif action in ("enable", "disable"):
        watch.set_watcher_enabled(wid, action == "enable")
        msg = "Watcher " + ("on." if action == "enable" else "paused.")
    else:
        raise HTTPException(404)
    return done_or_json(request, "/watchers", msg)


@router.post("/watch/vendor")
def watch_one(request: Request, vendor: str = Form(...), next: str = Form("/watchers")):
    res = watch.run_all(vendor=vendor)
    n = sum(len(r.get("alerts") or []) for r in res)
    errs = [r["error"] for r in res if r.get("error")]
    msg = (f"Checked {len(res)} page(s) for {vendor}: {n} new alert(s)." if res else f"No watcher for {vendor}.")
    if errs:
        msg += " Error: " + errs[0][:120]
    if wants_json(request):
        return JSONResponse(json.loads(json.dumps(res, default=str)))
    return back(request, local_next(next, "/watchers"), msg, "bad" if errs else "ok")


@router.post("/alerts/{aid}/restore")
def alert_restore(request: Request, aid: int):
    watch.set_dismissed(aid, False)
    return done_or_json(request, "/watchers?show=all", "Alert restored.")


@router.post("/alerts/dismiss-all")
def alerts_dismiss_all(request: Request):
    n = watch.dismiss_all()
    return done_or_json(request, "/watchers", f"Dismissed {n} alert(s).", {"dismissed": n})


# ------------------------------------------------------------------ history: questions, digests, activity, changes

@router.get("/history", response_class=HTMLResponse)
def history_page(request: Request, kind: str = "", page_: int = 1, since: str = ""):
    per = 50
    page_ = max(1, page_)
    where, params = "", []
    if kind:
        where = "WHERE kind=?"
        params.append(kind)
    total = store.one(f"SELECT COUNT(*) n FROM events {where}", params)["n"]
    events = store.q(f"SELECT * FROM events {where} ORDER BY id DESC LIMIT ? OFFSET ?", params + [per, (page_ - 1) * per])
    kinds = [r["kind"] for r in store.q("SELECT DISTINCT kind FROM events ORDER BY kind")]
    since_d = since or (date.today() - timedelta(days=7)).isoformat()
    return page(request, "f_history.html", {
        "questions": ask_mod.history(30), "digests": digest.history(30), "events": events, "kind": kind,
        "kinds": kinds, "page_": page_, "pages": max(1, -(-total // per)), "total": total,
        "changes": changes_since(since_d), "since": since_d})


def changes_since(since: str) -> dict[str, Any]:
    """What changed since a date: documents read, corrections, alerts, payments, cancellations."""
    featdb.ensure()
    docs = [dict(r) for r in store.q("SELECT id, name, ingested_at FROM documents WHERE ingested_at >= ? "
                                     "ORDER BY ingested_at DESC", (since,))]
    alerts = [dict(r) for r in store.q("SELECT id, kind, vendor, message, created_at FROM alerts WHERE created_at >= ? "
                                       "ORDER BY id DESC", (since,))]
    pays = [p for p in planner.payments() if p["created_at"] >= since]
    saved = [dict(r) for r in store.q("SELECT * FROM savings WHERE cancelled_on >= ?", (since[:10],))]
    edits = [dict(r) for r in store.q("SELECT * FROM events WHERE created_at >= ? AND kind IN "
                                      "('correct','archive','review','deadline','reminder') ORDER BY id DESC", (since,))]
    return {"since": since, "documents": docs, "alerts": alerts, "payments": pays, "cancelled": saved, "edits": edits}


@router.get("/api/changes")
def api_changes(since: str = ""):
    return changes_since(since or (date.today() - timedelta(days=7)).isoformat())


@router.post("/questions/clear")
def questions_clear(request: Request):
    ask_mod.clear_history()
    return done_or_json(request, "/history#questions", "Question history cleared.")


@router.get("/digests/{did}", response_class=HTMLResponse)
def digest_view(request: Request, did: int):
    d = digest.get(did)
    if not d:
        raise HTTPException(404)
    return page(request, "f_digest.html", {"d": d})


@router.get("/api/questions")
def api_questions(limit: int = 20):
    return ask_mod.history(min(200, max(1, limit)))


# ------------------------------------------------------------------ settings, members, backup

SETTING_FIELDS = [
    ("household.name", "Your name (for letters)", "text", ""),
    ("household.address", "Your address (for letters)", "text", ""),
    ("locale.country", "Country (ISO code, e.g. US, DE, JP)", "text", ""),
    ("locale.home_currency", "Home currency (ISO code, e.g. USD, EUR, JPY)", "text", ""),
    ("locale.date_order", "Date order for ambiguous dates", "select:auto,DMY,MDY,YMD", ""),
    ("locale.week_start", "Week starts on", "select:,mon,sun,sat", ""),
    ("persona", "Default voice", "select:normal,uncle", ""),
    ("digest.day", "Digest day", "select:mon,tue,wed,thu,fri,sat,sun", ""),
    ("digest.hour", "Digest hour (0-23)", "number", ""),
    ("digest.channel", "Delivery channel", "select:web,telegram,email,webhook", ""),
    ("digest.horizon_days", "Digest looks ahead (days)", "number", ""),
    ("reminders.enabled", "Daily reminders", "select:true,false", ""),
    ("reminders.days", "Remind this many days before (comma list)", "text", ""),
    ("reminders.hour", "Reminder hour (0-23)", "number", ""),
    ("poll_minutes", "Check the inbox every (minutes)", "number", ""),
    ("review_confidence", "Ask for review below this confidence (0-1)", "text", ""),
    ("insights.anomaly_pct", "Flag a bill this % above average", "number", ""),
]


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    values = {}
    for key, *_ in SETTING_FIELDS:
        v = config.get(key, "")
        values[key] = ",".join(str(i) for i in v) if isinstance(v, list) else ("" if v is None else str(v).lower()
                                                                             if isinstance(v, bool) else str(v))
    p = loc.profile()
    return page(request, "f_settings.html", {
        "fields": SETTING_FIELDS, "values": values, "overlay": config.overlay(), "members": planner.members(),
        "effective": {"home_currency": insights.base_currency(), "country": p.country if p else None,
                      "date_order": loc.configured_date_order(), "week": planner.weekday_names()}})


@router.post("/settings")
async def settings_save(request: Request):
    form = await request.form()
    values = {k: str(form[k]).strip() for k, *_ in SETTING_FIELDS if k in form}
    try:
        config.save_settings(values)
    except (ValueError, KeyError) as exc:
        return fail(request, "/settings", exc)
    _reschedule()
    store.event("settings", "settings updated: " + ", ".join(sorted(k for k, v in values.items() if v)))
    return done_or_json(request, "/settings", "Settings saved.")


@router.post("/members")
def member_add(request: Request, name: str = Form(...)):
    try:
        n = planner.add_member(name)
    except ValueError as exc:
        return fail(request, "/settings#members", exc)
    return done_or_json(request, "/settings#members", f"Added {n}.")


@router.post("/members/delete")
def member_delete(request: Request, name: str = Form(...)):
    planner.remove_member(name)
    return done_or_json(request, "/settings#members", f"Removed {name}.")


@router.get("/backup.json")
def backup_download(chunks: bool = False):
    return Response(backup.dumps(include_chunks=chunks), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="oikos-backup-{date.today().isoformat()}.json"'})


@router.post("/backup/restore")
async def backup_restore(request: Request, file: UploadFile = File(...), confirm: str = Form("")):
    if confirm != "replace":
        return fail(request, "/settings#backup", ValueError('type "replace" to confirm the restore'))
    raw = await file.read()
    try:
        data = json.loads(raw.decode("utf-8"))
        counts = backup.restore(data)
    except (ValueError, UnicodeDecodeError) as exc:
        return fail(request, "/settings#backup", exc)
    return done_or_json(request, "/settings#backup",
                        "Restored: " + ", ".join(f"{n} {t}" for t, n in counts.items() if n), {"counts": counts})


# ------------------------------------------------------------------ scheduler

_sched = {"s": None}


def _safe(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except Exception as exc:  # a scheduled job must never take the scheduler down
        store.event("error", f"{getattr(fn, '__name__', 'job')} failed: {exc}")


def daily_job() -> None:
    from . import reports

    _safe(planner.send_nudges)
    _safe(insights.check_budgets)
    _safe(reports.check_missing_bills)
    _safe(reports.snapshot)          # once a month is enough, but re-running in the month just updates it


def weekly_job() -> None:
    from . import household

    _safe(household.empty_trash, 30)


def register_jobs(scheduler: Any) -> None:
    """Called by web.py when the scheduler starts: daily reminders and budget checks."""
    _sched["s"] = scheduler
    scheduler.add_job(daily_job, "cron", hour=int(config.get("reminders.hour", 8) or 8), minute=5,
                      id="oikos-daily-reminders", replace_existing=True)
    scheduler.add_job(weekly_job, "cron", day_of_week="mon", hour=3, id="oikos-weekly-cleanup", replace_existing=True)
    # Per-watcher schedules (every_hours): a frequent tick that only checks the pages that are due.
    scheduler.add_job(lambda: _safe(watch.run_all, due_only=True), "interval", minutes=15,
                      id="oikos-watch-due", replace_existing=True)


def _reschedule() -> None:
    """After a settings change: move the reminder job and the weekly digest to their new times."""
    s = _sched.get("s")
    if s is None:
        return
    try:
        s.reschedule_job("oikos-daily-reminders", trigger="cron", hour=int(config.get("reminders.hour", 8) or 8),
                         minute=5)
    except Exception:
        pass
    try:
        s.reschedule_job("digest", trigger="cron", day_of_week=config.get("digest.day", "sun"),
                         hour=int(config.get("digest.hour", 9)))
    except Exception:
        pass
    try:
        s.reschedule_job("poll", trigger="interval", minutes=int(config.get("poll_minutes", 30)))
    except Exception:
        pass


@router.post("/reminders/send-now")
def reminders_send_now(request: Request):
    r = planner.send_nudges()
    msg = f"Sent {r['sent']} reminder(s) via {r.get('channel')}." if r["sent"] else "Nothing to remind about today."
    return done_or_json(request, "/planner", msg, r)


# Round 2: household register, bank, reports (separate module, same guards).
from .household_routes import router as _household_router  # noqa: E402

router.include_router(_household_router)
