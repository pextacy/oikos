from datetime import date

from oikos import ask, digest, ingest, obligations, persona, store, watch


def _ingest_samples():
    res = ingest.poll()
    assert sum(len(r.ingested) for r in res) == 12
    assert not any(r.errors for r in res)


def test_ingest_builds_deadlines_and_is_idempotent():
    _ingest_samples()
    rows = obligations.table(today=date(2026, 11, 27), include_past=True)
    by = {(r.vendor, r.kind): r.date.isoformat() for r in rows}
    assert by[("Vantel Mobile", "notice_deadline")] == "2026-12-16"
    assert by[("Kelvinware Appliances", "warranty_end")] == "2026-12-20"
    assert by[("Nimbus Fiber", "due")] == "2026-12-08"
    again = ingest.poll()
    assert sum(len(r.ingested) for r in again) == 0


def test_retrieval_returns_source_document():
    _ingest_samples()
    cases = {"What's the warranty on the dishwasher?": "03_kelvinware_dishwasher_warranty.pdf",
             "When can I cancel the phone contract?": "02_vantel_mobile_contract.pdf",
             "car insurance renewal": "04_harbor_mutual_car_policy.pdf",
             "laptop warranty": "12_lumora_laptop_warranty.pdf",
             "electricity bill due": "09_brightline_energy_bill.pdf"}
    for q, want in cases.items():
        r = ask.ask(q)
        assert r["sources"][0]["name"] == want, (q, r["sources"])
        assert r["sources"][0]["link"]


def test_spend_question_is_computed():
    _ingest_samples()
    r = ask.ask("How much do we pay for streaming?")
    assert "$60.96" in r["answer"] and len(r["sources"]) == 4


def test_parity_check_detects_changed_facts():
    original = "Pay $64.99 by Dec 8, 2026."
    assert persona.parity(original, "Cough up $64.99 by Dec 8, 2026, kiddo.")[0]
    ok, missing, invented = persona.parity(original, "Cough up $65.00 by Dec 8, 2026.")
    assert not ok and missing == ["$64.99"] and invented == ["$65.00"]
    assert not persona.parity(original, "Pay $64.99 by Dec 9, 2026.")[0]


def test_uncle_digest_has_same_facts_as_normal():
    _ingest_samples()
    normal = digest.build("normal", today=date(2026, 11, 27))
    uncle = digest.build("uncle", today=date(2026, 11, 27))
    assert normal["parity"]["ok"] and uncle["parity"]["ok"]
    assert set(persona.tokens(normal["text"])) == set(persona.tokens(uncle["text"]))
    assert uncle["text"] != normal["text"]
    assert "Cinemoth" in normal["text"] and "Hours streamed this period: 0" in normal["text"]


def test_uncle_rejects_llm_rewrite_that_changes_a_number(monkeypatch):
    from oikos import llm
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "Pay $70.00 by Dec 8, 2026, you rascal.")
    text, writer, report = persona.uncle("[due] Bills due:\n- Dec 8, 2026: Nimbus Fiber $64.99.")
    assert writer == "template" and report["rejected_llm"] and report["ok"]
    assert "$64.99" in text


def test_uncle_accepts_faithful_llm_rewrite(monkeypatch):
    from oikos import llm
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "Listen, kiddo: Nimbus Fiber wants $64.99 by Dec 8, 2026.")
    text, writer, report = persona.uncle("[due] Bills due:\n- Dec 8, 2026: Nimbus Fiber $64.99.")
    assert writer == "llm" and report["ok"]


def test_price_diff_alerts(monkeypatch):
    _ingest_samples()
    page = {"text": "Streamly plans\nBasic — $7.99 / month\nPremium — $22.99 / month\n"}
    monkeypatch.setattr(watch, "fetch", lambda url: (page["text"], "test"))
    entry = {"vendor": "Streamly", "url": "http://x", "plan": "Premium"}
    assert watch.check(entry)["alerts"] == []
    page["text"] = "Premium — $24.99 / month\nPremium Annual Saver — $19.99 / month\n"
    res = watch.check(entry)
    assert "price_increase" in res["alerts"] and "cheaper_plan" in res["alerts"]
    assert watch.check(entry)["alerts"] == []  # no duplicate alerts
    msgs = [a["message"] for a in watch.open_alerts()]
    assert any("$22.99 to $24.99" in m for m in msgs)


def test_parse_plans_two_line_cards():
    plans = watch.parse_plans("Fiber 300\n$49.99/mo\nFiber 500 — $64.99 / month")
    assert {p.name: p.price for p in plans} == {"Fiber 300": 49.99, "Fiber 500": 64.99}


def test_ics_export():
    _ingest_samples()
    ics = obligations.to_ics(obligations.table(include_past=True))
    assert ics.startswith("BEGIN:VCALENDAR") and "DTSTART;VALUE=DATE:20261216" in ics


def test_web_smoke():
    from fastapi.testclient import TestClient
    import os
    os.environ["OIKOS_NO_SCHEDULER"] = "1"
    from oikos.web import app
    with TestClient(app) as c:
        assert c.post("/poll", headers={"accept": "application/json"}).status_code == 200
        assert "Deadlines" in c.get("/").text
        assert "Uncle Oikos" in c.get("/?persona=uncle").text
        r = c.post("/ask", data={"q": "dishwasher warranty"}, headers={"accept": "application/json"}).json()
        assert r["sources"][0]["name"].startswith("03_")
        assert c.get("/calendar.ics").status_code == 200
        assert c.get("/demo/vendors/streamly/pricing").status_code == 200
    os.environ.pop("OIKOS_NO_SCHEDULER")
    store.reset_connection()
