"""Tests for G1 (no silent fallbacks), G2 (test-split gate), and G3 (ledger)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from casegraph.config import (
    ComponentModes,
    MissingCredentialsError,
    StubNotAllowedError,
    enforce_stub_policy,
    require_api_key,
    resolve_default_model,
    resolve_modes,
)
from casegraph.evaluation.gates import FreezeGateError, verify_test_split_gate
from casegraph.evaluation.ledger import append_ledger_entry
from casegraph.graph.gateway import GatewayConfig, GraphGateway
from casegraph.reasoning.answer import Answerer
from casegraph.retrieval.packer import PackedContext
from casegraph.retrieval.vector import HashingEmbedder, make_embedder
from casegraph.storage.cache import DiskCache
from casegraph.storage.sqlite import EvidenceStore


def _clear_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr("casegraph.config.load_env", lambda *_a, **_kw: None)


def test_g1_answerer_and_embedder_refuse_silent_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_api_key(monkeypatch)
    cache = DiskCache(tmp_path / "cache")

    with pytest.raises(MissingCredentialsError):
        Answerer(cache, mode="llm")

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with pytest.raises(MissingCredentialsError, match="OPENROUTER_API_KEY"):
        require_api_key("test", model="openrouter/openai/gpt-4o-mini")

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(MissingCredentialsError, match="GEMINI_API_KEY"):
        require_api_key("test", model="gemini/gemini-3.5-flash-lite")

    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(MissingCredentialsError, match="GROQ_API_KEY"):
        require_api_key("test", model="groq/openai/gpt-oss-120b")

    monkeypatch.delenv("BEDROCK_MANTLE_API_KEY", raising=False)
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_WEB_IDENTITY_TOKEN_FILE", raising=False)
    with pytest.raises(MissingCredentialsError, match="BEDROCK_MANTLE_API_KEY"):
        require_api_key("test", model="bedrock_mantle/qwen.qwen3-next-80b-a3b-instruct")
    with pytest.raises(MissingCredentialsError, match="AWS_BEARER_TOKEN_BEDROCK"):
        require_api_key("test", model="bedrock/amazon.nova-lite-v1:0")

    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "bearer-tok")
    assert require_api_key("test", model="bedrock/amazon.nova-lite-v1:0") == "bearer-tok"
    assert require_api_key("test", model="bedrock_mantle/qwen.qwen3-next-80b-a3b-instruct") == "bearer-tok"
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIA_TEST")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "SECRET_TEST")
    assert require_api_key("test", model="bedrock/converse/amazon.nova-lite-v1:0") == "aws-iam"
    assert require_api_key("test", model="bedrock_mantle/nvidia.nemotron-super-3-120b") == "aws-iam"
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)

    with pytest.raises(MissingCredentialsError):
        make_embedder(cache, embedder="text-embedding-3-small")

    stub = Answerer(cache, mode="stub")
    ans = stub.answer(
        "q?",
        PackedContext(context_text="", passages=[], document_ids=[], token_estimate=0, truncated=False),
    )
    assert ans.model == "stub"
    assert ans.status == "insufficient"

    assert isinstance(make_embedder(cache, embedder="hashing"), HashingEmbedder)


def test_g1_allow_stub_policy_and_gateway_extraction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_api_key(monkeypatch)
    for bad in (
        ComponentModes(answer_mode="stub", embedder="text-embedding-3-small", extraction="llm"),
        ComponentModes(answer_mode="llm", embedder="hashing", extraction="llm"),
        ComponentModes(answer_mode="llm", embedder="text-embedding-3-small", extraction="regex"),
    ):
        with pytest.raises(StubNotAllowedError):
            enforce_stub_policy(bad, allow_stub=False)
        enforce_stub_policy(bad, allow_stub=True)

    resolved = resolve_modes(
        {
            "answer_mode": "llm",
            "embedder": "text-embedding-3-small",
            "store": {"extraction": "llm"},
        }
    )
    assert resolved.uses_stub is False


async def test_g1_gateway_llm_extraction_requires_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_api_key(monkeypatch)
    gw = GraphGateway(
        GatewayConfig(
            backend="kuzu",
            kuzu_path=str(tmp_path / "g.kuzu"),
            extraction="llm",
        )
    )
    async with gw:
        with pytest.raises(MissingCredentialsError):
            await gw.insert_text("Acme acquired Beta.", source_id="v1")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def test_g2_test_split_gate_enforces_all_preconditions(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")

    proto = repo / "benchmark" / "PROTOCOL.md"
    proto.parent.mkdir(parents=True)
    proto.write_text("# Protocol\n")
    _git(repo, "add", "benchmark/PROTOCOL.md")
    _git(repo, "commit", "-m", "add protocol")

    store = EvidenceStore(tmp_path / "db.sqlite")
    llm_modes = ComponentModes(answer_mode="llm", embedder="text-embedding-3-small", extraction="llm")
    stub_modes = ComponentModes(answer_mode="stub", embedder="text-embedding-3-small", extraction="llm")

    # Stub rejected
    with pytest.raises(FreezeGateError, match="stub"):
        verify_test_split_gate(
            modes=stub_modes, allow_stub=True, config_hash="abc", store=store, repo_root=repo
        )

    # Missing freeze-v1 tag rejected
    with pytest.raises(FreezeGateError, match="freeze-v1"):
        verify_test_split_gate(
            modes=llm_modes, allow_stub=False, config_hash="abc", store=store, repo_root=repo
        )

    # Tagging on the same commit as PROTOCOL.md (not strictly before) rejected
    _git(repo, "tag", "freeze-v1")
    with pytest.raises(FreezeGateError, match="strictly before"):
        verify_test_split_gate(
            modes=llm_modes, allow_stub=False, config_hash="abc", store=store, repo_root=repo
        )

    # Second commit (e.g. config freeze) + move tag -> passes
    _git(repo, "tag", "-d", "freeze-v1")
    (repo / "eval.yaml").write_text("seed: 42\n")
    _git(repo, "add", "eval.yaml")
    _git(repo, "commit", "-m", "freeze config")
    _git(repo, "tag", "freeze-v1")

    verify_test_split_gate(
        modes=llm_modes, allow_stub=False, config_hash="abc", store=store, repo_root=repo
    )

    # Dirty tree rejected
    (repo / "dirty.txt").write_text("x")
    with pytest.raises(FreezeGateError, match="clean"):
        verify_test_split_gate(
            modes=llm_modes, allow_stub=False, config_hash="abc", store=store, repo_root=repo
        )
    (repo / "dirty.txt").unlink()

    # Existing test run with same config_hash rejected unless --rerun-reason is given
    store.execute(
        "INSERT INTO eval_runs(run_id, git_sha, config_hash, split, started_at) VALUES (?,?,?,?,?)",
        ("r1", "deadbeef", "abc", "test", "2026-12-13T00:00:00+00:00"),
    )
    store.commit()
    with pytest.raises(FreezeGateError, match="rerun-reason"):
        verify_test_split_gate(
            modes=llm_modes, allow_stub=False, config_hash="abc", store=store, repo_root=repo
        )
    verify_test_split_gate(
        modes=llm_modes,
        allow_stub=False,
        config_hash="abc",
        store=store,
        rerun_reason="verified cache rerun",
        repo_root=repo,
    )
    store.close()


def test_g3_append_ledger_entry(tmp_path: Path) -> None:
    ledger = tmp_path / "LEDGER.md"
    meta = {
        "run_id": "20261213T180000-dev",
        "created_at": "2026-12-13T18:00:00+00:00",
        "git_sha": "abc1234",
        "git_dirty": True,
        "config_hash": "1234567890abcdef",
        "split": "dev",
        "systems": ["A", "D"],
        "n_questions": 100,
        "extraction": "llm",
        "answer_mode": "llm",
        "embedder": "text-embedding-3-small",
        "backend": "kuzu",
        "non_default": [],
        "rerun_reason": None,
    }
    overall = {
        "A": {"accuracy": (0.71, 0.62, 0.80), "cost_mean": 0.001},
        "D": {"accuracy": (0.78, 0.70, 0.85), "cost_mean": 0.002},
    }
    append_ledger_entry(meta, overall, ledger_path=ledger, purpose="dev-baseline")
    text = ledger.read_text(encoding="utf-8")
    assert "20261213T180000-dev" in text
    assert "abc1234-dirty" in text
    assert "dev-baseline" in text
    assert "A:0.710 D:0.780" in text
    assert "NOT RESULTS" not in text


def test_resolve_default_model_prefers_gemini_when_present(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_api_key(monkeypatch)
    for var in (
        "OPENROUTER_API_KEY",
        "GROQ_API_KEY",
        "BEDROCK_MANTLE_API_KEY",
        "AWS_BEARER_TOKEN_BEDROCK",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "CASEGRAPH_MODEL",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    monkeypatch.setattr("casegraph.config.dotenv_values", lambda *_a, **_kw: {"GEMINI_API_KEY": "dummy-gemini"})
    assert resolve_default_model() == "gemini/gemini-3.5-flash-lite"

    monkeypatch.setenv("CASEGRAPH_MODEL", "groq/openai/gpt-oss-120b")
    assert resolve_default_model() == "groq/openai/gpt-oss-120b"


def test_resolve_default_model_supports_all_bedrock_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_api_key(monkeypatch)
    for var in (
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
        "GROQ_API_KEY",
        "BEDROCK_MANTLE_API_KEY",
        "AWS_BEARER_TOKEN_BEDROCK",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "CASEGRAPH_MODEL",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("casegraph.config.dotenv_values", lambda *_a, **_kw: {})

    monkeypatch.setenv("BEDROCK_MANTLE_API_KEY", "mantle-tok")
    assert resolve_default_model() == "bedrock_mantle/qwen.qwen3-next-80b-a3b-instruct"
    monkeypatch.delenv("BEDROCK_MANTLE_API_KEY", raising=False)

    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "bearer-tok")
    assert resolve_default_model() == "bedrock/amazon.nova-lite-v1:0"
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIA_TEST")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "SECRET_TEST")
    assert resolve_default_model() == "bedrock/amazon.nova-lite-v1:0"
