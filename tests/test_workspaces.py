"""Phase 1 tests: migrations, workspace isolation/leak, LRU eviction, security, archive/delete, export."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from casegraph.api.main import create_app
from casegraph.ingestion.extract import ingest_incident_manifest
from casegraph.ingestion.fictional_seed import fictional_seed_extractions
from casegraph.reasoning.answer import Answerer
from casegraph.reasoning.discrepancy import detect_and_store_discrepancies
from casegraph.storage.cache import DiskCache
from casegraph.storage.sqlite import EvidenceStore
from casegraph.workspaces import WorkspaceManager
from tests.test_step_b import FakeExtractAndAdjudicateLLM


def _stub_answerer_factory(ws_dir: Path) -> Answerer:
    return Answerer(DiskCache(ws_dir / "llm_cache"), mode="stub")


def test_migrations_record_schema_version(tmp_path: Path) -> None:
    db = tmp_path / "ev.sqlite"
    store = EvidenceStore(db)
    versions = store.execute("SELECT version, name FROM schema_version ORDER BY version").fetchall()
    applied = [(r["version"], r["name"]) for r in versions]
    assert (1, "0001_initial.sql") in applied
    assert (2, "0002_jobs.sql") in applied
    store.close()

    # Re-opening is idempotent.
    store2 = EvidenceStore(db)
    versions2 = store2.execute("SELECT version FROM schema_version").fetchall()
    assert len(versions2) == len(versions)
    store2.close()


async def test_workspace_isolation_and_no_cross_leak(tmp_path: Path) -> None:
    mgr = WorkspaceManager(
        registry_path=tmp_path / "reg.sqlite",
        workspaces_root=tmp_path / "ws",
        max_open=3,
        answerer_factory=_stub_answerer_factory,
    )
    ws_a = mgr.create_workspace(name="Case Alpha", slug="case-alpha", fictional=True, is_default=True)
    ws_b = mgr.create_workspace(name="Case Beta", slug="case-beta", description="Empty case")

    # Seed fictional fixture into ws_a only
    async with mgr.lease(ws_a.workspace_id) as ha:
        llm = FakeExtractAndAdjudicateLLM()
        await ingest_incident_manifest(
            store=ha.store,
            gateway=ha.gateway,
            manifest_path="data/incident/manifest.json",
            llm=llm,
            seed_extractions=fictional_seed_extractions(),
        )
        detect_and_store_discrepancies(ha.store, llm=llm)

    app = create_app(manager=mgr)
    try:
        with TestClient(app) as client:
            # ws_a has 3 snapshots & discrepancies
            assert len(client.get(f"/workspaces/{ws_a.workspace_id}/snapshots").json()["snapshots"]) == 3
            assert len(client.get(f"/workspaces/{ws_a.workspace_id}/discrepancies").json()["discrepancies"]) >= 3

            # ws_b must see ZERO snapshots, ZERO claims, ZERO discrepancies, and abstain on /ask
            assert client.get(f"/workspaces/{ws_b.workspace_id}/snapshots").json()["snapshots"] == []
            assert client.get(f"/workspaces/{ws_b.workspace_id}/discrepancies").json()["discrepancies"] == []
            ask_b = client.post(
                f"/workspaces/{ws_b.workspace_id}/ask",
                json={"question": "How many shipping containers were damaged at Port Meridian?"},
            )
            assert ask_b.status_code == 200
            assert ask_b.json()["status"] == "insufficient"
            assert ask_b.json()["claims"] == []

            # Legacy unprefixed routes alias to default workspace (ws_a)
            assert len(client.get("/snapshots").json()["snapshots"]) == 3
            assert len(client.get("/discrepancies").json()["discrepancies"]) >= 3
            ask_legacy = client.post("/ask", json={"question": "Port Meridian containers"})
            assert ask_legacy.status_code == 200
    finally:
        await mgr.close_all()


async def test_lru_eviction_and_reload(tmp_path: Path) -> None:
    mgr = WorkspaceManager(
        registry_path=tmp_path / "reg.sqlite",
        workspaces_root=tmp_path / "ws",
        max_open=2,
        answerer_factory=_stub_answerer_factory,
    )
    try:
        w1 = mgr.create_workspace(name="One", slug="ws-one")
        w2 = mgr.create_workspace(name="Two", slug="ws-two")
        w3 = mgr.create_workspace(name="Three", slug="ws-three")

        h1 = await mgr.get(w1.workspace_id)
        h1.store.execute(
            "INSERT INTO documents(document_id, canonical_url, publisher, title, corpus) VALUES (?,?,?,?,?)",
            ("doc1", "https://example.invalid/1", "Pub", "Title", "incident"),
        )
        h1.store.commit()

        await mgr.get(w2.workspace_id)
        assert mgr.open_workspace_ids() == [w1.workspace_id, w2.workspace_id]

        # Opening w3 must evict w1 (LRU) and close w1's gateway cleanly
        await mgr.get(w3.workspace_id)
        assert mgr.open_workspace_ids() == [w2.workspace_id, w3.workspace_id]
        assert h1.gateway._graph is None

        # Reloading w1 restores its persisted SQLite document and evicts w2
        h1_reloaded = await mgr.get(w1.workspace_id)
        assert mgr.open_workspace_ids() == [w3.workspace_id, w1.workspace_id]
        row = h1_reloaded.store.execute("SELECT title FROM documents WHERE document_id='doc1'").fetchone()
        assert row is not None and row["title"] == "Title"

        # Concurrent leases across 3 workspaces do not crash
        async def _touch(wid: str) -> str:
            async with mgr.lease(wid) as h:
                await asyncio.sleep(0.01)
                return h.workspace_id

        got = await asyncio.gather(_touch(w1.workspace_id), _touch(w2.workspace_id), _touch(w3.workspace_id))
        assert set(got) == {w1.workspace_id, w2.workspace_id, w3.workspace_id}
    finally:
        await mgr.close_all()


async def test_api_validation_archive_delete_and_export(tmp_path: Path) -> None:
    mgr = WorkspaceManager(
        registry_path=tmp_path / "reg.sqlite",
        workspaces_root=tmp_path / "ws",
        max_open=3,
        answerer_factory=_stub_answerer_factory,
    )
    default_ws = mgr.create_workspace(name="Default", slug="default-case", is_default=True)
    target = mgr.create_workspace(name="Target Case", slug="target-case")
    async with mgr.lease(target.workspace_id) as h:
        llm = FakeExtractAndAdjudicateLLM()
        await ingest_incident_manifest(
            store=h.store,
            gateway=h.gateway,
            manifest_path="data/incident/manifest.json",
            llm=llm,
            seed_extractions=fictional_seed_extractions(),
            batches=["batch-1", "batch-2"],
        )
        detect_and_store_discrepancies(h.store, llm=llm)

    app = create_app(manager=mgr)
    try:
        with TestClient(app) as client:
            # Invalid slugs & path-traversal rejected
            for bad_slug in ("../etc", "BadSlug", "a", "foo/bar", "has spaces"):
                r = client.post("/workspaces", json={"name": "Bad", "slug": bad_slug})
                assert r.status_code == 422

            assert client.get("/workspaces/../../etc").status_code in (404, 422)
            assert client.get("/workspaces/not-a-hex-id").status_code == 422

            # Duplicate slug rejected with 409
            assert client.post("/workspaces", json={"name": "Dup", "slug": "target-case"}).status_code == 409

            # Update works
            patch = client.patch(
                f"/workspaces/{target.workspace_id}",
                json={"name": "Target Renamed", "spend_cap_usd": 2.5},
            )
            assert patch.status_code == 200
            assert patch.json()["name"] == "Target Renamed"
            assert patch.json()["spend_cap_usd"] == 2.5

            # Export returns valid ZIP containing evidence.sqlite + export.json
            exp = client.get(f"/workspaces/{target.workspace_id}/export")
            assert exp.status_code == 200
            assert exp.headers["content-type"] == "application/zip"
            with zipfile.ZipFile(io.BytesIO(exp.content)) as zf:
                assert set(zf.namelist()) == {"evidence.sqlite", "export.json"}
                dump = json.loads(zf.read("export.json").decode("utf-8"))
                assert dump["workspace"]["slug"] == "target-case"
                assert len(dump["claims"]) > 0
                assert all("review_status" in c for c in dump["claims"])

            # Archive hides from default listing, keeps reads/export, blocks writes
            arch = client.post(f"/workspaces/{target.workspace_id}/archive")
            assert arch.status_code == 200 and arch.json()["status"] == "archived"
            active_ids = {w["workspace_id"] for w in client.get("/workspaces").json()["workspaces"]}
            assert default_ws.workspace_id in active_ids
            assert target.workspace_id not in active_ids
            all_ids = {
                w["workspace_id"]
                for w in client.get("/workspaces", params={"include_archived": "true"}).json()["workspaces"]
            }
            assert target.workspace_id in all_ids

            # Mutations on archived workspace return 409
            assert client.patch(f"/workspaces/{target.workspace_id}", json={"name": "Blocked"}).status_code == 409
            discs = client.get(f"/workspaces/{target.workspace_id}/discrepancies").json()["discrepancies"]
            assert (
                client.post(
                    f"/workspaces/{target.workspace_id}/discrepancies/{discs[0]['discrepancy_id']}/reviews",
                    json={"status": "confirmed"},
                ).status_code
                == 409
            )

            # Soft-delete requires exact ?confirm=<slug>
            assert client.delete(f"/workspaces/{target.workspace_id}", params={"confirm": "wrong"}).status_code == 422
            d_ok = client.delete(f"/workspaces/{target.workspace_id}", params={"confirm": "target-case"})
            assert d_ok.status_code == 200 and d_ok.json()["status"] == "deleted"
            assert client.get(f"/workspaces/{target.workspace_id}").status_code == 404

            # L1 evidence.sqlite file stays untouched on disk (append-only)
            assert target.db_path.exists()
            conn = sqlite3.connect(target.db_path)
            assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] > 0
            conn.close()
    finally:
        await mgr.close_all()


async def test_legacy_workspace_dir_migrates_in_place_without_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy_dir = tmp_path / "legacy_demo"
    legacy_dir.mkdir()
    legacy_db = legacy_dir / "workspace.sqlite"
    store = EvidenceStore(legacy_db)
    store.execute(
        "INSERT INTO documents(document_id, canonical_url, publisher, title, corpus) VALUES (?,?,?,?,?)",
        ("leg1", "https://example.invalid/leg", "Wire", "Legacy Doc", "incident"),
    )
    store.execute(
        "INSERT INTO document_versions(version_id, document_id, content_hash, body, published_at) "
        "VALUES (?,?,?,?,?)",
        ("ver1", "leg1", "ch1", "Legacy body.", "2026-11-04T08:00:00Z"),
    )
    store.execute(
        "INSERT INTO ingestion_runs(run_id, version_id, profile, status, known_at) VALUES (?,?,?,?,?)",
        ("r1", "ver1", "incident:batch-1", "committed", "2026-11-04T12:00:00Z"),
    )
    store.commit()
    store.close()

    monkeypatch.setenv("CASEGRAPH_WORKSPACE_DIR", str(legacy_dir))
    monkeypatch.setenv("CASEGRAPH_REGISTRY_PATH", str(tmp_path / "reg.sqlite"))
    monkeypatch.setenv("CASEGRAPH_WORKSPACES_DIR", str(tmp_path / "ws_root"))
    monkeypatch.setenv("CASEGRAPH_DEMO_MODE", "stub")

    from casegraph.api.main import bootstrap_manager

    mgr = await bootstrap_manager()
    try:
        items = mgr.list_workspaces()
        assert len(items) == 1
        meta = items[0]
        assert meta.name == "Port Meridian (fictional demo)"
        assert meta.storage_dir == legacy_dir.resolve()
        assert meta.db_path == legacy_db.resolve()
        # No copy made under ws_root
        assert not (tmp_path / "ws_root" / meta.workspace_id).exists()
        async with mgr.lease(meta.workspace_id) as h:
            cnt = h.store.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            assert cnt == 1
    finally:
        await mgr.close_all()

