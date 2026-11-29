from datetime import date

from oikos import evaluate, extract


def test_schema_normalises_llm_output():
    x = extract.Extraction.model_validate({
        "doc_type": "Invoice", "vendor": "Nimbus Fiber", "amount": {"value": "$1,284.00", "currency": "$"},
        "period": "annual", "dates": {"due": "December 8, 2026", "renewal": "null", "issued": "garbage"},
        "auto_renew": "yes", "notice_period_days": "30 days", "account_last4": "4401 2287 9931 5520",
        "confidence": 85,
    })
    assert x.doc_type == "bill"
    assert x.amount.value == 1284.0 and x.amount.currency == "USD"
    assert x.period == "yearly"
    assert x.dates.due == date(2026, 12, 8) and x.dates.renewal is None and x.dates.issued is None
    assert x.auto_renew is True and x.notice_period_days == 30
    assert x.account_last4 == "5520"
    assert x.confidence == 0.85


def test_notice_deadline_is_computed_not_trusted():
    x = extract.Extraction.model_validate({
        "doc_type": "contract", "vendor": "Vantel Mobile", "auto_renew": True, "notice_period_days": 30,
        "dates": {"renewal": "2027-01-15", "notice_deadline": "2020-01-01"}})
    assert x.dates.notice_deadline == date(2026, 12, 16)


def test_notice_deadline_crosses_month_and_year():
    x = extract.Extraction.model_validate({"doc_type": "contract", "vendor": "V", "notice_period_days": 60,
                                           "dates": {"renewal": "2027-05-31"}})
    assert x.dates.notice_deadline == date(2027, 4, 1)
    y = extract.Extraction.model_validate({"doc_type": "policy", "vendor": "V", "notice_period_days": 21,
                                           "dates": {"renewal": "2027-01-04"}})
    assert y.dates.notice_deadline == date(2026, 12, 14)


def test_notice_deadline_uses_end_only_when_auto_renewing():
    base = {"doc_type": "contract", "vendor": "V", "notice_period_days": 10, "dates": {"end": "2027-01-11"}}
    assert extract.Extraction.model_validate({**base, "auto_renew": True}).dates.notice_deadline == date(2027, 1, 1)
    assert extract.Extraction.model_validate({**base, "auto_renew": False}).dates.notice_deadline is None


def test_review_flags():
    x = extract.Extraction.model_validate({"doc_type": "bill", "vendor": "", "confidence": 0.3})
    reasons = extract.review_reasons(x)
    assert any("confidence" in r for r in reasons)
    assert any("due" in r for r in reasons)
    assert any("vendor" in r for r in reasons)


def test_mask_numbers_keeps_last4_and_dates():
    out = extract.mask_numbers("Account number: 4401 2287 9931 5520 on 20261208")
    assert "4401" not in out and "5520" in out and "20261208" in out


def test_heuristic_accuracy_on_samples_meets_goal():
    r = evaluate.run(use_llm=False)
    assert r["key_date_accuracy"] >= 0.9, r


def test_llm_answer_is_merged_with_heuristic(monkeypatch):
    from oikos import llm
    monkeypatch.setattr(llm, "backend", lambda refresh=False: llm.Backend("local", "x", "m", "m", "e"))
    monkeypatch.setattr(llm, "chat", lambda *a, **k: '{"doc_type":"warranty","vendor":"Kelvinware Appliances",'
                                                      '"dates":{"warranty_end":null},"confidence":0.9}')
    text = "Kelvinware Appliances - Warranty\nWarranty expires: December 20, 2026\n"
    x, label = extract.extract(text)
    assert label == "ollama-local:m"
    assert x.dates.warranty_end == date(2026, 12, 20)  # filled from the regex pass


# ------------------------------------------------------------------ international formats

import pytest


@pytest.mark.parametrize("raw,want", [
    ("2026-12-08", date(2026, 12, 8)), ("2026/12/08", date(2026, 12, 8)),
    ("8 December 2026", date(2026, 12, 8)), ("Dec 8, 2026", date(2026, 12, 8)),
    ("Tuesday, December 8th, 2026", date(2026, 12, 8)), ("08.12.2026", date(2026, 12, 8)),
    ("8. Dezember 2026", date(2026, 12, 8)), ("8 März 2027", date(2027, 3, 8)),
    ("1er janvier 2027", date(2027, 1, 1)), ("8 décembre 2026", date(2026, 12, 8)),
    ("8 de diciembre de 2026", date(2026, 12, 8)), ("8 dicembre 2026", date(2026, 12, 8)),
    ("8 de dezembro de 2026", date(2026, 12, 8)), ("8 maart 2027", date(2027, 3, 8)),
    ("25/12/2026", date(2026, 12, 25)), ("12/25/2026", date(2026, 12, 25)),
])
def test_parse_date_international(raw, want):
    assert extract.parse_date(raw) == want


def test_ambiguous_slash_dates_follow_order():
    assert extract.parse_date("03/04/2026", order="DMY") == date(2026, 4, 3)
    assert extract.parse_date("03/04/2026", order="MDY") == date(2026, 3, 4)


@pytest.mark.parametrize("raw,value,cur", [
    ("$1,284.00", 1284.0, "USD"), ("1.234,56 €", 1234.56, "EUR"), ("€ 9,99", 9.99, "EUR"),
    ("£1,234.56", 1234.56, "GBP"), ("¥1,490", 1490.0, "JPY"), ("₹2,499.00", 2499.0, "INR"),
    ("₹1,24,999", 124999.0, "INR"), ("C$89.50", 89.5, "CAD"), ("A$12.00", 12.0, "AUD"),
    ("R$ 1.234,56", 1234.56, "BRL"), ("CHF 1'234.50", 1234.5, "CHF"), ("199,00 kr", 199.0, "SEK"),
    ("49,99 zł", 49.99, "PLN"), ("USD 64.99", 64.99, "USD"), ("12,50 EUR", 12.5, "EUR"),
])
def test_amounts_any_currency(raw, value, cur):
    found = extract.find_amounts(f"Total: {raw} today")
    assert found and found[0] == (cur, value), found
    assert extract.parse_amount(raw) == value


def test_currency_codes_normalise():
    for raw, want in (("€", "EUR"), ("eur", "EUR"), ("Euro", "EUR"), ("C$", "CAD"), ("£", "GBP"), ("JPY", "JPY")):
        assert extract.currency_code(raw) == want
    assert extract.Amount(value=1, currency="₹").currency == "INR"


def test_mask_iban_card_and_ids():
    text = ("IBAN: DE89 3704 0044 0532 0130 00\nGB IBAN GB82WEST12345698765432\n"
            "Card 4111 1111 1111 1111\nSSN 123-45-6789\nDue 08-12-2026, ref 20261208, total 1.234,56 €")
    out = extract.mask_numbers(text)
    assert "3704" not in out and "DE••••3000" in out
    assert "GB••••5432" in out and "WEST1234" not in out
    assert "4111 1111" not in out and "••••1111" in out
    assert "123-45" not in out and "••••6789" in out
    assert "08-12-2026" in out and "20261208" in out and "1.234,56 €" in out


def test_iban_and_luhn_validators():
    assert extract.iban_valid("DE89370400440532013000")
    assert extract.iban_valid("FR14 2004 1010 0505 0001 3M02 606")
    assert not extract.iban_valid("DE00370400440532013000")
    assert extract.luhn_valid("4111111111111111") and not extract.luhn_valid("4111111111111112")


def test_no_turkey_special_cases_left():
    import inspect
    src = inspect.getsource(extract)
    import re
    for word in ("Aralık", "ocak", "fatura tarihi", "son ödeme", '"TL"', r"\bTRY\b", "₺"):
        assert not re.search(word, src), word


# ------------------------------------------------------------------ weak models (qwen2.5:0.5b on the samples)

def _weak_model(monkeypatch, reply: str):
    from oikos import llm
    monkeypatch.setattr(llm, "backend", lambda refresh=False: llm.Backend("local", "x", "m", "m", "e"))
    monkeypatch.setattr(llm, "chat", lambda *a, **k: reply)


def test_weak_model_copies_dates_and_footer_name(monkeypatch):
    # The pattern a 0.5B model produced: one date stamped into every field, the footer's name as vendor,
    # a guessed currency and a default 30-day notice.
    _weak_model(monkeypatch, '{"doc_type":"subscription","vendor":"Oikos","amount":{"value":749,"currency":"EUR"},'
                             '"period":"yearly","dates":{"issued":"2024-12-20","due":"2024-12-20",'
                             '"renewal":"2024-12-20","warranty_end":"2024-12-20"},"notice_period_days":30,'
                             '"confidence":0.9}')
    text = ("Kelvinware Appliances - Limited Warranty Certificate\nIssued by: Kelvinware Appliances\n"
            "Product: Kelvinware DW-450 dishwasher\nPurchase date: December 20, 2024\nPurchase price: $749.00\n"
            "This product is covered for 24 months from the purchase date.\n"
            "SYNTHETIC SAMPLE DOCUMENT for the Oikos demo. Fictional vendor and customer.\n")
    x, _ = extract.extract(text)
    assert x.vendor == "Kelvinware Appliances" and x.doc_type == "warranty"
    assert x.amount.currency == "USD"
    assert x.dates.warranty_end == date(2026, 12, 20)
    assert x.dates.due is None and x.dates.renewal is None and x.notice_period_days is None


def test_labelled_values_beat_the_model_when_both_are_in_the_text(monkeypatch):
    _weak_model(monkeypatch, '{"doc_type":"contract","vendor":"Vantel Mobile","amount":{"value":55},'
                             '"dates":{"renewal":"2025-01-15"},"notice_period_days":60,"confidence":0.9}')
    text = ("Vantel Mobile - Service Contract\nStart date: January 15, 2025\nMonthly fee: $45.00 per month\n"
            "Activation fee: $55.00\nRenewal date: January 15, 2027\n"
            "Auto-renews unless cancelled with 30 days' notice before the renewal date.\n")
    x, _ = extract.extract(text)
    assert x.dates.renewal == date(2027, 1, 15) and x.amount.value == 45.0 and x.notice_period_days == 30
    assert x.dates.notice_deadline == date(2026, 12, 16)


def test_model_dates_in_a_document_without_dates_are_dropped(monkeypatch):
    _weak_model(monkeypatch, '{"doc_type":"bill","vendor":"Northpeak Storage","amount":{"value":89},'
                             '"dates":{"due":"2026-03-31"},"confidence":0.9}')
    text = "Northpeak Storage - Invoice\nVendor: Northpeak Storage\nAmount due: $89.00\n"
    x, _ = extract.extract(text)
    assert x.dates.due is None
    reasons = extract.review_reasons(x)
    assert "missing due date" in reasons and not any(r.startswith("model's") for r in reasons)
