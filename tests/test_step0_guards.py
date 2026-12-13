"""Step 0 invariant & safety tests (claim keys, non-blocking lock, 429/5xx retry, bench backup, XSS)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from casegraph.api.main import create_app
from casegraph.graph.gateway import GatewayConfig, GraphGateway
from casegraph.ingestion.extract import (
    LitellmJSONClient,
    parse_and_validate_extraction,
)
from casegraph.ingestion.normalize import normalize_body
from casegraph.reasoning.answer import Answerer
from casegraph.storage.cache import DiskCache
from casegraph.storage.sqlite import (
    EvidenceStore,
    content_hash,
    document_id_from_url,
    version_id_for,
)
from casegraph.workspaces.manager import WorkspaceManager


def _wait_for_job(client: TestClient, ws_id: str, job_id: str, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get(f"/workspaces/{ws_id}/jobs/{job_id}")
        assert res.status_code == 200
        data = res.json()
        if data["status"] in {"committed", "failed", "cancelled"}:
            return data
        time.sleep(0.05)
    raise TimeoutError(f"Job {job_id} timed out")


def test_seed_claim_keys_identical_to_main(tmp_path: Path) -> None:
    manifest = json.loads(Path("data/incident/manifest.json").read_text(encoding="utf-8"))
    seeds = json.loads(Path("data/incident/seed_extractions.json").read_text(encoding="utf-8"))
    gw = GraphGateway(GatewayConfig(backend="kuzu", kuzu_path=str(tmp_path / "g.kuzu"), extraction="regex"))

    prod_keys: dict[str, list[str]] = {}
    for art in manifest["articles"]:
        url = art["canonical_url"]
        body = normalize_body(art["body"])
        vid = version_id_for(document_id_from_url(url), content_hash(body))
        bundle = parse_and_validate_extraction(raw=seeds[url], version_id=vid, body=body, gateway=gw)
        prod_keys[url] = sorted(c.claim_key for c in bundle.claims)

    total_claims = sum(len(v) for v in prod_keys.values())
    assert total_claims == 21

    # Verify byte-for-byte identity against `main` if git history is available.
    try:
        main_src = subprocess.check_output(
            ["git", "show", "main:src/casegraph/ingestion/extract.py"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return

    mod_path = tmp_path / "main_extract.py"
    mod_path.write_text(main_src, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("main_extract", mod_path)
    assert spec is not None and spec.loader is not None
    main_mod = importlib.util.module_from_spec(spec)
    sys.modules["main_extract"] = main_mod
    try:
        spec.loader.exec_module(main_mod)
        for art in manifest["articles"]:
            url = art["canonical_url"]
            body = normalize_body(art["body"])
            vid = version_id_for(document_id_from_url(url), content_hash(body))
            b_main = main_mod.parse_and_validate_extraction(
                raw=seeds[url], version_id=vid, body=body, gateway=gw
            )
            assert sorted(c.claim_key for c in b_main.claims) == prod_keys[url]
    finally:
        sys.modules.pop("main_extract", None)


def test_ask_answers_while_slow_ingest_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
    mgr = WorkspaceManager(
        registry_path=tmp_path / "registry.sqlite",
        workspaces_root=tmp_path / "workspaces",
        kuzu_buffer_mb=64,
        answerer_factory=lambda p: Answerer(DiskCache(p / "llm_cache"), mode="stub"),
    )
    ws_id = mgr.create_workspace(name="Lock Check", is_default=True).workspace_id

    started_evt = threading.Event()
    release_evt = threading.Event()

    class GatedSlowLLM:
        model = "gated-fake"

        def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
            if "verdict" in system and "compatible" in system:
                return {"verdict": "compatible", "explanation": "ok"}
            body = user.split("BODY:\n", 1)[-1]
            if "SLOW_MARKER" in body:
                started_evt.set()
                release_evt.wait(timeout=8.0)
                quote = "SLOW_MARKER West Pier lost 9 containers."
                subj = "West Pier"
                val = "9 containers"
            else:
                quote = "Fast Pier lost 3 containers."
                subj = "Fast Pier"
                val = "3 containers"
            return {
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
                        "attributed_to": "Port Log",
                        "event_time": "2026-04-01",
                        "time_precision": "day",
                        "quote": quote,
                        "confidence": 0.9,
                    }
                ],
            }

    app = create_app(manager=mgr, llm_factory=lambda: GatedSlowLLM())
    try:
        with TestClient(app) as client:
            # First commit one fast document so /ask has graph context
            j1 = client.post(
                f"/workspaces/{ws_id}/ingest",
                json={
                    "articles": [
                        {
                            "title": "Seed Doc",
                            "publisher": "Port Log",
                            "published_at": "2026-04-01",
                            "canonical_url": "https://example.org/fast",
                            "body": "Fast Pier lost 3 containers.",
                        }
                    ]
                },
            ).json()["job_id"]
            assert _wait_for_job(client, ws_id, j1)["status"] == "committed"

            # Now queue slow article that pauses inside LLM call
            j2 = client.post(
                f"/workspaces/{ws_id}/ingest",
                json={
                    "articles": [
                        {
                            "title": "Slow Doc",
                            "publisher": "Port Log",
                            "published_at": "2026-04-02",
                            "canonical_url": "https://example.org/slow",
                            "body": "SLOW_MARKER West Pier lost 9 containers.",
                        }
                    ]
                },
            ).json()["job_id"]

            assert started_evt.wait(timeout=5.0)
            # While ingest LLM call is blocked, /ask must NOT block on graph_lock
            t0 = time.monotonic()
            r_ask = client.post(
                f"/workspaces/{ws_id}/ask",
                json={"question": "How many containers were lost at Fast Pier?"},
            )
            elapsed = time.monotonic() - t0
            assert r_ask.status_code == 200
            assert elapsed < 1.5
            assert not release_evt.is_set()

            release_evt.set()
            assert _wait_for_job(client, ws_id, j2)["status"] == "committed"
    finally:
        release_evt.set()
        asyncio.run(mgr.close_all())


def test_litellm_retry_backoff_jitter_and_single_item_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake-key")
    import litellm

    class HttpError(RuntimeError):
        def __init__(self, msg: str, status_code: int) -> None:
            super().__init__(msg)
            self.status_code = status_code

    class FakeResp:
        def __init__(self, text: str) -> None:
            msg = type("Msg", (), {"content": text})()
            choice = type("Choice", (), {"message": msg})()
            self.choices = [choice]

    sleeps: list[float] = []
    attempts = {"n": 0}

    def fake_completion_succeeds_4th(**kwargs: Any) -> Any:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise HttpError("rate limit", 429)
        if attempts["n"] in (2, 3):
            raise HttpError("upstream 503", 503)
        return FakeResp('{"ok": true}')

    monkeypatch.setattr(litellm, "completion", fake_completion_succeeds_4th)
    client = LitellmJSONClient(
        model="gpt-4o-mini",
        max_attempts=4,
        base_delay=0.5,
        sleep_fn=sleeps.append,
        jitter_fn=lambda: 0.5,  # multiplier = 0.75
    )
    assert client.complete_json(system="s", user="u") == {"ok": True}
    assert attempts["n"] == 4
    # Exponential backoff: 0.5*1*0.75=0.375, 0.5*2*0.75=0.75, 0.5*4*0.75=1.5
    assert sleeps == [0.375, 0.75, 1.5]

    # Exhausting all 4 attempts raises cleanly
    attempts["n"] = 0
    sleeps.clear()

    def always_429(**kwargs: Any) -> Any:
        attempts["n"] += 1
        raise HttpError("still 429", 429)

    monkeypatch.setattr(litellm, "completion", always_429)
    with pytest.raises(HttpError):
        client.complete_json(system="s", user="u")
    assert attempts["n"] == 4
    assert len(sleeps) == 3

    # Non-retryable 401 fails on attempt 1 with zero sleeps
    attempts["n"] = 0
    sleeps.clear()

    def auth_401(**kwargs: Any) -> Any:
        attempts["n"] += 1
        raise HttpError("unauthorized", 401)

    monkeypatch.setattr(litellm, "completion", auth_401)
    with pytest.raises(HttpError):
        client.complete_json(system="s", user="u")
    assert attempts["n"] == 1
    assert sleeps == []

    # Truncated JSON retries with escalated max_tokens and parses fenced JSON cleanly
    default_client = LitellmJSONClient(model="gpt-4o-mini")
    assert default_client.max_tokens == 4096

    seen_max_tokens: list[int] = []

    def truncated_then_complete(**kwargs: Any) -> Any:
        seen_max_tokens.append(int(kwargs["max_tokens"]))
        if len(seen_max_tokens) == 1:
            return FakeResp('{"claims": [{"quote": "unterminated')
        return FakeResp('```json\n{"ok": true}\n```')

    monkeypatch.setattr(litellm, "completion", truncated_then_complete)
    retry_trunc = LitellmJSONClient(
        model="gpt-4o-mini",
        max_tokens=1024,
        max_attempts=3,
        base_delay=0.0,
        sleep_fn=lambda _d: None,
    )
    assert retry_trunc.complete_json(system="s", user="u") == {"ok": True}
    assert seen_max_tokens == [1024, 8192]

    # In a batch job, 429 exhaustion fails ONLY that single item while the other commits.
    monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
    mgr = WorkspaceManager(
        registry_path=tmp_path / "reg.sqlite",
        workspaces_root=tmp_path / "ws",
        kuzu_buffer_mb=64,
        answerer_factory=lambda p: Answerer(DiskCache(p / "llm_cache"), mode="stub"),
    )
    ws_id = mgr.create_workspace(name="Retry Isolation", is_default=True).workspace_id

    def selective_completion(**kwargs: Any) -> Any:
        user_msg = kwargs["messages"][1]["content"]
        if "RETRY_FAIL" in user_msg:
            raise HttpError("persistent 502", 502)
        if "verdict" in kwargs["messages"][0]["content"]:
            return FakeResp('{"verdict": "compatible", "explanation": "ok"}')
        return FakeResp(
            json.dumps(
                {
                    "entities": [{"type": "Location", "name": "Good Pier"}],
                    "relations": [],
                    "claims": [
                        {
                            "subject_type": "Location",
                            "subject_name": "Good Pier",
                            "predicate": "containers_lost",
                            "slot_type": "numeric",
                            "value_raw": "2 containers",
                            "value_norm": "2",
                            "attributed_to": "Gazette",
                            "event_time": "2026-04-01",
                            "time_precision": "day",
                            "quote": "Good Pier lost 2 containers.",
                            "confidence": 0.9,
                        }
                    ],
                }
            )
        )

    monkeypatch.setattr(litellm, "completion", selective_completion)
    prod_client = LitellmJSONClient(
        model="gpt-4o-mini",
        max_attempts=4,
        base_delay=0.0,
        sleep_fn=lambda _d: None,
    )
    app = create_app(manager=mgr, llm_factory=lambda: prod_client)
    try:
        with TestClient(app) as tc:
            j = tc.post(
                f"/workspaces/{ws_id}/ingest",
                json={
                    "articles": [
                        {
                            "title": "Fails 4x",
                            "publisher": "Pub A",
                            "published_at": "2026-04-01",
                            "body": "RETRY_FAIL broken pier.",
                        },
                        {
                            "title": "Succeeds",
                            "publisher": "Pub B",
                            "published_at": "2026-04-01",
                            "body": "Good Pier lost 2 containers.",
                        },
                    ]
                },
            ).json()["job_id"]
            job = _wait_for_job(tc, ws_id, j)
            assert job["status"] == "failed"
            assert job["done"] == 1
            by_title = {it["title"]: it["status"] for it in job["items"]}
            assert by_title == {"Fails 4x": "failed", "Succeeds": "committed"}
    finally:
        asyncio.run(mgr.close_all())


def test_benchmark_db_backed_up_before_migration(tmp_path: Path) -> None:
    bench_db = tmp_path / "bench_evidence.sqlite"
    # Build a legacy un-migrated SQLite DB with corpus='bench' and an eval_runs row.
    raw_conn = sqlite3.connect(bench_db)
    raw_conn.executescript(
        """
        CREATE TABLE documents (
          document_id TEXT PRIMARY KEY,
          canonical_url TEXT NOT NULL,
          publisher TEXT,
          title TEXT,
          corpus TEXT NOT NULL CHECK (corpus IN ('bench', 'incident'))
        );
        CREATE TABLE document_versions (
          version_id TEXT PRIMARY KEY,
          document_id TEXT NOT NULL REFERENCES documents(document_id),
          content_hash TEXT NOT NULL,
          body TEXT NOT NULL,
          published_at TEXT,
          retrieved_at TEXT,
          supersedes_version TEXT
        );
        CREATE TABLE passages (
          passage_id TEXT PRIMARY KEY,
          version_id TEXT NOT NULL REFERENCES document_versions(version_id),
          ordinal INTEGER NOT NULL,
          char_start INTEGER NOT NULL,
          char_end INTEGER NOT NULL,
          text TEXT NOT NULL
        );
        CREATE TABLE dedup_clusters (
          cluster_id TEXT NOT NULL,
          version_id TEXT NOT NULL REFERENCES document_versions(version_id),
          role TEXT NOT NULL CHECK (role IN ('origin', 'derived')),
          similarity REAL,
          PRIMARY KEY (cluster_id, version_id)
        );
        CREATE TABLE ingestion_runs (
          run_id TEXT PRIMARY KEY,
          version_id TEXT NOT NULL,
          profile TEXT NOT NULL,
          status TEXT NOT NULL,
          attempts INTEGER NOT NULL DEFAULT 0,
          error TEXT,
          model TEXT,
          prompt_version TEXT,
          known_at TEXT,
          started_at TEXT,
          finished_at TEXT
        );
        CREATE TABLE claims (
          claim_key TEXT PRIMARY KEY,
          version_id TEXT NOT NULL,
          run_id TEXT,
          subject_id TEXT,
          predicate TEXT NOT NULL,
          slot_type TEXT,
          value_raw TEXT,
          value_norm TEXT,
          attributed_to TEXT,
          quote TEXT,
          char_start INTEGER,
          char_end INTEGER,
          event_time TEXT,
          time_precision TEXT,
          extraction_confidence REAL,
          state TEXT NOT NULL DEFAULT 'active'
        );
        CREATE TABLE discrepancies (
          discrepancy_id TEXT PRIMARY KEY,
          claim_key_a TEXT NOT NULL,
          claim_key_b TEXT NOT NULL,
          subject_id TEXT,
          predicate TEXT,
          verdict TEXT,
          explanation TEXT,
          created_at TEXT NOT NULL
        );
        CREATE TABLE reviews (
          review_id TEXT PRIMARY KEY,
          discrepancy_id TEXT NOT NULL,
          status TEXT NOT NULL,
          note TEXT,
          reviewed_at TEXT
        );
        CREATE TABLE eval_runs (
          run_id TEXT PRIMARY KEY,
          git_sha TEXT,
          config_hash TEXT,
          split TEXT,
          started_at TEXT
        );
        CREATE TABLE eval_results (
          run_id TEXT NOT NULL,
          query_id TEXT NOT NULL,
          system TEXT NOT NULL,
          retrieved_json TEXT,
          context_hash TEXT,
          answer TEXT,
          correct INTEGER,
          latency_ms REAL,
          cost_usd REAL,
          PRIMARY KEY (run_id, query_id, system)
        );
        CREATE TABLE llm_cache (
          cache_key TEXT PRIMARY KEY,
          response TEXT NOT NULL,
          model TEXT,
          created_at TEXT
        );
        INSERT INTO documents VALUES ('d1', 'https://bench.example/1', 'News', 'Bench Title', 'bench');
        INSERT INTO document_versions VALUES ('v1', 'd1', 'ch1', 'Bench body text', '2023-09-01', '2026-01-01', NULL);
        INSERT INTO passages VALUES ('v1:0', 'v1', 0, 0, 15, 'Bench body text');
        INSERT INTO eval_runs VALUES ('run_bench_1', 'abc123', '9419df847ac1acf2', 'dev', '2026-01-01');
        """
    )
    raw_conn.commit()
    raw_conn.close()

    with EvidenceStore(bench_db) as store:
        bak = bench_db.with_name("bench_evidence.sqlite.pre_v1.bak")
        assert bak.exists()
        # Verify backup still reflects the unmigrated pre-schema_version DB
        bak_conn = sqlite3.connect(bak)
        bak_tables = {
            r[0] for r in bak_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        bak_conn.close()
        assert "schema_version" not in bak_tables
        assert "jobs" not in bak_tables

        # Verify benchmark loader queries continue working cleanly
        rows = store.iter_passage_rows(corpus="bench")
        assert len(rows) == 1
        assert rows[0]["text"] == "Bench body text"
        assert store.execute("SELECT split FROM eval_runs WHERE run_id='run_bench_1'").fetchone()[0] == "dev"


def test_xss_payloads_inert_in_api_and_static_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    html_src = Path("app/static/index.html").read_text(encoding="utf-8")
    script_code = Path("app/static/app.js").read_text(encoding="utf-8")
    for label, text in (("index.html", html_src), ("app.js", script_code)):
        for sink in ("innerHTML", "insertAdjacentHTML", "outerHTML", "document.write"):
            assert sink not in text, f"Unsafe HTML sink {sink!r} found in {label}"
    assert "<script src=\"/static/app.js\" defer></script>" in html_src

    monkeypatch.setenv("CASEGRAPH_INGEST_ENABLED", "true")
    mgr = WorkspaceManager(
        registry_path=tmp_path / "reg.sqlite",
        workspaces_root=tmp_path / "ws",
        kuzu_buffer_mb=64,
        answerer_factory=lambda p: Answerer(DiskCache(p / "llm_cache"), mode="stub"),
    )
    ws_id = mgr.create_workspace(name="XSS Test", is_default=True).workspace_id

    xss_title = '<script>window.__xss=1</script>Crane Report'
    xss_pub = '<img src=x onerror="window.__xss=2">'
    xss_body = 'Depot <img src=x onerror=alert(1)> lost 7 containers. <script>alert(9)</script>'

    class XssLLM:
        model = "xss-fake"

        def complete_json(self, *, system: str, user: str) -> dict[str, Any]:
            if "verdict" in system and "compatible" in system:
                return {"verdict": "differs", "explanation": "<script>alert(3)</script>"}
            body = user.split("BODY:\n", 1)[-1]
            quote = body[: min(len(body), 80)]
            return {
                "entities": [{"type": "Location", "name": "Depot"}],
                "relations": [],
                "claims": [
                    {
                        "subject_type": "Location",
                        "subject_name": "Depot",
                        "predicate": "containers_lost",
                        "slot_type": "numeric",
                        "value_raw": "7 containers",
                        "value_norm": "7",
                        "attributed_to": xss_pub,
                        "event_time": "2026-04-01",
                        "time_precision": "day",
                        "quote": quote,
                        "confidence": 0.9,
                    }
                ],
            }

    app = create_app(manager=mgr, llm_factory=lambda: XssLLM())
    try:
        with TestClient(app) as client:
            home_res = client.get("/")
            assert home_res.status_code == 200
            csp = home_res.headers.get("content-security-policy", "")
            assert "script-src 'self'" in csp
            assert "'unsafe-inline'" not in csp.split("script-src", 1)[1].split(";", 1)[0]
            assert home_res.headers.get("x-content-type-options") == "nosniff"
            assert home_res.headers.get("x-frame-options") == "DENY"

            # 1. Pasted XSS strings
            j1 = client.post(
                f"/workspaces/{ws_id}/ingest",
                json={
                    "articles": [
                        {
                            "title": xss_title,
                            "publisher": xss_pub,
                            "published_at": "2026-04-01",
                            "body": xss_body,
                        }
                    ]
                },
            ).json()["job_id"]
            assert _wait_for_job(client, ws_id, j1)["status"] == "committed"

            # 2. Uploaded .html file has <script> stripped completely at ingest time
            j2 = client.post(
                f"/workspaces/{ws_id}/ingest",
                files=[
                    (
                        "files",
                        (
                            "evil.html",
                            b"<html><body><script>EVIL_SCRIPT()</script><p>Safe text 12 drums.</p></body></html>",
                            "text/html",
                        ),
                    )
                ],
                data={"publisher": "HTML Pub", "published_at": "2026-04-02"},
            ).json()["job_id"]
            assert _wait_for_job(client, ws_id, j2)["status"] == "committed"

            docs_res = client.get(f"/workspaces/{ws_id}/documents")
            assert docs_res.headers["content-type"].startswith("application/json")
            docs = docs_res.json()["documents"]
            html_doc = next(d for d in docs if d["publisher"] == "HTML Pub")
            detail = client.get(f"/workspaces/{ws_id}/documents/{html_doc['version_id']}").json()
            assert "EVIL_SCRIPT" not in detail["document"]["body"]

            # 3. Verify UI DOM construction in Node renders payloads purely as text nodes (zero injected tags).
            if shutil.which("node"):
                el_fn_start = script_code.index("function el(")
                render_start = script_code.index("function renderDocuments(")
                render_end = script_code.index("async function loadDocuments(")
                js_snippet = (
                    script_code[el_fn_start : script_code.index("function wsFromHash(")]
                    + "\n"
                    + script_code[render_start:render_end]
                )
                probe_js = f"""
                const injected = [];
                function mkNode(tag) {{
                  const kids = [];
                  const n = {{
                    tagName: tag.toUpperCase(),
                    children: kids,
                    style: {{}},
                    _text: "",
                    className: "",
                    set textContent(v) {{ this._text = String(v); }},
                    get textContent() {{ return this._text; }},
                    setAttribute(k, v) {{}},
                    addEventListener() {{}},
                    appendChild(c) {{ kids.push(c); }},
                    replaceChildren(...cs) {{ kids.length = 0; kids.push(...cs); if (cs.some(x => x && x.tagName === 'SCRIPT')) injected.push('script'); }},
                  }};
                  if (tag.toLowerCase() === 'script' || tag.toLowerCase() === 'img') injected.push(tag);
                  return n;
                }}
                global.document = {{
                  createElement: mkNode,
                  createTextNode: (t) => ({{ nodeType: 3, textContent: String(t) }}),
                  getElementById: () => mkNode('div'),
                }};
                {js_snippet}
                renderDocuments({json.dumps(docs)});
                if (injected.length !== 0) {{ throw new Error('XSS element created: ' + injected.join(',')); }}
                console.log('DOM_XSS_CHECK_OK');
                """
                res = subprocess.run(
                    ["node", "-e", probe_js],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                assert "DOM_XSS_CHECK_OK" in res.stdout
    finally:
        asyncio.run(mgr.close_all())
