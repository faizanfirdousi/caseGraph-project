"""Graph path (product Ask) and graph build provenance (eval run record)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace as NS

from casegraph.evaluation.runner import read_graph_build_meta
from casegraph.reasoning.incident_ask import collect_graph_path, graph_facts_block
from casegraph.retrieval.protocol import PassageRecord


def _rec(version_id: str, document_id: str) -> PassageRecord:
    return PassageRecord(
        passage_id=f"{version_id}:0",
        version_id=version_id,
        document_id=document_id,
        ordinal=0,
        char_start=0,
        char_end=10,
        text="x",
        publisher="BBC News",
        published_at="2026-12-12",
        corpus="incident",
    )


class _FakeGateway:
    def __init__(self, evidence: dict[str, list]) -> None:
        self._evidence = evidence

    async def relation_evidence(self, rid: str):
        # SelfGraph returns a paginated Page(items=..., next_cursor=...).
        return NS(items=self._evidence.get(rid, []), next_cursor=None)


def _result():
    return NS(
        evidence=[
            NS(kind="passage", id="sv:1:chunk:0", text="..."),
            NS(kind="relation", id="r1", text="Biocanin -[LEADS]-> Prva Iskra"),
            NS(kind="relation", id="r1dup", text="Biocanin -[LEADS]-> Prva Iskra"),
            NS(kind="relation", id="r2", text="Prva Iskra -[LOCATED_IN]-> Baric"),
            NS(kind="relation", id="r3", text="Unseen -[X]-> Doc"),
        ],
        subgraph=NS(
            entities=[
                NS(id="person:b", name="Biocanin", type="Person"),
                NS(id="org:p", name="Prva Iskra", type="Organization"),
            ],
            relations=[NS(id="r1", from_entity="person:b", type="LEADS", to_entity="org:p", event_time=None)],
        ),
    )


def test_collect_graph_path_unwraps_pages_dedups_and_drops_unseen_sources() -> None:
    gw = _FakeGateway(
        {
            "r1": [NS(source_id="v1", quote="general manager, Biocanin")],
            "r1dup": [NS(source_id="v1", quote="general manager, Biocanin")],
            "r2": [NS(source_id="v1", quote="in the town of Baric")],
            # r3's only evidence is a version not visible at this snapshot.
            "r3": [NS(source_id="v-future", quote="later")],
        }
    )
    path = asyncio.run(collect_graph_path(gw, _result(), records=[_rec("v1", "d1")]))
    assert [f["relation_id"] for f in path] == ["r1", "r2"]
    first = path[0]
    assert first["from"] == {"id": "person:b", "name": "Biocanin", "type": "Person"}
    assert first["type"] == "LEADS"
    assert first["sources"][0]["document_id"] == "d1"
    assert first["sources"][0]["quote"] == "general manager, Biocanin"
    block = graph_facts_block(path)
    assert "cite only verbatim passage quotes" in block
    assert "Biocanin -[LEADS]-> Prva Iskra (source: BBC News, 2026-12-12)" in block


def test_collect_graph_path_handles_missing_result() -> None:
    assert asyncio.run(collect_graph_path(_FakeGateway({}), None, records=[])) == []
    assert graph_facts_block([]) == ""


def test_read_graph_build_meta(tmp_path) -> None:
    sm = tmp_path / "source_map.json"
    sm.write_text("{}")
    assert read_graph_build_meta(sm) is None
    (tmp_path / "source_map_meta.json").write_text(json.dumps({"extraction": "regex", "backend": "kuzu"}))
    assert read_graph_build_meta(sm) == {"extraction": "regex", "backend": "kuzu"}


def test_system_h_counts_graph_facts_inside_the_shared_budget() -> None:
    from casegraph.evaluation.product_system import ProductRetriever, QueryCapturingGateway, pack_product
    from casegraph.retrieval.packer import pack_candidates
    from casegraph.retrieval.protocol import PassageCandidate

    cands = [
        PassageCandidate(
            document_id=f"d{i}", version_id=f"v{i}", passage_id=f"v{i}:0", text="word " * 400,
            score=1.0 / (i + 1), publisher="P", published_at="2023-10-01", system="G",
        )
        for i in range(5)
    ]
    gw = _FakeGateway({"r1": [NS(source_id="v1", quote="q")], "r2": [NS(source_id="v1", quote="q")]})
    capturing = QueryCapturingGateway(gw)
    capturing.by_query["q?"] = _result()
    retr = ProductRetriever(None, capturing, [_rec("v1", "d1")], include_facts=True)  # ablation H
    budget = 1200
    packed = asyncio.run(
        pack_product(retr, "q?", cands, budget_tokens=budget, include_header=True,
                     origin_by_document={}, max_documents=5)
    )
    baseline = pack_candidates(cands, budget_tokens=budget, include_header=True,
                               origin_by_document={}, max_documents=5)
    assert "GRAPH FACTS" in packed.context_text
    assert packed.extras["graph_fact_tokens"] > 0
    # Passages are trimmed so passages + facts never exceed the budget A-F get.
    assert packed.token_estimate <= max(budget, baseline.token_estimate)
    assert len(packed.passages) <= len(baseline.passages)


def test_free_tier_embedder_batches_stay_under_token_cap() -> None:
    from casegraph.retrieval.vector import LitellmEmbedder

    emb = LitellmEmbedder("gemini/x", cache=None, batch_size=100, tokens_per_minute=30_000)  # type: ignore[arg-type]
    texts = ["a" * 2000] * 250  # ~667 est. tokens each
    batches = emb._batches(list(range(250)), texts)
    assert sum(len(b) for b in batches) == 250
    for b in batches:
        assert len(b) <= 100
        assert sum(len(texts[i]) // 3 + 1 for i in b) <= 24_000


def test_local_embedder_uses_query_instruction_and_separate_cache(tmp_path) -> None:
    import numpy as np

    from casegraph.retrieval.vector import LocalEmbedder, make_embedder
    from casegraph.storage.cache import DiskCache

    class _Engine:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def passage_embed(self, texts, batch_size=64):
            self.calls.append("passage")
            return [np.array([1.0, 0.0]) for _ in texts]

        def query_embed(self, texts):
            self.calls.append("query")
            return [np.array([0.0, 1.0]) for _ in texts]

    emb = make_embedder(DiskCache(tmp_path), embedder="local/BAAI/bge-base-en-v1.5")
    assert isinstance(emb, LocalEmbedder)  # no API key required
    eng = _Engine()
    emb._impl = eng
    p = emb.encode(["same text"])
    q = emb.encode_query(["same text"])
    assert eng.calls == ["passage", "query"]
    assert not np.allclose(p, q)  # query and passage vectors are cached separately
    emb.encode(["same text"])
    assert eng.calls == ["passage", "query"]  # second passage call served from cache


def test_system_g_product_config_sends_no_graph_facts_to_the_model() -> None:
    from casegraph.evaluation.product_system import ProductRetriever, QueryCapturingGateway
    from casegraph.reasoning.incident_ask import INCLUDE_GRAPH_FACTS_IN_PROMPT

    capturing = QueryCapturingGateway(_FakeGateway({"r1": [NS(source_id="v1", quote="q")]}))
    capturing.by_query["q?"] = _result()
    retr = ProductRetriever(None, capturing, [_rec("v1", "d1")])
    assert asyncio.run(retr.facts_block("q?")) == ""
    assert INCLUDE_GRAPH_FACTS_IN_PROMPT is False
