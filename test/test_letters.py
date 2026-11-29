import re
from datetime import date

import pytest

from oikos import ingest, letters, llm, store, watch


def _ingest():
    ingest.poll()
    return {d["name"][:2]: d["id"] for d in ingest.documents()}


def _no_full_numbers(text):
    assert not re.search(r"\d{7,}", text), text


def test_cancel_vantel_contract_has_exact_facts():
    ids = _ingest()
    d = letters.draft(ids["02"])
    body, subject = d["body"], d["subject"]
    assert d["writer"] == "template" and d["fact_check"]["ok"]
    assert "Vantel Mobile" in body and "Unlimited 5G" in body
    assert "Dec 16, 2026" in body and "Jan 15, 2027" in body
    assert "end of the current term" in body and "confirm in writing" in body
    assert "•••• 6619" in body and "•••• 6619" in subject
    _no_full_numbers(body + subject)
    # Never invent personal data: placeholders unless the sender is given.
    assert "[Your name]" in body and "Alex Rivera" not in body
    assert d["to_email"] == ""


def test_cancel_ironpulse_with_sender_and_uncle_ps_outside_body():
    ids = _ingest()
    d = letters.draft(ids["11"], persona="uncle", sender={"name": "Sam Test", "address": "1 Test St"})
    assert "IronPulse Gym" in d["body"] and "Dec 11, 2026" in d["body"] and "Jan 10, 2027" in d["body"]
    assert "•••• 0094" in d["body"]
    assert "Sam Test" in d["body"] and "1 Test St" in d["body"] and "[Your name]" not in d["body"]
    assert d["ps"].startswith("P.S. from Uncle Oikos")
    assert "Uncle" not in d["body"] and "P.S." not in d["body"]
    lid = letters.save(d)
    assert "Uncle" not in letters.text_file(letters.get(lid))
    assert letters.draft(ids["11"])["ps"] == ""


def test_sender_from_config(monkeypatch):
    ids = _ingest()
    from oikos import config
    real = config.get
    monkeypatch.setattr(config, "get", lambda k, default=None: {"household.name": "Config Name",
                                                               "household.address": "9 Config Rd"}.get(k) or real(k, default))
    d = letters.draft(ids["02"])
    assert "Config Name" in d["body"] and "9 Config Rd" in d["body"]


def test_warranty_claim_dishwasher():
    ids = _ingest()
    d = letters.draft(ids["03"], kind="warranty_claim")
    assert "Kelvinware" in d["body"] and "DW-450" in d["body"]
    assert "Dec 20, 2026" in d["body"] and "$749.00" in d["body"]
    assert d["fact_check"]["ok"]
    with pytest.raises(ValueError):
        letters.draft(ids["02"], kind="warranty_claim")
    with pytest.raises(ValueError):
        letters.draft(ids["03"], kind="cancel")
    with pytest.raises(LookupError):
        letters.draft("nope")


def test_price_hike_streamly_uses_alerts(monkeypatch):
    ids = _ingest()
    with pytest.raises(ValueError):
        letters.draft(ids["05"], kind="price_hike")
    page = {"text": "Premium — $22.99 / month\n"}
    monkeypatch.setattr(watch, "fetch", lambda url: (page["text"], "test"))
    entry = {"vendor": "Streamly", "url": "http://x", "plan": "Premium"}
    watch.check(entry)
    page["text"] = "Premium — $24.99 / month\nPremium Annual Saver — $19.99 / month\n"
    assert "price_increase" in watch.check(entry)["alerts"]
    d = letters.draft(ids["05"], kind="price_hike")
    assert "$22.99" in d["body"] and "$24.99" in d["body"]
    assert "Premium Annual Saver" in d["body"] and "$19.99" in d["body"]
    assert "Dec 3, 2026" in d["body"] and d["fact_check"]["ok"]
    sug = {s["vendor"]: s for s in letters.suggestions(date(2026, 11, 28))}
    assert sug["Streamly"]["kind"] == "price_hike"


def test_llm_rewrite_that_breaks_a_fact_falls_back(monkeypatch):
    ids = _ingest()
    template = letters.draft(ids["02"])["body"]
    monkeypatch.setattr(llm, "chat", lambda *a, **k: template.replace("Dec 16, 2026", "Dec 17, 2026"))
    d = letters.draft(ids["02"])
    assert d["writer"] == "template" and d["fact_check"]["rejected_llm"]
    assert "Dec 16, 2026" in d["body"] and "Dec 17, 2026" not in d["body"]
    # An LLM that leaks a long account number is rejected too.
    monkeypatch.setattr(llm, "chat", lambda *a, **k: template.replace("•••• 6619", "88812346619"))
    assert letters.draft(ids["02"])["writer"] == "template"
    # A P.S. sneaking into the body is rejected.
    monkeypatch.setattr(llm, "chat", lambda *a, **k: template + "\nP.S. Hi")
    assert letters.draft(ids["02"])["writer"] == "template"


def test_llm_faithful_rewrite_is_accepted(monkeypatch):
    ids = _ingest()
    template = letters.draft(ids["02"])["body"]
    polished = template.replace("I am writing to give formal notice", "Please accept this letter as formal notice")
    monkeypatch.setattr(llm, "chat", lambda *a, **k: polished)
    d = letters.draft(ids["02"])
    assert d["writer"] == "llm" and d["body"] == polished.strip()


def test_store_mark_sent_and_suggestions():
    ids = _ingest()
    today = date(2026, 11, 28)
    sug = {s["vendor"] for s in letters.suggestions(today)}
    assert {"Vantel Mobile", "IronPulse Gym"} <= sug
    assert "Oakridge Property Management" not in sug  # Apr 1, 2027: outside 30 days
    lid = letters.save(letters.draft(ids["02"]))
    assert letters.get(lid)["status"] == "draft"
    assert next(s for s in letters.suggestions(today) if s["vendor"] == "Vantel Mobile")["draft_id"] == lid
    letters.mark_sent(lid, "2026-11-29")
    row = letters.get(lid)
    assert row["status"] == "sent" and row["sent_at"] == "2026-11-29"
    assert "Vantel Mobile" not in {s["vendor"] for s in letters.suggestions(today)}
    # Edits that paste a full account number get masked on save.
    lid2 = letters.save({"doc_id": ids["11"], "kind": "cancel", "subject": "x", "body": "acct 123456780094"})
    assert letters.get(lid2)["body"] == "acct •••• 0094"


def _client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from oikos.letters_routes import router
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_routes_render_and_roundtrip():
    ids = _ingest()
    c = _client()
    r = c.get(f"/letters/new?doc_id={ids['02']}&kind=cancel")
    assert r.status_code == 200
    assert "Dec 16, 2026" in r.text and "•••• 6619" in r.text and "Copy to clipboard" in r.text
    assert "Download .txt" in r.text and "mailto:" not in r.text.split("<script>")[0].replace('href="#"', "")
    r = c.get(f"/letters/new?doc_id={ids['11']}&kind=cancel&persona=uncle")
    assert "P.S. from Uncle Oikos" in r.text and "Not part of the letter" in r.text
    assert c.get("/letters/new?doc_id=missing").status_code == 404
    assert c.get(f"/letters/new?doc_id={ids['02']}&kind=warranty_claim").status_code == 400

    d = c.get(f"/api/letters/draft?doc_id={ids['02']}").json()
    r = c.post("/letters", data={"doc_id": ids["02"], "kind": "cancel", "subject": d["subject"],
                                 "body": d["body"] + "\nEdited.", "to_email": "help@vantel.example"},
               follow_redirects=False)
    assert r.status_code == 303
    lid = int(r.headers["location"].rsplit("/", 1)[1])
    page = c.get(f"/letters/{lid}").text
    assert "Edited." in page and "mailto:help@vantel.example" in page
    assert "Edited." in c.get(f"/letters/{lid}/download").text
    assert c.get("/letters").status_code == 200 and d["subject"] in c.get("/letters").text
    assert c.post(f"/letters/{lid}/sent", data={"csrf": "ignored"}, follow_redirects=False).status_code == 303
    assert c.get(f"/api/letters/{lid}").json()["status"] == "sent"

    j = c.post("/api/letters", json={"doc_id": ids["03"], "kind": "warranty_claim"}).json()
    assert j["status"] == "draft" and "Dec 20, 2026" in j["body"]
    assert c.post(f"/api/letters/{j['id']}/sent").json()["status"] == "sent"
    assert len(c.get("/api/letters").json()) == 2
    assert c.get("/api/letters?status=sent").json()
    assert isinstance(c.get("/api/letters/suggestions?within=60").json(), list)
    assert c.post("/api/letters/9999/sent").status_code == 404
    store.reset_connection()


def test_cli_draft_and_list(capsys):
    _ingest()
    from oikos import letters_cli
    assert letters_cli.main(["draft", "02_vantel", "--save"]) == 0
    out = capsys.readouterr().out
    assert "Dec 16, 2026" in out and "saved as #1" in out
    assert letters_cli.main(["list"]) == 0
    assert "Vantel Mobile" in capsys.readouterr().out
    assert letters_cli.main(["draft", "03_", "--kind", "cancel"]) == 2


def test_generic_wording_and_document_currency():
    import json as _json
    ids = _ingest()
    d = letters.draft(ids["02"])
    assert "in accordance with the notice terms of my contract" in d["body"]
    assert "law" not in d["body"].lower()
    # Currency-agnostic: amounts follow the document's currency via fmt.money.
    row = store.one("SELECT extraction FROM documents WHERE id=?", (ids["03"],))
    x = _json.loads(row["extraction"])
    x["amount"]["currency"] = "EUR"
    store.run("UPDATE documents SET extraction=? WHERE id=?", (_json.dumps(x), ids["03"]))
    w = letters.draft(ids["03"], kind="warranty_claim")
    assert "€749.00" in w["body"] and "$" not in w["body"] and w["fact_check"]["ok"]
