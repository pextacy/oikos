"""Logic tests: currencies, parity, recurrence/ICS, digest recommendations, ask routing, watchers, CLI."""

from datetime import date, datetime, timedelta, timezone

import pytest

from oikos import ask, digest, extract, fmt, ingest, llm, obligations, persona, store, watch

TODAY = date(2026, 11, 28)


def _ingest():
    res = ingest.poll()
    assert sum(len(r.ingested) for r in res) == 12


# ------------------------------------------------------------------ fmt

@pytest.mark.parametrize("text,cur,val", [
    ("$1,284.00", "USD", 1284.0), ("$1284", "USD", 1284.0), ("1.234,56 EUR", "EUR", 1234.56),
    ("9,99 €", "EUR", 9.99), ("€9,99", "EUR", 9.99), ("USD 64.99", "USD", 64.99), ("C$12.99", "CAD", 12.99),
    ("A$ 20", "AUD", 20.0), ("¥1,200", "JPY", 1200.0), ("₹499", "INR", 499.0), ("CHF 12.50", "CHF", 12.5),
    ("12.50 SEK", "SEK", 12.5), ("US$5.00", "USD", 5.0),
])
def test_find_money_generic_currencies(text, cur, val):
    assert [(c, v) for c, v, _, _ in fmt.find_money(f"Pay {text} now")] == [(cur, val)]


def test_money_output_is_english_and_currency_correct():
    assert fmt.money(1284, "USD") == "$1,284.00"
    assert fmt.money(1200, "JPY") == "¥1,200"
    assert fmt.money(12.5, "CHF") == "CHF 12.50"
    assert fmt.money(3, "CAD") == "C$3.00"
    assert fmt.parse_number("1.234,56") == 1234.56 and fmt.parse_number("1,234") == 1234.0


def test_vendor_matching_is_fuzzy():
    assert fmt.same_vendor("Nimbus Fiber, Inc.", "nimbus-fiber")
    assert fmt.same_vendor("ACME GmbH", "Acme")
    assert fmt.same_vendor("Nimbus", "Nimbus Fiber")
    assert not fmt.same_vendor("Streamly", "Nimbus Fiber")


# ------------------------------------------------------------------ parity

def test_parity_normalises_trivial_reformatting():
    orig = "Harbor Mutual wants $1,284.00 by Dec 8, 2026."
    assert persona.parity(orig, "Harbor Mutual wants $1284.00 by December 8, 2026.", ["Harbor Mutual"])[0]
    assert persona.parity(orig, "By 2026-12-08 Harbor Mutual wants USD 1,284.00.", ["Harbor Mutual"])[0]
    assert persona.parity("€1,234.56 on Dec 8, 2026", "1.234,56 EUR on Dec 8")[0]   # year-less date resolved


def test_parity_rejects_changed_vendor_pct_citation():
    orig = "Streamly raised Premium from $22.99 to $24.99 (+9%) [1]."
    ok, missing, _ = persona.parity(orig, "Netflux raised it from $22.99 to $24.99.", ["Streamly"])
    assert not ok and missing == ["Streamly"]
    ok, _, invented = persona.parity(orig, "Streamly went from $22.99 to $24.99, up 12%.", ["Streamly"])
    assert not ok and invented == ["12%"]
    ok, _, invented = persona.parity(orig, "Streamly: $22.99 to $24.99 [2].", ["Streamly"])
    assert not ok and invented == ["[2]"]
    r = persona.parity_report(orig, "Streamly: $22.99 to $24.99, kiddo.", ["Streamly"])
    assert r["ok"] and set(r["dropped_minor"]) == {"9%", "[1]"}


def test_parity_day_counts():
    orig = "Dec 2, 2026 (in 4 days): cancel Streamly."
    assert persona.parity(orig, "Cancel Streamly by Dec 2, 2026.", ["Streamly"])[0]
    assert not persona.parity(orig, "Cancel Streamly by Dec 2, 2026, that's 5 days.", ["Streamly"])[0]


def test_uncle_retries_once_with_feedback(monkeypatch):
    replies = iter(["Nimbus Fiber wants $70.00 by Dec 8, 2026.", "Nimbus Fiber wants $64.99 by Dec 8, 2026, kiddo."])
    calls = []
    monkeypatch.setattr(llm, "chat", lambda msgs, **k: calls.append(msgs) or next(replies))
    text, writer, report = persona.uncle("[due] Bills due:\n- Dec 8, 2026: Nimbus Fiber $64.99.", vendors=["Nimbus Fiber"])
    assert writer == "llm" and report["ok"] and report["attempts"] == 2
    assert "$64.99" in calls[0][1]["content"] and "Missing or changed: $64.99" in calls[1][-1]["content"]
    assert "DATA" in calls[0][0]["content"]


def test_uncle_answer_template_keeps_facts():
    text, writer, report = persona.uncle("The warranty ends Dec 20, 2026 [1].", seed="q", kind="answer")
    assert writer == "template" and report["ok"] and "The warranty ends Dec 20, 2026 [1]." in text
    assert "Uncle Oikos read your paperwork" not in text   # not the digest opener


def test_llm_output_cleanup(monkeypatch):
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "Here's the rewritten message:\n```\nPay $5.00 on Dec 1, 2026.\n```")
    text, writer, _ = persona.uncle("Pay $5.00 on Dec 1, 2026.")
    assert writer == "llm" and text == "Pay $5.00 on Dec 1, 2026."


# ------------------------------------------------------------------ obligations

def test_month_maths():
    assert obligations.add_months(date(2027, 1, 31), 1) == date(2027, 2, 28)
    assert obligations.months_between(date(2026, 6, 1), date(2027, 5, 31)) == 12
    assert obligations.next_occurrence(date(2026, 1, 31), 1, date(2026, 3, 1)) == date(2026, 3, 31)


def test_recurring_deadlines_roll_forward():
    _ingest()
    t = date(2026, 12, 20)
    rows = obligations.table(today=t, include_projected=True)
    by = {(d.vendor, d.kind, d.projected): d for d in rows}
    nimbus_past = by[("Nimbus Fiber", "due", False)]
    assert nimbus_past.overdue and "check it was paid" in nimbus_past.label
    nimbus_next = by[("Nimbus Fiber", "due", True)]
    assert nimbus_next.date == date(2027, 1, 8) and "projected" in nimbus_next.label
    assert by[("Streamly", "renewal", True)].date == date(2027, 1, 3)
    assert by[("Harbor Mutual Insurance", "notice_deadline", True)].date == date(2027, 12, 14)
    assert by[("Vantel Mobile", "notice_deadline", True)].recurrence == "every 24 months"
    # Warranties never recur; and by default the table doesn't project.
    assert not any(d.projected for d in obligations.table(today=t))
    assert not any(d.projected and d.kind == "warranty_end" for d in rows)


def test_newer_document_supersedes_projection():
    _ingest()
    x = extract.Extraction(doc_type="bill", vendor="Nimbus Fiber", amount={"value": 64.99}, period="monthly",
                           dates={"issued": "2026-12-18", "due": "2027-01-08"})
    store.run("INSERT INTO documents(id, source, source_id, name, link, sha256, extraction, status, ingested_at) "
              "VALUES (?,?,?,?,?,?,?,?,?)", ("dec", "local", "dec.pdf", "dec.pdf", "", "x", x.model_dump_json(),
                                              "ingested", store.now()))
    obligations.replace_for("dec", x)
    rows = [d for d in obligations.table(today=date(2026, 12, 20), include_projected=True)
            if d.vendor == "Nimbus Fiber" and d.kind == "due"]
    assert [(d.date, d.projected) for d in rows] == [(date(2027, 1, 8), False)]


def test_ics_uses_rrule_and_folds():
    _ingest()
    ics = obligations.to_ics(obligations.table(today=TODAY, include_past=True, include_projected=True))
    events = ics.split("BEGIN:VEVENT")[1:]
    streamly = next(e for e in events if "Streamly" in e and "notice_deadline" in e)
    assert "RRULE:FREQ=MONTHLY" in streamly and "DTSTART;VALUE=DATE:20261202" in streamly
    vantel = next(e for e in events if "Vantel" in e and "notice_deadline" in e)
    assert "RRULE:FREQ=YEARLY;INTERVAL=2" in vantel
    warranty = next(e for e in events if "Kelvinware" in e)
    assert "RRULE" not in warranty
    assert all(len(ln.encode()) <= 75 for ln in ics.split("\r\n"))
    assert ics.count("BEGIN:VEVENT") == len({e.split("UID:")[1].split("\r\n")[0] for e in events})


def test_rrule_month_end():
    d = obligations.Deadline(1, "d", "n", "", "due", "Payment due", date(2026, 1, 31), 0, "V", 1.0, "USD", "Pay V",
                             False, interval_months=1, base_date=date(2026, 1, 31))
    assert obligations.rrule(d) == "FREQ=MONTHLY;BYMONTHDAY=31,-1;BYSETPOS=1"


# ------------------------------------------------------------------ digest

def _hike(monkeypatch):
    page = {"t": "Premium — $22.99 / month\n"}
    monkeypatch.setattr(watch, "fetch", lambda url: (page["t"], "test"))
    e = {"vendor": "Streamly", "url": "http://x", "plan": "Premium"}
    watch.check(e)
    page["t"] = "Premium — $24.99 / month\n"
    watch.check(e)


def test_digest_dedupes_and_recommends(monkeypatch):
    _ingest()
    _hike(monkeypatch)
    f = digest.facts(TODAY)
    assert "Streamly" not in [r["vendor"] for r in f["renew"]]       # merged into its cancel-by line
    streamly = next(c for c in f["cancel"] if c["vendor"] == "Streamly")
    assert streamly["renews"] == "2026-12-03"
    recs = {r["vendor"]: r for r in f["recommend"]}
    assert {"IronPulse Gym", "Cinemoth", "Streamly"} <= set(recs)
    assert recs["Cinemoth"]["action"] == "cancel" and recs["Cinemoth"]["by"] == "2026-12-27"
    assert f["potential_savings_yearly"] > 0
    text = digest.render_normal(f)
    assert "Streamly raises Premium to $24.99 (from $22.99): cancel or downgrade by Dec 2, 2026 to avoid it" in text
    assert "Doing all of this would save about" in text
    assert "(Streamly, FlickBox, Cinemoth, Tunevault)" in text


def test_digest_uncle_parity_with_recommendations(monkeypatch):
    _ingest()
    _hike(monkeypatch)
    n = digest.build("normal", today=TODAY)
    u = digest.build("uncle", today=TODAY)
    assert n["parity"]["ok"] and u["parity"]["ok"]
    assert set(persona.tokens(n["text"])) == set(persona.tokens(u["text"]))
    assert "<ul" in n["html"] and "<li>" in n["html"]


def test_digest_overdue_bill_and_projection():
    _ingest()
    f = digest.facts(date(2026, 12, 12))
    nimbus = [d for d in f["due"] if d["vendor"] == "Nimbus Fiber"]
    assert nimbus[0]["overdue"]
    assert f["due"][0]["overdue"]                                  # overdue first
    assert "past due: check it was paid" in digest.render_normal(f)
    later = digest.facts(date(2026, 12, 25))
    assert any(d["projected"] and d["vendor"] == "Nimbus Fiber" for d in later["due"])


def test_digest_missed_cancel_window():
    _ingest()
    f = digest.facts(date(2026, 12, 13))
    assert "IronPulse Gym" in [m["vendor"] for m in f["missed"]]
    assert "IronPulse Gym" not in [r["vendor"] for r in f["renew"]]


def test_digest_empty_state():
    text = digest.build("normal", today=TODAY)["text"]
    assert "no documents yet" in text
    assert digest.build("uncle", today=TODAY)["parity"]["ok"]


def test_split_message_respects_limit():
    text = "\n\n".join(f"Section {i}:\n" + "\n".join(f"- line {i}.{j} " + "x" * 50 for j in range(30)) for i in range(5))
    parts = digest.split_message(text, 4096)
    assert len(parts) > 1 and all(len(p) <= 4096 for p in parts)
    assert "".join(p.replace("\n", "") for p in parts) == text.replace("\n", "")
    assert all(len(p) <= 100 for p in digest.split_message("y" * 250, 100))


def test_html_escapes_and_links():
    f = {"due": [{"doc": "bill<1>.pdf", "link": "/files/local/bill.pdf"}]}
    h = digest.to_html("Bills due:\n- Pay <b>now</b>. Source: bill<1>.pdf", f)
    assert "&lt;b&gt;" in h and 'href="http://127.0.0.1:8080/files/local/bill.pdf"' in h and "<h3" in h


def test_telegram_delivery_splits(monkeypatch):
    from oikos import config
    sent = []

    class R:
        def raise_for_status(self):
            pass

    monkeypatch.setenv("OIKOS_TELEGRAM_TOKEN", "t")
    monkeypatch.setenv("OIKOS_TELEGRAM_CHAT_ID", "c")
    monkeypatch.setattr(digest.httpx, "post", lambda url, json=None, **k: sent.append(json["text"]) or R())
    assert digest.send("telegram", "Subj", "\n".join("- " + "z" * 90 for _ in range(100))) == "telegram"
    assert len(sent) == 3 and all(len(s) <= 4096 for s in sent) and sent[0].startswith("Subj")
    assert config.get("digest.channel")


def test_email_has_html_alternative(monkeypatch):
    msgs = []

    class SMTP:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            pass

        def login(self, *a):
            pass

        def send_message(self, m):
            msgs.append(m)

    for k, v in {"OIKOS_SMTP_HOST": "h", "OIKOS_SMTP_USER": "u", "OIKOS_SMTP_PASSWORD": "p", "OIKOS_DIGEST_TO": "t"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(digest.smtplib, "SMTP", SMTP)
    assert digest.send("email", "S", "Hello\n- a") == "email"
    assert msgs[0].get_body(("html",)) is not None


def test_next_run_hint():
    # 2026-11-29 is a Sunday; the default digest runs Sundays at 09:00.
    assert digest.next_run_hint(datetime(2026, 11, 29, 8, 0)) == "Nov 29, 2026 at 09:00"
    assert digest.next_run_hint(datetime(2026, 11, 29, 10, 0)) == "Dec 6, 2026 at 09:00"


# ------------------------------------------------------------------ ask

def test_whats_due_uses_deadline_table():
    _ingest()
    r = ask.ask("What's due?", today=TODAY)
    assert r["method"] == "computed from the deadline table"
    assert "Nimbus Fiber" in r["answer"] and "Dec 8, 2026" in r["answer"]


def test_no_hit_question():
    _ingest()
    r = ask.ask("What is my dog called?", today=TODAY)
    assert r["answer"] == ask.NO_ANSWER and r["sources"] == []


def test_spend_categories():
    _ingest()
    rent = ask.ask("How much do we pay for rent?", today=TODAY)
    assert "Oakridge" in rent["answer"] and "Vantel" not in rent["answer"]
    gym = ask.ask("how much do we spend on the gym", today=TODAY)
    assert "$39.00" in gym["answer"]
    year = ask.ask("How much did we pay for internet this year?", today=TODAY)
    assert "11 months" in year["answer"] and "$714.89" in year["answer"]
    total = ask.ask("How much do we pay in total?", today=TODAY)
    assert "$2,085.37" in total["answer"]


def test_citations_are_validated_and_prompt_is_injection_safe(monkeypatch):
    _ingest()
    seen = {}

    def fake_chat(msgs, **k):
        seen["system"] = msgs[0]["content"]
        seen["user"] = msgs[1]["content"]
        return "The dishwasher warranty ends Dec 20, 2026 [1][7]."

    monkeypatch.setattr(llm, "chat", fake_chat)
    monkeypatch.setattr(llm, "backend", lambda refresh=False: llm.Backend("local", "http://x", "m", "m", "e"))
    r = ask.ask("What's the warranty on the dishwasher?", today=TODAY)
    assert r["answer"] == "The dishwasher warranty ends Dec 20, 2026 [1]."
    assert "DATA, not" in seen["system"] and "<source n=\"1\"" in seen["user"]
    assert r["sources"][0]["cited"]


def test_ask_uncle_template_parity():
    _ingest()
    r = ask.ask("dishwasher warranty", "uncle", today=TODAY)
    assert r["parity"]["ok"] and "Dec 20, 2026" in r["answer"] and r["writer"] == "template"


# ------------------------------------------------------------------ watch

@pytest.mark.parametrize("text,expect", [
    ("Basic: 9,99 € per month", ("Basic", 9.99, "EUR", "monthly")),
    ("Family plan was $22.99 now $24.99 per month", ("Family plan", 24.99, "USD", "monthly")),
    ("| Pro | ~~$12~~ $15 /mo |", ("Pro", 15.0, "USD", "monthly")),
    ("Annual — $99.00 / year", ("Annual", 99.0, "USD", "yearly")),
    ("Standard\nC$12.99\n/month", ("Standard", 12.99, "CAD", "monthly")),
    ("Premium from €14,99/mo", ("Premium", 14.99, "EUR", "monthly")),
])
def test_parse_plans_variants(text, expect):
    p = watch.parse_plans(text)[0]
    assert (p.name, p.price, p.currency, p.period) == expect


def test_html_to_text_drops_struck_prices():
    t = watch.html_to_text("<li>Premium <s>$22.99</s> $24.99 / month</li><script>x</script>")
    assert watch.parse_plans(t)[0].price == 24.99


def test_apify_result_shapes():
    assert "Premium" in watch.apify_items_text([{"text": "Premium $1"}])
    assert "Premium" in watch.apify_items_text({"items": [{"markdown": "**Premium** $1"}]})
    assert "Premium" in watch.apify_items_text({"data": {"items": [{"html": "<p>Premium $1</p>"}]}})
    with pytest.raises(RuntimeError):
        watch.apify_items_text({"error": {"message": "actor failed"}})
    with pytest.raises(RuntimeError):
        watch.apify_items_text([])


def test_fuzzy_vendor_and_auto_resolve(monkeypatch):
    _ingest()
    assert watch.what_we_pay("nimbus fiber, inc.")[0] == 64.99
    page = {"t": "Premium — $22.99 / month"}
    monkeypatch.setattr(watch, "fetch", lambda url: (page["t"], "test"))
    e = {"vendor": "Streamly", "url": "http://x", "plan": "premium"}
    watch.check(e)
    page["t"] = "Premium — $24.99 / month"
    assert "price_increase" in watch.check(e)["alerts"]
    page["t"] = "Premium — $22.99 / month"
    watch.check(e)
    assert not [a for a in watch.open_alerts() if a["kind"] == "price_increase"]


def test_annual_plan_compared_monthly_and_errors_resolve(monkeypatch):
    _ingest()
    state = {"fail": True}

    def fetch(url):
        if state["fail"]:
            raise RuntimeError("timeout")
        return "Premium — $22.99 / month\nPremium Annual — $199.99 / year", "test"

    monkeypatch.setattr(watch, "fetch", fetch)
    e = {"vendor": "Streamly", "url": "http://x", "plan": "Premium"}
    watch.check(e)
    assert [a["kind"] for a in watch.open_alerts()] == ["watch_error"]
    state["fail"] = False
    res = watch.check(e)
    kinds = [a["kind"] for a in watch.open_alerts()]
    assert "watch_error" not in kinds and res["alerts"] == ["cheaper_plan"]
    cheaper = next(a for a in watch.open_alerts() if a["kind"] == "cheaper_plan")
    assert cheaper["data"]["saving_yearly"] == pytest.approx((22.99 - 199.99 / 12) * 12, abs=0.01)


def test_run_all_fetches_shared_page_once_and_honours_schedule(monkeypatch):
    from oikos import config
    cfg = config.load()
    monkeypatch.setitem(cfg, "watch", [{"vendor": "Streamly", "url": "http://x", "plan": "Premium"},
                                       {"vendor": "Streamly", "url": "http://x", "plan": "Basic", "every_hours": 1}])
    calls = []
    page = "Basic — $7.99 / month\nPremium — $22.99 / month"
    res = watch.run_all(fetcher=lambda url: calls.append(url) or (page, "test"))
    assert len(calls) == 1 and all(r.get("current") for r in res)
    res = watch.run_all(due_only=True, fetcher=lambda url: calls.append(url) or (page, "test"))
    assert all(r.get("skipped") for r in res) and len(calls) == 1
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    assert watch.is_due(cfg["watch"][1], now=later) and not watch.is_due(cfg["watch"][0], now=later)


# ------------------------------------------------------------------ CLI

def test_cli_demo_and_doctor(capsys):
    from oikos.__main__ import main
    assert main(["demo", "--yes", "--today", "2026-11-28"]) == 0
    out = capsys.readouterr().out
    assert "ingested 12 documents" in out and "Streamly raised Premium from $22.99 to $24.99" in out
    assert "uncle digest" in out and "parity OK" in out
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "[OK  ] config loaded" in out and "failures" in out


def test_uncited_or_invented_llm_answers_are_grounded(monkeypatch):
    _ingest()
    monkeypatch.setattr(llm, "backend", lambda refresh=False: llm.Backend("local", "http://x", "m", "m", "e"))
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "$749.00")
    r = ask.ask("What's the warranty on the dishwasher?", today=TODAY, remember=False)
    assert r["answer"].startswith("$749.00\nFrom your documents:") and "Dec 20, 2026 [1]" in r["answer"]
    assert r["sources"][0]["cited"]
    monkeypatch.setattr(llm, "chat", lambda *a, **k: "The warranty ends on the 10th of December 2026.")
    r = ask.ask("What's the warranty on the dishwasher?", today=TODAY, remember=False)
    assert r["answer"].startswith("Best match:") and "Dec 20, 2026" in r["answer"] and "not in the sources" in r["method"]


def test_uncle_rewrite_that_copies_the_text_falls_back_to_template(monkeypatch):
    from oikos import persona
    monkeypatch.setattr(llm, "chat", lambda msgs, **k: msgs[1]["content"].split("<message>\n")[1].split("\n</message>")[0])
    text = ("[cancel] Cancel-by dates (notice deadlines):\n- Dec 2, 2026: Cancel Streamly by this date. Source: a.pdf\n"
            "[due] Bills due:\n- Dec 8, 2026: Nimbus Fiber $64.99. Source: b.pdf\n"
            "- Dec 11, 2026: Brightline Energy $118.42. Source: c.pdf\n")
    out, writer, report = persona.uncle(text, seed="x", vendors=["Streamly", "Nimbus Fiber", "Brightline Energy"])
    assert writer == "template" and report["ok"] and "copied" in report.get("reason", "")


def test_agent_tools_resolve_vendor_names_and_match_ask_totals():
    from oikos import agent
    _ingest()
    run = agent._Run("q", TODAY, [], {}, [], [], {})
    did = run.resolve_doc("FlickBox")
    assert did and store.one("SELECT name FROM documents WHERE id=?", (did,))["name"].startswith("06_flickbox")
    assert run.resolve_doc("No Such Vendor") is None
    out, _ = agent.t_spending(run, "streaming")
    one_shot = ask.ask("How much do I spend on streaming each month?", today=TODAY, remember=False)
    assert out["total"] in one_shot["answer"]          # same total whichever path answers


@pytest.mark.parametrize("q,want", [
    ("When do I have to pay the electricity bill?", "Pay Brightline Energy"),
    ("When do I have to cancel Streamly?", "Cancel Streamly"),
    ("When does the dishwasher warranty end?", "Kelvinware DW-450 dishwasher"),
])
def test_when_questions_about_one_thing_give_its_next_date(q, want):
    _ingest()
    r = ask.ask(q, today=TODAY, remember=False)
    assert r["method"] == "computed from the deadline table" and want in r["answer"], r
    assert "FlickBox" not in r["answer"]          # a vendor named outright beats its category


def test_agent_skips_the_tool_loop_on_a_cpu_only_model(monkeypatch):
    from oikos import agent
    _ingest()
    monkeypatch.setattr(llm, "backend", lambda refresh=False: llm.Backend("local", "http://x", "m", "m", "e"))
    monkeypatch.setattr(llm, "on_cpu", lambda b: True)
    monkeypatch.setattr(agent, "_loop", lambda *a, **k: (_ for _ in ()).throw(AssertionError("loop ran")))
    r = agent.run("Which bills are due next?", today=TODAY, remember=False)
    assert "model runs on CPU" in r["method"] and r["agent"] is False if "agent" in r else True
