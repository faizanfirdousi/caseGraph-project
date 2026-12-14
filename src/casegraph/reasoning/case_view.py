"""Case-level views for the investigator UI: the case graph, the case overview, and the
connection finder.

Product-only module (not on the frozen benchmark path). Everything here is read-only and
deterministic: no LLM calls. The graph comes from SelfGraph (HydraDB or embedded Kuzu)
via ``export_facts``/``find_path``; documents, snapshots, claims and discrepancies come
from the workspace's L1 SQLite store. Every edge carries the verbatim quotes and the
documents that support it, and the time each fact first became known (``known_at``), so
the UI can replay the case as it stood at any snapshot.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from casegraph.graph.vocabulary import RELATION_TYPES
from casegraph.ingestion.validate import locate_quote_span
from casegraph.reasoning.discrepancy import list_discrepancies
from casegraph.reasoning.snapshot import diff_snapshots, list_snapshots
from casegraph.storage.sqlite import EvidenceStore

# CANDIDATE_ALIAS is a review-only near-match link, never a factual connection.
PATH_RELATION_TYPES = sorted(RELATION_TYPES - {"CANDIDATE_ALIAS"})
MAX_LIST = 8

# Plain-language reading of each relation type, used to explain connections.
RELATION_PHRASES: dict[str, str] = {
    "LEADS": "{a} leads {b}",
    "EMPLOYED_BY": "{a} works for {b}",
    "ACQUIRED": "{a} acquired {b}",
    "INVESTED_IN": "{a} invested in {b}",
    "PARTNERED_WITH": "{a} partnered with {b}",
    "COMPETES_WITH": "{a} competes with {b}",
    "LOCATED_IN": "{a} is located in {b}",
    "PARTICIPATED_IN": "{a} took part in {b}",
    "ANNOUNCED": "{a} announced {b}",
    "ABOUT_EVENT": "{a} is reported in connection with {b}",
    "CANDIDATE_ALIAS": "{a} may be the same entity as {b}",
    "RELATED_TO": "{a} is mentioned alongside {b}",
}


def relation_sentence(rel_type: str | None, a: str, b: str) -> str:
    template = RELATION_PHRASES.get(rel_type or "", "{a} is linked to {b} (" + human_type(rel_type) + ")")
    return template.format(a=a, b=b)


def human_type(rel_type: str | None) -> str:
    return (rel_type or "related").replace("_", " ").lower()


def strength_label(independent: int) -> str:
    if independent >= 3:
        return "strong: 3+ independent sources"
    if independent == 2:
        return "corroborated: 2 independent sources"
    if independent == 1:
        return "single source: verify before relying on it"
    return "no resolvable source in this case"


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _humanize(entity_id: str | None) -> str:
    if not entity_id:
        return "?"
    tail = entity_id.split(":", 1)[-1]
    return tail.replace("-", " ").strip().title() or entity_id


def version_meta(store: EvidenceStore) -> dict[str, dict[str, Any]]:
    """version_id -> document metadata, first committed known_at, and independence cluster."""
    rows = store.execute(
        """
        SELECT dv.version_id, dv.document_id, dv.published_at, d.title, d.publisher,
               COALESCE(dc.cluster_id, 'solo:' || d.document_id) AS cluster_id,
               COALESCE(dc.role, 'unclustered') AS dedup_role,
               (
                 SELECT MIN(ir.known_at) FROM ingestion_runs ir
                 WHERE ir.version_id = dv.version_id AND ir.status = 'committed'
               ) AS known_at
        FROM document_versions dv
        JOIN documents d ON d.document_id = dv.document_id
        LEFT JOIN dedup_clusters dc ON dc.version_id = dv.version_id
        """
    ).fetchall()
    return {r["version_id"]: dict(r) for r in rows}


def _bodies(store: EvidenceStore) -> dict[str, str]:
    return {r["version_id"]: r["body"] for r in store.execute("SELECT version_id, body FROM document_versions")}


def _source(
    meta: dict[str, dict[str, Any]], source_id: str, quote: str | None, bodies: dict[str, str] | None = None
) -> dict[str, Any]:
    m = meta.get(source_id) or {}
    span = locate_quote_span((bodies or {}).get(source_id, ""), quote or "") if m else None
    return {
        "char_start": span[0] if span else None,
        "char_end": span[1] if span else None,
        "version_id": source_id if m else None,
        "document_id": m.get("document_id"),
        "title": m.get("title"),
        "publisher": m.get("publisher"),
        "published_at": m.get("published_at"),
        "known_at": m.get("known_at"),
        "cluster_id": m.get("cluster_id"),
        "quote": quote,
    }


def _min_time(values: list[str | None]) -> str | None:
    vals = [v for v in values if v]
    return min(vals) if vals else None


def _claims_by_subject(
    store: EvidenceStore, meta: dict[str, dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = defaultdict(list)
    rows = store.execute(
        "SELECT claim_key, version_id, subject_id, predicate, value_raw, attributed_to, quote, "
        "char_start, char_end, event_time FROM claims WHERE state = 'active' AND subject_id IS NOT NULL "
        "ORDER BY claim_key"
    ).fetchall()
    for r in rows:
        m = meta.get(r["version_id"]) or {}
        out[r["subject_id"]].append(
            {
                "claim_key": r["claim_key"],
                "predicate": r["predicate"],
                "value": r["value_raw"],
                "attributed_to": r["attributed_to"] or m.get("publisher"),
                "quote": r["quote"],
                "char_start": r["char_start"],
                "char_end": r["char_end"],
                "event_time": r["event_time"],
                "version_id": r["version_id"],
                "title": m.get("title"),
                "publisher": m.get("publisher"),
                "published_at": m.get("published_at"),
                "known_at": m.get("known_at"),
            }
        )
    return out


async def case_graph(store: EvidenceStore, gateway: Any) -> dict[str, Any]:
    """The whole case as an entity graph with evidence-backed edges.

    Nodes are entities that take part in at least one relation or carry at least one
    claim. Each edge lists its supporting sources (quote + document) and counts the
    independent source clusters behind it (near-duplicate copies count once).
    """
    facts = await gateway.graph.export_facts()
    meta = version_meta(store)
    claims = _claims_by_subject(store, meta)
    bodies = _bodies(store)

    disc_by_subject: Counter[str] = Counter()
    for d in list_discrepancies(store):
        if d.subject_id and d.review_status != "dismissed":
            disc_by_subject[d.subject_id] += 1

    entities = {e["id"]: e for e in facts.get("entities", [])}
    edges: list[dict[str, Any]] = []
    degree: Counter[str] = Counter()
    edge_times: dict[str, list[str | None]] = defaultdict(list)
    for rel in facts.get("relations", []):
        frm, to = rel.get("from_entity"), rel.get("to_entity")
        if frm not in entities or to not in entities:
            continue
        sources = [
            _source(meta, str(ev.get("source_id") or ""), ev.get("quote"), bodies)
            for ev in rel.get("evidence") or []
        ]
        known = [s for s in sources if s["version_id"]]
        first_known = _min_time([s["known_at"] for s in known])
        n_indep = len({s["cluster_id"] for s in known})
        edges.append(
            {
                "id": rel["id"],
                "source": frm,
                "target": to,
                "sentence": relation_sentence(
                    rel.get("type"),
                    entities[frm].get("name") or _humanize(frm),
                    entities[to].get("name") or _humanize(to),
                ),
                "strength": strength_label(n_indep),
                "type": rel.get("type") or "RELATED_TO",
                "sources": sources,
                "independent_sources": n_indep,
                "first_known_at": first_known,
            }
        )
        degree[frm] += 1
        degree[to] += 1
        edge_times[frm].append(first_known)
        edge_times[to].append(first_known)

    nodes: list[dict[str, Any]] = []
    for eid, ent in entities.items():
        ent_claims = claims.get(eid, [])
        if not degree[eid] and not ent_claims:
            continue
        first_known = _min_time(edge_times[eid] + [c["known_at"] for c in ent_claims])
        nodes.append(
            {
                "id": eid,
                "name": ent.get("name") or _humanize(eid),
                "type": ent.get("type") or "Entity",
                "degree": degree[eid],
                "claims": ent_claims,
                "discrepancies": disc_by_subject.get(eid, 0),
                "first_known_at": first_known,
            }
        )
    nodes.sort(key=lambda n: (-n["degree"], n["name"].lower()))
    return {
        "backend": gateway.backend,
        "nodes": nodes,
        "edges": edges,
        "snapshots": [s.known_at for s in list_snapshots(store)],
    }


async def case_overview(store: EvidenceStore, gateway: Any) -> dict[str, Any]:
    """What the tool found before anyone asks a question.

    Deterministic findings: contradictions between sources, facts that changed between
    the first and the latest snapshot, connections resting on a single independent
    source, the most connected entities, and what arrived in each batch.
    """
    graph = await case_graph(store, gateway)
    meta = version_meta(store)
    names = {n["id"]: n["name"] for n in graph["nodes"]}
    snaps = list_snapshots(store)

    contradictions = []
    for d in list_discrepancies(store):
        if d.review_status == "dismissed":
            continue
        a, b = d.claim_a or {}, d.claim_b or {}
        contradictions.append(
            {
                "discrepancy_id": d.discrepancy_id,
                "subject_id": d.subject_id,
                "subject": names.get(d.subject_id or "") or _humanize(d.subject_id),
                "predicate": d.predicate,
                "verdict": d.verdict,
                "review_status": d.review_status,
                "explanation": d.explanation,
                "a": {k: a.get(k) for k in ("value_raw", "publisher", "published_at", "quote", "version_id", "char_start", "char_end")},
                "b": {k: b.get(k) for k in ("value_raw", "publisher", "published_at", "quote", "version_id", "char_start", "char_end")},
            }
        )

    changed: list[dict[str, Any]] = []
    if len(snaps) >= 2:
        diff = await diff_snapshots(store, snaps[0].known_at, snaps[-1].known_at)
        for old, new in diff.revised:
            changed.append(
                {
                    "subject_id": new.subject_id,
                    "subject": names.get(new.subject_id or "") or _humanize(new.subject_id),
                    "predicate": new.predicate,
                    "old": {"value_raw": old.value_raw, "publisher": old.publisher, "known_at": old.known_at, "quote": old.quote, "version_id": old.version_id},
                    "new": {"value_raw": new.value_raw, "publisher": new.publisher, "known_at": new.known_at, "quote": new.quote, "version_id": new.version_id},
                }
            )

    edges = graph["edges"]
    single = [e for e in edges if e["independent_sources"] <= 1]
    corroborated = [e for e in edges if e["independent_sources"] >= 2]

    def _edge_brief(e: dict[str, Any]) -> dict[str, Any]:
        src = next((s for s in e["sources"] if s["version_id"]), e["sources"][0] if e["sources"] else {})
        return {
            "id": e["id"],
            "from": names.get(e["source"], _humanize(e["source"])),
            "to": names.get(e["target"], _humanize(e["target"])),
            "type": e["type"],
            "sentence": e["sentence"],
            "independent_sources": e["independent_sources"],
            "publisher": src.get("publisher"),
            "quote": src.get("quote"),
            "version_id": src.get("version_id"),
            "char_start": src.get("char_start"),
            "char_end": src.get("char_end"),
        }

    hubs = [
        {"id": n["id"], "name": n["name"], "type": n["type"], "degree": n["degree"], "claims": len(n["claims"])}
        for n in graph["nodes"][:5]
        if n["degree"] > 0
    ]

    by_known: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for m in meta.values():
        if m.get("known_at"):
            by_known[m["known_at"]].append(
                {"version_id": m["version_id"], "title": m.get("title"), "publisher": m.get("publisher"), "published_at": m.get("published_at")}
            )
    timeline = []
    for s in snaps:
        docs = sorted(by_known.get(s.known_at, []), key=lambda d: d.get("published_at") or "")
        timeline.append({"known_at": s.known_at, "n_documents_total": s.n_documents, "n_claims_total": s.n_claims, "arrived": docs})

    publishers = {m.get("publisher") for m in meta.values() if m.get("publisher")}
    clusters = {m.get("cluster_id") for m in meta.values()}
    n_claims = sum(len(n["claims"]) for n in graph["nodes"])
    return {
        "backend": graph["backend"],
        "stats": {
            "documents": len(meta),
            "publishers": len(publishers),
            "independent_sources": len(clusters),
            "entities": len(graph["nodes"]),
            "connections": len(edges),
            "claims": n_claims,
            "contradictions": len(contradictions),
            "changed_facts": len(changed),
            "single_source_connections": len(single),
            "corroborated_connections": len(corroborated),
            "snapshots": len(snaps),
        },
        "contradictions": contradictions[:MAX_LIST],
        "changed": changed[:MAX_LIST],
        "single_source": [_edge_brief(e) for e in single[:MAX_LIST]],
        "hubs": hubs,
        "timeline": timeline,
    }


async def connection_path(
    store: EvidenceStore, gateway: Any, from_id: str, to_id: str, *, max_depth: int = 4
) -> dict[str, Any]:
    """Shortest evidence-backed path between two entities (SelfGraph ``find_path``).

    Only factual relation types are walked (never review-only alias links). Each step
    carries the quotes and documents that support it.
    """
    graph = await case_graph(store, gateway)
    edge_by_id = {e["id"]: e for e in graph["edges"]}
    names = {n["id"]: n["name"] for n in graph["nodes"]}
    result = await gateway.graph.find_path(from_id, to_id, max_depth=max_depth, types=PATH_RELATION_TYPES)
    steps = []
    prev = from_id
    for step in _get(result, "steps", None) or []:
        rel = _get(step, "relation")
        ent = _get(step, "entity")
        rid = _get(rel, "id")
        edge = edge_by_id.get(rid, {})
        ent_id = _get(ent, "id")
        ent_name = _get(ent, "name") or names.get(ent_id, _humanize(ent_id))
        prev_name = names.get(prev, _humanize(prev))
        direction = _get(step, "direction")
        subj, obj = (prev_name, ent_name) if direction != "in" else (ent_name, prev_name)
        srcs = [s for s in edge.get("sources", []) if s.get("version_id")][:3]
        steps.append(
            {
                "sentence": relation_sentence(_get(rel, "type"), subj, obj),
                "strength": strength_label(edge.get("independent_sources", 0)),
                "relation_id": rid,
                "type": _get(rel, "type"),
                "direction": _get(step, "direction"),
                "from": {"id": prev, "name": names.get(prev, _humanize(prev))},
                "to": {"id": ent_id, "name": _get(ent, "name") or names.get(ent_id, _humanize(ent_id))},
                "sources": srcs,
                "independent_sources": edge.get("independent_sources", 0),
            }
        )
        prev = ent_id
    a_name, b_name = names.get(from_id, _humanize(from_id)), names.get(to_id, _humanize(to_id))
    found = bool(_get(result, "found", False))
    weakest = min(steps, key=lambda st: st["independent_sources"]) if steps else None
    if found and steps:
        parts = []
        for st in steps:
            pub = next((x.get("publisher") for x in st["sources"] if x.get("publisher")), None)
            parts.append(st["sentence"] + (f" (per {pub})" if pub else ""))
        hops = "1 step" if len(steps) == 1 else f"{len(steps)} steps"
        narrative = f"{a_name} is connected to {b_name} in {hops}: " + "; then ".join(parts) + "."
    else:
        narrative = (
            f"The documents in this case do not connect {a_name} and {b_name} within {max_depth} steps. "
            "CaseGraph does not infer links the sources do not state."
        )
    return {
        "from": {"id": from_id, "name": a_name},
        "to": {"id": to_id, "name": b_name},
        "found": found,
        "narrative": narrative,
        "weakest_link": (
            {"sentence": weakest["sentence"], "independent_sources": weakest["independent_sources"]}
            if weakest
            else None
        ),
        "steps": steps,
    }
