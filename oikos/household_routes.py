"""Round-2 pages: household register (/assets), bank (/bank), reports (/reports), search, agenda, emergency sheet,
tax report, trash, CSV import/export and a JSON API. Included by features_routes.router (same auth + CSRF)."""

from __future__ import annotations

import csv
import io
import json
from datetime import date
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

from . import bank, docmeta, household, insights, obligations, planner, reports

router = APIRouter()

MAX_CSV_BYTES = 5 * 1024 * 1024


def _fr():
    from . import features_routes

    return features_routes


def page(request: Request, name: str, ctx: dict[str, Any]) -> Response:
    return _fr().page(request, name, ctx)


def ok(request: Request, url: str, msg: str, data: dict[str, Any] | None = None) -> Response:
    return _fr().done_or_json(request, url, msg, data)


def fail(request: Request, url: str, exc: Exception) -> Response:
    return _fr().fail(request, url, exc)


def amount(s: str | None) -> float | None:
    return _fr().parse_amount(s)


def js(data: Any) -> JSONResponse:
    return JSONResponse(json.loads(json.dumps(data, default=str)))


# ------------------------------------------------------------------ household register

@router.get("/assets", response_class=HTMLResponse)
def assets_page(request: Request):
    items = household.assets()
    ctx = {"items": items, "categories": household.ASSET_CATEGORIES, "value": household.inventory_value(),
           "maintenance": household.maintenance(), "board": household.board(), "goals": household.goals(),
           "income": household.income(), "flow": household.cash_flow(), "who": household.who_pays(),
           "settle": household.settle_up(date.today().year), "shares": household.shares(),
           "members": planner.members(), "spend_categories": docmeta.CATEGORIES, "periods": list(household.PERIODS),
           "suggest": {a["id"]: household.suggest_warranties(a["id"])[:3] for a in items if not a["warranty"]},
           "maint_costs": household.maintenance_costs(date.today().year)}
    if _fr().wants_json(request):
        return js({k: v for k, v in ctx.items() if k != "suggest"})
    return page(request, "f2_assets.html", ctx)


@router.post("/assets")
def asset_add(request: Request, name: str = Form(...), category: str = Form("other"), vendor: str = Form(""),
              purchased_on: str = Form(""), price: str = Form(""), currency: str = Form(""), serial: str = Form(""),
              location: str = Form(""), return_days: str = Form(""), notes: str = Form("")):
    try:
        aid = household.add_asset(name, category, vendor, purchased_on or None, amount(price), currency or None, serial,
                                  location, None, int(return_days) if return_days.strip().isdigit() else None,
                                  None, notes)
        linked = household.auto_link_warranty(aid)
    except (ValueError, KeyError) as exc:
        return fail(request, "/assets", exc)
    return ok(request, "/assets", f"Added {name}." + (" Linked its warranty." if linked else ""),
              {"id": aid, "warranty_doc_id": linked})


@router.post("/assets/{aid}/link")
def asset_link(request: Request, aid: int, doc_id: str = Form("")):
    try:
        household.update_asset(aid, warranty_doc_id=doc_id or None)
    except (ValueError, KeyError) as exc:
        return fail(request, "/assets", exc)
    return ok(request, "/assets", "Warranty linked." if doc_id else "Warranty unlinked.")


@router.post("/maintenance")
def maint_add(request: Request, task: str = Form(...), interval_months: str = Form(...), asset_id: str = Form(""),
              last_done: str = Form("")):
    try:
        mid = household.add_maintenance(task, int(interval_months), int(asset_id) if asset_id else None,
                                        last_done or None)
    except (ValueError, KeyError) as exc:
        return fail(request, "/assets#maintenance", exc)
    return ok(request, "/assets#maintenance", "Maintenance task added.", {"id": mid})


@router.post("/maintenance/{mid}/done")
def maint_done(request: Request, mid: int, done_on: str = Form(""), cost: str = Form(""), currency: str = Form(""),
               note: str = Form("")):
    try:
        household.log_maintenance(mid, done_on or None, amount(cost), currency or None, note)
    except (ValueError, KeyError) as exc:
        return fail(request, "/assets#maintenance", exc)
    return ok(request, "/assets#maintenance", "Logged. Next due date moved on.")


@router.post("/board")
def board_post(request: Request, text: str = Form(...), author: str = Form(""), pinned: str = Form("")):
    try:
        nid = household.post_note(text, author, bool(pinned))
    except ValueError as exc:
        return fail(request, "/assets#board", exc)
    return ok(request, "/assets#board", "Note posted.", {"id": nid})


@router.post("/board/{nid}/pin")
def board_pin(request: Request, nid: int, pinned: str = Form("1")):
    household.pin_note(nid, pinned == "1")
    return ok(request, "/assets#board", "Pinned." if pinned == "1" else "Unpinned.")


@router.post("/goals")
def goal_add(request: Request, name: str = Form(...), target: str = Form(...), currency: str = Form(""),
             target_date: str = Form("")):
    try:
        gid = household.add_goal(name, amount(target), currency or None, target_date or None)
    except ValueError as exc:
        return fail(request, "/assets#goals", exc)
    return ok(request, "/assets#goals", "Goal added.", {"id": gid})


@router.post("/goals/{gid}/add")
def goal_contribute(request: Request, gid: int, amount_: str = Form(..., alias="amount"), member: str = Form(""),
                    on_date: str = Form("")):
    try:
        household.contribute(gid, amount(amount_), on_date or None, member)
    except (ValueError, KeyError) as exc:
        return fail(request, "/assets#goals", exc)
    return ok(request, "/assets#goals", "Saved towards the goal.")


@router.post("/income")
def income_add(request: Request, name: str = Form(...), amount_: str = Form(..., alias="amount"),
               period: str = Form("monthly"), currency: str = Form(""), member: str = Form("")):
    try:
        iid = household.add_income(name, amount(amount_), period, currency or None, member)
    except ValueError as exc:
        return fail(request, "/assets#income", exc)
    return ok(request, "/assets#income", "Income added.", {"id": iid})


@router.post("/shares")
async def shares_set(request: Request):
    form = await request.form()
    target = str(form.get("target") or "*")
    split = {}
    for k, v in form.items():
        if k.startswith("pct:") and str(v).strip():
            try:
                split[k[4:]] = float(str(v).replace(",", "."))
            except ValueError:
                return fail(request, "/assets#sharing", ValueError(f"'{v}' is not a percentage"))
    try:
        household.set_share(target, split)
    except ValueError as exc:
        return fail(request, "/assets#sharing", exc)
    return ok(request, "/assets#sharing", "Split saved." if split else "Split removed.")


@router.get("/contacts", response_class=HTMLResponse)
def contacts_page(request: Request):
    return page(request, "f2_contacts.html", {"contacts": household.contacts()})


@router.post("/contacts")
def contact_set(request: Request, vendor: str = Form(...), phone: str = Form(""), email: str = Form(""),
                website: str = Form(""), portal: str = Form(""), customer_no: str = Form(""), notes: str = Form("")):
    try:
        household.set_contact(vendor, phone, email, website, portal, customer_no, notes)
    except ValueError as exc:
        return fail(request, "/contacts", exc)
    return ok(request, "/contacts", f"Saved contact details for {vendor}.")


@router.get("/vendor/{name}/timeline", response_class=HTMLResponse)
def vendor_timeline(request: Request, name: str):
    ev = reports.vendor_timeline(name)
    if _fr().wants_json(request):
        return js(ev)
    return page(request, "f2_timeline.html", {"vendor": name, "events": ev, "contact": household.contact(name)})


# ------------------------------------------------------------------ trash

@router.get("/trash", response_class=HTMLResponse)
def trash_page(request: Request):
    return page(request, "f2_trash.html", {"items": household.trash_items()})


@router.post("/trash/{table}/{rid}/{action}")
def trash_action(request: Request, table: str, rid: int, action: str, next: str = Form("")):
    fn = {"delete": household.trash, "restore": household.restore, "purge": household.purge}.get(action)
    if fn is None or table not in household.TRASHABLE:
        raise HTTPException(404)
    fn(table, rid)
    msg = {"delete": "Moved to the trash (restore it from Trash).", "restore": "Restored.",
           "purge": "Deleted for good."}[action]
    return ok(request, _fr().local_next(next, "/trash"), msg)


@router.post("/trash/empty")
def trash_empty(request: Request):
    return ok(request, "/trash", f"Deleted {household.empty_trash(0)} item(s) for good.")


# ------------------------------------------------------------------ bank

@router.get("/bank", response_class=HTMLResponse)
def bank_page(request: Request):
    ctx = {"summary": bank.summary(), "imports": bank.imports(), "transactions": bank.transactions(200),
           "recurring": bank.recurring_charges(), "versus": bank.actual_vs_expected()}
    if _fr().wants_json(request):
        return js(ctx)
    return page(request, "f2_bank.html", ctx)


@router.post("/bank/import")
async def bank_import(request: Request, file: UploadFile = File(...), currency: str = Form("")):
    raw = await file.read(MAX_CSV_BYTES + 1)
    if len(raw) > MAX_CSV_BYTES:
        return fail(request, "/bank", ValueError("statement is larger than 5 MB"))
    try:
        r = bank.import_csv(raw, file.filename or "", currency.strip().upper() or None)
    except ValueError as exc:
        return fail(request, "/bank", exc)
    finally:
        raw = b""  # the statement is parsed in memory only; nothing of it is kept but the masked rows
    return ok(request, "/bank", f"Imported {r['added']} new transaction(s) ({r['duplicates']} already known, "
              f"{r['skipped']} unreadable); matched {r['matched']} to your bills.", r)


@router.post("/bank/match")
def bank_match(request: Request):
    r = bank.match_payments()
    return ok(request, "/bank", f"Matched {r['matched']} more transaction(s).", r)


@router.post("/bank/imports/{iid}/delete")
def bank_import_delete(request: Request, iid: int):
    n = bank.delete_import(iid)
    return ok(request, "/bank", f"Removed that import ({n} transactions and the payments they created).")


# ------------------------------------------------------------------ reports

@router.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request):
    ctx = {"health": reports.health(), "onboarding": reports.onboarding(), "missing": reports.missing_bills(),
           "creep": reports.price_creep(), "renegotiate": reports.renegotiation(), "offers": reports.offers(),
           "offer_savings": reports.offer_savings(), "trials": reports.trials(), "quality": reports.data_quality(),
           "retention": reports.retention(), "history": reports.spend_history(), "nudges": reports.nudge_preview(),
           "categories": docmeta.CATEGORIES, "year": date.today().year}
    if _fr().wants_json(request):
        return js(ctx)
    peak = max((h["total"] for h in ctx["history"]), default=0) or 1
    return page(request, "f2_reports.html", {**ctx, "peak": peak})


@router.post("/trials")
def trial_add(request: Request, vendor: str = Form(...), ends_on: str = Form(...), item: str = Form(""),
              price_after: str = Form(""), currency: str = Form("")):
    try:
        tid = reports.add_trial(vendor, ends_on, item, amount(price_after), currency or None)
    except ValueError as exc:
        return fail(request, "/reports#trials", exc)
    return ok(request, "/reports#trials", "Trial added: it's in the planner now.", {"id": tid})


@router.post("/trials/{tid}/status")
def trial_status(request: Request, tid: int, status: str = Form(...)):
    try:
        reports.set_trial_status(tid, status)
    except ValueError as exc:
        return fail(request, "/reports#trials", exc)
    return ok(request, "/reports#trials", f"Trial marked {status}.")


@router.post("/offers")
def offer_add(request: Request, category: str = Form(...), vendor: str = Form(...), monthly: str = Form(...),
              currency: str = Form(""), plan: str = Form(""), url: str = Form(""), note: str = Form("")):
    try:
        oid = reports.add_offer(category, vendor, amount(monthly), currency or None, plan, url, note)
    except ValueError as exc:
        return fail(request, "/reports#offers", exc)
    return ok(request, "/reports#offers", "Offer saved.", {"id": oid})


@router.post("/reports/snapshot")
def snapshot_now(request: Request):
    r = reports.snapshot()
    return ok(request, "/reports#history", f"Recorded {r['month']}.", r)


@router.post("/reports/missing-bills/check")
def missing_check(request: Request):
    r = reports.check_missing_bills()
    return ok(request, "/reports#missing", f"{len(r)} new missing-bill alert(s).", {"raised": r})


# ------------------------------------------------------------------ search, agenda, emergency, tax

@router.get("/search", response_class=HTMLResponse)
def search_page(request: Request, q: str = ""):
    results = reports.search(q) if q.strip() else []
    if _fr().wants_json(request):
        return js(results)
    return page(request, "f2_search.html", {"q": q, "results": results})


@router.get("/agenda", response_class=HTMLResponse)
def agenda_page(request: Request, days: int = 7, member: str = ""):
    days = max(1, min(days, 92))
    a = reports.agenda(days, member or None)
    if _fr().wants_json(request):
        return js({**a, "days": [{"date": d["date"], "items": [_fr().deadline_json(i) for i in d["items"]]}
                                 for d in a["days"]], "overdue": [_fr().deadline_json(i) for i in a["overdue"]]})
    return page(request, "f2_agenda.html", {"a": a, "ndays": days, "members": planner.members()})


@router.get("/member/{name}.ics")
def member_ics(name: str):
    if name not in planner.members():
        raise HTTPException(404, "no such household member")
    rows = [d for d in planner.table(include_past=True) if getattr(d, "assignee", None) == name]
    return PlainTextResponse(obligations.to_ics(rows), media_type="text/calendar",
                             headers={"Content-Disposition": f'attachment; filename="oikos-{name}.ics"'})


@router.get("/emergency", response_class=HTMLResponse)
def emergency_page(request: Request):
    return page(request, "f2_emergency.html", {"e": reports.emergency_sheet()})


@router.get("/tax/{year}", response_class=HTMLResponse)
def tax_page(request: Request, year: int):
    if not 1990 <= year <= 2100:
        raise HTTPException(404)
    r = reports.tax_report(year)
    if _fr().wants_json(request):
        return js(r)
    return page(request, "f2_tax.html", {"r": r})


@router.get("/export/tax-{year}.csv")
def tax_csv(year: int):
    return PlainTextResponse(reports.tax_csv(year), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="oikos-tax-{year}.csv"'})


# ------------------------------------------------------------------ CSV import/export of the register

ASSET_COLS = ["name", "category", "vendor", "purchased_on", "price", "currency", "location", "return_by", "notes"]
CONTACT_COLS = ["vendor", "phone", "email", "website", "portal", "customer_last4", "notes"]


@router.get("/export/assets.csv")
def assets_csv():
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(ASSET_COLS + ["serial_last4", "warranty_document"])
    for a in household.assets():
        w.writerow([a[c] if a[c] is not None else "" for c in ASSET_COLS] +
                   [a["serial_last4"] or "", a["warranty"]["name"] if a["warranty"] else ""])
    return PlainTextResponse(buf.getvalue(), media_type="text/csv",
                             headers={"Content-Disposition": 'attachment; filename="oikos-inventory.csv"'})


@router.get("/export/contacts.csv")
def contacts_csv():
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CONTACT_COLS)
    for c in household.contacts():
        w.writerow([c.get(k) or "" for k in CONTACT_COLS])
    return PlainTextResponse(buf.getvalue(), media_type="text/csv",
                             headers={"Content-Disposition": 'attachment; filename="oikos-contacts.csv"'})


@router.post("/import/{kind}")
async def register_import(request: Request, kind: str, file: UploadFile = File(...)):
    if kind not in ("assets", "contacts"):
        raise HTTPException(404)
    raw = await file.read(MAX_CSV_BYTES + 1)
    url = "/assets" if kind == "assets" else "/contacts"
    if len(raw) > MAX_CSV_BYTES:
        return fail(request, url, ValueError("file is larger than 5 MB"))
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text), delimiter=";" if text.count(";") > text.count(",") else ",")
    added, errors = 0, []
    for i, row in enumerate(reader, start=2):
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        try:
            if kind == "assets":
                household.add_asset(row.get("name", ""), row.get("category") or "other", row.get("vendor", ""),
                                    row.get("purchased_on") or None, amount(row.get("price")), row.get("currency") or None,
                                    row.get("serial", ""), row.get("location", ""), None, None,
                                    row.get("return_by") or None, row.get("notes", ""))
            else:
                household.set_contact(row.get("vendor", ""), row.get("phone", ""), row.get("email", ""),
                                      row.get("website", ""), row.get("portal", ""),
                                      row.get("customer_no") or row.get("customer_last4", ""), row.get("notes", ""))
            added += 1
        except (ValueError, KeyError) as exc:
            errors.append(f"line {i}: {exc}")
    msg = f"Imported {added} row(s)." + (f" Skipped {len(errors)}: {errors[0]}" if errors else "")
    return ok(request, url, msg, {"added": added, "errors": errors})


# ------------------------------------------------------------------ JSON API

@router.get("/api/household/{what}")
def api_household(what: str, year: int | None = None):
    year = year or date.today().year
    fns = {"assets": household.assets, "maintenance": household.maintenance, "goals": household.goals,
           "income": household.income, "cashflow": household.cash_flow, "shares": household.shares,
           "who-pays": household.who_pays, "settle-up": lambda: household.settle_up(year),
           "inventory-value": household.inventory_value, "contacts": household.contacts, "board": household.board,
           "trash": household.trash_items, "transactions": bank.transactions, "bank-summary": bank.summary,
           "recurring-charges": bank.recurring_charges, "unknown-subscriptions": bank.unknown_subscriptions,
           "actual-vs-expected": bank.actual_vs_expected, "health": reports.health, "onboarding": reports.onboarding,
           "missing-bills": reports.missing_bills, "price-creep": reports.price_creep,
           "renegotiation": reports.renegotiation, "offers": reports.offers, "offer-savings": reports.offer_savings,
           "trials": reports.trials, "data-quality": reports.data_quality, "retention": reports.retention,
           "spend-history": reports.spend_history, "tax": lambda: reports.tax_report(year),
           "emergency": reports.emergency_sheet, "nudge-preview": reports.nudge_preview}
    fn = fns.get(what)
    if fn is None:
        raise HTTPException(404, f"unknown endpoint; try one of: {', '.join(sorted(fns))}")
    return js(fn())
