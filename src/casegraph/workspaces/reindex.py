"""Rebuild a workspace's L2 graph from its L1 evidence store, without LLM calls.

SQLite (L1) is the source of truth: every committed document version keeps its body
and its raw extraction JSON (``llm_cache``; seeded fixtures come from
``fictional_seed_extractions``). Replaying those through the same validator and
``insert_text(..., facts=...)`` path reproduces the graph on any backend. This is how
workspaces move onto HydraDB, and how a HydraDB namespace is restored after its
volume is lost or can no longer accept writes.
"""

from __future__ import annotations

import json
from typing import Any

from casegraph.ingestion.extract import parse_and_validate_extraction
from casegraph.ingestion.fictional_seed import fictional_seed_extractions
from casegraph.storage.sqlite import EvidenceStore


def _committed_versions(store: EvidenceStore) -> list[Any]:
    return store.execute(
        """
        SELECT dv.version_id, dv.body, dv.published_at, d.canonical_url, d.publisher, d.title,
               MIN(ir.known_at) AS known_at
        FROM document_versions dv
        JOIN documents d ON d.document_id = dv.document_id
        JOIN ingestion_runs ir ON ir.version_id = dv.version_id
        WHERE ir.status = 'committed'
        GROUP BY dv.version_id
        ORDER BY known_at, dv.version_id
        """
    ).fetchall()


def _raw_extraction(store: EvidenceStore, version_id: str, url: str, seeds: dict[str, Any]) -> Any:
    row = store.execute(
        "SELECT response FROM llm_cache WHERE cache_key LIKE 'extract|%' AND cache_key LIKE ? "
        "ORDER BY created_at DESC LIMIT 1",
        (f"%|{version_id}",),
    ).fetchone()
    if row is not None:
        return json.loads(row["response"])
    return seeds.get(url)


async def reindex_graph(store: EvidenceStore, gateway: Any, *, namespace: str = "casegraph") -> dict[str, Any]:
    """Insert every committed version's facts into ``gateway``; returns counts.

    Idempotent: SelfGraph upserts facts by deterministic ids and ``source_id`` is the
    CaseGraph ``version_id``, so replaying an already-present version is a no-op.
    """
    seeds = fictional_seed_extractions()
    inserted = 0
    missing: list[str] = []
    for row in _committed_versions(store):
        vid = str(row["version_id"])
        raw = _raw_extraction(store, vid, str(row["canonical_url"]), seeds)
        if raw is None:
            missing.append(vid)
            continue
        bundle = parse_and_validate_extraction(
            raw=raw, version_id=vid, body=str(row["body"]), gateway=gateway, namespace=namespace
        )
        await gateway.insert_text(
            str(row["body"]),
            source_id=vid,
            metadata={
                "publisher": row["publisher"],
                "published_at": row["published_at"],
                "title": row["title"],
                "known_at": row["known_at"],
            },
            facts=bundle.to_insert_facts_payload(),
        )
        inserted += 1
    return {"inserted": inserted, "missing_extraction": missing}


async def ensure_graph_populated(
    store: EvidenceStore, gateway: Any, *, namespace: str = "casegraph"
) -> dict[str, Any] | None:
    """Reindex when the graph namespace is missing committed L1 versions; else no-op."""
    committed = {str(r["version_id"]) for r in _committed_versions(store)}
    if not committed:
        return None
    present = set(await gateway.list_source_ids())
    if committed <= present:
        return None
    return await reindex_graph(store, gateway, namespace=namespace)
