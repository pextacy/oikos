"""The 40 household features (docmeta, planner, insights, watchers, history, settings, backup)."""

import json
import os
from datetime import date, timedelta

import pytest

from oikos import (ask, backup, config, digest, docmeta, extract, featdb, ingest, insights, planner, store, watch)

TODAY = date(2026, 11, 28)


def _ingest():
    ingest.poll()
    return {d["name"][:2]: d["id"] for d in ingest.documents()}


def _x(doc_id):
    return extract.Extraction.model_validate_json(docmeta.get_row(doc_id)["extraction"])


def _add_text_doc(name, text):
    d = config.data_dir() / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(text)
    ingest.poll()
    return next(x["id"] for x in ingest.documents() if x["name"] == name)


# ---------------------------------------------------------------- documents (1-9)

def test_01_corrections_survive_reread_and_recompute_deadlines():
    ids = _ingest()
    docmeta.set_overrides(ids["02"], {"dates.renewal": "2027-02-15", "notice_period_days": "45"})
    x = _x(ids["02"])
    assert x.dates.renewal == date(2027, 2, 15) and x.dates.notice_deadline == date(2027, 1, 1)
    ingest.reread(ids["02"])
    assert _x(ids["02"]).dates.notice_deadline == date(2027, 1, 1)
    keys = {r.key for r in planner.table(today=TODAY, include_past=True) if r.doc_id == ids["02"]}
    assert f"{ids['02']}|notice_deadline|2027-01-01" in keys
    assert docmeta.effective_changes(ids["02"])[0]["field"] == "dates.renewal"
    docmeta.set_overrides(ids["02"], {"dates.renewal": "", "notice_period_days": ""})
    assert _x(ids["02"]).dates.notice_deadline == date(2026, 12, 16)
    with pytest.raises(ValueError):
        docmeta.set_overrides(ids["02"], {"dates.due": "not a date"})
    with pytest.raises(KeyError):
        docmeta.set_overrides(ids["02"], {"text": "x"})


def test_01b_corrections_accept_any_number_format_and_iso_currency():
    assert docmeta.clean_override_value("amount.value", "1.284,56 €") == 1284.56
    assert docmeta.clean_override_value("amount.value", "CHF 12.50") == 12.5
    assert docmeta.clean_override_value("amount.currency", "€") == "EUR"
    with pytest.raises(ValueError):
        docmeta.clean_override_value("amount.currency", "euros")


def test_02_mark_reviewed_clears_badge_until_file_changes():
    ids = _ingest()
    docmeta.set_overrides(ids["01"], {"vendor": ""})  # force a review reason
    store.run("UPDATE documents SET overrides=? WHERE id=?", (json.dumps({}), ids["01"]))
    store.run("UPDATE documents SET review_reasons=?, needs_review=1 WHERE id=?", (json.dumps(["x"]), ids["01"]))
    docmeta.mark_reviewed(ids["01"])
    assert docmeta.get_row(ids["01"])["needs_review"] == 0
    docmeta.mark_reviewed(ids["01"], False)
    assert docmeta.get_row(ids["01"])["needs_review"] == 1


def test_03_tags_and_04_notes():
    ids = _ingest()
    docmeta.add_tag(ids["04"], "Car!")
    docmeta.add_tag(ids["04"], "tax")
    docmeta.add_tag(ids["12"], "tax")
    assert docmeta.tags_of(docmeta.get_row(ids["04"])) == ["car", "tax"]
    assert dict(docmeta.all_tags()) == {"car": 1, "tax": 2}
    docmeta.remove_tag(ids["04"], "car")
    docmeta.set_notes(ids["04"], "  paper copy in the blue folder ")
    assert docmeta.get_row(ids["04"])["notes"] == "paper copy in the blue folder"


def test_05_document_search_and_filters():
    ids = _ingest()
    docmeta.add_tag(ids["12"], "electronics")
    docs = ingest.documents()
    assert [d["id"] for d in docmeta.search(docs, q="dishwasher")] == [ids["03"]]
    assert {d["id"] for d in docmeta.search(docs, doc_type="warranty")} == {ids["03"], ids["12"]}
    assert [d["id"] for d in docmeta.search(docs, tag="electronics")] == [ids["12"]]
    assert {d["id"] for d in docmeta.search(docs, category="streaming")} == {ids["05"], ids["06"], ids["07"]}


def test_06_duplicates_are_flagged_and_counted_once():
    ids = _ingest()
    src = config.ROOT / "sample_docs" / "pdf" / "01_nimbus_fiber_bill_nov.pdf"
    up = config.data_dir() / "uploads"
    up.mkdir(parents=True, exist_ok=True)
    (up / "nimbus_copy.pdf").write_bytes(src.read_bytes())
    ingest.poll()
    copy = next(d for d in ingest.documents() if d["name"] == "nimbus_copy.pdf")
    assert copy["duplicate_of"] == ids["01"] and copy["status"] == "duplicate"
    dues = [r for r in planner.table(today=TODAY) if r.vendor == "Nimbus Fiber" and r.kind == "due"]
    assert len({r.date for r in dues}) == len(dues)
    assert len(insights.recurring()) == len([r for r in insights.recurring() if r["vendor"] != "x"])
    assert sum(1 for r in insights.recurring() if r["vendor"] == "Nimbus Fiber") == 1


def test_07_reread_single_document():
    ids = _ingest()
    r = ingest.reread(ids["03"])
    assert r["doc_id"] == ids["03"]
    with pytest.raises(KeyError):
        ingest.reread("nope")


def test_08_archive_hides_deadlines():
    ids = _ingest()
    assert any(r.doc_id == ids["11"] for r in planner.table(today=TODAY))
    docmeta.set_archived(ids["11"])
    assert not any(r.doc_id == ids["11"] for r in planner.table(today=TODAY))
    assert not any(r["doc_id"] == ids["11"] for r in insights.recurring())
    docmeta.set_archived(ids["11"], False)
    assert any(r.doc_id == ids["11"] for r in planner.table(today=TODAY))


def test_09_categories_in_several_languages():
    ids = _ingest()
    cats = {d["name"][:2]: d["category"] for d in ingest.documents()}
    assert cats["01"] == "internet & phone" and cats["04"] == "insurance" and cats["10"] == "housing"
    assert cats["05"] == "streaming" and cats["08"] == "music" and cats["11"] == "fitness"
    assert cats["09"] == "utilities" and cats["03"] == "electronics & appliances"
    for vendor, item, want in [("Stadtwerke", "Stromrechnung", "utilities"), ("Immo SA", "Bail, loyer", "housing"),
                               ("Gimnasio Sol", "Cuota", "fitness"), ("X", "Assicurazione auto", "insurance")]:
        x = extract.Extraction.model_validate({"doc_type": "contract", "vendor": vendor, "item": item})
        assert docmeta.categorize(x) == want, (vendor, item)
    docmeta.set_overrides(ids["11"], {"category": "other"})
    assert docmeta.get_row(ids["11"])["category"] == "other"


# ---------------------------------------------------------------- deadlines (10-16)

def test_10_done_and_snooze():
    ids = _ingest()
    key = f"{ids['02']}|notice_deadline|2026-12-16"
    assert planner.find(key, today=TODAY)
    planner.set_state(key, "done")
    assert key not in {r.key for r in planner.table(today=TODAY)}
    assert planner.find(key, today=TODAY).status == "done"
    planner.set_state(key, None)
    planner.set_state(key, "snoozed", snooze_until=date.today() + timedelta(days=5))
    assert key not in {r.key for r in planner.table(today=TODAY)}
    # The snooze runs out: back on the list.
    assert key in {r.key for r in planner.table(today=date.today() + timedelta(days=6), include_past=True)}
    with pytest.raises(ValueError):
        planner.set_state(key, "snoozed")
    # The home page's quick "done" list is honoured too.
    store.kv_set("deadlines_done", {f"{ids['01']}|due|2026-12-08": "2026-11-28"})
    assert f"{ids['01']}|due|2026-12-08" not in {r.key for r in planner.table(today=TODAY)}


def test_11_manual_reminders_repeat():
    planner.add_reminder("Renew passport", date(2026, 12, 5))
    rid = planner.add_reminder("Pocket money", date(2026, 12, 1), amount=20, currency="eur", repeat="monthly")
    rows = [r for r in planner.table(today=TODAY, horizon_days=70) if r.manual]
    assert [r.date for r in rows if r.label == "Pocket money"] == [date(2026, 12, 1), date(2027, 1, 1), date(2027, 2, 1)]
    assert any(r.label == "Renew passport" for r in rows)
    assert all(r.currency == "EUR" for r in rows if r.label == "Pocket money")
    planner.delete_reminder(rid)
    assert not any(r.label == "Pocket money" for r in planner.table(today=TODAY, horizon_days=70))
    with pytest.raises(ValueError):
        planner.add_reminder("", date(2026, 12, 1))


def test_12_household_members_and_assignment():
    ids = _ingest()
    planner.add_member("  Sam  ")
    planner.add_member("Alex")
    assert planner.members() == ["Alex", "Sam"]
    planner.assign(f"doc:{ids['04']}", "Sam")
    key = f"{ids['01']}|due|2026-12-08"
    planner.assign(key, "Alex")
    rows = planner.table(today=TODAY)
    assert all(r.assignee == "Sam" for r in rows if r.doc_id == ids["04"])
    assert next(r for r in rows if r.key == key).assignee == "Alex"
    assert {r.key for r in planner.filter_rows(rows, assignee="Alex")} == {key}
    with pytest.raises(ValueError):
        planner.assign(key, "Nobody")
    planner.remove_member("Alex")
    assert next(r for r in planner.table(today=TODAY) if r.key == key).assignee is None


def test_13_payments_log_marks_done():
    ids = _ingest()
    key = f"{ids['01']}|due|2026-12-08"
    pid = planner.record_payment("Nimbus Fiber", 64.99, date(2026, 12, 2), doc_id=ids["01"], deadline_key=key)
    assert key not in {r.key for r in planner.table(today=TODAY)}
    t = planner.payment_totals(2026)
    assert t["total"] == 64.99 and t["by_month"] == [("2026-12", 64.99)]
    planner.delete_payment(pid)
    assert key in {r.key for r in planner.table(today=TODAY)}
    with pytest.raises(ValueError):
        planner.record_payment("X", 0, TODAY)


def test_14_filters():
    _ingest()
    rows = planner.table(today=TODAY)
    assert {r.kind for r in planner.filter_rows(rows, kind="warranty_end")} == {"warranty_end"}
    assert all(r.urgency == "urgent" for r in planner.filter_rows(rows, urgency="urgent"))
    assert all("streamly" in (r.label + r.vendor).lower() for r in planner.filter_rows(rows, q="streamly"))


def test_15_calendar_grid_and_week_start(monkeypatch):
    _ingest()
    rows = planner.table(today=TODAY, include_past=True)
    weeks = planner.month_grid(2026, 12, rows)
    days = {c["date"]: c for w in weeks for c in w}
    assert any(d.kind == "warranty_end" for d in days[date(2026, 12, 20)]["items"])
    real = config.get
    monkeypatch.setattr(config, "get", lambda k, d=None: None if k in ("locale.country", "locale.week_start")
                        else real(k, d))
    assert planner.month_grid(2026, 12, [])[0][0]["date"].weekday() == 0  # no country: ISO Monday
    monkeypatch.setattr(config, "get", lambda k, d=None: "US" if k == "locale.country" else
                        None if k == "locale.week_start" else real(k, d))
    assert planner.month_grid(2026, 12, [])[0][0]["date"].weekday() == 6
    assert planner.weekday_names()[0] == "Sun"
    monkeypatch.setattr(config, "get", lambda k, d=None: "sat" if k == "locale.week_start" else real(k, d))
    assert planner.weekday_names()[0] == "Sat"


def test_16_csv_and_ics_exports():
    ids = _ingest()
    planner.add_reminder("Dentist", date(2026, 12, 9))
    csv_text = planner.to_csv(planner.table(today=TODAY))
    assert csv_text.splitlines()[0].startswith("date,days_left,kind")
    assert "Dentist" in csv_text and "2026-12-16" in csv_text
    docs_csv = planner.documents_csv(ingest.documents())
    assert "Kelvinware Appliances" in docs_csv and "2026-12-20" in docs_csv
    from oikos import obligations
    ics = obligations.to_ics(planner.table(today=TODAY))
    assert "Dentist" in ics and "BEGIN:VEVENT" in ics


# ---------------------------------------------------------------- money (17-26)

def test_17_spend_by_category():
    _ingest()
    cats = {c["category"]: c for c in insights.by_category()}
    assert cats["streaming"]["monthly"] == round(22.99 + 11.99 + 8.99, 2)
    assert cats["housing"]["monthly"] == 1650.0
    assert abs(sum(c["share"] for c in cats.values()) - 1) < 0.01


def test_18_budgets_raise_alerts_once():
    _ingest()
    insights.set_budget("streaming", 30)
    assert insights.check_budgets() == ["streaming"]
    assert insights.check_budgets() == []  # same overspend: no duplicate
    b = {x["category"]: x for x in insights.budget_status()}["streaming"]
    assert b["over"] and b["left"] == round(30 - 43.97, 2)
    assert any(a["kind"] == "over_budget" for a in watch.open_alerts())
    insights.set_budget("streaming", None)
    assert insights.budget_status() == []
    with pytest.raises(ValueError):
        insights.set_budget("snacks", 10)


def test_19_twelve_month_forecast():
    _ingest()
    planner.add_reminder("School trip", date(2027, 3, 3), amount=150)
    f = insights.forecast(12, today=TODAY)
    assert len(f) == 12 and f[0]["month"] == "2026-11"
    jan = next(m for m in f if m["month"] == "2027-01")
    assert any(i["vendor"] == "Harbor Mutual Insurance" and i["why"] == "yearly" for i in jan["items"])
    mar = next(m for m in f if m["month"] == "2027-03")
    assert any(i["vendor"] == "School trip" for i in mar["items"])
    assert mar["total"] > jan["total"] - 1284 + 150 - 1


def test_20_price_history_chart(monkeypatch):
    _ingest()
    page = {"text": "Premium — $22.99 / month\n"}
    monkeypatch.setattr(watch, "fetch", lambda url, *a, **k: (page["text"], "test"))
    e = {"vendor": "Streamly", "url": "http://x", "plan": "Premium"}
    watch.check(e)
    page["text"] = "Premium — $24.99 / month\n"
    watch.check(e)
    v = insights.vendor_overview("Streamly")
    assert v["charts"] and v["charts"][0]["first"] == 22.99 and v["charts"][0]["last"] == 24.99
    assert v["charts"][0]["svg"].startswith("<svg") and "polyline" in v["charts"][0]["svg"]


def test_21_savings_tracker():
    ids = _ingest()
    r = insights.record_cancellation(ids["07"], date(2026, 10, 29))
    assert r["monthly"] == 8.99 and docmeta.get_row(ids["07"])["archived"] == 1
    s = insights.savings_summary(date(2026, 11, 28))
    assert s["monthly"] == 8.99 and s["so_far"] == round(8.99 * 30 / 30.44, 2)
    assert not any(d.doc_id == ids["07"] for d in planner.table(today=TODAY))
    insights.undo_cancellation(s["items"][0]["id"])
    assert docmeta.get_row(ids["07"])["archived"] == 0
    with pytest.raises(ValueError):
        insights.record_cancellation(ids["03"])  # a warranty has no monthly cost


def test_22_bill_anomaly():
    _add_text_doc("water_jan.txt", "Clearwater Utility\nVendor: Clearwater Utility\nWater bill\nInvoice date: 2026-01-10\n"
                  "Amount due: $40.00\nDue date: 2026-01-30\n")
    _add_text_doc("water_feb.txt", "Clearwater Utility\nVendor: Clearwater Utility\nWater bill\nInvoice date: 2026-02-10\n"
                  "Amount due: $42.00\nDue date: 2026-02-28\n")
    assert not [a for a in watch.open_alerts() if a["kind"] == "bill_spike"]
    _add_text_doc("water_mar.txt", "Clearwater Utility\nVendor: Clearwater Utility\nWater bill\nInvoice date: 2026-03-10\n"
                  "Amount due: $90.00\nDue date: 2026-03-30\n")
    spikes = [a for a in watch.open_alerts() if a["kind"] == "bill_spike"]
    assert len(spikes) == 1 and "$90.00" in spikes[0]["message"] and "$41.00" in spikes[0]["message"]


def test_23_vendor_pages():
    _ingest()
    names = {v["vendor"] for v in insights.vendors()}
    assert {"Streamly", "Lumora Computers"} <= names
    v = insights.vendor_overview("streamly")
    assert v["vendor"] == "Streamly" and v["monthly"] == 22.99 and v["documents"]


def test_24_warranty_vault():
    _ingest()
    w = {x["vendor"]: x for x in insights.warranty_vault(TODAY)}
    assert w["Kelvinware Appliances"]["state"] == "ending" and w["Lumora Computers"]["state"] == "active"
    assert 0 < w["Lumora Computers"]["pct_left"] < 1
    assert insights.warranty_vault(date(2028, 1, 1))[0]["state"] == "expired"


def test_25_subscription_audit_cost_per_use_any_language():
    _ingest()
    a = {x["vendor"]: x for x in insights.subscription_audit()}
    assert a["Cinemoth"]["verdict"] == "unused: cancel" and a["IronPulse Gym"]["verdict"] == "unused: cancel"
    assert a["Streamly"]["per_use"] == round(22.99 / 41, 2) and a["Streamly"]["verdict"] == "good value"
    assert list(a)[0] in ("Cinemoth", "IronPulse Gym")
    assert insights.usage_of("Besuche in den letzten 60 Tagen: 2")["days"] == 60
    assert insights.usage_of("Horas reproducidas: 12")["count"] == 12


def test_26_year_in_review():
    _ingest()
    y = insights.year_in_review(2026)
    assert {b["vendor"] for b in y["bills"]} == {"Nimbus Fiber", "Brightline Energy"}
    assert y["bills_total"] == round(64.99 + 118.42, 2) and y["documents_added"] >= 12
    assert any(w["vendor"] == "Kelvinware Appliances" for w in y["warranties_ending"])


def test_26b_foreign_currency_is_converted_or_reported_never_mixed(monkeypatch):
    _ingest()
    _add_text_doc("tokyo_gym.txt", "Sakura Gym\nVendor: Sakura Gym\nGym membership\nMonthly price: ¥5,000 per month\n"
                  "Invoice date: 2026-11-01\nNext billing date: 2026-12-01\nRenews automatically.\n")
    monkeypatch.setattr(insights, "_fx_module", lambda: None)
    before = insights.total_monthly()
    unc = insights.unconverted_monthly()
    assert unc.get("JPY") == 5000 and insights.total_monthly() == before  # not summed as dollars
    real = config.get
    monkeypatch.setattr(config, "get", lambda k, d=None: {"JPY": 0.0067} if k == "fx" else real(k, d))
    assert insights.to_base(5000, "JPY") == 33.5
    assert insights.unconverted_monthly() == {} and insights.total_monthly() == round(before + 33.5, 2)


# ---------------------------------------------------------------- watchers (27-30)

def test_27_ui_watchers(monkeypatch):
    wid = watch.add_watcher("Nimbus Fiber", "https://example.test/plans", "Fiber 300")
    assert any(e["id"] == wid for e in watch.entries())
    with pytest.raises(ValueError):
        watch.add_watcher("Nimbus Fiber", "https://example.test/plans", "Fiber 300")
    with pytest.raises(ValueError):
        watch.add_watcher("X", "ftp://nope", "Y")
    watch.set_watcher_enabled(wid, False)
    assert not any(e["id"] == wid for e in watch.entries())
    watch.remove_watcher(wid)
    assert not any(e.get("id") == wid for e in watch.entries(include_disabled=True))


def test_28_alert_history_restore_and_30_dismiss_all():
    _ingest()
    insights.set_budget("housing", 100)
    insights.check_budgets()
    insights.set_budget("streaming", 1)
    insights.check_budgets()
    assert watch.dismiss_all() == 2 and watch.open_alerts() == []
    hist = watch.all_alerts()
    assert len(hist) == 2 and all(a["dismissed"] for a in hist)
    watch.set_dismissed(hist[0]["id"], False)
    assert len(watch.open_alerts()) == 1


def test_29_check_one_vendor(monkeypatch):
    calls = []
    monkeypatch.setattr(watch, "check", lambda e, *a, **k: calls.append(e["vendor"]) or {"vendor": e["vendor"], "alerts": []})
    watch.run_all(vendor="streamly")
    assert calls == ["Streamly"]


# ---------------------------------------------------------------- ask (31-33)

def test_31_question_history():
    _ingest()
    ask.ask("What's the warranty on the dishwasher?")
    ask.ask("laptop warranty")
    h = ask.history()
    assert [x["q"] for x in h] == ["laptop warranty", "What's the warranty on the dishwasher?"]
    assert h[1]["sources"][0]["name"].startswith("03_")
    ask.clear_history()
    assert ask.history() == []


def test_32_date_window_answers_are_computed():
    _ingest()
    r = ask.ask("What do I have to pay before Dec 10, 2026?", today=TODAY)
    assert r["method"] == "computed from the deadline table"
    assert "Dec 8, 2026" in r["answer"] and "$64.99" in r["answer"] and r["sources"]
    r = ask.ask("What renews in January?", today=TODAY)
    assert "Harbor Mutual" in r["answer"] or "Vantel" in r["answer"]
    r = ask.ask("what is due in décembre", today=TODAY)
    assert r["method"] == "computed from the deadline table"


def test_33_list_answers():
    _ingest()
    r = ask.ask("Which warranties are still active?", today=TODAY)
    assert r["answer"].startswith("You have 2 warranties") and len(r["sources"]) == 2
    r = ask.ask("What auto-renews?", today=TODAY)
    assert "Vantel Mobile" in r["answer"]
    # A specific question still goes to retrieval.
    assert ask.ask("What's the warranty on the dishwasher?")["sources"][0]["name"].startswith("03_")


# ---------------------------------------------------------------- digest & notifications (34-37)

def test_34_digest_history():
    _ingest()
    a = digest.build("normal", today=TODAY)
    digest.build("uncle", today=TODAY)
    h = digest.history()
    assert len(h) == 2 and h[1]["id"] == a["id"]
    assert digest.get(a["id"])["facts"]["today"] == TODAY.isoformat()
    assert digest.get(999) is None


def test_35_webhook_delivery(monkeypatch):
    sent = {}

    class R:
        def raise_for_status(self):
            return None

    def fake_post(url, json=None, content=None, headers=None, timeout=None):
        sent.update(url=url, json=json, content=content)
        return R()

    monkeypatch.setenv("OIKOS_WEBHOOK_URL", "https://hooks.example.test/abc")
    monkeypatch.setattr(digest.httpx, "post", fake_post)
    assert digest.send("webhook", "Subject", "Body") == "webhook"
    assert sent["json"]["text"].startswith("Subject")
    js, raw = digest.webhook_payload("S", "T", "discord")
    assert js == {"content": "S\n\nT"} and raw is None
    assert digest.webhook_payload("S", "T", "ntfy") == (None, b"T")


def test_36_changes_since():
    from oikos.features_routes import changes_since
    _ingest()
    store.run("UPDATE documents SET ingested_at='2026-01-01T00:00:00+00:00'")
    since = "2026-06-01T00:00:00+00:00"
    planner.record_payment("Nimbus Fiber", 64.99, TODAY)
    ch = changes_since(since)
    assert len(ch["payments"]) == 1 and ch["documents"] == []
    assert len(changes_since("2000-01-01")["documents"]) == 12


def test_37_daily_nudges_sent_once():
    ids = _ingest()
    today = date(2026, 12, 7)  # Nimbus due Dec 8 (1 day), Kelvinware warranty Dec 14? no: Dec 20 is 13 days
    r = planner.send_nudges(today)
    assert r["sent"] >= 1 and "Nimbus Fiber" in r["text"]
    assert planner.send_nudges(today)["sent"] == 0  # not twice
    key = f"{ids['01']}|due|2026-12-08"
    assert fdb_one(f"remind:{key}:1")


def fdb_one(k):
    return featdb.one("SELECT 1 FROM notifications WHERE key=?", (k,))


# ---------------------------------------------------------------- system (38-40)

def test_38_settings_overlay_is_validated():
    config.save_settings({"locale.home_currency": "eur", "digest.day": "fri", "reminders.days": "3, 1"})
    assert config.get("locale.home_currency") == "EUR" and insights.base_currency() == "EUR"
    assert config.get("digest.day") == "fri" and config.get("reminders.days") == [3, 1]
    for bad in ({"digest.day": "someday"}, {"locale.country": "Germany"}, {"locale.home_currency": "euro"},
                {"data_dir": "/tmp"}):
        with pytest.raises((ValueError, KeyError)):
            config.save_settings(bad)
    config.save_settings({"locale.home_currency": ""})
    assert "locale.home_currency" not in config.overlay()  # back to the config file / country default


def test_39_backup_roundtrip():
    ids = _ingest()
    planner.add_reminder("Passport", date(2027, 5, 1))
    docmeta.add_tag(ids["03"], "kitchen")
    insights.set_budget("streaming", 50)
    data = json.loads(backup.dumps())
    for t in ("documents", "reminders", "budgets"):
        store.run(f"DELETE FROM {t}")
    counts = backup.restore(data)
    assert counts["documents"] == 12 and counts["reminders"] == 1
    assert docmeta.tags_of(docmeta.get_row(ids["03"])) == ["kitchen"] and insights.budgets() == {"streaming": 50}
    with pytest.raises(ValueError):
        backup.restore({"format": "nope"})


def test_40_feature_pages_and_forms_over_http():
    from fastapi.testclient import TestClient
    os.environ["OIKOS_NO_SCHEDULER"] = "1"
    try:
        from oikos.web import app
        with TestClient(app) as c:
            c.post("/poll?wait=true", headers={"accept": "application/json"})
            ids = {d["name"][:2]: d["id"] for d in ingest.documents()}
            for u in ["/planner", "/calendar", "/calendar?month=2027-01", "/money", "/year/2026", "/vendors",
                      "/vendor/Streamly", "/documents?q=warranty", f"/doc/{ids['02']}/manage", "/watchers",
                      "/history", "/settings", "/backup.json", "/export/deadlines.csv", "/export/documents.csv",
                      "/planner.ics", "/api/changes"]:
                assert c.get(u).status_code == 200, u
            assert c.get("/vendor/Nobody%20Inc").status_code == 404
            j = {"accept": "application/json"}
            key = f"{ids['01']}|due|2026-12-08"
            assert c.post("/planner/state", data={"key": key, "action": "done"}, headers=j).json()["ok"]
            assert key not in {r["key"] for r in c.get("/planner", headers=j).json()}
            assert c.post("/reminders", data={"title": "Gift", "date": "2026-12-20", "amount": "25,50",
                                              "currency": "EUR"}, headers=j).json()["ok"]
            assert c.post("/budgets", data={"category": "streaming", "limit": "10"}, headers=j).json()["over"] == ["streaming"]
            assert c.post(f"/doc/{ids['02']}/correct", data={"f:notice_period_days": "60"}, headers=j).json()["changed"] == \
                ["notice_period_days"]
            assert c.post(f"/doc/{ids['04']}/meta", data={"action": "add_tag", "tag": "car"}, headers=j).json()["ok"]
            assert c.post("/settings", data={"locale.country": "de"}, headers=j).json()["ok"]
            assert c.post("/settings", data={"digest.hour": "99"}, headers=j).status_code == 400
            assert c.post("/members", data={"name": "Sam"}, headers=j).json()["ok"]
            assert c.post("/watchers", data={"vendor": "V", "plan": "P", "url": "https://v.example/p"}, headers=j).json()["ok"]
            # A browser POST without the CSRF token is refused; with it, accepted.
            assert c.post("/members", data={"name": "Eve"}, headers={"origin": "http://testserver"}).status_code in (400, 403)
            tok = c.cookies.get("oikos_csrf")
            ok = c.post("/members", data={"name": "Eve", "csrf_token": tok}, headers={"origin": "http://testserver"},
                        follow_redirects=False)
            assert ok.status_code == 303 and "Eve" in planner.members()
    finally:
        os.environ.pop("OIKOS_NO_SCHEDULER", None)
        store.reset_connection()
