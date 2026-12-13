"""Explicit component-mode resolution and credential guards (G1)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

VALID_ANSWER_MODES = {"llm", "stub"}
VALID_EXTRACTION_MODES = {"llm", "regex"}

_PROVIDER_ENV_VARS: tuple[tuple[str, str], ...] = (
    ("openrouter/", "OPENROUTER_API_KEY"),
    ("gemini/", "GEMINI_API_KEY"),
    ("groq/", "GROQ_API_KEY"),
)


class MissingCredentialsError(RuntimeError):
    """Raised when an LLM/embedding component is configured without an API key."""


class StubNotAllowedError(RuntimeError):
    """Raised when stub/hashing/regex components are used without --allow-stub."""


def load_env(env_path: str | Path = ".env") -> None:
    """Load environment variables from .env if present (without overriding exported env)."""
    load_dotenv(dotenv_path=env_path, override=False)


def provider_env_var(model: str = "") -> str:
    """Return the API-key environment variable required for ``model``."""
    for prefix, env_var in _PROVIDER_ENV_VARS:
        if model.startswith(prefix):
            return env_var
    return "OPENAI_API_KEY"


def require_api_key(component: str, model: str = "") -> str:
    """Return the required provider API key or raise loudly (no silent fallback)."""
    load_env()
    env_var = provider_env_var(model)
    key = os.environ.get(env_var, "").strip()
    if not key:
        raise MissingCredentialsError(
            f"{component} requires {env_var} (set it in the environment or .env; "
            "silent fallback to stub/hashing/regex is disabled)."
        )
    return key


def require_openai_api_key(component: str) -> str:
    """Backward-compatible wrapper requiring OPENAI_API_KEY."""
    return require_api_key(component, model="")


@dataclass(frozen=True)
class ComponentModes:
    answer_mode: str
    embedder: str
    extraction: str

    @property
    def is_hashing_embedder(self) -> bool:
        return self.embedder == "hashing" or self.embedder.startswith("hashing-")

    @property
    def non_default_reasons(self) -> list[str]:
        reasons: list[str] = []
        if self.answer_mode != "llm":
            reasons.append(f"answerer={self.answer_mode} (extractive stub, not an LLM)")
        if self.is_hashing_embedder:
            reasons.append(f"embedder={self.embedder} (not a semantic model)")
        if self.extraction != "llm":
            reasons.append(f"extraction={self.extraction} (not LLM extraction)")
        return reasons

    @property
    def uses_stub(self) -> bool:
        return bool(self.non_default_reasons)


def resolve_modes(
    cfg: dict[str, Any],
    *,
    answer_mode: str | None = None,
    embedder: str | None = None,
    extraction: str | None = None,
) -> ComponentModes:
    """Resolve explicit component modes from eval config and optional CLI overrides."""
    ans_mode = (
        answer_mode
        or cfg.get("answer_mode")
        or (cfg.get("answer") or {}).get("mode")
    )
    if ans_mode not in VALID_ANSWER_MODES:
        raise ValueError(
            f"Explicit answer_mode must be one of {sorted(VALID_ANSWER_MODES)}; got {ans_mode!r}"
        )

    emb_mode = (
        embedder
        or cfg.get("embedder")
        or (cfg.get("embedding") or {}).get("model")
    )
    if not emb_mode or not isinstance(emb_mode, str):
        raise ValueError(f"Explicit embedder (<model name>|hashing) is required; got {emb_mode!r}")

    ext_mode = (
        extraction
        or cfg.get("extraction_mode")
        or (cfg.get("store") or {}).get("extraction")
        or (cfg.get("extraction") or {}).get("mode")
    )
    if ext_mode not in VALID_EXTRACTION_MODES:
        raise ValueError(
            f"Explicit extraction must be one of {sorted(VALID_EXTRACTION_MODES)}; got {ext_mode!r}"
        )

    return ComponentModes(
        answer_mode=ans_mode,
        embedder=emb_mode,
        extraction=ext_mode,
    )


def enforce_stub_policy(modes: ComponentModes, *, allow_stub: bool) -> None:
    """Require --allow-stub whenever any non-LLM component (stub/hashing/regex) is active."""
    if modes.uses_stub and not allow_stub:
        joined = "; ".join(modes.non_default_reasons)
        raise StubNotAllowedError(
            f"Non-default stub/hashing/regex components require --allow-stub: {joined}"
        )

