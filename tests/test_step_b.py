"""Step B acceptance tests on the FICTIONAL incident fixture (fake LLM client, offline)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from casegraph.graph.gateway import GatewayConfig, GraphGateway
from casegraph.ingestion.extract import (
    ingest_incident_manifest,
    parse_and_validate_extraction,
)
from casegraph.ingestion.validate import ClaimValidationError
from casegraph.reasoning.answer import Answerer
from casegraph.reasoning.discrepancy import (
    detect_and_store_discrepancies,
    list_discrepancies,
    record_review,
)
from casegraph.reasoning.incident_ask import ask_incident
from casegraph.reasoning.independence import summarize_independence
from casegraph.reasoning.snapshot import (
    claims_at_snapshot,
    diff_snapshots,
    list_snapshots,
)
from casegraph.storage.cache import DiskCache
from casegraph.storage.sqlite import EvidenceStore, document_id_from_url

MANIFEST = Path("data/incident/manifest.json")


def _fake_extractions_by_url() -> dict[str, dict[str, Any]]:
    """Deterministic structured extractions matching the FICTIONAL manifest quotes."""
    return {
        "https://fictional.example.invalid/meridian-port/authority-bulletin-01": {
            "entities": [
                {"type": "Product", "name": "Gantry Crane 4"},
                {"type": "Location", "name": "Port Meridian"},
                {"type": "Organization", "name": "Meridian Port Authority"},
                {"type": "Organization", "name": "Harbour Police"},
            ],
            "relations": [
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "LOCATED_IN",
                    "object_type": "Location",
                    "object_name": "Port Meridian",
                    "event_time": "2026-11-04T06:15:00Z",
                    "quote": "Gantry Crane 4 collapsed at Berth 7 of Port Meridian during overnight unloading.",
                }
            ],
            "claims": [
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "damaged_containers_count",
                    "slot_type": "numeric",
                    "value_raw": "14 shipping containers",
                    "value_norm": "14:containers",
                    "attributed_to": "Meridian Port Authority",
                    "quote": "The Meridian Port Authority reported that 14 shipping containers were damaged",
                    "event_time": "2026-11-04T06:15:00Z",
                    "time_precision": "exact",
                    "confidence": 0.95,
                },
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "estimated_loss",
                    "slot_type": "numeric",
                    "value_raw": "$4.2 million",
                    "value_norm": "usd:4.2e+06",
                    "attributed_to": "Meridian Port Authority",
                    "quote": "estimated initial structural damages at $4.2 million.",
                    "event_time": "2026-11-04T06:15:00Z",
                    "time_precision": "exact",
                    "confidence": 0.9,
                },
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "collapse_time",
                    "slot_type": "temporal",
                    "value_raw": "2026-11-04T06:15:00Z",
                    "value_norm": "2026-11-04T06:15:00Z",
                    "attributed_to": "Meridian Port Authority",
                    "quote": "At 2026-11-04T06:15:00Z, Gantry Crane 4 collapsed at Berth 7 of Port Meridian",
                    "event_time": "2026-11-04T06:15:00Z",
                    "time_precision": "exact",
                    "confidence": 0.95,
                },
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "reported_cause_and_cargo",
                    "slot_type": "attribution",
                    "value_raw": "mechanical winch brake failure; no hazardous cargo",
                    "value_norm": "mechanical winch brake failure; no hazardous cargo",
                    "attributed_to": "Harbour Police",
                    "quote": "Harbour Police stated that preliminary inspection pointed to a mechanical winch brake failure and confirmed that no hazardous cargo was aboard the berth.",
                    "event_time": "2026-11-04T06:15:00Z",
                    "time_precision": "exact",
                    "confidence": 0.92,
                },
            ],
        },
        "https://fictional.example.invalid/wire/meridian-crane-origin": {
            "entities": [
                {"type": "Location", "name": "Port Meridian"},
                {"type": "Product", "name": "Gantry Crane 4"},
            ],
            "relations": [],
            "claims": [
                {
                    "subject_type": "Location",
                    "subject_name": "Port Meridian",
                    "predicate": "berth_capacity",
                    "slot_type": "numeric",
                    "value_raw": "twelve deep-water berths",
                    "value_norm": "12:berths",
                    "attributed_to": "Meridian Wire",
                    "quote": "Port Meridian operates twelve deep-water berths",
                    "event_time": "2026-11-04",
                    "time_precision": "day",
                    "confidence": 0.95,
                }
            ],
        },
        "https://fictional.example.invalid/coastal-daily/meridian-crane-copy": {
            "entities": [{"type": "Location", "name": "Port Meridian"}],
            "relations": [],
            "claims": [
                {
                    "subject_type": "Location",
                    "subject_name": "Port Meridian",
                    "predicate": "berth_capacity",
                    "slot_type": "numeric",
                    "value_raw": "twelve deep-water berths",
                    "value_norm": "12:berths",
                    "attributed_to": "Coastal Daily",
                    "quote": "Port Meridian operates twelve deep-water berths",
                    "event_time": "2026-11-04",
                    "time_precision": "day",
                    "confidence": 0.95,
                }
            ],
        },
        "https://fictional.example.invalid/regional-herald/meridian-crane-copy": {
            "entities": [{"type": "Location", "name": "Port Meridian"}],
            "relations": [],
            "claims": [
                {
                    "subject_type": "Location",
                    "subject_name": "Port Meridian",
                    "predicate": "berth_capacity",
                    "slot_type": "numeric",
                    "value_raw": "twelve deep-water berths",
                    "value_norm": "12:berths",
                    "attributed_to": "Regional Herald",
                    "quote": "Port Meridian operates twelve deep-water berths",
                    "event_time": "2026-11-04",
                    "time_precision": "day",
                    "confidence": 0.95,
                }
            ],
        },
        "https://fictional.example.invalid/maritime-gazette/union-tally-02": {
            "entities": [
                {"type": "Product", "name": "Gantry Crane 4"},
                {"type": "Organization", "name": "Harbor Logistics Union"},
            ],
            "relations": [
                {
                    "subject_type": "Organization",
                    "subject_name": "Harbor Logistics Union",
                    "predicate": "ANNOUNCED",
                    "object_type": "Product",
                    "object_name": "Gantry Crane 4",
                    "event_time": "2026-11-04T07:40:00Z",
                    "quote": "the Harbor Logistics Union reported that 23 shipping containers were damaged in the Gantry Crane 4 collapse",
                }
            ],
            "claims": [
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "damaged_containers_count",
                    "slot_type": "numeric",
                    "value_raw": "23 shipping containers",
                    "value_norm": "23:containers",
                    "attributed_to": "Harbor Logistics Union",
                    "quote": "Harbor Logistics Union reported that 23 shipping containers were damaged",
                    "event_time": "2026-11-04T07:40:00Z",
                    "time_precision": "exact",
                    "confidence": 0.93,
                },
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "estimated_loss",
                    "slot_type": "numeric",
                    "value_raw": "$7.8 million",
                    "value_norm": "usd:7.8e+06",
                    "attributed_to": "Harbor Logistics Union",
                    "quote": "placed early repair estimates at $7.8 million.",
                    "event_time": "2026-11-04T07:40:00Z",
                    "time_precision": "exact",
                    "confidence": 0.9,
                },
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "collapse_time",
                    "slot_type": "temporal",
                    "value_raw": "2026-11-04T07:40:00Z",
                    "value_norm": "2026-11-04T07:40:00Z",
                    "attributed_to": "Harbor Logistics Union",
                    "quote": "logged the collapse timestamp at 2026-11-04T07:40:00Z",
                    "event_time": "2026-11-04T07:40:00Z",
                    "time_precision": "exact",
                    "confidence": 0.92,
                },
            ],
        },
        "https://fictional.example.invalid/harbor-chronicle/operator-witness-03": {
            "entities": [{"type": "Product", "name": "Gantry Crane 4"}],
            "relations": [],
            "claims": [
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "reported_cause_and_cargo",
                    "slot_type": "attribution",
                    "value_raw": "55-knot crosswind gusts; two dockside drums leaking solvent",
                    "value_norm": "55-knot crosswind gusts; two dockside drums leaking solvent",
                    "attributed_to": "Eyewitness crane operator",
                    "quote": "sudden 55-knot crosswind gusts struck Gantry Crane 4 before the boom gave way. The eyewitness also stated that two dockside drums were leaking solvent near the collapsed trolley, contradicting Harbour Police assurances that no hazardous cargo was present.",
                    "event_time": "2026-11-04",
                    "time_precision": "day",
                    "confidence": 0.91,
                }
            ],
        },
        "https://fictional.example.invalid/trade-ledger/insurer-corroboration-04": {
            "entities": [
                {"type": "Location", "name": "Port Meridian"},
                {"type": "Organization", "name": "Bluewater Maritime Insurance"},
                {"type": "Organization", "name": "Capstone Marine Surveyors"},
            ],
            "relations": [
                {
                    "subject_type": "Organization",
                    "subject_name": "Bluewater Maritime Insurance",
                    "predicate": "PARTNERED_WITH",
                    "object_type": "Organization",
                    "object_name": "Capstone Marine Surveyors",
                    "event_time": "2026-11-05",
                    "quote": "Bluewater Maritime Insurance appointed Capstone Marine Surveyors to oversee the Berth 7 hull and cargo claim.",
                }
            ],
            "claims": [
                {
                    "subject_type": "Location",
                    "subject_name": "Port Meridian",
                    "predicate": "berth_capacity",
                    "slot_type": "numeric",
                    "value_raw": "twelve deep-water berths",
                    "value_norm": "12:berths",
                    "attributed_to": "Bluewater Maritime Insurance",
                    "quote": "Port Meridian operates twelve deep-water berths",
                    "event_time": "2026-11-05",
                    "time_precision": "day",
                    "confidence": 0.95,
                }
            ],
        },
        "https://fictional.example.invalid/meridian-port/correction-bulletin-05": {
            "entities": [
                {"type": "Product", "name": "Gantry Crane 4"},
                {"type": "Organization", "name": "Meridian Port Authority"},
            ],
            "relations": [],
            "claims": [
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "damaged_containers_count",
                    "slot_type": "numeric",
                    "value_raw": "19 shipping containers",
                    "value_norm": "19:containers",
                    "attributed_to": "Meridian Port Authority",
                    "quote": "Correction: An earlier Meridian Port Authority bulletin stated that 14 shipping containers were damaged at Berth 7; a verified manifest reconciliation today shows 19 shipping containers were damaged.",
                    "event_time": "2026-11-06",
                    "time_precision": "day",
                    "confidence": 0.96,
                }
            ],
        },
        "https://fictional.example.invalid/capstone/engineering-note-06": {
            "entities": [
                {"type": "Organization", "name": "Capstone Marine Surveyors"},
                {"type": "Organization", "name": "Northstar Rail Engineering"},
                {"type": "Product", "name": "Gantry Crane 4"},
            ],
            "relations": [
                {
                    "subject_type": "Organization",
                    "subject_name": "Capstone Marine Surveyors",
                    "predicate": "PARTNERED_WITH",
                    "object_type": "Organization",
                    "object_name": "Northstar Rail Engineering",
                    "event_time": "2026-11-05",
                    "quote": "Capstone Marine Surveyors partnered with Northstar Rail Engineering to test alloy samples from the failed winch assembly.",
                }
            ],
            "claims": [
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "inspection_date",
                    "slot_type": "temporal",
                    "value_raw": "yesterday's inspection",
                    "value_norm": "2026-11-05",
                    "attributed_to": "Capstone Marine Surveyors",
                    "quote": "Capstone Marine Surveyors reported yesterday's inspection of Gantry Crane 4 found sheared tie-down bolts on the seaside rail bogie.",
                    "event_time": "2026-11-05",
                    "time_precision": "day",
                    "confidence": 0.9,
                }
            ],
        },
        "https://fictional.example.invalid/northstar/alloy-dispatch-07": {
            "entities": [
                {"type": "Organization", "name": "Northstar Rail Engineering"},
                {"type": "Product", "name": "Gantry Crane 4"},
            ],
            "relations": [],
            "claims": [],
        },
    }


class FakeExtractAndAdjudicateLLM:
    model = "fake-gpt-4o-mini"

    def __init__(self) -> None:
        self.by_url = _fake_extractions_by_url()
        self.manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))

    def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
        # Discrepancy adjudication path
        if "Subject:" in user and "Claim A:" in user and "Claim B:" in user:
            if "Correction:" in user or "19 shipping containers" in user:
                return {
                    "verdict": "corrected_by_later_statement",
                    "explanation": "The later Meridian Port Authority bulletin explicitly revises its earlier 14-container figure to 19.",
                }
            if "berth_capacity" in user:
                return {
                    "verdict": "compatible",
                    "explanation": "Both sources report twelve deep-water berths.",
                }
            if "Harbour Police" in user and "Eyewitness" in user:
                # Only hazardous-cargo wording conflicts; still flagged as differs
                return {
                    "verdict": "differs",
                    "explanation": "Harbour Police reported no hazardous cargo whereas an eyewitness reported leaking solvent drums.",
                }
            return {
                "verdict": "differs",
                "explanation": "Independent sources report conflicting values for the same subject and predicate.",
            }

        # Extraction path: match by title in prompt
        for art in self.manifest["articles"]:
            if art["title"] in user:
                return self.by_url[art["canonical_url"]]
        raise KeyError(f"Unexpected prompt in fake LLM: {user[:120]}")


async def test_step_b_full_acceptance_invariants(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path / "incident.sqlite")
    gw = GraphGateway(
        GatewayConfig(
            backend="kuzu",
            kuzu_path=str(tmp_path / "incident.kuzu"),
            kuzu_buffer_mb=256,
            extraction="regex",
        )
    )
    fake_llm = FakeExtractAndAdjudicateLLM()

    async with gw:
        # Ingest Batch 1 only
        res1 = await ingest_incident_manifest(
            store=store, gateway=gw, manifest_path=MANIFEST, llm=fake_llm, batches=["batch-1"]
        )
        assert res1["committed"] == 4
        assert res1["skipped"] == 0

        snaps1 = list_snapshots(store)
        assert len(snaps1) == 1
        snap1_t = snaps1[0].known_at
        claims_s1 = claims_at_snapshot(store, snap1_t)
        assert claims_s1
        # (iv) Snapshot 1 contains NO batch-2 claims (e.g. Union 23 containers)
        assert all(c.value_norm != "23:containers" for c in claims_s1)

        # Ingest Batch 2 + Batch 3
        res2 = await ingest_incident_manifest(
            store=store, gateway=gw, manifest_path=MANIFEST, llm=fake_llm, batches=["batch-2", "batch-3"]
        )
        assert res2["committed"] == 6

        snaps = list_snapshots(store)
        assert [s.known_at for s in snaps] == [
            "2026-11-04T12:00:00Z",
            "2026-11-05T14:00:00Z",
            "2026-11-06T16:00:00Z",
        ]

        # (iv) diff(1, 2) is exact
        d12 = await diff_snapshots(store, snaps[0].known_at, snaps[1].known_at)
        assert d12.retired == []
        added_norms = {c.value_norm for c in d12.added}
        assert "23:containers" in added_norms
        assert "usd:7.8e+06" in added_norms
        assert "2026-11-04T07:40:00Z" in added_norms

        # (v) Rerunning ingestion changes nothing
        before_claims = store.execute("SELECT COUNT(*) FROM claims").fetchone()[0]
        rerun = await ingest_incident_manifest(
            store=store, gateway=gw, manifest_path=MANIFEST, llm=fake_llm
        )
        after_claims = store.execute("SELECT COUNT(*) FROM claims").fetchone()[0]
        assert rerun["committed"] == 0
        assert rerun["skipped"] == 10
        assert rerun["claims_written"] == 0
        assert before_claims == after_claims

        # (iii) Wire copies count as ONE independent source cluster
        wire_docs = [
            document_id_from_url("https://fictional.example.invalid/wire/meridian-crane-origin"),
            document_id_from_url("https://fictional.example.invalid/coastal-daily/meridian-crane-copy"),
            document_id_from_url("https://fictional.example.invalid/regional-herald/meridian-crane-copy"),
        ]
        indep = summarize_independence(store, wire_docs)
        assert indep.article_count == 3
        assert indep.independent_cluster_count == 1
        assert "1 independent source cluster" in indep.badge

        # (i) & (ii) Conflicts found while compatible pairs are not flagged; correction not auto-truth
        stored = detect_and_store_discrepancies(store, llm=fake_llm)
        predicates = {d.predicate for d in stored}
        assert "damaged_containers_count" in predicates
        assert "estimated_loss" in predicates
        assert "collapse_time" in predicates
        assert "reported_cause_and_cargo" in predicates
        assert "berth_capacity" not in predicates  # compatible corroboration not flagged!

        all_disc = list_discrepancies(store)
        corrections = [d for d in all_disc if d.verdict == "corrected_by_later_statement"]
        assert len(corrections) >= 1
        # Correction stays unreviewed (never auto-labelled as truth)
        assert all(d.review_status == "unreviewed" for d in all_disc)

        # Analyst review works
        reviewed = record_review(
            store,
            discrepancy_id=corrections[0].discrepancy_id,
            status="confirmed",
            note="Verified against manifest note.",
        )
        assert reviewed["status"] == "confirmed"

        # (vi) Fabricated citation rejected by ask_incident / verifier
        auth_doc = document_id_from_url(
            "https://fictional.example.invalid/meridian-port/authority-bulletin-01"
        )
        fake_answerer = Answerer(
            DiskCache(tmp_path / "cache"),
            mode="llm",
            completion_fn=lambda _msgs: json.dumps(
                {
                    "answer": "14 containers were damaged.",
                    "status": "supported",
                    "claims": [
                        {
                            "text": "14 containers damaged",
                            "document_id": auth_doc,
                            "quote": "COMPLETELY FABRICATED QUOTE NEVER IN ARTICLE",
                            "published_at": "2026-11-04T08:30:00Z",
                        }
                    ],
                    "unknowns": [],
                }
            ),
        )
        asked = await ask_incident(
            store=store,
            gateway=gw,
            answerer=fake_answerer,
            question="How many shipping containers were damaged at Port Meridian?",
            known_at=snaps[0].known_at,
        )
        assert asked["claims"] == []
        assert len(asked["rejected_claims"]) == 1
        assert asked["status"] == "insufficient"
        assert asked["confidence_signals"]["support"]["rejected_claims"] == 1
        assert asked["broken_chain"] is not None

        # (vii) Verified partial answer survives meta/synonym query terms; insufficient w/ all terms has no fake broken_chain
        partial_ans = Answerer(
            DiskCache(tmp_path / "cache_partial"),
            mode="llm",
            completion_fn=lambda _msgs: json.dumps(
                {
                    "answer": "Port Authority reported 14 damaged containers; cause remains under investigation.",
                    "status": "partially_supported",
                    "claims": [
                        {
                            "text": "14 shipping containers damaged",
                            "document_id": auth_doc,
                            "quote": "The Meridian Port Authority reported that 14 shipping containers were damaged",
                            "published_at": "2026-11-04T08:30:00Z",
                        }
                    ],
                    "unknowns": ["Final root cause pending investigation."],
                }
            ),
        )
        partial_res = await ask_incident(
            store=store,
            gateway=gw,
            answerer=partial_ans,
            question="What relationships connect Port Meridian, containers, and investigators?",
            known_at=None,
        )
        assert partial_res["status"] == "partially_supported"
        assert len(partial_res["claims"]) == 1
        assert partial_res["broken_chain"] is None
        assert partial_res["confidence_signals"]["extraction"]["mean_confidence"] is not None

        empty_insuff = Answerer(
            DiskCache(tmp_path / "cache_insuff"),
            mode="llm",
            completion_fn=lambda _msgs: json.dumps(
                {
                    "answer": "Insufficient information.",
                    "status": "insufficient",
                    "claims": [],
                    "unknowns": ["Authority did not confirm cause."],
                }
            ),
        )
        insuff_res = await ask_incident(
            store=store,
            gateway=gw,
            answerer=empty_insuff,
            question="Port Meridian containers?",
            known_at=None,
        )
        assert insuff_res["status"] == "insufficient"
        assert insuff_res["broken_chain"] is None

    store.close()


async def test_step_b_validator_rejects_fabricated_quote(tmp_path: Path) -> None:
    gw = GraphGateway(GatewayConfig(backend="kuzu", kuzu_path=str(tmp_path / "v.kuzu"), kuzu_buffer_mb=128))
    bad_raw = {
        "entities": [{"type": "Product", "name": "Gantry Crane 4"}],
        "relations": [],
        "claims": [
            {
                "subject_type": "Product",
                "subject_name": "Gantry Crane 4",
                "predicate": "damaged_containers_count",
                "slot_type": "numeric",
                "value_raw": "99",
                "quote": "THIS QUOTE DOES NOT EXIST IN BODY",
                "time_precision": "exact",
            }
        ],
    }
    res = parse_and_validate_extraction(
        raw=bad_raw, version_id="v1", body="Actual short body.", gateway=gw
    )
    # Parser skips ungrounded quotes; direct validate_extraction catches invalid inputs
    assert res.claims == []

    from casegraph.ingestion.validate import ValidatedClaim, validate_extraction

    with pytest.raises(ClaimValidationError):
        validate_extraction(
            version_id="v1",
            body="Actual short body.",
            entities=[],
            relations=[],
            claims=[
                ValidatedClaim(
                    claim_key="ck",
                    version_id="v1",
                    subject_id="product:gantry-crane-4",
                    subject_name="Gantry Crane 4",
                    subject_type="Product",
                    predicate="count",
                    slot_type="numeric",
                    value_raw="99",
                    value_norm="99",
                    attributed_to=None,
                    quote="NOT IN BODY",
                    char_start=0,
                    char_end=5,
                    event_time=None,
                    time_precision="exact",
                    extraction_confidence=0.9,
                )
            ],
        )

