"""Tests for bounded LLM retries, explicit error accounting, atomic cache, and incomplete runs."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from casegraph.config import ComponentModes, MissingCredentialsError
from casegraph.evaluation.gates import verify_test_split_gate
from casegraph.evaluation.runner import (
    AnswerCallStats,
    RetryConfig,
    _answer_with_retry,
    is_retryable_answer_error,
    run,
)
from casegraph.reasoning.answer import Answerer
from casegraph.retrieval.packer import PackedContext, PackedPassage
from casegraph.storage.cache import DiskCache
from casegraph.storage.sqlite import EvidenceStore


class _FakeHTTPError(RuntimeError):
    def __init__(self, status_code: int, message: str = "http error") -> None:
        super().__init__(message)
        self.status_code = status_code


class AuthenticationError(RuntimeError):
    pass


class BadRequestError(RuntimeError):
    pass


def _sample_packed() -> PackedContext:
    p = PackedPassage(
        document_id="doc-1",
        version_id="ver-1",
        passage_id="doc-1:0",
        text="Acme acquired Beta in October 2023.",
        score=1.0,
        publisher="Wire",
        published_at="2023-10-02",
        header="[doc-1 | Wire | 2023-10-02]",
        system="A",
    )
    return PackedContext(
        context_text=f"{p.header}\n{p.text}",
        passages=[p],
        document_ids=["doc-1"],
        token_estimate=20,
        truncated=False,
    )


def _write_mini_bench(tmp_path: Path) -> Path:
    corpus_path = tmp_path / "corpus.json"
    corpus_path.write_text(
        json.dumps(
            [
                {
                    "title": "Acme Deal",
                    "author": "Reporter",
                    "published_at": "2023-10-02",
                    "source": "Wire",
                    "category": "business",
                    "url": "https://example.org/acme",
                    "body": "Acme acquired Beta in October 2023 for 10 million dollars.",
                }
            ]
        ),
        encoding="utf-8",
    )
    qa_path = tmp_path / "qa.json"
    qa_path.write_text(
        json.dumps(
            [
                {
                    "query": "Who acquired Beta?",
                    "answer": "Acme",
                    "question_type": "inference_query",
                    "evidence_list": [{"url": "https://example.org/acme"}],
                },
                {
                    "query": "What is the unknown secret metric?",
                    "answer": "Insufficient information.",
                    "question_type": "null_query",
                    "evidence_list": [],
                },
            ]
        ),
        encoding="utf-8",
    )
    splits_path = tmp_path / "splits.json"
    splits_path.write_text(
        json.dumps(
            {
                "seed": 42,
                "dev_per_type": 1,
                "test_per_type": 1,
                "dev": [0, 1],
                "test": [],
                "unused": [],
            }
        ),
        encoding="utf-8",
    )
    cfg_path = tmp_path / "eval.yaml"
    cfg_path.write_text(
        "\n".join(
            [
                "seed: 42",
                "context_budget_tokens: 4000",
                "pack_k: 5",
                "answerability_enabled: false",
                'answer_mode: "llm"',
                'embedder: "hashing"',
                'extraction_mode: "regex"',
                "answer:",
                '  mode: "llm"',
                '  model: "gemini/gemini-3.5-flash-lite"',
                "  temperature: 0",
                '  prompt_version: "answer-v2"',
                "extraction:",
                '  mode: "regex"',
                '  model: "gemini/gemini-3.5-flash-lite"',
                "embedding:",
                '  model: "hashing"',
                "splits:",
                f"  path: {splits_path}",
                "  dev_per_type: 1",
                "  test_per_type: 1",
                "  fast_limit: 2",
                "systems:",
                "  - A",
                "store:",
                "  backend: kuzu",
                '  extraction: "regex"',
                "paths:",
                f"  multihop_qa: {qa_path}",
                f"  multihop_corpus: {corpus_path}",
                f"  sqlite: {tmp_path / 'bench.sqlite'}",
                f"  llm_cache: {tmp_path / 'llm_cache'}",
                f"  results: {tmp_path / 'results'}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return cfg_path


async def test_retry_success_with_exponential_backoff_and_jitter(tmp_path: Path) -> None:
    cache = DiskCache(tmp_path / "cache")
    calls = 0
    sleeps: list[float] = []

    def flaky_completion(_messages: list[dict[str, str]]) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _FakeHTTPError(503, "Service Unavailable")
        if calls == 2:
            raise TimeoutError("request timed out")
        return json.dumps(
            {
                "answer": "Acme",
                "status": "supported",
                "claims": [],
                "unknowns": [],
            }
        )

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    answerer = Answerer(cache, model="gemini/gemini-3.5-flash-lite", mode="llm", completion_fn=flaky_completion)
    retry_cfg = RetryConfig(
        max_attempts=4,
        base_delay=1.0,
        max_delay=10.0,
        sleep_fn=fake_sleep,
        jitter_fn=lambda: 0.5,  # factor = 0.75
    )

    ans, stats, err = await _answer_with_retry(
        answerer,
        "Who acquired Beta?",
        _sample_packed(),
        system="A",
        retry_cfg=retry_cfg,
    )

    assert err is None
    assert ans is not None
    assert ans.answer == "Acme"
    assert ans.status == "supported"
    assert calls == 3
    assert sleeps == [0.75, 1.5]
    assert stats == AnswerCallStats(
        api_attempts=3,
        api_successes=1,
        api_failures=2,
        cache_hits=0,
        api_cost_usd=0.0,
    )

    # Subsequent call hits cache with zero API attempts or sleeps.
    ans2, stats2, err2 = await _answer_with_retry(
        answerer,
        "Who acquired Beta?",
        _sample_packed(),
        system="A",
        retry_cfg=retry_cfg,
    )
    assert err2 is None
    assert ans2 is not None and ans2.cached is True
    assert calls == 3
    assert stats2 == AnswerCallStats(
        api_attempts=0,
        api_successes=0,
        api_failures=0,
        cache_hits=1,
        api_cost_usd=0.0,
    )


async def test_non_retryable_errors_fail_fast(tmp_path: Path) -> None:
    assert is_retryable_answer_error(_FakeHTTPError(429, "rate limit")) is True
    assert is_retryable_answer_error(_FakeHTTPError(503, "unavailable")) is True
    assert is_retryable_answer_error(TimeoutError("timed out")) is True
    assert is_retryable_answer_error(ConnectionError("reset")) is True
    assert is_retryable_answer_error(_FakeHTTPError(401, "unauthorized")) is False
    assert is_retryable_answer_error(_FakeHTTPError(400, "bad request")) is False
    assert is_retryable_answer_error(_FakeHTTPError(403, "forbidden")) is False
    assert is_retryable_answer_error(AuthenticationError("bad api key")) is False
    assert is_retryable_answer_error(BadRequestError("invalid model")) is False
    assert is_retryable_answer_error(MissingCredentialsError("missing key")) is False

    cache = DiskCache(tmp_path / "cache")
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    def bad_auth(_messages: list[dict[str, str]]) -> str:
        raise _FakeHTTPError(401, "invalid api key")

    answerer = Answerer(cache, model="gemini/gemini-3.5-flash-lite", mode="llm", completion_fn=bad_auth)
    with pytest.raises(_FakeHTTPError, match="invalid api key"):
        await _answer_with_retry(
            answerer,
            "Who acquired Beta?",
            _sample_packed(),
            system="A",
            retry_cfg=RetryConfig(max_attempts=5, sleep_fn=fake_sleep),
        )
    assert sleeps == []


async def test_retry_exhaustion_records_explicit_errors_not_abstentions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = _write_mini_bench(tmp_path)
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    def always_503(_self: Any, _messages: list[dict[str, str]]) -> str:
        raise _FakeHTTPError(503, "Service Unavailable")

    monkeypatch.setattr(Answerer, "__init__", _patched_answerer_init_factory(always_503))

    res = await run(
        str(cfg_path),
        split="dev",
        systems=["A"],
        allow_stub=True,
        include_diagnostics=True,
        ledger_path=tmp_path / "LEDGER.md",
        retry_config=RetryConfig(
            max_attempts=3,
            base_delay=0.5,
            max_delay=2.0,
            sleep_fn=fake_sleep,
            jitter_fn=lambda: 0.0,
        ),
    )

    meta = res["meta"]
    assert meta["run_status"] == "incomplete"
    assert meta["incomplete"] is True
    # 2 questions * (system A + ORACLE) = 4 LLM queries; ALWAYS-ABSTAIN makes 0 API calls.
    assert meta["failed_count"] == 4
    assert meta["api_usage"]["api_attempts"] == 12
    assert meta["api_usage"]["api_successes"] == 0
    assert meta["api_usage"]["api_failures"] == 12
    assert meta["api_usage"]["cache_hits"] == 0
    assert len(sleeps) == 8  # 2 retries per failed query * 4 queries

    run_dir = Path(res["run_dir"])
    rows = [json.loads(line) for line in (run_dir / "results.jsonl").read_text().splitlines()]
    a_rows = [r for r in rows if r["system"] == "A"]
    assert len(a_rows) == 2
    for r in a_rows:
        assert r["failed"] == 1
        assert r["status"] == "error"
        assert r["answer"] == ""
        assert r["abstained"] == 0
        # Crucial: even the null_query MUST NOT be counted as correct or abstained on API failure.
        assert r["correct"] == 0
        assert "503" in (r["error"] or "") or "Service Unavailable" in (r["error"] or "")

    assert res["overall"]["A"]["failed_count"] == 2
    assert res["overall"]["A"]["abstention_rate"] == 0.0

    report_md = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "INCOMPLETE RUN" in report_md
    assert "## Failures" in report_md
    assert "| Failed |" in report_md

    ledger_md = (tmp_path / "LEDGER.md").read_text(encoding="utf-8")
    assert "INCOMPLETE (failed=4)" in ledger_md

    # SQLite preserves incomplete run + diagnostic rows and does not block a held-out test gate.
    with EvidenceStore(tmp_path / "bench.sqlite") as store:
        run_row = store.execute(
            "SELECT status, failed_count FROM eval_runs WHERE run_id = ?", (res["run_id"],)
        ).fetchone()
        assert run_row["status"] == "incomplete"
        assert run_row["failed_count"] == 4

        err_rows = store.execute(
            "SELECT system, status, failed, answer, correct FROM eval_results WHERE run_id = ? AND failed = 1",
            (res["run_id"],),
        ).fetchall()
        assert len(err_rows) == 4
        assert {r["system"] for r in err_rows} == {"A", "ORACLE"}
        assert all(r["status"] == "error" and r["correct"] == 0 and r["answer"].startswith("[ERROR] ") for r in err_rows)

        # Simulate an incomplete test run row and verify the test-split gate does not treat it as completed.
        store.execute(
            "INSERT INTO eval_runs(run_id, git_sha, config_hash, split, started_at, status, failed_count)"
            " VALUES (?,?,?,?,?,?,?)",
            ("incomplete-test-1", "deadbeef", "cfg123", "test", "2026-12-14T00:00:00+00:00", "incomplete", 2),
        )
        store.commit()
        repo = tmp_path / "gitrepo"
        _init_frozen_git_repo(repo)
        verify_test_split_gate(
            modes=ComponentModes(answer_mode="llm", embedder="gemini/gemini-embedding-001", extraction="llm"),
            allow_stub=False,
            config_hash="cfg123",
            store=store,
            repo_root=repo,
        )


def test_atomic_disk_cache_preserves_prior_entry_on_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = DiskCache(tmp_path / "cache")
    cache.set("k1", {"answer": "Acme"}, model="gemini/gemini-3.5-flash-lite")
    assert cache.get("k1") == {"answer": "Acme"}
    assert [p.name for p in (tmp_path / "cache").iterdir()] == ["k1.json"]

    def failing_replace(_src: Any, _dst: Any) -> None:
        raise OSError("simulated crash during rename")

    monkeypatch.setattr("casegraph.storage.cache.os.replace", failing_replace)
    with pytest.raises(OSError, match="simulated crash"):
        cache.set("k1", {"answer": "CORRUPTED"}, model="gemini/gemini-3.5-flash-lite")

    # Original cache entry remains valid and uncorrupted, and temp file is cleaned up.
    assert cache.get("k1") == {"answer": "Acme"}
    assert [p.name for p in (tmp_path / "cache").iterdir()] == ["k1.json"]


async def test_cache_survives_interrupted_run_and_is_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = _write_mini_bench(tmp_path)
    calls_run1: list[str] = []

    def fail_on_second(_self: Any, messages: list[dict[str, str]]) -> str:
        calls_run1.append(messages[-1]["content"])
        if len(calls_run1) == 1:
            return json.dumps({"answer": "Acme", "status": "supported", "claims": [], "unknowns": []})
        raise _FakeHTTPError(401, "invalid api key")

    monkeypatch.setattr(Answerer, "__init__", _patched_answerer_init_factory(fail_on_second))
    with pytest.raises(_FakeHTTPError, match="invalid api key"):
        await run(
            str(cfg_path),
            split="dev",
            systems=["A"],
            allow_stub=True,
            include_diagnostics=False,
            ledger_path=tmp_path / "LEDGER.md",
        )
    assert len(calls_run1) == 2

    # Second run reuses the cached response for q_0000 and only calls the API for q_0001.
    calls_run2: list[str] = []

    def succeed_all(_self: Any, messages: list[dict[str, str]]) -> str:
        calls_run2.append(messages[-1]["content"])
        return json.dumps({"answer": "Insufficient information.", "status": "insufficient", "claims": [], "unknowns": []})

    monkeypatch.setattr(Answerer, "__init__", _patched_answerer_init_factory(succeed_all))
    res2 = await run(
        str(cfg_path),
        split="dev",
        systems=["A"],
        allow_stub=True,
        include_diagnostics=False,
        ledger_path=tmp_path / "LEDGER.md",
    )

    assert len(calls_run2) == 1
    assert res2["meta"]["run_status"] == "completed"
    assert res2["meta"]["failed_count"] == 0
    assert res2["meta"]["api_usage"]["cache_hits"] == 1
    assert res2["meta"]["api_usage"]["api_attempts"] == 1
    assert res2["meta"]["api_usage"]["api_successes"] == 1
    assert res2["meta"]["api_usage"]["api_failures"] == 0


def _patched_answerer_init_factory(fn: Any) -> Any:
    def _init(
        self: Any,
        cache: DiskCache,
        *,
        model: str = "gpt-4o-mini",
        prompt_version: str = "answer-v2",
        mode: str = "llm",
        completion_fn: Any = None,
    ) -> None:
        self.cache = cache
        self.model = model
        self.prompt_version = prompt_version
        self.mode = mode
        self._completion_fn = completion_fn or (lambda msgs: fn(self, msgs))

    return _init


def _init_frozen_git_repo(repo: Path) -> None:
    import subprocess

    repo.mkdir()
    for args in (
        ("init", "-b", "main"),
        ("config", "user.email", "test@example.com"),
        ("config", "user.name", "Test"),
    ):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    proto = repo / "benchmark" / "PROTOCOL.md"
    proto.parent.mkdir(parents=True)
    proto.write_text("# Protocol\n")
    subprocess.run(["git", "add", "benchmark/PROTOCOL.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "protocol"], cwd=repo, check=True, capture_output=True)
    (repo / "eval.yaml").write_text("seed: 42\n")
    subprocess.run(["git", "add", "eval.yaml"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "freeze"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "tag", "freeze-v1"], cwd=repo, check=True, capture_output=True)


def test_sqlite_schema_includes_new_eval_columns(tmp_path: Path) -> None:
    db = tmp_path / "db.sqlite"
    with EvidenceStore(db) as store:
        run_cols = {r[1] for r in store.execute("PRAGMA table_info(eval_runs)").fetchall()}
        res_cols = {r[1] for r in store.execute("PRAGMA table_info(eval_results)").fetchall()}
    assert {"status", "failed_count"}.issubset(run_cols)
    assert {"status", "failed", "error", "attempts", "cached"}.issubset(res_cols)
    # Also ensure raw sqlite connection check doesn't fail on missing columns.
    conn = sqlite3.connect(db)
    conn.close()

