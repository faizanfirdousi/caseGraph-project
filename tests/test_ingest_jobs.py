"""Offline end-to-end and unit tests for Phase 2 Part A (background ingest jobs, API, safety valves)."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from casegraph.api.main import create_app
from casegraph.config import MissingCredentialsError
from casegraph.reasoning.answer import Answerer
from casegraph.storage.cache import DiskCache
from casegraph.workspaces.manager import WorkspaceManager


class FakeStructuredLLM:
    """Deterministic offline JSON LLM test double (no network, no live API key)."""

    model = "fake-extract-v1"

    def __init__(
        self,
        *,
        delay_s: float = 0.0,
        fail_if: Callable[[str], bool] | None = None,
    ) -> None:
        self.delay_s = delay_s
        self.fail_if = fail_if
        self.extract_calls: list[str] = []
        self.adjudicate_calls: list[str] = []

    def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        if self.fail_if is not None and self.fail_if(user):
            raise RuntimeError("Simulated LLM failure")

        if "verdict" in system and "compatible" in system:
            self.adjudicate_calls.append(user)
            return {
                "verdict": "differs",
                "explanation": "Independent sources disagree on reported figures.",
            }

        self.extract_calls.append(user)
        # Extract verbatim body after "BODY:\n"
        body = user.split("BODY:\n", 1)[-1] if "BODY:\n" in user else user
        pub_m = re.search(r"^Publisher:\s*(.+)$", user, re.MULTILINE)
        publisher = pub_m.group(1).strip() if pub_m else "Test Wire"

        # Match patterns like: "<SubjectName> <predicate_tag> <N> <unit> ..." or fall back to first sentence.
        num_m = re.search(
            r"([A-Z][A-Za-z0-9 ]{2,35}?)\s+(reported|reportedly lost|damaged|spilled)\s+(\d+\s+[a-zA-Z]+)",
            body,
        )
        if num_m:
            subj = num_m.group(1).strip()
            pred = "COUNT_REPORTED"
            val_raw = num_m.group(3).strip()
            val_norm = val_raw.split()[0]
            quote = num_m.group(0)
            return {
                "entities": [
                    {"type": "Location", "name": subj},
                    {"type": "Organization", "name": publisher},
                ],
                "relations": [
                    {
                        "subject_type": "Organization",
                        "subject_name": publisher,
                        "predicate": "REPORTED_ON",
                        "object_type": "Location",
                        "object_name": subj,
                        "event_time": None,
                        "quote": quote,
                    }
                ],
                "claims": [
                    {
                        "subject_type": "Location",
                        "subject_name": subj,
                        "predicate": pred,
                        "slot_type": "numeric",
                        "value_raw": val_raw,
                        "value_norm": val_norm,
                        "attributed_to": publisher,
                        "event_time": "2026-04-01",
                        "time_precision": "day",
                        "quote": quote,
                        "confidence": 0.92,
                    }
                ],
            }

        # Fallback: pick first non-empty sentence for arbitrary text (e.g. Port Meridian manifest articles).
        first_line = next((ln.strip() for ln in body.splitlines() if ln.strip()), body[:80].strip())
        quote = first_line[:120]
        return {
            "entities": [{"type": "Organization", "name": publisher}],
            "relations": [],
            "claims": [
                {
                    "subject_type": "Organization",
                    "subject_name": publisher,
                    "predicate": "STATEMENT",
                    "slot_type": "text",
                    "value_raw": quote[:60],
                    "value_norm": quote[:60].lower(),
                    "attributed_to": publisher,
                    "event_time": None,
                    "time_precision": "unknown",
                    "quote": quote,
                    "confidence": 0.8,
                }
            ],
        }


def _offline_manager(tmp_path: Path) -> WorkspaceManager:
    mgr = WorkspaceManager(
        registry_path=tmp_path / "registry.sqlite",
        workspaces_root=tmp_path / "workspaces",
        kuzu_buffer_mb=64,
        answerer_factory=lambda p: Answerer(DiskCache(p / "llm_cache"), mode="stub"),
    )
    mgr.create_workspace(
        name="Default Case",
        slug="default-case",
        fictional=False,
        notice="TEST CASE WORKSPACE",
        is_default=True,
    )
    return mgr


def _wait_for_job(client: TestClient, ws_id: str, job_id: str, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get(f"/workspaces/{ws_id}/jobs/{job_id}")
        assert res.status_code == 200
        data = res.json()
        if data["status"] in {"committed", "failed", "cancelled"}:
            return data
        time.sleep(0.05)
    raise TimeoutError(f"Job {job_id} did not settle within {timeout}s")


def test_ingest_disabled_and_archived_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = _offline_manager(tmp_path)
    llm = FakeStructuredLLM()
    monkeypatch.delenv("CASEGRAPH_INGEST_ENABLED", raising=False)

    app = create_app(manager=mgr, llm_factory=lambda: llm)
    try:
        with TestClient(app) as client:
            ws_id = mgr.default_workspace_id()
            # Default disabled -> 403
            r_prev = client.post(
                f"/workspaces/{ws_id}/ingest/preview",
                json={
                    "articles": [
                        {
                            "title": "T1",
                            "publisher": "Pub",
                            "published_at": "2026-04-01",
                            "body": "Rivergate Depot reported 5 trucks delayed.",
                        }
                    ]
                },
            )
            assert r_prev.status_code == 403
            r_ing = client.post(f"/workspaces/{ws_id}/ingest", json={"articles": []})
            assert r_ing.status_code == 403
            assert client.post("/workspaces/sample").status_code == 403

            # Enable ingest, create second workspace, archive it -> 409
            monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
            ws2 = client.post("/workspaces", json={"name": "Archived One"}).json()["workspace_id"]
            assert client.post(f"/workspaces/{ws2}/archive").status_code == 200
            r_arch = client.post(
                f"/workspaces/{ws2}/ingest",
                json={
                    "articles": [
                        {
                            "title": "T1",
                            "publisher": "Pub",
                            "published_at": "2026-04-01",
                            "body": "Rivergate Depot reported 5 trucks delayed.",
                        }
                    ]
                },
            )
            assert r_arch.status_code == 409
    finally:
        asyncio.run(mgr.close_all())


def test_async_nonblocking_and_idempotency(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
    mgr = _offline_manager(tmp_path)
    llm = FakeStructuredLLM(delay_s=0.18)

    article = {
        "title": "Rivergate update",
        "publisher": "Metro Desk",
        "published_at": "2026-04-01T10:00:00Z",
        "canonical_url": "https://example.org/rivergate-1",
        "body": "Rivergate Depot damaged 12 containers in storm.",
    }

    app = create_app(manager=mgr, llm_factory=lambda: llm)
    try:
        with TestClient(app) as client:
            ws_id = mgr.default_workspace_id()

            t0 = time.monotonic()
            r1 = client.post(f"/workspaces/{ws_id}/ingest", json={"articles": [article]})
            elapsed = time.monotonic() - t0
            assert r1.status_code == 202
            assert elapsed < 0.12  # returned immediately before 0.18s extraction finishes
            job1 = _wait_for_job(client, ws_id, r1.json()["job_id"])
            assert job1["status"] == "committed"
            assert job1["done"] == 1
            calls_after_first = len(llm.extract_calls)
            assert calls_after_first == 1

            # Preview sees second submit as duplicate
            prev = client.post(f"/workspaces/{ws_id}/ingest/preview", json={"articles": [article]})
            assert prev.status_code == 200
            assert prev.json()["duplicate_articles"] == 1
            assert prev.json()["new_articles"] == 0

            # Double submit skips committed version idempotently
            r2 = client.post(f"/workspaces/{ws_id}/ingest", json={"articles": [article]})
            assert r2.status_code == 202
            job2 = _wait_for_job(client, ws_id, r2.json()["job_id"])
            assert job2["status"] == "committed"
            assert job2["items"][0]["status"] == "skipped"
            assert len(llm.extract_calls) == calls_after_first

            docs = client.get(f"/workspaces/{ws_id}/documents").json()["documents"]
            assert len(docs) == 1
            assert docs[0]["status"] == "committed"
    finally:
        asyncio.run(mgr.close_all())


def test_partial_failure_and_retry_fixes_only_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
    mgr = _offline_manager(tmp_path)
    state = {"fail_marker": True}
    llm = FakeStructuredLLM(fail_if=lambda user: state["fail_marker"] and "FORCE_FAIL" in user)

    articles = [
        {
            "title": "Good One",
            "publisher": "Pub A",
            "published_at": "2026-04-01",
            "canonical_url": "https://example.org/good1",
            "body": "North Pier damaged 3 cranes on Monday.",
        },
        {
            "title": "Failing Doc",
            "publisher": "Pub B",
            "published_at": "2026-04-01",
            "canonical_url": "https://example.org/bad1",
            "body": "FORCE_FAIL East Terminal damaged 8 gates overnight.",
        },
        {
            "title": "Good Two",
            "publisher": "Pub C",
            "published_at": "2026-04-01",
            "canonical_url": "https://example.org/good2",
            "body": "South Wharf damaged 4 forklifts during wind.",
        },
    ]

    app = create_app(manager=mgr, llm_factory=lambda: llm)
    try:
        with TestClient(app) as client:
            ws_id = mgr.default_workspace_id()
            r = client.post(f"/workspaces/{ws_id}/ingest", json={"articles": articles})
            assert r.status_code == 202
            job_id = r.json()["job_id"]
            job = _wait_for_job(client, ws_id, job_id)
            assert job["status"] == "failed"
            assert job["done"] == 2
            assert len(llm.extract_calls) == 2

            statuses = {it["title"]: it["status"] for it in job["items"]}
            assert statuses["Good One"] == "committed"
            assert statuses["Good Two"] == "committed"
            assert statuses["Failing Doc"] == "failed"

            # Now clear failure condition and retry: only the 1 failed item should invoke the LLM
            state["fail_marker"] = False
            calls_before_retry = len(llm.extract_calls)
            r_retry = client.post(f"/workspaces/{ws_id}/jobs/{job_id}/retry")
            assert r_retry.status_code == 200
            job_retried = _wait_for_job(client, ws_id, job_id)
            assert job_retried["status"] == "committed"
            assert job_retried["done"] == 3
            assert len(llm.extract_calls) == calls_before_retry + 1
    finally:
        asyncio.run(mgr.close_all())


def test_cancel_budget_and_missing_key_fail_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
    monkeypatch.setenv("CASEGRAPH_EXTRACT_CONCURRENCY", "1")
    mgr = _offline_manager(tmp_path)

    # 1. Cancel running job cleanly
    slow_llm = FakeStructuredLLM(delay_s=0.15)
    app = create_app(manager=mgr, llm_factory=lambda: slow_llm)
    try:
        with TestClient(app) as client:
            ws_id = mgr.default_workspace_id()
            batch = [
                {
                    "title": f"Slow {i}",
                    "publisher": f"Pub {i}",
                    "published_at": "2026-04-01",
                    "canonical_url": f"https://example.org/slow-{i}",
                    "body": f"Pier {i} damaged {i + 2} cranes yesterday.",
                }
                for i in range(4)
            ]
            job_id = client.post(f"/workspaces/{ws_id}/ingest", json={"articles": batch}).json()["job_id"]
            time.sleep(0.08)
            r_can = client.post(f"/workspaces/{ws_id}/jobs/{job_id}/cancel")
            assert r_can.status_code == 200
            settled = _wait_for_job(client, ws_id, job_id)
            assert settled["status"] == "cancelled"
    finally:
        asyncio.run(mgr.close_all())

    # 2. Budget exceeded (max_llm_calls & spend_cap_usd)
    mgr2 = _offline_manager(tmp_path / "b2")
    fast_llm = FakeStructuredLLM()
    app2 = create_app(manager=mgr2, llm_factory=lambda: fast_llm)
    try:
        with TestClient(app2) as client:
            ws_id = mgr2.default_workspace_id()
            batch = [
                {
                    "title": f"Bud {i}",
                    "publisher": f"Pub {i}",
                    "published_at": "2026-04-01",
                    "canonical_url": f"https://example.org/bud-{i}",
                    "body": f"Berth {i} damaged {i + 5} containers.",
                }
                for i in range(3)
            ]
            r = client.post(
                f"/workspaces/{ws_id}/ingest",
                json={"articles": batch, "max_llm_calls": 1},
            )
            assert r.status_code == 202
            job = _wait_for_job(client, ws_id, r.json()["job_id"])
            assert job["status"] == "failed"
            assert job["error"] == "budget_exceeded"

            # Reached spend_cap_usd on workspace rejects before queuing
            ws_cap = client.post(
                "/workspaces", json={"name": "Zero Budget", "spend_cap_usd": 0.0}
            ).json()["workspace_id"]
            r_cap = client.post(f"/workspaces/{ws_cap}/ingest", json={"articles": batch[:1]})
            assert r_cap.status_code == 402
            assert "budget_exceeded" in r_cap.json()["detail"]
    finally:
        asyncio.run(mgr2.close_all())

    # 3. No silent fallback when no API key and no llm_factory
    for var in (
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "GEMINI_API_KEY",
        "GROQ_API_KEY",
        "BEDROCK_MANTLE_API_KEY",
        "AWS_BEARER_TOKEN_BEDROCK",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_PROFILE",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "CASEGRAPH_MODEL",
    ):
        monkeypatch.setenv(var, "")
    monkeypatch.setattr("casegraph.config.load_env", lambda *_a, **_kw: None)
    from casegraph.workspaces.jobs import build_live_llm_client

    with pytest.raises(MissingCredentialsError):
        build_live_llm_client()


def test_crash_recovery_marks_running_interrupted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
    mgr = _offline_manager(tmp_path)
    llm = FakeStructuredLLM()

    async def _seed_interrupted() -> tuple[str, str, str]:
        ws_id = mgr.default_workspace_id()
        # Create an idle second workspace that should not be opened by startup recovery
        idle_ws = mgr.create_workspace(name="Idle WS").workspace_id
        async with mgr.lease(ws_id) as handle:
            job_id = "deadbeef" * 4
            payload = {
                "articles": [
                    {
                        "item_ref": "item-0-crash",
                        "title": "Crash Article",
                        "publisher": "Recovery Desk",
                        "published_at": "2026-04-02",
                        "canonical_url": "https://example.org/crash-1",
                        "body": "West Basin damaged 9 pallets on arrival.",
                    }
                ]
            }
            handle.store.execute(
                "INSERT INTO jobs(job_id, kind, status, payload_json, done, total, max_llm_calls, created_at, started_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (job_id, "ingest", "running", json.dumps(payload), 0, 1, 4, "2026-04-02T00:00:00+00:00", "2026-04-02T00:00:01+00:00"),
            )
            handle.store.execute(
                "INSERT INTO job_items(job_id, item_ref, status) VALUES (?,?,?)",
                (job_id, "item-0-crash", "running"),
            )
            handle.store.commit()
            mgr.enqueue_pending_job(ws_id, job_id, "2026-04-02T00:00:00+00:00")
            await mgr.evict(ws_id)
            return ws_id, job_id, idle_ws

    try:
        ws_id, job_id, idle_ws = asyncio.run(_seed_interrupted())
        assert idle_ws not in mgr.open_workspace_ids()

        # create_app lifespan automatically runs recover_interrupted_jobs on startup
        app = create_app(manager=mgr, llm_factory=lambda: llm)
        with TestClient(app) as client:
            assert idle_ws not in mgr.open_workspace_ids()
            job = client.get(f"/workspaces/{ws_id}/jobs/{job_id}").json()
            assert job["status"] == "failed"
            assert job["error"] == "interrupted"
            assert job["items"][0]["status"] == "failed"
            assert job["items"][0]["error"] == "interrupted"

            # Retrying the interrupted job finishes cleanly
            client.post(f"/workspaces/{ws_id}/jobs/{job_id}/retry")
            settled = _wait_for_job(client, ws_id, job_id)
            assert settled["status"] == "committed"
            assert settled["done"] == 1
    finally:
        asyncio.run(mgr.close_all())


def test_validation_caps_multipart_conflicts_and_workspace_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
    mgr = _offline_manager(tmp_path)
    llm = FakeStructuredLLM()

    app = create_app(manager=mgr, llm_factory=lambda: llm)
    try:
        with TestClient(app) as client:
            ws_a = mgr.default_workspace_id()
            ws_b = client.post("/workspaces", json={"name": "Case Bravo"}).json()["workspace_id"]

            # Missing / invalid published_at rejected cleanly (422)
            bad_date = client.post(
                f"/workspaces/{ws_a}/ingest",
                json={"articles": [{"title": "X", "publisher": "P", "published_at": "yesterday", "body": "Text"}]},
            )
            assert bad_date.status_code == 422

            # Over 50 articles rejected (413)
            too_many = [
                {
                    "title": f"T{i}",
                    "publisher": "P",
                    "published_at": "2026-04-01",
                    "body": f"Pier {i} damaged 1 crane.",
                }
                for i in range(51)
            ]
            assert client.post(f"/workspaces/{ws_a}/ingest", json={"articles": too_many}).status_code == 413

            # Body > 200 KB rejected (413)
            big_body = "A" * (200 * 1024 + 10)
            assert (
                client.post(
                    f"/workspaces/{ws_a}/ingest",
                    json={"articles": [{"title": "Big", "publisher": "P", "published_at": "2026-04-01", "body": big_body}]},
                ).status_code
                == 413
            )

            # Multipart > 5 MB rejected (413)
            huge_bytes = b"X" * (5 * 1024 * 1024 + 50)
            r_huge = client.post(
                f"/workspaces/{ws_a}/ingest",
                files=[("files", ("huge.txt", huge_bytes, "text/plain"))],
                data={"publisher": "Pub", "published_at": "2026-04-01"},
            )
            assert r_huge.status_code == 413

            # Multipart valid HTML + conflicting pasted numbers in ws_a -> discrepancy!
            pair_a = [
                {
                    "title": "Harbor Police Initial Note",
                    "publisher": "Harbor Police",
                    "published_at": "2026-04-01",
                    "canonical_url": "https://example.org/a1",
                    "body": "Terminal Four damaged 12 containers at dawn.",
                },
                {
                    "title": "Dock Union Statement",
                    "publisher": "Dock Union",
                    "published_at": "2026-04-02",
                    "canonical_url": "https://example.org/a2",
                    "body": "Terminal Four damaged 19 containers according to gate logs.",
                },
            ]
            # Concurrent ingestion into ws_a and ws_b (multipart in ws_b)
            ja = client.post(f"/workspaces/{ws_a}/ingest", json={"articles": pair_a}).json()["job_id"]
            jb = client.post(
                f"/workspaces/{ws_b}/ingest",
                files=[
                    (
                        "files",
                        (
                            "note.html",
                            b"<html><head><title>Bravo Dispatch</title></head><body><p>Warehouse Bravo damaged 7 trucks on route 9.</p></body></html>",
                            "text/html",
                        ),
                    )
                ],
                data={"publisher": "Bravo Times", "published_at": "2026-04-03"},
            ).json()["job_id"]

            assert _wait_for_job(client, ws_a, ja)["status"] == "committed"
            assert _wait_for_job(client, ws_b, jb)["status"] == "committed"

            # Discrepancy detected cleanly in ws_a; zero cross-workspace leak
            discs_a = client.get(f"/workspaces/{ws_a}/discrepancies").json()["discrepancies"]
            assert len(discs_a) == 1
            assert {discs_a[0]["claim_a"]["value_raw"], discs_a[0]["claim_b"]["value_raw"]} == {
                "12 containers",
                "19 containers",
            }
            docs_a = client.get(f"/workspaces/{ws_a}/documents").json()["documents"]
            docs_b = client.get(f"/workspaces/{ws_b}/documents").json()["documents"]
            assert len(docs_a) == 2
            assert len(docs_b) == 1
            assert all("Bravo" not in d["title"] for d in docs_a)
            assert docs_b[0]["title"] == "Bravo Dispatch"
    finally:
        asyncio.run(mgr.close_all())


def test_max_5_queued_jobs_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
    mgr = _offline_manager(tmp_path)
    llm = FakeStructuredLLM(delay_s=0.35)
    app = create_app(manager=mgr, llm_factory=lambda: llm)
    try:
        with TestClient(app) as client:
            ws_id = mgr.default_workspace_id()
            statuses = []
            for i in range(6):
                r = client.post(
                    f"/workspaces/{ws_id}/ingest",
                    json={
                        "articles": [
                            {
                                "title": f"Queue {i}",
                                "publisher": "Pub",
                                "published_at": "2026-04-01",
                                "canonical_url": f"https://example.org/q-{i}",
                                "body": f"Pier {i} damaged 1 crane.",
                            }
                        ]
                    },
                )
                statuses.append(r.status_code)
            assert statuses[:5] == [202, 202, 202, 202, 202]
            assert statuses[5] == 409
    finally:
        asyncio.run(mgr.close_all())


def test_e2e_create_preview_ingest_two_batches_diff_ask_and_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
    mgr = _offline_manager(tmp_path)
    llm = FakeStructuredLLM()

    batch1 = [
        {
            "title": "Batch 1 Report",
            "publisher": "Bay Chronicle",
            "published_at": "2026-04-01",
            "canonical_url": "https://example.org/b1",
            "body": "West Quay damaged 6 containers during gale winds.",
        }
    ]
    batch2 = [
        {
            "title": "Batch 2 Followup",
            "publisher": "Coastal Monitor",
            "published_at": "2026-04-02",
            "canonical_url": "https://example.org/b2",
            "body": "East Quay damaged 11 containers after power outage.",
        }
    ]

    app = create_app(manager=mgr, llm_factory=lambda: llm)
    try:
        with TestClient(app) as client:
            ws = client.post("/workspaces", json={"name": "E2E Case"}).json()
            ws_id = ws["workspace_id"]

            # Preview
            prev = client.post(f"/workspaces/{ws_id}/ingest/preview", json={"articles": batch1})
            assert prev.status_code == 200
            assert prev.json()["can_submit"] is True
            assert prev.json()["approx_tokens"] > 0

            # Batch 1 -> snapshot 1
            j1 = client.post(f"/workspaces/{ws_id}/ingest", json={"articles": batch1}).json()["job_id"]
            assert _wait_for_job(client, ws_id, j1)["status"] == "committed"

            # Batch 2 -> snapshot 2
            j2 = client.post(f"/workspaces/{ws_id}/ingest", json={"articles": batch2}).json()["job_id"]
            assert _wait_for_job(client, ws_id, j2)["status"] == "committed"

            snaps = client.get(f"/workspaces/{ws_id}/snapshots").json()["snapshots"]
            assert len(snaps) == 2
            s1, s2 = snaps[0]["known_at"], snaps[1]["known_at"]
            assert s1 < s2

            # Diff shows added claim from batch 2
            diff = client.get(f"/workspaces/{ws_id}/diff", params={"since": s1, "until": s2}).json()
            assert len(diff["added"]) == 1
            assert diff["added"][0]["subject_id"] == "location:east-quay"

            # Documents list & /ask on new workspace
            docs = client.get(f"/workspaces/{ws_id}/documents").json()["documents"]
            assert len(docs) == 2

            ask_res = client.post(
                f"/workspaces/{ws_id}/ask",
                json={"question": "How many containers were damaged at East Quay?"},
            )
            assert ask_res.status_code == 200
            assert ask_res.json()["status"] in {"supported", "partially_supported", "insufficient_evidence"}

            # Sample endpoint loads bundled Port Meridian manifest through real ingest pipeline
            r_samp = client.post("/workspaces/sample")
            assert r_samp.status_code == 202
            samp_data = r_samp.json()
            samp_job = _wait_for_job(
                client, samp_data["workspace"]["workspace_id"], samp_data["job_id"], timeout=15.0
            )
            assert samp_job["status"] == "committed"
            samp_docs = client.get(
                f"/workspaces/{samp_data['workspace']['workspace_id']}/documents"
            ).json()["documents"]
            assert len(samp_docs) >= 10
    finally:
        asyncio.run(mgr.close_all())
