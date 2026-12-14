"""Case overview, case graph and connection finder (product investigator views)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace as NS

from casegraph.reasoning.case_view import PATH_RELATION_TYPES, case_graph, case_overview, connection_path
from casegraph.storage.sqlite import EvidenceStore

BODY_A = "The factory's general manager, Stanoje Biocanin, said 300 people were evacuated."
BODY_B = "Prva Iskra is in the town of Baric. About 6,000 residents were evacuated."


def _store(tmp_path: Path) -> EvidenceStore:
    s = EvidenceStore(tmp_path / "ev.sqlite")
    for i, (vid, pub, body, known) in enumerate(
        [("v1", "BBC News", BODY_A, "2026-12-13T21:45:00+00:00"), ("v2", "Al Jazeera", BODY_B, "2026-12-13T21:47:00+00:00")]
    ):
        s.execute(
            "INSERT INTO documents (document_id, canonical_url, publisher, title, corpus) VALUES (?, ?, ?, ?, 'incident')",
            (f"d{i}", f"urn:{i}", pub, f"Title {i}"),
        )
        s.execute(
            "INSERT INTO document_versions (version_id, document_id, content_hash, body, published_at) VALUES (?, ?, ?, ?, ?)",
            (vid, f"d{i}", vid, body, "2026-12-12"),
        )
        s.execute(
            "INSERT INTO ingestion_runs (run_id, version_id, profile, status, known_at) VALUES (?, ?, 'incident', 'committed', ?)",
            (f"r{i}", vid, known),
        )
    s.execute(
        "INSERT INTO claims (claim_key, version_id, subject_id, predicate, value_raw, quote) VALUES "
        "('c1', 'v1', 'event:blast', 'evacuated_count', '300', '300 people were evacuated'), "
        "('c2', 'v2', 'event:blast', 'evacuated_count', 'About 6,000', 'About 6,000 residents were evacuated')"
    )
    s.execute(
        "INSERT INTO discrepancies (discrepancy_id, claim_key_a, claim_key_b, subject_id, predicate, verdict, created_at) "
        "VALUES ('x1', 'c1', 'c2', 'event:blast', 'evacuated_count', 'conflict', '2026-12-13')"
    )
    s.commit()
    return s


class _Graph:
    def __init__(self) -> None:
        self.path_types = None

    async def export_facts(self):
        return {
            "entities": [
                {"id": "person:biocanin", "type": "Person", "name": "Stanoje Biocanin"},
                {"id": "organization:prva-iskra", "type": "Organization", "name": "Prva Iskra"},
                {"id": "location:baric", "type": "Location", "name": "Baric"},
                {"id": "event:blast", "type": "Event", "name": "Serbia blast"},
                {"id": "location:nowhere", "type": "Location", "name": "Nowhere"},
            ],
            "relations": [
                {"id": "rel:1", "from_entity": "person:biocanin", "type": "LEADS", "to_entity": "organization:prva-iskra",
                 "evidence": [{"source_id": "v1", "quote": "general manager, Stanoje Biocanin"}]},
                {"id": "rel:2", "from_entity": "organization:prva-iskra", "type": "LOCATED_IN", "to_entity": "location:baric",
                 "evidence": [{"source_id": "v2", "quote": "Prva Iskra is in the town of Baric"},
                              {"source_id": "v1", "quote": "not in this body"}]},
            ],
        }

    async def find_path(self, a, b, *, max_depth, types):
        self.path_types = types
        return NS(found=True, steps=[
            NS(relation=NS(id="rel:1", type="LEADS"), direction="out", entity=NS(id="organization:prva-iskra", name="Prva Iskra")),
            NS(relation=NS(id="rel:2", type="LOCATED_IN"), direction="out", entity=NS(id="location:baric", name="Baric")),
        ])


def _gw() -> NS:
    return NS(graph=_Graph(), backend="hydradb")


def test_case_graph_edges_carry_quotes_spans_independence_and_first_known(tmp_path: Path) -> None:
    g = asyncio.run(case_graph(_store(tmp_path), _gw()))
    ids = {n["id"] for n in g["nodes"]}
    assert "location:nowhere" not in ids  # no relation and no claim -> not drawn
    assert "event:blast" in ids  # claims only, still listed
    e1 = next(e for e in g["edges"] if e["id"] == "rel:1")
    src = e1["sources"][0]
    assert BODY_A[src["char_start"]:src["char_end"]] == "general manager, Stanoje Biocanin"
    assert e1["independent_sources"] == 1 and e1["first_known_at"].startswith("2026-12-13T21:45")
    e2 = next(e for e in g["edges"] if e["id"] == "rel:2")
    assert e2["independent_sources"] == 2
    assert e2["first_known_at"].startswith("2026-12-13T21:45")  # earliest supporting source
    blast = next(n for n in g["nodes"] if n["id"] == "event:blast")
    assert blast["discrepancies"] == 1 and len(blast["claims"]) == 2
    assert len(g["snapshots"]) == 2


def test_case_overview_findings(tmp_path: Path) -> None:
    o = asyncio.run(case_overview(_store(tmp_path), _gw()))
    s = o["stats"]
    assert (s["documents"], s["contradictions"], s["connections"], s["single_source_connections"]) == (2, 1, 2, 1)
    c = o["contradictions"][0]
    assert {c["a"]["value_raw"], c["b"]["value_raw"]} == {"300", "About 6,000"}
    assert o["single_source"][0]["from"] == "Stanoje Biocanin"
    assert [len(t["arrived"]) for t in o["timeline"]] == [1, 1]


def test_connection_path_walks_only_factual_relations_and_attaches_quotes(tmp_path: Path) -> None:
    gw = _gw()
    p = asyncio.run(connection_path(_store(tmp_path), gw, "person:biocanin", "location:baric"))
    assert p["found"] and [s["type"] for s in p["steps"]] == ["LEADS", "LOCATED_IN"]
    assert p["steps"][1]["from"]["name"] == "Prva Iskra"
    assert p["steps"][0]["sources"][0]["publisher"] == "BBC News"
    assert "CANDIDATE_ALIAS" not in gw.graph.path_types and gw.graph.path_types == PATH_RELATION_TYPES


def test_connections_are_explained_in_plain_language(tmp_path: Path) -> None:
    store = _store(tmp_path)
    g = asyncio.run(case_graph(store, _gw()))
    e1 = next(e for e in g["edges"] if e["id"] == "rel:1")
    assert e1["sentence"] == "Stanoje Biocanin leads Prva Iskra"
    assert e1["strength"].startswith("single source")
    p = asyncio.run(connection_path(store, _gw(), "person:biocanin", "location:baric"))
    assert p["narrative"].startswith("Stanoje Biocanin is connected to Baric in 2 steps: Stanoje Biocanin leads Prva Iskra (per BBC News)")
    assert p["weakest_link"]["independent_sources"] == 1
