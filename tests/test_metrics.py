from casegraph.evaluation.metrics import answer_correct, evidence_metrics, normalize_answer
from casegraph.reasoning.verify import CitedClaim, quote_in_passage, verify_claims


def test_normalize_and_answer_match():
    assert normalize_answer(" Sam Bankman-Fried ") == normalize_answer("sam bankman-fried")
    assert answer_correct("Yes", "yes")
    assert not answer_correct("Yes", "No")


def test_evidence_metrics_hand_computed():
    gold = ["a", "b"]
    retrieved = ["x", "a", "y", "b"]
    m = evidence_metrics(retrieved, gold, k=5)
    assert m.recall_at_k == 1.0
    assert m.precision_at_k == 0.5  # 2 of 4 unique
    assert m.mrr == 0.5  # first gold at rank 2
    assert m.multi_source_coverage == 1.0


def test_verifier_rejects_fabricated_quote():
    claims = [CitedClaim(text="x", document_id="d1", quote="this quote is fake")]
    result = verify_claims(
        claims,
        passages_by_doc={"d1": ["The real passage mentions Acme Corp."]},
        known_document_ids={"d1"},
    )
    assert result.status == "insufficient"
    assert result.rejected[0][1] == "quote_not_in_passage"
    assert quote_in_passage("Acme Corp", "The real passage mentions Acme Corp.")
