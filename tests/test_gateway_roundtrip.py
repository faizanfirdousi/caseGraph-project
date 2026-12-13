"""GraphGateway write/read round trip and double-ingest idempotency (Kuzu)."""

from __future__ import annotations

import pytest

from casegraph.graph.gateway import GatewayConfig, GraphGateway

DOC = (
    "Jane Doe, CEO of Acme Corp, announced that Acme acquired Beta Labs for $120 million."
)


@pytest.mark.asyncio
async def test_gateway_roundtrip_and_idempotency(tmp_path):
    cfg = GatewayConfig(
        backend="kuzu",
        kuzu_path=str(tmp_path / "g.kuzu"),
        namespace="test-gateway",
        raw_log_dir=str(tmp_path / "raw"),
    )

    async with GraphGateway(cfg) as gw:
        jane = gw.entity_id("Person", "Jane Doe")
        acme = gw.entity_id("Organization", "Acme Corp")
        beta = gw.entity_id("Organization", "Beta Labs")
        facts = {
            "entities": [
                {"type": "Person", "name": "Jane Doe"},
                {"type": "Organization", "name": "Acme Corp"},
                {"type": "Organization", "name": "Beta Labs"},
            ],
            "relations": [
                {
                    "from_entity": jane,
                    "type": "LEADS",
                    "to_entity": acme,
                    "evidence": [{"quote": "Jane Doe, CEO of Acme Corp"}],
                },
                {
                    "from_entity": acme,
                    "type": "ACQUIRED",
                    "to_entity": beta,
                    "evidence": [{"quote": "Acme acquired Beta Labs for $120 million"}],
                    "event_time": "2023-09-28T12:00:00",
                },
            ],
        }
        await gw.insert_text(
            DOC,
            source_id="doc:test-1",
            metadata={"published_at": "2023-09-28T12:00:00", "publisher": "Demo"},
            facts=facts,
        )
        result = await gw.retrieve("Who leads Acme and what did Acme acquire?", depth=2, k=10)
        assert "Jane Doe" in result.context or any(
            getattr(s, "id", "").startswith("person:") for s in result.seeds
        )
        assert "ACQUIRED" in result.context or any(
            r.type == "ACQUIRED" for r in result.subgraph.relations
        )

        ents_before = [e async for e in gw.graph.entities.iterate()]
        rels_before = [r async for r in gw.graph.relations.iterate()]
        await gw.insert_text(DOC, source_id="doc:test-1", facts=facts)
        ents_after = [e async for e in gw.graph.entities.iterate()]
        rels_after = [r async for r in gw.graph.relations.iterate()]
        assert {e.id for e in ents_before} == {e.id for e in ents_after}
        assert {r.id for r in rels_before} == {r.id for r in rels_after}
        assert gw.raw_calls  # recorded
