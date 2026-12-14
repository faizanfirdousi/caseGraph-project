"""Phase 2 B1 tests: per-call llm_usage ledger, spend_cap_usd enforcement, unknown pricing."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from casegraph.api.main import create_app
from casegraph.reasoning.answer import Answerer
from casegraph.storage.cache import DiskCache
from casegraph.workspaces.costs import compute_cost_usd, get_model_rates
from casegraph.workspaces.manager import WorkspaceManager


class UsageFakeLLM:
    def __init__(self, model: str = "gpt-4o-mini", *, in_tokens: int = 1200, out_tokens: int = 400) -> None:
        self.model = model
        self.in_tokens = in_tokens
        self.out_tokens = out_tokens
        self.calls: list[str] = []

    def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
        payload, _i, _o = self.complete_json_with_usage(system=system, user=user)
        return payload

    def complete_json_with_usage(self, *, system: str, user: str) -> tuple[dict[str, Any], int, int]:
        self.calls.append(user)
        if "verdict" in system and "compatible" in system:
            return (
                {"verdict": "differs", "explanation": "Reported counts disagree."},
                self.in_tokens,
                self.out_tokens,
            )

        body = user.split("BODY:\n", 1)[-1]
        pub_m = re.search(r"^Publisher:\s*(.+)$", user, re.MULTILINE)
        publisher = pub_m.group(1).strip() if pub_m else "Wire"
        m = re.search(r"([A-Z][A-Za-z0-9 ]{2,30}?)\s+lost\s+(\d+\s+[a-zA-Z]+)", body)
        subj = m.group(1).strip() if m else "Dock"
        val = m.group(2).strip() if m else "1 unit"
        quote = m.group(0) if m else body[:60]
        return (
            {
                "entities": [{"type": "Location", "name": subj}],
                "relations": [],
                "claims": [
                    {
                        "subject_type": "Location",
                        "subject_name": subj,
                        "predicate": "containers_lost",
                        "slot_type": "numeric",
                        "value_raw": val,
                        "value_norm": val.split()[0],
                        "attributed_to": publisher,
                        "event_time": "2026-04-01",
                        "time_precision": "day",
                        "quote": quote,
                        "confidence": 0.9,
                    }
                ],
            },
            self.in_tokens,
            self.out_tokens,
        )


def _wait_job(client: TestClient, ws_id: str, job_id: str, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get(f"/workspaces/{ws_id}/jobs/{job_id}").json()
        if res["status"] in {"committed", "failed", "cancelled"}:
            return res
        time.sleep(0.05)
    raise TimeoutError(f"Job {job_id} timed out")


def test_b1_usage_rows_sum_to_spent_usd_and_visibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
    ask_calls = {"n": 0}

    def _ask_factory(ws_dir: Path) -> Answerer:
        def _fake_comp(_messages: list[dict[str, str]]) -> str:
            ask_calls["n"] += 1
            return json.dumps(
                {
                    "answer": "14 containers at North Basin",
                    "status": "supported",
                    "claims": [],
                    "unknowns": [],
                }
            )

        return Answerer(
            DiskCache(ws_dir / "llm_cache"),
            model="gpt-4o-mini",
            mode="llm",
            completion_fn=_fake_comp,
        )

    mgr = WorkspaceManager(
        registry_path=tmp_path / "reg.sqlite",
        workspaces_root=tmp_path / "ws",
        kuzu_buffer_mb=64,
        answerer_factory=_ask_factory,
    )
    ws_id = mgr.create_workspace(name="Cost Tracking", is_default=True).workspace_id
    llm = UsageFakeLLM(model="gpt-4o-mini", in_tokens=1000, out_tokens=500)
    expected_per_call = compute_cost_usd("gpt-4o-mini", 1000, 500)
    assert expected_per_call is not None and expected_per_call > 0

    app = create_app(manager=mgr, llm_factory=lambda: llm)
    try:
        with TestClient(app) as client:
            j = client.post(
                f"/workspaces/{ws_id}/ingest",
                json={
                    "articles": [
                        {
                            "title": "Doc 1",
                            "publisher": "Pub A",
                            "published_at": "2026-04-01",
                            "canonical_url": "https://example.org/c1",
                            "body": "North Basin lost 14 containers in gale.",
                        },
                        {
                            "title": "Doc 2",
                            "publisher": "Pub B",
                            "published_at": "2026-04-02",
                            "canonical_url": "https://example.org/c2",
                            "body": "North Basin lost 19 containers according to logs.",
                        },
                    ]
                },
            ).json()["job_id"]
            job = _wait_job(client, ws_id, j)
            assert job["status"] == "committed"
            # 2 extract calls + 1 adjudication call
            assert job["cost_usd"] == pytest.approx(expected_per_call * 3, rel=1e-6)
            assert job["cost_unknown"] is False

            docs = client.get(f"/workspaces/{ws_id}/documents").json()["documents"]
            assert len(docs) == 2
            for d in docs:
                assert d["cost_usd"] == pytest.approx(expected_per_call, rel=1e-6)
                assert d["cost_unknown"] is False

            # Live /ask records 1 ask usage row; repeat /ask hits DiskCache (free)
            r_ask1 = client.post(
                f"/workspaces/{ws_id}/ask",
                json={"question": "How many containers did North Basin lose?"},
            )
            assert r_ask1.status_code == 200
            assert ask_calls["n"] == 1
            spent_after_ask1 = client.get(f"/workspaces/{ws_id}").json()["spent_usd"]

            r_ask2 = client.post(
                f"/workspaces/{ws_id}/ask",
                json={"question": "How many containers did North Basin lose?"},
            )
            assert r_ask2.status_code == 200
            assert ask_calls["n"] == 1
            spent_after_ask2 = client.get(f"/workspaces/{ws_id}").json()["spent_usd"]
            assert spent_after_ask2 == pytest.approx(spent_after_ask1, rel=1e-9)

            async def _check_db() -> None:
                async with mgr.lease(ws_id) as h:
                    rows = h.store.execute("SELECT purpose, cost_usd FROM llm_usage").fetchall()
                    purposes = sorted(r["purpose"] for r in rows)
                    assert purposes == ["adjudication", "ask", "extract", "extract"]
                    row_sum = sum(float(r["cost_usd"]) for r in rows)
                    assert row_sum == pytest.approx(h.meta.spent_usd, rel=1e-8)

            asyncio.run(_check_db())
    finally:
        asyncio.run(mgr.close_all())


def test_b1_spend_cap_hit_mid_job_keeps_committed_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
    monkeypatch.setenv("CASEGRAPH_EXTRACT_CONCURRENCY", "1")
    mgr = WorkspaceManager(
        registry_path=tmp_path / "reg.sqlite",
        workspaces_root=tmp_path / "ws",
        kuzu_buffer_mb=64,
        answerer_factory=lambda p: Answerer(DiskCache(p / "llm_cache"), mode="stub"),
    )
    # Worst-case per extract call on gpt-4o-mini (~500 in + 1024 max_out): ~0.0007 USD.
    # Cap at 0.0010 USD -> 1st article passes & commits (cost ~0.00045), 2nd worst-case pushes over 0.0010!
    ws_id = mgr.create_workspace(
        name="Tight Cap",
        spend_cap_usd=0.0010,
        is_default=True,
    ).workspace_id
    llm = UsageFakeLLM(model="gpt-4o-mini", in_tokens=1000, out_tokens=500)

    app = create_app(manager=mgr, llm_factory=lambda: llm)
    try:
        with TestClient(app) as client:
            j = client.post(
                f"/workspaces/{ws_id}/ingest",
                json={
                    "articles": [
                        {
                            "title": "First Fits",
                            "publisher": "Pub A",
                            "published_at": "2026-04-01",
                            "canonical_url": "https://example.org/cap1",
                            "body": "South Quay lost 4 cranes in storm.",
                        },
                        {
                            "title": "Second Exceeds",
                            "publisher": "Pub B",
                            "published_at": "2026-04-02",
                            "canonical_url": "https://example.org/cap2",
                            "body": "South Quay lost 9 cranes in storm.",
                        },
                    ]
                },
            ).json()["job_id"]
            job = _wait_job(client, ws_id, j)
            assert job["status"] == "failed"
            assert job["error"] == "budget_exceeded"
            assert job["done"] == 1
            assert len(llm.calls) == 1

            docs = client.get(f"/workspaces/{ws_id}/documents").json()["documents"]
            committed_docs = [d for d in docs if d["status"] == "committed"]
            assert len(committed_docs) == 1
            assert committed_docs[0]["title"] == "First Fits"
            failed_docs = [d for d in docs if d["status"] == "failed"]
            assert len(failed_docs) == 1
            assert failed_docs[0]["title"] == "Second Exceeds"
            assert failed_docs[0]["claim_count"] == 0

            ws_meta = client.get(f"/workspaces/{ws_id}").json()
            assert ws_meta["spent_usd"] <= 0.0010
            assert ws_meta["spent_usd"] == pytest.approx(
                compute_cost_usd("gpt-4o-mini", 1000, 500), rel=1e-6
            )
    finally:
        asyncio.run(mgr.close_all())


def test_b1_unknown_model_price_refused_with_cap_and_logged_without_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")

    def _ask_unknown(ws_dir: Path) -> Answerer:
        return Answerer(
            DiskCache(ws_dir / "llm_cache"),
            model="vendor/unknown-price-v0",
            mode="llm",
            completion_fn=lambda _m: '{"answer":"x","status":"insufficient","claims":[],"unknowns":[]}',
        )

    mgr = WorkspaceManager(
        registry_path=tmp_path / "reg.sqlite",
        workspaces_root=tmp_path / "ws",
        kuzu_buffer_mb=64,
        answerer_factory=_ask_unknown,
    )
    ws_capped = mgr.create_workspace(
        name="Capped Unknown", spend_cap_usd=1.0, is_default=True
    ).workspace_id
    ws_uncapped = mgr.create_workspace(name="Uncapped Unknown", spend_cap_usd=None).workspace_id
    llm = UsageFakeLLM(model="vendor/unknown-price-v0")

    app = create_app(manager=mgr, llm_factory=lambda: llm)
    try:
        with caplog.at_level(logging.WARNING), TestClient(app) as client:
            # 1. Capped workspace refuses unknown-price ingest job without calling LLM
            j_cap = client.post(
                f"/workspaces/{ws_capped}/ingest",
                json={
                    "articles": [
                        {
                            "title": "Doc",
                            "publisher": "Pub",
                            "published_at": "2026-04-01",
                            "body": "West Dock lost 5 containers.",
                        }
                    ]
                },
            ).json()["job_id"]
            job_cap = _wait_job(client, ws_capped, j_cap)
            assert job_cap["status"] == "failed"
            assert "unknown_model_price" in (job_cap["error"] or "")
            assert len(llm.calls) == 0

            # 2. Uncapped workspace runs cleanly, logs unknown price, records cost_usd=NULL (no silent 0)
            j_uncap = client.post(
                f"/workspaces/{ws_uncapped}/ingest",
                json={
                    "articles": [
                        {
                            "title": "Doc Uncapped",
                            "publisher": "Pub",
                            "published_at": "2026-04-01",
                            "body": "West Dock lost 5 containers.",
                        }
                    ]
                },
            ).json()["job_id"]
            job_uncap = _wait_job(client, ws_uncapped, j_uncap)
            assert job_uncap["status"] == "committed"
            assert job_uncap["cost_usd"] is None
            assert job_uncap["cost_unknown"] is True

            docs_uncap = client.get(f"/workspaces/{ws_uncapped}/documents").json()["documents"]
            assert docs_uncap[0]["cost_unknown"] is True
            assert docs_uncap[0]["cost_usd"] == 0.0

            # 3. Also seed 1 doc into capped ws (uncapped check not needed) or ask capped ws after temporarily raising?
            # Put 1 doc via temporary cap removal on uncapped? No, capped ws already has 0 docs — empty snapshot returns before LLM,
            # so create capped ws after seeding one doc in uncapped, or test ask on capped by patching cap on ws_uncapped!
            patch_res = client.patch(
                f"/workspaces/{ws_uncapped}", json={"spend_cap_usd": 5.0}
            )
            assert patch_res.status_code == 200
            r_ask = client.post(
                f"/workspaces/{ws_uncapped}/ask",
                json={"question": "How many containers were lost at West Dock?"},
            )
            assert r_ask.status_code == 402
            assert "unknown_model_price" in r_ask.json()["detail"]

            assert any(
                "unknown pricing" in rec.message.lower() or "cost unknown" in rec.message.lower()
                for rec in caplog.records
            )
    finally:
        asyncio.run(mgr.close_all())


def test_b1_spend_cap_race_6_concurrent_extractions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With concurrency=6 and cap just above 1 call worst-case, at most ONE call executes."""
    import threading

    from casegraph.ingestion.extract import EXTRACT_SYSTEM_PROMPT, build_extraction_prompt
    from casegraph.workspaces.costs import worst_case_call_cost_usd

    monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
    monkeypatch.setenv("CASEGRAPH_EXTRACT_CONCURRENCY", "6")

    sample_body = "Berth 9 lost 4 cranes."
    sample_prompt = build_extraction_prompt(
        title="Doc 0",
        publisher="Pub",
        published_at="2026-04-01",
        body=sample_body,
    )
    one_wc = worst_case_call_cost_usd(
        "gpt-4o-mini", EXTRACT_SYSTEM_PROMPT, sample_prompt, max_out_tokens=1024
    )
    assert one_wc is not None
    # Cap strictly covers 1 worst-case call, NEVER 2 concurrent worst-case calls.
    cap = round(one_wc * 1.15, 8)
    assert cap >= one_wc and cap < one_wc * 2

    mgr = WorkspaceManager(
        registry_path=tmp_path / "reg.sqlite",
        workspaces_root=tmp_path / "ws",
        kuzu_buffer_mb=64,
        answerer_factory=lambda p: Answerer(DiskCache(p / "llm_cache"), mode="stub"),
    )
    ws_id = mgr.create_workspace(
        name="Concurrent Cap Race", spend_cap_usd=cap, is_default=True
    ).workspace_id

    lock = threading.Lock()
    entered: list[str] = []

    class SlowConcurrentLLM(UsageFakeLLM):
        def complete_json_with_usage(self, *, system: str, user: str) -> tuple[dict[str, Any], int, int]:
            with lock:
                entered.append(user)
            # Hold call open so all 6 threads overlap cleanly inside sem(6).
            time.sleep(0.15)
            return super().complete_json_with_usage(system=system, user=user)

    llm = SlowConcurrentLLM(model="gpt-4o-mini", in_tokens=500, out_tokens=200)
    app = create_app(manager=mgr, llm_factory=lambda: llm)
    try:
        with TestClient(app) as client:
            articles = [
                {
                    "title": f"Doc {i}",
                    "publisher": "Pub",
                    "published_at": "2026-04-01",
                    "canonical_url": f"https://example.org/conc-{i}",
                    "body": sample_body,
                }
                for i in range(6)
            ]
            j = client.post(
                f"/workspaces/{ws_id}/ingest", json={"articles": articles}
            ).json()["job_id"]
            job = _wait_job(client, ws_id, j)
            assert job["status"] == "failed"
            assert job["error"] == "budget_exceeded"
            assert len(entered) == 1
            assert client.get(f"/workspaces/{ws_id}").json()["spent_usd"] <= cap
    finally:
        asyncio.run(mgr.close_all())


def test_b1_gemini_and_groq_model_rates_known() -> None:
    assert get_model_rates("gemini/gemini-3.5-flash-lite") == (0.30, 2.50)
    assert get_model_rates("groq/openai/gpt-oss-120b") == (0.15, 0.60)
    assert get_model_rates("bedrock_mantle/qwen.qwen3-next-80b-a3b-instruct") == (0.14, 1.20)
    assert get_model_rates("bedrock_mantle/nvidia.nemotron-super-3-120b") == (0.15, 0.65)
    cost = compute_cost_usd("gemini/gemini-3.5-flash-lite", 1_000_000, 1_000_000)
    assert cost == pytest.approx(2.80, rel=1e-9)
    qwen_cost = compute_cost_usd("bedrock_mantle/qwen.qwen3-next-80b-a3b-instruct", 1_000_000, 1_000_000)
    assert qwen_cost == pytest.approx(1.34, rel=1e-9)
    nemo_cost = compute_cost_usd("bedrock_mantle/nvidia.nemotron-super-3-120b", 1_000_000, 1_000_000)
    assert nemo_cost == pytest.approx(0.80, rel=1e-9)
    # Regional and converse/ routing prefixes normalize to pinned Bedrock rates.
    assert get_model_rates("bedrock_mantle/us-east-1/nvidia.nemotron-super-3-120b") == (0.15, 0.65)
    assert get_model_rates("bedrock/converse/us-east-1/amazon.nova-lite-v1:0") == (0.06, 0.24)
    assert get_model_rates("bedrock/amazon.titan-embed-text-v2:0") == (0.02, 0.0)
