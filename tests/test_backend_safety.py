"""Phase 0 backend safety: source verification and report-header honesty."""

from __future__ import annotations

import pytest

from casegraph.evaluation.report import render_report
from casegraph.graph.gateway import GatewayConfig, GraphGateway, GraphSourceError


@pytest.mark.asyncio
async def test_verify_sources_passes_when_present_and_aborts_when_missing(tmp_path):
    cfg = GatewayConfig(
        backend="kuzu",
        kuzu_path=str(tmp_path / "g.kuzu"),
        namespace="test-verify",
    )
    async with GraphGateway(cfg) as gw:
        await gw.insert_text(
            "Acme acquired Beta Labs.",
            source_id="ver-present",
            metadata={"publisher": "Demo"},
        )
        # The map's *values* are CaseGraph version ids == the graph's source ids.
        assert await gw.verify_sources({"sv:abc": "ver-present"}) == {"missing": [], "extra": []}

        # A source the graph does not contain must abort loudly.
        with pytest.raises(GraphSourceError) as excinfo:
            await gw.verify_sources({"sv:abc": "ver-present", "sv:def": "ver-absent"})
        assert "ver-absent" in str(excinfo.value)
        assert gw.backend == "kuzu"
        assert str(tmp_path) in gw.graph_description


def _meta(**overrides) -> dict:
    base = {
        "run_id": "R",
        "split": "dev",
        "systems": ["A"],
        "n_questions": 1,
        "model": "mock",
        "embedder": "hashing-256",
        "config_hash": "deadbeef",
        "git_sha": "abc1234",
        "created_at": "now",
        "backend": "kuzu",
        "graph": "data/graphs/dev.kuzu",
        "extraction": "regex",
        "answer_mode": "mock",
        "source_map_hash": "cafe",
        "non_default": ["answerer=mock (extractive stub, not an LLM)"],
    }
    base.update(overrides)
    return base


def test_report_header_names_components_and_flags_non_default():
    data = {
        "meta": _meta(),
        "overall": {"A": {"n": 1, "accuracy": (1.0, 1.0, 1.0)}},
        "by_type": {"null_query": {"A": {"n": 1, "accuracy": (1.0, 1.0, 1.0)}}},
    }
    text = render_report(data)
    assert "Backend: `kuzu`" in text
    assert "data/graphs/dev.kuzu" in text
    assert "Extraction: `regex`" in text and "answerer: `mock`" in text
    assert "NOT RESULTS" in text


def test_report_header_without_non_default_is_clean():
    data = {
        "meta": _meta(non_default=[], answer_mode="llm", embedder="text-embedding-3-small"),
        "overall": {"A": {"n": 1, "accuracy": (1.0, 1.0, 1.0)}},
        "by_type": {"null_query": {"A": {"n": 1, "accuracy": (1.0, 1.0, 1.0)}}},
    }
    text = render_report(data)
    assert "NOT RESULTS" not in text
