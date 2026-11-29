import json
from datetime import date

from oikos import ask, i18n, llm

from test_logic import TODAY, _ingest


def test_looks_english():
    assert i18n.looks_english("What's the warranty on the dishwasher?")
    assert i18n.looks_english("When is my next bill due")
    assert not i18n.looks_english("Bulaşık makinesinin garantisi ne zaman bitiyor?")
    assert not i18n.looks_english("Wann muss ich Streamly kündigen?")
    assert not i18n.looks_english("食洗機の保証はいつまで？")
    assert not i18n.looks_english("cuanto pago por streaming al mes")


def test_mask_keeps_every_fact():
    text = ("For streaming you pay about $60.96 a month (Streamly $22.99/mo [1], FlickBox €11.99 [2]); "
            "cancel by Dec 2, 2026, 30 days before. See 05_streamly_subscription.pdf")
    masked, kept = i18n._mask(text, ["Streamly", "FlickBox"])
    for fact in ("$60.96", "$22.99", "€11.99", "[1]", "[2]", "Dec 2, 2026", "30", "Streamly", "FlickBox",
                 "05_streamly_subscription.pdf"):
        assert fact in kept, fact
    assert "$" not in masked and "Dec" not in masked and "Streamly" not in masked
    assert i18n._unmask(masked, kept) == text
    assert i18n._unmask(masked.replace("⟦1⟧", "", 1), kept) is None          # dropped fact -> rejected


def _fake_llm(monkeypatch, translate):
    monkeypatch.setattr(llm, "backend", lambda refresh=False: llm.Backend("local", "http://x", "m", "m", "e"))

    def chat(msgs, **k):
        sys_ = msgs[0]["content"]
        if "detect the language" in sys_:
            return json.dumps({"language": "Turkish", "code": "tr",
                               "english": "How much do I spend on streaming each month?"})
        if sys_.startswith("Translate the message"):
            return translate(msgs[-1]["content"] if msgs[-1]["role"] == "user" and "⟦" in msgs[-1]["content"]
                             else msgs[1]["content"])
        return None
    monkeypatch.setattr(llm, "chat", chat)


def test_question_in_turkish_gets_a_turkish_answer_with_the_same_facts(monkeypatch):
    _ingest()
    english = ask.ask("How much do I spend on streaming each month?", today=TODAY, remember=False)
    _fake_llm(monkeypatch, lambda m: "Çeviri: " + m)
    r = ask.ask("Her ay streaming için ne kadar ödüyorum?", today=TODAY, remember=False)
    assert r["language"]["code"] == "tr" and r["language"]["translated"]
    assert r["answer"] == "Çeviri: " + english["answer"]          # every amount and [n] restored verbatim
    assert "translated to Turkish" in r["method"]


def test_translation_that_drops_a_fact_falls_back_to_english(monkeypatch):
    _ingest()
    english = ask.ask("How much do I spend on streaming each month?", today=TODAY, remember=False)
    _fake_llm(monkeypatch, lambda m: m.replace("⟦1⟧", "bir şey"))
    r = ask.ask("Her ay streaming için ne kadar ödüyorum?", today=TODAY, remember=False)
    assert r["answer"] == english["answer"] and not r["language"]["translated"]


def test_english_questions_never_call_the_model_for_translation(monkeypatch):
    _ingest()
    calls = []
    monkeypatch.setattr(llm, "backend", lambda refresh=False: llm.Backend("local", "http://x", "m", "m", "e"))
    monkeypatch.setattr(llm, "chat", lambda msgs, **k: calls.append(msgs[0]["content"][:30]) or None)
    r = ask.ask("Which bills are due next?", today=TODAY, remember=False)
    assert "language" not in r and not any("detect the language" in c for c in calls)
