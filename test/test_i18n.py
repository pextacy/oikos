import json
import re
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


def _turkishish(m: str) -> str:
    """A stand-in translation: every word changes, placeholders stay."""
    return "Çeviri: " + re.sub(r"(?<![⟦\d])\b([A-Za-z]+)\b", r"\1ş", m)


def _facts(text: str) -> list[str]:
    return re.findall(r"[$€£]\d[\d,.]*\d|\[\d+\]|\b[A-Z][a-z]{2} \d{1,2}, \d{4}", text)


def test_question_in_turkish_gets_a_turkish_answer_with_the_same_facts(monkeypatch):
    _ingest()
    english = ask.ask("How much do I spend on streaming each month?", today=TODAY, remember=False)
    _fake_llm(monkeypatch, _turkishish)
    r = ask.ask("Her ay streaming için ne kadar ödüyorum?", today=TODAY, remember=False)
    assert r["language"]["code"] == "tr" and r["language"]["translated"]
    assert r["answer"].startswith("Çeviri:") and _facts(r["answer"]) == _facts(english["answer"])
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


def test_translation_cleanup(monkeypatch):
    _ingest()
    english = ask.ask("How much do I spend on streaming each month?", today=TODAY, remember=False)
    # echoes the question, wraps a citation placeholder in brackets
    def messy(m: str) -> str:
        return "Her ay streaming için ne kadar ödüyorum?\n" + _turkishish(m)
    _fake_llm(monkeypatch, messy)
    r = ask.ask("Her ay streaming için ne kadar ödüyorum?", today=TODAY, remember=False)
    assert r["language"]["translated"] and r["answer"].startswith("Çeviri:")       # echoed question dropped
    assert _facts(r["answer"]) == _facts(english["answer"])


def test_bracketed_citation_placeholder_is_not_doubled():
    masked, kept = i18n._mask("Due Dec 8, 2026 [1].", [])
    cite = kept.index("[1]") + 1
    out = masked.replace(f"⟦{cite}⟧", f"[⟦{cite}⟧]")
    out = re.sub(r"\[\s*(⟦\d+⟧)\s*\]", r"\1", out)
    assert i18n._unmask(out, kept) == "Due Dec 8, 2026 [1]."


def test_untranslated_reply_is_retried_then_kept_english(monkeypatch):
    _ingest()
    english = ask.ask("How much do I spend on streaming each month?", today=TODAY, remember=False)
    _fake_llm(monkeypatch, lambda m: m)            # hands the English back
    r = ask.ask("Her ay streaming için ne kadar ödüyorum?", today=TODAY, remember=False)
    assert r["answer"] == english["answer"] and not r["language"]["translated"]
