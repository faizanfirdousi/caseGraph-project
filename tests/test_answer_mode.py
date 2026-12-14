"""answer_mode contract: every /ask reply carries it, and stub answers never report "supported"."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from casegraph.api.main import create_app
from casegraph.reasoning.answer import Answerer
from casegraph.storage.cache import DiskCache
from tests.test_api import _make_test_state

_QUESTION = "How many shipping containers were damaged at Port Meridian?"


async def test_llm_answer_includes_answer_mode(tmp_path: Path) -> None:
    ws = await _make_test_state(tmp_path)
    app = create_app(state=ws)
    try:
        with TestClient(app) as client:
            snaps = client.get("/snapshots").json()["snapshots"]
            ask = client.post(
                "/ask", json={"question": _QUESTION, "known_at": snaps[0]["known_at"]}
            )
            assert ask.status_code == 200
            assert ask.json()["answer_mode"] == "llm"
    finally:
        await ws.gateway.__aexit__(None, None, None)
        ws.store.close()


async def test_stub_answer_flagged_and_never_supported(tmp_path: Path) -> None:
    ws = await _make_test_state(tmp_path)
    ws.answerer = Answerer(DiskCache(tmp_path / "cache"), mode="stub")
    app = create_app(state=ws)
    try:
        with TestClient(app) as client:
            snaps = client.get("/snapshots").json()["snapshots"]
            ask = client.post(
                "/ask", json={"question": _QUESTION, "known_at": snaps[0]["known_at"]}
            )
            assert ask.status_code == 200
            body = ask.json()
            assert body["answer_mode"] == "stub"
            assert body["status"] != "supported"
    finally:
        await ws.gateway.__aexit__(None, None, None)
        ws.store.close()
