"""Phase 2 B4 tests: document reader API, version switcher metadata, dedup origin, and overlapping DOM highlights."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from casegraph.api.main import create_app
from casegraph.reasoning.answer import Answerer
from casegraph.storage.cache import DiskCache
from casegraph.workspaces.manager import WorkspaceManager


class MultiSpanFakeLLM:
    model = "reader-fake"

    def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
        if "verdict" in system and "compatible" in system:
            return {"verdict": "differs", "explanation": "Counts conflict."}
        body = user.split("Article body:\n", 1)[-1]
        if "TWELVE" in body:
            q1 = "Berth 7 reported 12 damaged containers"
            q2 = "12 damaged containers during morning shift"
            return {
                "entities": [{"type": "Location", "name": "Berth 7"}],
                "relations": [],
                "claims": [
                    {
                        "subject_type": "Location",
                        "subject_name": "Berth 7",
                        "predicate": "containers_count",
                        "slot_type": "numeric",
                        "value_raw": "12 containers",
                        "value_norm": "12",
                        "attributed_to": "Port Gazette",
                        "event_time": "2026-04-01",
                        "time_precision": "day",
                        "quote": q1,
                        "confidence": 0.9,
                    },
                    {
                        "subject_type": "Location",
                        "subject_name": "Berth 7",
                        "predicate": "shift_reported",
                        "slot_type": "attribution",
                        "value_raw": "morning shift",
                        "value_norm": "morning shift",
                        "attributed_to": "Port Gazette",
                        "event_time": "2026-04-01T08:00:00Z",
                        "time_precision": "exact",
                        "quote": q2,
                        "confidence": 0.85,
                    },
                ],
            }
        first = body.splitlines()[0][:80]
        return {
            "entities": [{"type": "Location", "name": "Berth 7"}],
            "relations": [],
            "claims": [
                {
                    "subject_type": "Location",
                    "subject_name": "Berth 7",
                    "predicate": "containers_count",
                    "slot_type": "numeric",
                    "value_raw": "19 containers",
                    "value_norm": "19",
                    "attributed_to": "Revised Desk",
                    "event_time": "2026-04-02",
                    "time_precision": "day",
                    "quote": first,
                    "confidence": 0.95,
                }
            ],
        }


def _wait_job(client: TestClient, ws_id: str, job_id: str, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get(f"/workspaces/{ws_id}/jobs/{job_id}").json()
        if res["status"] in {"committed", "failed", "cancelled"}:
            return res
        time.sleep(0.05)
    raise TimeoutError(f"Job {job_id} timed out")


def test_b4_reader_endpoint_versions_dedup_origin_and_ask_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
    mgr = WorkspaceManager(
        registry_path=tmp_path / "reg.sqlite",
        workspaces_root=tmp_path / "ws",
        kuzu_buffer_mb=64,
        answerer_factory=lambda p: Answerer(DiskCache(p / "llm_cache"), mode="stub"),
    )
    ws_id = mgr.create_workspace(name="Reader WS", is_default=True).workspace_id
    app = create_app(manager=mgr, llm_factory=lambda: MultiSpanFakeLLM())

    shared_text = (
        "TWELVE: Berth 7 reported 12 damaged containers during morning shift at the terminal. "
        "Operations inspectors fenced off the quay pending crane structural checks across three adjacent bays."
    )
    try:
        with TestClient(app) as client:
            # Batch 1: origin article + near-duplicate wire copy
            j1 = client.post(
                f"/workspaces/{ws_id}/ingest",
                json={
                    "articles": [
                        {
                            "title": "Origin Dispatch",
                            "publisher": "Port Gazette",
                            "published_at": "2026-04-01",
                            "canonical_url": "https://example.org/story",
                            "body": shared_text,
                        },
                        {
                            "title": "Wire Copy Dispatch",
                            "publisher": "Syndicate Wire",
                            "published_at": "2026-04-02",
                            "canonical_url": "https://wire.example.org/reprint",
                            "body": shared_text,
                        },
                    ]
                },
            ).json()["job_id"]
            assert _wait_job(client, ws_id, j1)["status"] == "committed"

            # Batch 2: revised version of same canonical_url (supersedes v1)
            j2 = client.post(
                f"/workspaces/{ws_id}/ingest",
                json={
                    "articles": [
                        {
                            "title": "Origin Dispatch",
                            "publisher": "Port Gazette",
                            "published_at": "2026-04-03",
                            "canonical_url": "https://example.org/story",
                            "body": "Berth 7 confirmed 19 damaged containers after full count.",
                        }
                    ]
                },
            ).json()["job_id"]
            assert _wait_job(client, ws_id, j2)["status"] == "committed"

            docs = client.get(f"/workspaces/{ws_id}/documents").json()["documents"]
            assert len(docs) == 3
            v1_origin = next(
                d for d in docs if d["publisher"] == "Port Gazette" and d["published_at"] == "2026-04-01"
            )
            v2_origin = next(
                d for d in docs if d["publisher"] == "Port Gazette" and d["published_at"] == "2026-04-03"
            )
            wire_doc = next(d for d in docs if d["publisher"] == "Syndicate Wire")

            # Reader detail for v2 shows both versions in version switcher
            reader_v2 = client.get(f"/workspaces/{ws_id}/documents/{v2_origin['version_id']}").json()
            assert [v["version_id"] for v in reader_v2["versions"]] == [
                v1_origin["version_id"],
                v2_origin["version_id"],
            ]
            assert reader_v2["document"]["known_at"] == v2_origin["known_at"]
            assert len(reader_v2["claims"]) == 1
            c_v2 = reader_v2["claims"][0]
            assert c_v2["event_time"] == "2026-04-02"
            assert c_v2["time_precision"] == "day"

            # Dedicated /claims endpoint returns identical spans
            claims_ep = client.get(
                f"/workspaces/{ws_id}/documents/{v2_origin['version_id']}/claims"
            ).json()
            assert claims_ep["claims"] == reader_v2["claims"]

            # Wire copy shows dedup origin metadata
            wire_reader = client.get(f"/workspaces/{ws_id}/documents/{wire_doc['version_id']}").json()
            assert wire_reader["document"]["dedup_role"] == "derived"
            assert wire_reader["document"]["origin_version_id"] == v1_origin["version_id"]
            assert wire_reader["document"]["origin_title"] == "Origin Dispatch"

            # /ask citations carry version_id + char_start/char_end for "Open in document"
            ask = client.post(
                f"/workspaces/{ws_id}/ask",
                json={"question": "How many containers were damaged at Berth 7?"},
            ).json()
            assert ask["claims"]
            assert ask["claims"][0]["version_id"] is not None
            assert ask["claims"][0]["char_start"] is not None
    finally:
        asyncio.run(mgr.close_all())


def test_b4_dom_highlights_overlapping_and_adjacent_spans() -> None:
    html_src = Path("app/static/index.html").read_text(encoding="utf-8")
    script_code = Path("app/static/app.js").read_text(encoding="utf-8")
    for text in (html_src, script_code):
        for sink in ("innerHTML", "insertAdjacentHTML", "outerHTML", "document.write"):
            assert sink not in text

    assert shutil.which("node"), "Node.js required to validate reader highlight sweep"

    el_code = script_code[
        script_code.index("function el(") : script_code.index("function wsFromHash(")
    ]
    hl_code = script_code[
        script_code.index("function buildHighlightedNodes(") : script_code.index(
            "async function openDocumentReader("
        )
    ]

    # Body with overlapping claims [10, 40) & [25, 55), adjacent claim [55, 70), plus XSS text
    body = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz!@#$%<script>x</script>"
    claims = [
        {"claim_key": "c1", "char_start": 10, "char_end": 40},
        {"claim_key": "c2", "char_start": 25, "char_end": 55},
        {"claim_key": "c3", "char_start": 55, "char_end": 70},
    ]

    probe_js = f"""
    const createdTags = [];
    function mkNode(tag) {{
      createdTags.push(tag.toLowerCase());
      return {{
        tagName: tag.toUpperCase(),
        attrs: {{}},
        children: [],
        style: {{}},
        className: "",
        setAttribute(k, v) {{ this.attrs[k] = String(v); }},
        addEventListener() {{}},
        appendChild(c) {{ this.children.push(c); }},
      }};
    }}
    global.document = {{
      createElement: mkNode,
      createTextNode: (t) => ({{ nodeType: 3, textContent: String(t) }}),
    }};
    {el_code}
    {hl_code}
    const nodes = buildHighlightedNodes({json.dumps(body)}, {json.dumps(claims)}, "c2", null, null);
    function collectText(n) {{
      if (n.nodeType === 3) return n.textContent;
      return n.children.map(collectText).join("");
    }}
    const fullText = nodes.map(collectText).join("");
    if (fullText !== {json.dumps(body)}) {{
      throw new Error("Rendered text mismatch: " + fullText);
    }}
    const marks = nodes.filter(n => n.tagName === "MARK");
    const summary = marks.map(m => ({{
      text: collectText(m),
      cls: m.className,
      keys: m.attrs["data-claim-keys"],
    }}));
    if (createdTags.some(t => t === "script" || t === "img")) {{
      throw new Error("Unsafe tag created: " + createdTags.join(","));
    }}
    console.log(JSON.stringify(summary));
    """
    proc = subprocess.run(["node", "-e", probe_js], capture_output=True, text=True, check=True)
    marks = json.loads(proc.stdout.strip())
    assert [m["keys"] for m in marks] == ["c1", "c1,c2", "c2", "c3"]
    assert "overlap" in marks[1]["cls"]
    assert "active" in marks[1]["cls"]
    assert "active" in marks[2]["cls"]
    assert "active" not in marks[0]["cls"]
    assert marks[2]["text"] + marks[3]["text"] == body[40:70]
