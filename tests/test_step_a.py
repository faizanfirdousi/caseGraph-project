"""Tests for Step A comparability, D/F candidate reuse, diagnostics, and citation metrics."""

from __future__ import annotations

import math

from casegraph.evaluation.report import render_report
from casegraph.evaluation.runner import CachedRetriever, QueryResult, _agg
from casegraph.retrieval.fusion import FusionRetriever, by_document
from casegraph.retrieval.packer import pack_candidates
from casegraph.retrieval.protocol import PassageCandidate, RetrievalRequest


def _cand(doc: str, passage: str, score: float) -> PassageCandidate:
    return PassageCandidate(
        document_id=doc,
        version_id=f"v-{doc}",
        passage_id=passage,
        text=f"Evidence text for {doc} / {passage}.",
        score=score,
        publisher="Wire",
        published_at="2023-10-01",
        system="A",
    )


def test_packer_caps_at_k_documents_and_preserves_round_robin() -> None:
    cands = [
        _cand("d1", "d1-p1", 10.0),
        _cand("d1", "d1-p2", 9.0),
        _cand("d2", "d2-p1", 8.0),
        _cand("d3", "d3-p1", 7.0),
        _cand("d4", "d4-p1", 6.0),
        _cand("d5", "d5-p1", 5.0),
        _cand("d6", "d6-p1", 4.0),
    ]
    packed = pack_candidates(cands, budget_tokens=4000, max_documents=5)
    unique_docs = list(dict.fromkeys(packed.document_ids))
    assert unique_docs == ["d1", "d2", "d3", "d4", "d5"]
    assert "d6" not in unique_docs
    # Round-robin puts d1-p1 first, d2-p1..d5-p1 before d1-p2.
    assert packed.passages[0].passage_id == "d1-p1"
    assert packed.passages[-1].passage_id == "d1-p2"


async def test_cached_retriever_reuses_d_candidates_for_f() -> None:
    calls = 0

    class FakeGraph:
        system_id = "D"

        async def retrieve(self, request: RetrievalRequest) -> list[PassageCandidate]:
            nonlocal calls
            calls += 1
            return [_cand("d1", "d1-p1", 1.0)]

    class FakeVec:
        system_id = "B"

        async def retrieve(self, request: RetrievalRequest) -> list[PassageCandidate]:
            return [_cand("d2", "d2-p1", 1.0)]

    shared_d = CachedRetriever(FakeGraph())
    fusion_f = FusionRetriever("F", [FakeVec(), shared_d], k=60, key=by_document)
    req = RetrievalRequest(query="who acquired whom?", query_id="q1", top_k=10)

    d_res = await shared_d.retrieve(req)
    f_res = await fusion_f.retrieve(req)
    assert calls == 1
    assert len(d_res) == 1
    assert {c.document_id for c in f_res} == {"d1", "d2"}


def test_agg_citation_metrics_non_vacuous_and_abstention_separate() -> None:
    rows = [
        QueryResult(
            run_id="r1",
            query_id="q1",
            system="A",
            query_type="inference_query",
            correct=0,
            recall_at_5=1.0,
            precision_at_5=0.5,
            mrr=1.0,
            multi_source=None,
            citation_precision=None,
            citations_made=0,
            abstained=1,
            is_null=0,
            answer="Insufficient information.",
            status="insufficient",
            gold_documents=["d1"],
            retrieved_documents=["d1"],
            latency_ms=10.0,
            cost_usd=0.001,
            context_hash="abc",
        ),
        QueryResult(
            run_id="r1",
            query_id="q2",
            system="A",
            query_type="null_query",
            correct=1,
            recall_at_5=0.0,
            precision_at_5=0.0,
            mrr=0.0,
            multi_source=None,
            citation_precision=None,
            citations_made=0,
            abstained=1,
            is_null=1,
            answer="Insufficient information.",
            status="insufficient",
            gold_documents=[],
            retrieved_documents=[],
            latency_ms=5.0,
            cost_usd=0.0,
            context_hash="def",
        ),
    ]
    agg = _agg(rows)
    assert agg["citations_made"] == 0
    assert math.isnan(agg["citation_precision"][0])
    assert agg["abstention_rate"] == 1.0


def test_report_renders_diagnostics_separately() -> None:
    sample_agg = {
        "accuracy": (0.8, 0.7, 0.9),
        "recall_at_5": (0.9, 0.8, 1.0),
        "precision_at_5": (0.5, 0.4, 0.6),
        "mrr": (0.85, 0.75, 0.95),
        "multi_source": (0.7, 0.5, 0.9),
        "citation_precision": (0.95, 0.9, 1.0),
        "citations_made": 40,
        "abstention_rate": 0.25,
        "null_recall": 1.0,
        "null_precision": 1.0,
        "latency_p50": 10.0,
        "latency_p95": 20.0,
        "cost_mean": 0.001,
    }
    md = render_report(
        {
            "meta": {
                "run_id": "test-run",
                "split": "dev",
                "systems": ["A"],
                "n_questions": 100,
                "pack_k": 5,
                "backend": "kuzu",
                "graph": "n/a",
                "extraction": "llm",
                "answer_mode": "llm",
                "embedder": "text-embedding-3-small",
                "model": "gpt-4o-mini",
                "config_hash": "abcd1234",
                "source_map_hash": None,
                "git_sha": "1234567",
                "git_dirty": False,
                "created_at": "2026-12-13T18:00:00+00:00",
                "non_default": [],
            },
            "overall": {"A": sample_agg},
            "by_type": {"inference_query": {"A": sample_agg}},
            "diagnostics": {
                "overall": {"ORACLE": sample_agg, "ALWAYS-ABSTAIN": sample_agg},
                "by_type": {"inference_query": {"ORACLE": sample_agg, "ALWAYS-ABSTAIN": sample_agg}},
            },
        }
    )
    assert "Diagnostics (diagnostic, not a system — excluded from rankings)" in md
    assert "| ORACLE |" in md
    assert "| ALWAYS-ABSTAIN |" in md

