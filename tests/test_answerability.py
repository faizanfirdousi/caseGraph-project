from casegraph.reasoning.answerability import AnswerabilityGate, significant_terms
from casegraph.retrieval.packer import PackedContext, PackedPassage


def _pack(text: str) -> PackedContext:
    passage = PackedPassage(
        document_id="d1",
        version_id="v1",
        passage_id="p1",
        text=text,
        header="[publisher=Wire | published_at=2023-01-01 | document_id=d1]",
        score=1.0,
        publisher="Wire",
        published_at="2023-01-01",
        system="A",
    )
    return PackedContext(
        passages=[passage],
        document_ids=["d1"],
        token_estimate=10,
        truncated=False,
        context_text=f"[1] {text}",
    )


def test_significant_terms_drops_stopwords_and_short_tokens():
    terms = significant_terms("What did Acme acquire in 2023 and why?")
    assert "Acme" in terms
    assert "acquire" in terms
    assert "what" not in [t.lower() for t in terms]
    assert "and" not in [t.lower() for t in terms]


def test_gate_flags_ungrounded_question():
    gate = AnswerabilityGate(enabled=True, max_missing=1)
    report = gate.evaluate("What did Acme acquire?", _pack("Unrelated weather content here."))
    assert report.insufficient is True
    assert report.missing


def test_gate_passes_when_grounded():
    gate = AnswerabilityGate(enabled=True, max_missing=1)
    report = gate.evaluate("What did Acme acquire?", _pack("Acme did acquire Beta Labs today."))
    assert report.insufficient is False


def test_gate_disabled_is_noop():
    gate = AnswerabilityGate(enabled=False)
    report = gate.evaluate("Anything at all", _pack(""))
    assert report.insufficient is False


def test_gate_flags_empty_pack():
    gate = AnswerabilityGate(enabled=True)
    packed = PackedContext(passages=[], document_ids=[], token_estimate=0, truncated=False, context_text="")
    report = gate.evaluate("What did Acme acquire?", packed)
    assert report.insufficient is True
    assert "empty pack" in report.reasons
