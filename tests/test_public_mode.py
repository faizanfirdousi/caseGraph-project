"""Public mode: allow-listed routes (asks + self-serve case create/upload) stay live;
every other state-changing route returns 403. `/ask` is rate-limited.

`CASEGRAPH_PUBLIC_MODE=true` is the deployed submission posture: users may read, ask,
start their own case, and upload documents. Everything else that mutates state is
unreachable. The block set is enumerated from the app's own route table, so a newly
added state-changing route is covered automatically.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from casegraph.api.main import (
    PUBLIC_MODE_POST_ALLOW,
    STATE_CHANGING_METHODS,
    create_app,
    public_mode_enabled,
)
from tests.test_api import _make_test_state

_ASK_BODY = {"question": "How many shipping containers were damaged at Port Meridian?"}


def _state_changing_routes(app: FastAPI) -> list[tuple[str, set[str]]]:
    out: list[tuple[str, set[str]]] = []
    for route in app.routes:
        methods = getattr(route, "methods", None) or set()
        mutating = set(methods) & STATE_CHANGING_METHODS
        if mutating:
            out.append((getattr(route, "path", ""), mutating))
    return out


def _concretize(template: str) -> str:
    return "/".join("x" if seg.startswith("{") else seg for seg in template.split("/"))


async def test_public_mode_blocks_every_state_changing_route(tmp_path: Path) -> None:
    ws = await _make_test_state(tmp_path)
    app = create_app(state=ws, public_mode=True)
    try:
        routes = _state_changing_routes(app)
        all_paths = {getattr(r, "path", "") for r in app.routes}
        # The routes we exempt (asks + self-serve create/upload) must actually exist.
        assert PUBLIC_MODE_POST_ALLOW <= all_paths
        with TestClient(app) as client:
            blocked: set[str] = set()
            for path, methods in routes:
                if path in PUBLIC_MODE_POST_ALLOW:
                    continue
                for method in methods:
                    resp = client.request(method, _concretize(path), json={})
                    assert resp.status_code == 403, (method, path, resp.status_code)
                    blocked.add(path)
            expected = {path for path, _ in routes if path not in PUBLIC_MODE_POST_ALLOW}
            assert blocked == expected and blocked
    finally:
        await ws.gateway.__aexit__(None, None, None)
        ws.store.close()


async def test_public_mode_keeps_reads_and_ask(tmp_path: Path) -> None:
    ws = await _make_test_state(tmp_path)
    app = create_app(state=ws, public_mode=True)
    try:
        with TestClient(app) as client:
            assert client.get("/healthz").status_code == 200
            snaps = client.get("/snapshots").json()["snapshots"]
            ask = client.post("/ask", json={**_ASK_BODY, "known_at": snaps[0]["known_at"]})
            assert ask.status_code == 200
            assert ask.json()["status"] == "supported"
    finally:
        await ws.gateway.__aexit__(None, None, None)
        ws.store.close()


async def test_public_mode_rate_limits_ask(tmp_path: Path) -> None:
    ws = await _make_test_state(tmp_path)
    app = create_app(state=ws, public_mode=True, ask_rate_limit=2)
    try:
        with TestClient(app) as client:
            snaps = client.get("/snapshots").json()["snapshots"]
            body = {**_ASK_BODY, "known_at": snaps[0]["known_at"]}
            codes = [client.post("/ask", json=body).status_code for _ in range(4)]
            assert codes == [200, 200, 429, 429]
    finally:
        await ws.gateway.__aexit__(None, None, None)
        ws.store.close()


async def test_public_mode_env_toggle_and_writes_when_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = await _make_test_state(tmp_path)
    try:
        # Env var drives the default when public_mode is not passed explicitly.
        monkeypatch.setenv("CASEGRAPH_PUBLIC_MODE", "true")
        assert public_mode_enabled() is True
        with TestClient(create_app(state=ws)) as client:
            # Self-serve case creation is reachable in public mode...
            created = client.post("/workspaces", json={"name": "Public case"})
            assert created.status_code == 201
            # ...but other writes (e.g. review submission) stay blocked.
            discs = client.get("/discrepancies").json()["discrepancies"]
            did = discs[0]["discrepancy_id"]
            rev = client.post(
                f"/discrepancies/{did}/reviews",
                json={"status": "confirmed", "note": "no"},
            )
            assert rev.status_code == 403

        # Off: state-changing routes reach their handlers again.
        monkeypatch.delenv("CASEGRAPH_PUBLIC_MODE", raising=False)
        assert public_mode_enabled() is False
        with TestClient(create_app(state=ws, public_mode=False)) as client:
            discs = client.get("/discrepancies").json()["discrepancies"]
            did = discs[0]["discrepancy_id"]
            rev = client.post(
                f"/discrepancies/{did}/reviews",
                json={"status": "confirmed", "note": "ok"},
            )
            assert rev.status_code == 200
    finally:
        await ws.gateway.__aexit__(None, None, None)
        ws.store.close()


async def test_public_mode_applies_default_spend_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = await _make_test_state(tmp_path)
    monkeypatch.setenv("CASEGRAPH_PUBLIC_MODE", "true")
    monkeypatch.setenv("CASEGRAPH_DEFAULT_SPEND_CAP_USD", "5")
    try:
        with TestClient(create_app(state=ws)) as client:
            created = client.post("/workspaces", json={"name": "Capped case"})
            assert created.status_code == 201
            assert created.json()["spend_cap_usd"] == 5.0

        # An explicit request cap still wins; with no env default, cases stay uncapped.
        monkeypatch.delenv("CASEGRAPH_DEFAULT_SPEND_CAP_USD", raising=False)
        with TestClient(create_app(state=ws)) as client:
            explicit = client.post("/workspaces", json={"name": "Explicit", "spend_cap_usd": 1.5})
            assert explicit.json()["spend_cap_usd"] == 1.5
            uncapped = client.post("/workspaces", json={"name": "Uncapped"})
            assert uncapped.json()["spend_cap_usd"] is None
    finally:
        await ws.gateway.__aexit__(None, None, None)
        ws.store.close()


def test_public_mode_refuses_stub_answer_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    # CASEGRAPH_DEMO_MODE=stub would serve extractive placeholders: fatal in public mode.
    monkeypatch.setenv("CASEGRAPH_DEMO_MODE", "stub")
    with pytest.raises(RuntimeError, match="answer_mode=llm"):
        create_app(public_mode=True)


def test_public_mode_refuses_without_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CASEGRAPH_DEMO_MODE", raising=False)
    monkeypatch.setattr("casegraph.api.main.has_any_api_key", lambda: False)
    with pytest.raises(RuntimeError, match="API key"):
        create_app(public_mode=True)


def test_public_mode_starts_with_llm_and_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CASEGRAPH_DEMO_MODE", raising=False)
    monkeypatch.setattr("casegraph.api.main.has_any_api_key", lambda: True)
    assert create_app(public_mode=True) is not None


async def test_public_mode_allows_injected_llm_state(tmp_path: Path) -> None:
    # An injected llm-mode answerer carries its own mode, so no key lookup is required.
    ws = await _make_test_state(tmp_path)
    try:
        assert create_app(state=ws, public_mode=True) is not None
    finally:
        await ws.gateway.__aexit__(None, None, None)
        ws.store.close()

