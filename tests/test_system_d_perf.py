"""Regression tests for System D read caching and lossless speedup."""

from __future__ import annotations

import pytest

from casegraph.graph.gateway import _FAST_CTX, GatewayConfig, GraphGateway
from casegraph.retrieval.graph import GraphRetriever
from casegraph.retrieval.protocol import PassageRecord, RetrievalRequest

DOCS = [
    (
        "doc-1",
        "ver-1",
        "Jane Doe, CEO of Acme Corp, announced that Acme acquired Beta Labs for $120 million in 2023.",
        {
            "entities": [
                {"type": "Person", "name": "Jane Doe"},
                {"type": "Organization", "name": "Acme Corp"},
                {"type": "Organization", "name": "Beta Labs"},
            ],
            "relations": [
                {
                    "from_entity": "person:jane doe",
                    "type": "LEADS",
                    "to_entity": "organization:acme",
                    "evidence": [{"quote": "Jane Doe, CEO of Acme Corp"}],
                },
                {
                    "from_entity": "organization:acme",
                    "type": "ACQUIRED",
                    "to_entity": "organization:beta labs",
                    "evidence": [{"quote": "Acme acquired Beta Labs for $120 million"}],
                },
            ],
        },
    ),
    (
        "doc-2",
        "ver-2",
        "Beta Labs previously partnered with Gamma Systems on cloud analytics software in 2022.",
        {
            "entities": [
                {"type": "Organization", "name": "Beta Labs"},
                {"type": "Organization", "name": "Gamma Systems"},
            ],
            "relations": [
                {
                    "from_entity": "organization:beta labs",
                    "type": "PARTNERED_WITH",
                    "to_entity": "organization:gamma systems",
                    "evidence": [{"quote": "Beta Labs previously partnered with Gamma Systems"}],
                }
            ],
        },
    ),
    (
        "doc-3",
        "ver-3",
        "Gamma Systems opened an engineering office in Austin led by Marcus Lee.",
        {
            "entities": [
                {"type": "Organization", "name": "Gamma Systems"},
                {"type": "Person", "name": "Marcus Lee"},
            ],
            "relations": [
                {
                    "from_entity": "person:marcus lee",
                    "type": "LEADS",
                    "to_entity": "organization:gamma systems",
                    "evidence": [{"quote": "led by Marcus Lee"}],
                }
            ],
        },
    ),
]


def _make_records(items: list[tuple[str, str, str, dict]]) -> list[PassageRecord]:
    return [
        PassageRecord(
            passage_id=f"p-{idx}",
            version_id=vid,
            document_id=did,
            ordinal=0,
            char_start=0,
            char_end=len(text),
            text=text,
            publisher="Wire",
            published_at="2023-09-28T12:00:00",
            corpus="test",
        )
        for idx, (did, vid, text, _facts) in enumerate(items, 1)
    ]


@pytest.mark.asyncio
async def test_cached_retrieve_matches_uncached_candidates_and_scores(tmp_path) -> None:
    cfg = GatewayConfig(
        backend="kuzu",
        kuzu_path=str(tmp_path / "parity.kuzu"),
        namespace="parity",
        kuzu_buffer_mb=64,
    )
    records = _make_records(DOCS)
    async with GraphGateway(cfg) as gw:
        for _did, vid, text, facts in DOCS:
            await gw.insert_text(text, source_id=vid, metadata={"publisher": "Wire"}, facts=facts)

        source_map = {vid: vid for _did, vid, _text, _facts in DOCS}
        ret = GraphRetriever(gw, records, source_map=source_map, depth=2)
        queries = [
            "Who leads Acme Corp?",
            "Which company did Acme acquire and who partnered with Beta Labs?",
            "Who leads Gamma Systems in Austin?",
            "Unrelated query with no matching entity",
        ]

        # Collect baseline directly on unwrapped inner store and without _FAST_CTX.
        cached_store = gw._cached_store
        fast_cache = gw._fast_cache
        assert cached_store is not None and fast_cache is not None
        uncached: list[list[tuple]] = []
        gw._graph.store = cached_store._inner
        gw._cached_store = None
        gw._fast_cache = None
        tok = _FAST_CTX.set(None)
        try:
            for idx, q in enumerate(queries):
                cands = await ret.retrieve(RetrievalRequest(query_id=f"u{idx}", query=q))
                uncached.append(
                    [(c.document_id, c.version_id, c.passage_id, round(c.score, 12), c.hop, c.path) for c in cands]
                )
        finally:
            _FAST_CTX.reset(tok)
            gw._cached_store = cached_store
            gw._fast_cache = fast_cache
            gw._graph.store = cached_store

        # Collect cached across two full passes (warm + warmer).
        for run_idx in range(2):
            for idx, q in enumerate(queries):
                cands = await ret.retrieve(RetrievalRequest(query_id=f"c{run_idx}-{idx}", query=q))
                got = [(c.document_id, c.version_id, c.passage_id, round(c.score, 12), c.hop, c.path) for c in cands]
                assert got == uncached[idx]


@pytest.mark.asyncio
async def test_read_cache_hits_on_repeat_queries_and_invalidates_on_write(tmp_path) -> None:
    cfg = GatewayConfig(
        backend="kuzu",
        kuzu_path=str(tmp_path / "cache_inv.kuzu"),
        namespace="inv",
        kuzu_buffer_mb=64,
    )
    items = list(DOCS[:2])
    records = _make_records(items)
    async with GraphGateway(cfg) as gw:
        for _did, vid, text, facts in items:
            await gw.insert_text(text, source_id=vid, metadata={"publisher": "Wire"}, facts=facts)

        inner = gw._cached_store._inner  # type: ignore[union-attr]
        inner_calls = {"mn": 0, "me": 0}
        orig_mn = inner.match_nodes
        orig_me = inner.match_edges

        async def counted_mn(*args, **kwargs):
            inner_calls["mn"] += 1
            return await orig_mn(*args, **kwargs)

        async def counted_me(*args, **kwargs):
            inner_calls["me"] += 1
            return await orig_me(*args, **kwargs)

        inner.match_nodes = counted_mn
        inner.match_edges = counted_me

        source_map = {vid: vid for _did, vid, _text, _facts in items}
        ret = GraphRetriever(gw, records, source_map=source_map, depth=2)

        # First pass populates caches; second pass must not hit inner store.
        await ret.retrieve(RetrievalRequest(query_id="q1", query="Acme Corp Beta Labs"))
        inner_calls["mn"] = 0
        inner_calls["me"] = 0
        await ret.retrieve(RetrievalRequest(query_id="q2", query="Beta Labs Gamma Systems"))
        assert inner_calls == {"mn": 0, "me": 0}

        # Writing a new doc invalidates caches so new facts/passages appear immediately.
        new_did, new_vid, new_text, new_facts = DOCS[2]
        await gw.insert_text(new_text, source_id=new_vid, metadata={"publisher": "Wire"}, facts=new_facts)
        records.append(
            PassageRecord(
                passage_id="p-3",
                version_id=new_vid,
                document_id=new_did,
                ordinal=0,
                char_start=0,
                char_end=len(new_text),
                text=new_text,
                publisher="Wire",
                published_at="2023-09-28T12:00:00",
                corpus="test",
            )
        )
        ret_after = GraphRetriever(
            gw,
            records,
            source_map={**source_map, new_vid: new_vid},
            depth=2,
        )
        out = await ret_after.retrieve(RetrievalRequest(query_id="q3", query="Who is Marcus Lee?"))
        assert any(c.document_id == new_did for c in out)


@pytest.mark.asyncio
async def test_seed_scan_memos_populate_and_preserve_candidates(tmp_path) -> None:
    """The seed-scan page memo and term-count memo are exercised and lossless."""
    cfg = GatewayConfig(
        backend="kuzu",
        kuzu_path=str(tmp_path / "memo.kuzu"),
        namespace="memo",
        kuzu_buffer_mb=64,
    )
    records = _make_records(DOCS)
    async with GraphGateway(cfg) as gw:
        for _did, vid, text, facts in DOCS:
            await gw.insert_text(text, source_id=vid, metadata={"publisher": "Wire"}, facts=facts)
        ret = GraphRetriever(gw, records, source_map={vid: vid for _d, vid, _t, _f in DOCS}, depth=2)
        query = "Who leads Acme Corp and which company partnered with Beta Labs?"

        first = await ret.retrieve(RetrievalRequest(query_id="m1", query=query))
        fc = gw._fast_cache
        assert fc is not None
        # Both new memos must be populated by a real seed scan, otherwise this
        # test would pass vacuously without covering the added code paths.
        assert len(fc.list_entities_cache) > 0, "entity-page memo was not exercised"
        assert len(fc.term_counts_cache) > 0, "term-count memo was not exercised"

        second = await ret.retrieve(RetrievalRequest(query_id="m2", query=query))
        key = lambda c: (c.document_id, c.passage_id, round(c.score, 12))
        assert [key(c) for c in second] == [key(c) for c in first]


@pytest.mark.asyncio
async def test_gateway_caches_are_isolated_across_instances(tmp_path) -> None:
    cfg_a = GatewayConfig(
        backend="kuzu",
        kuzu_path=str(tmp_path / "a.kuzu"),
        namespace="shared",
        kuzu_buffer_mb=64,
    )
    cfg_b = GatewayConfig(
        backend="kuzu",
        kuzu_path=str(tmp_path / "b.kuzu"),
        namespace="shared",
        kuzu_buffer_mb=64,
    )
    did_a, vid_a, text_a, facts_a = DOCS[0]
    did_b, vid_b, text_b, facts_b = DOCS[2]
    recs_a = _make_records([DOCS[0]])
    recs_b = _make_records([DOCS[2]])

    async with GraphGateway(cfg_a) as gw_a, GraphGateway(cfg_b) as gw_b:
        await gw_a.insert_text(text_a, source_id=vid_a, metadata={"publisher": "Wire"}, facts=facts_a)
        await gw_b.insert_text(text_b, source_id=vid_b, metadata={"publisher": "Wire"}, facts=facts_b)

        ret_a = GraphRetriever(gw_a, recs_a, source_map={vid_a: vid_a}, depth=2)
        ret_b = GraphRetriever(gw_b, recs_b, source_map={vid_b: vid_b}, depth=2)

        out_a = await ret_a.retrieve(RetrievalRequest(query_id="qa", query="Marcus Lee Austin"))
        out_b = await ret_b.retrieve(RetrievalRequest(query_id="qb", query="Marcus Lee Austin"))
        assert not any(c.document_id == did_b for c in out_a)
        assert any(c.document_id == did_b for c in out_b)
        assert not any(c.document_id == did_a for c in out_b)

