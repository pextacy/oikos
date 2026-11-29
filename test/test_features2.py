"""Round 2: household register, bank import, reports, views, CLI and API (40 features)."""

import json
import os
from datetime import date, timedelta

import pytest

from oikos import (bank, config, docmeta, featdb, household, ingest, insights, planner, reports, store, watch)

TODAY = date(2026, 11, 28)


def _ingest():
    ingest.poll()
    return {d["name"][:2]: d["id"] for d in ingest.documents()}


def _text_doc(name, text):
    d = config.data_dir() / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(text)
    ingest.poll()
    return next(x["id"] for x in ingest.documents() if x["name"] == name)


US_CSV = (b"Date,Description,Amount\n"
          b"12/08/2026,NIMBUS FIBER AUTOPAY 4401228799315520,-64.99\n"
          b"10/02/2026,GYMBOX MEMBERSHIP,-29.00\n11/02/2026,GYMBOX MEMBERSHIP,-29.00\n12/02/2026,GYMBOX MEMBERSHIP,-29.00\n"
          b"11/30/2026,SALARY ACME,3000.00\n")
DE_CSV = ("Konto;DE89370400440532013000\n\nBuchungstag;Verwendungszweck;Betrag;Währung\n"
          "03.12.2026;LASTSCHRIFT Streamly DE89370400440532013000;-22,99;USD\n"
          "15.11.2026;Gehalt;2.500,00;EUR\n").encode("utf-8")


# ---------------------------------------------------------------- 1-5 inventory & maintenance

def test_01_assets_crud_and_validation():
    aid = household.add_asset("Bike", "other", price=450, currency="eur", serial="SN-99812345", location="garage")
    a = household.assets()[0]
    assert a["id"] == aid and a["currency"] == "EUR" and a["serial_last4"] == "2345"
    with pytest.raises(ValueError):
        household.add_asset("", "other")
    with pytest.raises(ValueError):
        household.add_asset("X", "spaceship")
    household.update_asset(aid, location="hall")
    assert household.assets()[0]["location"] == "hall"


def test_02_warranty_auto_link_and_suggestions():
    ids = _ingest()
    aid = household.add_asset("Lumora Book 14 laptop", "electronics", vendor="Lumora Computers")
    assert household.suggest_warranties(aid)[0]["doc_id"] == ids["12"]
    assert household.auto_link_warranty(aid) == ids["12"]
    assert household.assets(today=TODAY)[0]["warranty"]["end"] == date(2027, 3, 2)


def test_03_return_window_becomes_a_deadline():
    aid = household.add_asset("Headphones", "electronics", vendor="ShopCo", purchased_on=TODAY, return_days=14)
    rows = [r for r in planner.table(today=TODAY) if r.kind == "return_by"]
    assert rows and rows[0].date == TODAY + timedelta(days=14) and rows[0].key == f"asset-{aid}|return_by|2026-12-12"
    planner.set_state(rows[0].key, "done")
    assert not [r for r in planner.table(today=TODAY) if r.kind == "return_by"]


def test_04_maintenance_schedule_feeds_planner():
    mid = household.add_maintenance("Boiler service", 12, last_done="2026-01-10")
    m = household.maintenance(TODAY)[0]
    assert m["next_due"] == date(2027, 1, 10)
    assert any(r.kind == "maintenance" and r.date == date(2027, 1, 10) for r in planner.table(today=TODAY))
    with pytest.raises(ValueError):
        household.add_maintenance("x", 0)
    assert mid


def test_05_maintenance_log_moves_next_due_and_counts_cost():
    mid = household.add_maintenance("Car service", 12, last_done="2025-12-01")
    household.log_maintenance(mid, "2026-11-20", cost=180, currency="USD")
    m = household.maintenance(TODAY)[0]
    assert m["last_done"] == "2026-11-20" and m["next_due"] == date(2027, 11, 20) and len(m["log"]) == 1
    assert household.maintenance_costs(2026)["total"] == 180


# ---------------------------------------------------------------- 6-11 money between people

def test_06_income_periods():
    household.add_income("Salary", 3000, "monthly")
    household.add_income("Bonus", 1200, "yearly")
    household.add_income("Tutoring", 100, "weekly")
    m = {i["name"]: i["monthly"] for i in household.income()}
    assert m == {"Salary": 3000, "Bonus": 100, "Tutoring": round(100 * 52 / 12, 2)}
    with pytest.raises(ValueError):
        household.add_income("x", 10, "hourly")


def test_07_cash_flow():
    _ingest()
    household.add_income("Salary", 4000)
    household.add_goal("Holiday", 1200, target_date=date.today() + timedelta(days=370))
    f = household.cash_flow()
    assert f["income"] == 4000 and f["costs"] == insights.total_monthly()
    assert f["goals"] > 0 and f["left"] == round(4000 - f["costs"] - f["goals"], 2)


def test_08_cost_sharing():
    _ingest()
    planner.add_member("Sam")
    planner.add_member("Alex")
    household.set_share("*", {"Sam": 50, "Alex": 50})
    household.set_share("category:housing", {"Sam": 70, "Alex": 30})
    w = household.who_pays()["per_member"]
    total = insights.total_monthly()
    assert abs(w["Sam"] + w["Alex"] - total) < 0.05 and w["Sam"] > w["Alex"]
    with pytest.raises(ValueError):
        household.set_share("*", {"Sam": 60, "Alex": 30})
    with pytest.raises(ValueError):
        household.set_share("*", {"Nobody": 100})


def test_09_settle_up():
    planner.add_member("Sam")
    planner.add_member("Alex")
    household.set_share("*", {"Sam": 50, "Alex": 50})
    planner.record_payment("Landlord", 1000, TODAY, method="member:Sam")
    planner.record_payment("Power co", 100, TODAY, method="member:Alex")
    s = household.settle_up(2026)
    assert s["balance"] == {"Alex": -450.0, "Sam": 450.0}
    assert s["transfers"] == [{"from": "Alex", "to": "Sam", "amount": 450.0}]


def test_10_goals_and_11_monthly_needed():
    gid = household.add_goal("Boiler", 2400, currency="EUR", target_date="2027-11-28")
    household.contribute(gid, 600, "2026-11-01", member="Sam")
    g = household.goals(TODAY)[0]
    assert g["saved"] == 600 and g["left"] == 1800 and g["pct"] == 0.25
    assert g["months_left"] == 12 and g["monthly_needed"] == 150
    with pytest.raises(ValueError):
        household.add_goal("x", 0)


# ---------------------------------------------------------------- 12-17 bank

def test_12_bank_csv_formats():
    us = bank.parse_csv(US_CSV, "USD")
    assert us["date_order"] == "MDY" or us["rows"][0]["posted_on"] == date(2026, 12, 8)
    assert us["rows"][0]["amount"] == -64.99 and us["rows"][-1]["amount"] == 3000
    de = bank.parse_csv(DE_CSV)
    assert de["delimiter"] == ";" and de["date_order"] == "DMY"
    assert de["rows"][0]["posted_on"] == date(2026, 12, 3) and de["rows"][1]["amount"] == 2500.0
    dc = bank.parse_csv(b"Date;Libelle;Debit;Credit\n05/12/2026;PRELEVEMENT EDF;45,10;\n06/12/2026;VIREMENT;;100,00\n")
    assert [r["amount"] for r in dc["rows"]] == [-45.10, 100.0]
    for s, v in [("-1.234,56", -1234.56), ("1,234.56-", -1234.56), ("(12.34)", -12.34), ("€ -9,99", -9.99)]:
        assert bank.parse_amount(s) == v
    with pytest.raises(ValueError):
        bank.parse_csv(b"foo,bar\n1,2\n")


def test_13_bank_numbers_masked_and_file_not_kept():
    before = set(p for p in config.data_dir().rglob("*") if p.is_file())
    bank.import_csv(DE_CSV, "auszug.csv", match=False)
    after = set(p for p in config.data_dir().rglob("*") if p.is_file())
    assert not any(p.suffix == ".csv" for p in after - before)
    for t in bank.transactions():
        assert "DE89370400440532013000" not in t["description"] and "532013000" not in t["description"]
    assert "3000" in bank.transactions()[0]["description"]  # last 4 kept


def test_14_matching_logs_payment_and_marks_bill_done():
    ids = _ingest()
    r = bank.import_csv(US_CSV, "us.csv", "USD")
    assert r["matched"] == 1
    p = planner.payments()[0]
    assert p["vendor"] == "Nimbus Fiber" and p["amount"] == 64.99 and p["method"] == "bank"
    assert f"{ids['01']}|due|2026-12-08" not in {d.key for d in planner.table(today=TODAY)}


def test_15_recurring_charges_without_documents():
    _ingest()
    bank.import_csv(US_CSV, "us.csv", "USD")
    unk = bank.unknown_subscriptions()
    assert [u["example"] for u in unk] == ["GYMBOX MEMBERSHIP"] and unk[0]["rhythm"] == "monthly"
    assert unk[0]["next_expected"] == "2027-01-01"


def test_16_documents_vs_bank():
    _ingest()
    bank.import_csv(US_CSV, "us.csv", "USD")
    v = {x["vendor"]: x for x in bank.actual_vs_expected(3, today=date(2026, 12, 20))}
    assert v["Nimbus Fiber"]["actual"] == 64.99 and v["Nimbus Fiber"]["transactions"] == 1
    assert v["Streamly"]["flag"] == "not seen in the bank"


def test_17_import_is_idempotent_and_undoable():
    _ingest()
    r1 = bank.import_csv(US_CSV, "us.csv", "USD")
    r2 = bank.import_csv(US_CSV, "us.csv", "USD")
    assert r1["added"] == 5 and r2["added"] == 0 and r2["duplicates"] == 5
    bank.delete_import(r1["id"])
    assert bank.transactions() == [] and planner.payments() == []


# ---------------------------------------------------------------- 18-25 reports

def test_18_missing_bills():
    _ingest()
    m = reports.missing_bills(today=date(2027, 2, 1))
    assert {x["vendor"] for x in m} == {"Nimbus Fiber", "Brightline Energy"}
    assert reports.missing_bills(today=TODAY) == []
    assert set(reports.check_missing_bills(today=date(2027, 2, 1))) == {"Nimbus Fiber", "Brightline Energy"}
    assert reports.check_missing_bills(today=date(2027, 2, 1)) == []


def test_19_price_creep_from_documents():
    _text_doc("p1.txt", "Clearwater\nVendor: Clearwater\nWater bill\nInvoice date: 2025-01-10\nAmount due: $40.00\nDue date: 2025-01-30\n")
    _text_doc("p2.txt", "Clearwater\nVendor: Clearwater\nWater bill\nInvoice date: 2026-01-10\nAmount due: $44.00\nDue date: 2026-01-30\n")
    c = reports.price_creep()[0]
    assert c["vendor"] == "Clearwater" and c["change_pct"] == 10.0 and c["points"] == 2


def test_20_free_trials_in_planner():
    tid = reports.add_trial("Cloudy TV", TODAY + timedelta(days=5), price_after=9.99, currency="EUR")
    row = next(r for r in planner.table(today=TODAY) if r.kind == "trial_end")
    assert "€9.99" in row.label and row.key == f"trial-{tid}|trial_end|{(TODAY + timedelta(days=5)).isoformat()}"
    reports.set_trial_status(tid, "cancelled")
    assert not any(r.kind == "trial_end" for r in planner.table(today=TODAY))


def test_21_renegotiation_and_22_offers(monkeypatch):
    ids = _ingest()
    reports.add_offer("internet & phone", "CheapNet", 30, plan="Fibre 500")
    s = {x["category"]: x for x in reports.offer_savings()}
    assert s["internet & phone"]["current_vendor"] == "Nimbus Fiber"
    assert s["internet & phone"]["saving_monthly"] == round(64.99 - 30, 2)
    cands = {c["vendor"]: c for c in reports.renegotiation(today=TODAY)}
    assert "Vantel Mobile" in cands and any("CheapNet" in r for r in cands["Vantel Mobile"]["reasons"])
    with pytest.raises(ValueError):
        reports.add_offer("snacks", "X", 1)


def test_23_health_score_and_24_data_quality():
    _ingest()
    h = reports.health(TODAY)
    assert 0 <= h["score"] <= 100 and len(h["checks"]) == 5
    q = reports.data_quality()
    assert q["documents"] == 12 and 0 <= q["score"] <= 1
    insights.set_budget("streaming", 1)
    assert reports.health(TODAY)["checks"][2]["value"] == 0


def test_25_retention_skips_tax_tagged():
    ids = _ingest()
    old = reports.retention(today=date(2031, 1, 1))
    assert ids["01"] in {r["doc_id"] for r in old}
    docmeta.add_tag(ids["01"], "tax")
    assert ids["01"] not in {r["doc_id"] for r in reports.retention(today=date(2031, 1, 1))}


# ---------------------------------------------------------------- 26-34 views

def test_26_global_search():
    ids = _ingest()
    household.add_asset("Garden boiler", "home")
    planner.add_reminder("Renew passport", TODAY)
    household.post_note("Spare key with the neighbours")
    types = {r["type"] for r in reports.search("dishwasher")}
    assert "document" in types
    assert reports.search("boiler")[0]["type"] == "item"
    assert reports.search("passport")[0]["type"] == "reminder"
    assert reports.search("neighbours")[0]["type"] == "note"
    assert reports.search("   ") == []


def test_27_tax_report():
    ids = _ingest()
    docmeta.add_tag(ids["09"], "tax")
    r = reports.tax_report(2026)
    assert r["total"] == 118.42 and r["rows"][0]["vendor"] == "Brightline Energy"
    assert "Brightline Energy" in reports.tax_csv(2026)


def test_28_spend_snapshots():
    _ingest()
    reports.snapshot("2026-10")
    insights.record_cancellation(ids_of()["07"], TODAY)
    reports.snapshot("2026-11")
    h = reports.spend_history()
    assert [x["month"] for x in h] == ["2026-10", "2026-11"] and h[1]["change"] == -8.99


def ids_of():
    return {d["name"][:2]: d["id"] for d in ingest.documents()}


def test_29_onboarding():
    steps = {s["label"]: s["done"] for s in reports.onboarding()}
    assert not any(v for k, v in steps.items() if not k.startswith("Watch"))  # the demo config ships watchers
    _ingest()
    planner.add_member("Sam")
    steps = {s["label"]: s["done"] for s in reports.onboarding()}
    assert steps["Add your first documents"] and steps["Add the people in your household"]


def test_30_agenda_and_31_member_agenda():
    ids = _ingest()
    planner.add_member("Sam")
    planner.assign(f"doc:{ids['01']}", "Sam")
    a = reports.agenda(14, today=TODAY)
    assert a["days"] and all(i.days_left >= 0 for d in a["days"] for i in d["items"])
    mine = reports.agenda(14, "Sam", today=TODAY)
    assert [i.vendor for d in mine["days"] for i in d["items"]] == ["Nimbus Fiber"]
    assert mine["money"] == {"USD": 64.99}


def test_32_emergency_sheet():
    _ingest()
    household.set_contact("Harbor Mutual Insurance", phone="+1 555 0100")
    household.post_note("Water stopcock under the sink", pinned=True)
    e = reports.emergency_sheet()
    pol = e["policies"][0]
    assert pol["vendor"] == "Harbor Mutual Insurance" and pol["contact"]["phone"] == "+1 555 0100"
    assert e["notes"][0]["text"].startswith("Water")


def test_33_contacts():
    _ingest()
    household.set_contact("Streamly", email="help@streamly.example", customer_no="ACC-55512345",
                          website="https://streamly.example")
    c = household.contact("streamly")
    assert c["customer_last4"] == "2345" and c["email"] == "help@streamly.example"
    assert any(x["vendor"] == "Streamly" and x.get("email") for x in household.contacts())
    with pytest.raises(ValueError):
        household.set_contact("X", email="not-an-email")
    with pytest.raises(ValueError):
        household.set_contact("X", website="javascript:alert(1)")


def test_34_vendor_timeline():
    _ingest()
    planner.record_payment("Nimbus Fiber", 64.99, TODAY)
    ev = reports.vendor_timeline("Nimbus Fiber")
    assert {e["type"] for e in ev} >= {"document", "payment"}
    assert ev == sorted(ev, key=lambda e: e["when"], reverse=True)


# ---------------------------------------------------------------- 35-40

def test_35_notes_board():
    a = household.post_note("first")
    b = household.post_note("second")
    household.pin_note(a)
    assert [n["text"] for n in household.board()] == ["first", "second"]
    with pytest.raises(ValueError):
        household.post_note("  ")
    assert b


def test_36_trash_restore_purge():
    aid = household.add_asset("Old TV", "electronics")
    household.trash("assets", aid)
    assert household.assets() == [] and household.trash_items()[0]["label"] == "Old TV"
    household.restore("assets", aid)
    assert household.assets()[0]["name"] == "Old TV"
    household.trash("assets", aid)
    household.purge("assets", aid)
    assert household.assets(include_deleted=True) == []
    with pytest.raises(KeyError):
        household.trash("documents", 1)


def test_37_nudge_preview():
    _ingest()
    p = reports.nudge_preview(7, today=date(2026, 12, 1))
    assert any("Nimbus Fiber" in n["label"] and n["days_before"] == 7 for n in p)


def test_38_inventory_value_never_mixes_currencies(monkeypatch):
    household.add_asset("Sofa", "furniture", price=800, currency="USD")
    household.add_asset("Kettle", "appliance", price=5000, currency="JPY")
    monkeypatch.setattr(insights, "_fx_module", lambda: None)
    v = household.inventory_value()
    assert v["total"] == 800 and v["unconverted"] == {"JPY": 5000}


def test_39_register_csv_roundtrip_and_40_api_cli(capsys):
    from fastapi.testclient import TestClient
    os.environ["OIKOS_NO_SCHEDULER"] = "1"
    try:
        from oikos.web import app
        with TestClient(app) as c:
            c.post("/poll?wait=true", headers={"accept": "application/json"})
            j = {"accept": "application/json"}
            r = c.post("/import/assets", files={"file": ("inv.csv", b"name,category,price,currency\nFridge,appliance,700,EUR\n"
                                                                     b",appliance,1,EUR\n", "text/csv")}, headers=j).json()
            assert r["added"] == 1 and len(r["errors"]) == 1
            assert "Fridge" in c.get("/export/assets.csv").text
            r = c.post("/import/contacts", files={"file": ("c.csv", b"vendor;phone\nStreamly;+1 555 0199\n", "text/csv")},
                       headers=j).json()
            assert r["added"] == 1 and "+1 555 0199" in c.get("/export/contacts.csv").text
            assert c.post("/bank/import", files={"file": ("s.csv", US_CSV, "text/csv")}, headers=j).json()["matched"] == 1
            for u in ["/assets", "/bank", "/reports", "/search?q=fridge", "/agenda?days=30", "/emergency", "/tax/2026",
                      "/export/tax-2026.csv", "/contacts", "/vendor/Streamly/timeline", "/trash", "/planner"]:
                assert c.get(u).status_code == 200, u
            for what in ["assets", "cashflow", "health", "unknown-subscriptions", "missing-bills", "price-creep",
                         "offer-savings", "spend-history", "emergency", "nudge-preview", "settle-up"]:
                assert c.get(f"/api/household/{what}").status_code == 200, what
            assert c.get("/api/household/nope").status_code == 404
            assert c.post("/members", data={"name": "Sam"}, headers=j).json()["ok"]
            assert c.get("/member/Sam.ics").status_code == 200 and c.get("/member/Nobody.ics").status_code == 404
            # Browser posts need the CSRF token here too.
            assert c.post("/board", data={"text": "x"}, headers={"origin": "http://testserver"}).status_code in (400, 403)
    finally:
        os.environ.pop("OIKOS_NO_SCHEDULER", None)
        store.reset_connection()
    from oikos import features_cli
    assert features_cli.main(["health"]) == 0
    assert "Household health" in capsys.readouterr().out
    assert features_cli.main(["search", "fridge"]) == 0
    assert "[item] Fridge" in capsys.readouterr().out
