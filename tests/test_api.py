"""API tests for Step C endpoints over the FICTIONAL incident workspace (offline fake LLM)."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from casegraph.api.main import WorkspaceState, create_app
from casegraph.graph.gateway import GatewayConfig, GraphGateway
from casegraph.ingestion.extract import ingest_incident_manifest
from casegraph.ingestion.fictional_seed import fictional_seed_extractions
from casegraph.reasoning.answer import Answerer
from casegraph.reasoning.discrepancy import detect_and_store_discrepancies
from casegraph.storage.cache import DiskCache
from casegraph.storage.sqlite import EvidenceStore, document_id_from_url
from tests.test_step_b import FakeExtractAndAdjudicateLLM


async def _make_test_state(tmp_path: Path) -> WorkspaceState:
    store = EvidenceStore(tmp_path / "api.sqlite")
    gw = GraphGateway(
        GatewayConfig(
            backend="kuzu",
            kuzu_path=str(tmp_path / "api.kuzu"),
            kuzu_buffer_mb=256,
            extraction="regex",
        )
    )
    await gw.__aenter__()
    llm = FakeExtractAndAdjudicateLLM()
    await ingest_incident_manifest(
        store=store,
        gateway=gw,
        manifest_path="data/incident/manifest.json",
        llm=llm,
        seed_extractions=fictional_seed_extractions(),
    )
    detect_and_store_discrepancies(store, llm=llm)

    auth_doc = document_id_from_url(
        "https://fictional.example.invalid/meridian-port/authority-bulletin-01"
    )
    answerer = Answerer(
        DiskCache(tmp_path / "cache"),
        mode="llm",
        completion_fn=lambda _msgs: json.dumps(
            {
                "answer": "14 shipping containers were reported damaged initially.",
                "status": "supported",
                "claims": [
                    {
                        "text": "14 shipping containers damaged",
                        "document_id": auth_doc,
                        "quote": "The Meridian Port Authority reported that 14 shipping containers were damaged",
                        "published_at": "2026-11-04T08:30:00Z",
                    }
                ],
                "unknowns": [],
            }
        ),
    )
    return WorkspaceState(store=store, gateway=gw, answerer=answerer)


async def test_api_endpoints_and_static_ui(tmp_path: Path) -> None:
    ws = await _make_test_state(tmp_path)
    app = create_app(state=ws)
    try:
        with TestClient(app) as client:
            ui = client.get("/")
            assert ui.status_code == 200
            assert "FICTIONAL" in ui.text

            hz = client.get("/healthz")
            assert hz.status_code == 200
            assert hz.json()["status"] == "ok"
            assert hz.json()["fictional"] is True
            assert hz.json()["snapshots"] == 3

            snaps = client.get("/snapshots").json()["snapshots"]
            assert len(snaps) == 3

            diff = client.get("/diff", params={"since": snaps[0]["known_at"], "until": snaps[1]["known_at"]})
            assert diff.status_code == 200
            assert len(diff.json()["added"]) >= 1

            discs = client.get("/discrepancies").json()["discrepancies"]
            assert len(discs) >= 3
            did = discs[0]["discrepancy_id"]

            rev = client.post(
                f"/discrepancies/{did}/reviews",
                json={"status": "confirmed", "note": "Reviewed in test"},
            )
            assert rev.status_code == 200
            assert rev.json()["status"] == "confirmed"

            bad_rev = client.post(
                f"/discrepancies/{did}/reviews",
                json={"status": "invalid_status"},
            )
            assert bad_rev.status_code == 400

            ask = client.post(
                "/ask",
                json={
                    "question": "How many shipping containers were damaged at Port Meridian?",
                    "known_at": snaps[0]["known_at"],
                },
            )
            assert ask.status_code == 200
            payload = ask.json()
            assert payload["fictional"] is True
            assert payload["status"] == "supported"
            assert len(payload["claims"]) == 1
            assert payload["claims"][0]["char_start"] is not None
            assert payload["independence"]["independent_cluster_count"] >= 1
    finally:
        await ws.gateway.__aexit__(None, None, None)
        ws.store.close()

