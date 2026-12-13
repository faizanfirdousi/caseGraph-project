from casegraph.retrieval.packer import estimate_tokens, pack_candidates
from casegraph.retrieval.protocol import PassageCandidate


def _cand(doc: str, score: float, text: str | None = None) -> PassageCandidate:
    return PassageCandidate(
        document_id=doc,
        version_id=f"v-{doc}",
        passage_id=f"p-{doc}-{score}",
        text=text or ("word " * 50),
        score=score,
        publisher="Wire",
        published_at="2023-01-01",
        system="A",
    )


def test_packer_round_robin_and_budget():
    cands = [
        _cand("d1", 1.0),
        _cand("d1", 0.9),
        _cand("d2", 0.8),
        _cand("d3", 0.7),
    ]
    packed = pack_candidates(cands, budget_tokens=80, include_header=True)
    # Round-robin should not dump both d1 passages first exclusively if budget allows others.
    assert packed.document_ids[0] == "d1"
    assert "d2" in packed.document_ids or packed.truncated
    assert packed.token_estimate <= 80 or len(packed.passages) == 1
    assert estimate_tokens(packed.context_text) >= 1


def test_packer_collapses_near_duplicates():
    cands = [_cand("copy", 0.9), _cand("origin", 1.0)]
    packed = pack_candidates(
        cands,
        budget_tokens=4000,
        origin_by_document={"copy": "origin"},
    )
    assert packed.document_ids == ["origin"]
