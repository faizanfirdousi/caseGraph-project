"""Test the explicit-ID hypothesis (insert_facts with explicit entity_id avoids O(n) key scan) on 100 bench docs."""

from __future__ import annotations

import asyncio
import math
import re
import tempfile
import time
from pathlib import Path

from casegraph.evaluation.multihop import load_corpus
from casegraph.graph.gateway import GatewayConfig, GraphGateway
from casegraph.ingestion.normalize import normalize_body
from casegraph.ingestion.register import version_id_for_body

_CAP_ENTITY = re.compile(r"\b([A-Z][a-z]+(?:[ ]+[A-Z][a-z]+){0,2})\b")


def _synth_explicit_facts(gateway: GraphGateway, body: str, source_id: str) -> dict:
    """Build deterministic explicit-id facts from capitalized spans (no LLM cost)."""
    names = []
    seen = set()
    for m in _CAP_ENTITY.finditer(body):
        n = m.group(1)
        if n not in seen:
            seen.add(n)
            names.append(n)
        if len(names) >= 6:
            break
    if len(names) < 2:
        names = ["Port Meridian", "Berth Seven"]

    entities = [
        {"id": gateway.entity_id("Organization", n), "type": "Organization", "name": n}
        for n in names
    ]
    relations = [
        {
            "from_entity": entities[i]["id"],
            "type": "PARTNERED_WITH",
            "to_entity": entities[i + 1]["id"],
            "evidence": [{"quote": body[:80], "source_id": source_id}],
        }
        for i in range(len(entities) - 1)
    ]
    return {"entities": entities, "relations": relations}


async def run_benchmark(limit: int = 100, buffer_mb: int = 512) -> None:
    docs = load_corpus("data/raw/multihop/corpus.json")[:limit]
    checkpoints = [25, 50, 75, 100]
    timings: dict[int, float] = {}

    with tempfile.TemporaryDirectory() as tmp:
        kuzu_path = str(Path(tmp) / "explicit_ids.kuzu")
        cfg = GatewayConfig(
            backend="kuzu",
            kuzu_path=kuzu_path,
            kuzu_buffer_mb=buffer_mb,
            resolver="default",
            extraction="regex",
        )
        async with GraphGateway(cfg) as gw:
            start = time.perf_counter()
            for i, doc in enumerate(docs, 1):
                norm = normalize_body(doc.body)
                vid = version_id_for_body(doc.document_id, norm)
                facts = _synth_explicit_facts(gw, norm, vid)
                await gw.insert_text(norm, source_id=vid, facts=facts)
                if i in checkpoints:
                    timings[i] = time.perf_counter() - start
                    print(f"n={i:3d}: {timings[i]:.2f}s ({timings[i]/i:.3f}s/doc)")

    if 25 in timings and 100 in timings and timings[25] > 0:
        alpha = math.log(timings[100] / timings[25]) / math.log(100 / 25)
        print(f"Power-law scaling exponent (25->100): n^{alpha:.2f}")
        print("Gate0 baseline (insert.text without explicit facts, Kuzu): 25=3.6s, 50=10.2s, 75=20.0s, 100=34.0s (~n^1.6)")


if __name__ == "__main__":
    asyncio.run(run_benchmark())
