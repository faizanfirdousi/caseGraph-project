"""Explicit component-mode resolution and credential guards (G1)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import dotenv_values, load_dotenv

VALID_ANSWER_MODES = {"llm", "stub"}
VALID_EXTRACTION_MODES = {"llm", "regex"}

_PROVIDER_ENV_VARS: tuple[tuple[str, str], ...] = (
    ("openrouter/", "OPENROUTER_API_KEY"),
    ("gemini/", "GEMINI_API_KEY"),
    ("groq/", "GROQ_API_KEY"),
    ("bedrock_mantle/", "BEDROCK_MANTLE_API_KEY"),
    ("bedrock/", "AWS_BEARER_TOKEN_BEDROCK"),
)


class MissingCredentialsError(RuntimeError):
    """Raised when an LLM/embedding component is configured without an API key."""


class StubNotAllowedError(RuntimeError):
    """Raised when stub/hashing/regex components are used without --allow-stub."""


class BudgetExceededError(RuntimeError):
    """Raised when a job or call exceeds its max_llm_calls or spend_cap_usd."""


class UnknownModelPriceError(RuntimeError):
    """Raised when a workspace has spend_cap_usd set and the model price is unknown."""


def load_env(env_path: str | Path = ".env") -> None:
    """Load environment variables from .env if present (without overriding exported env)."""
    load_dotenv(dotenv_path=env_path, override=False)


def provider_env_var(model: str = "") -> str:
    """Return the primary API-key environment variable required for ``model``."""
    for prefix, env_var in _PROVIDER_ENV_VARS:
        if model.startswith(prefix):
            return env_var
    return "OPENAI_API_KEY"


def _has_aws_iam_credentials() -> bool:
    """Return True if standard AWS IAM credentials (keys, profile, or web identity) are configured."""
    has_keys = bool(
        os.environ.get("AWS_ACCESS_KEY_ID", "").strip()
        and os.environ.get("AWS_SECRET_ACCESS_KEY", "").strip()
    )
    has_profile = bool(os.environ.get("AWS_PROFILE", "").strip())
    has_web_id = bool(os.environ.get("AWS_WEB_IDENTITY_TOKEN_FILE", "").strip())
    return has_keys or has_profile or has_web_id


def _resolve_bedrock_credential(model: str) -> str:
    """Return a Bedrock bearer token or 'aws-iam' if valid Bedrock auth is present, else ''."""
    if model.startswith("bedrock_mantle/"):
        token = (
            os.environ.get("BEDROCK_MANTLE_API_KEY", "").strip()
            or os.environ.get("AWS_BEARER_TOKEN_BEDROCK", "").strip()
        )
        if token:
            return token
        return "aws-iam" if _has_aws_iam_credentials() else ""
    if model.startswith("bedrock/"):
        token = os.environ.get("AWS_BEARER_TOKEN_BEDROCK", "").strip()
        if not token:
            # A Bedrock API key is valid for bedrock-runtime too; export it under the
            # name litellm's bedrock provider reads.
            token = os.environ.get("BEDROCK_MANTLE_API_KEY", "").strip()
            if token:
                os.environ["AWS_BEARER_TOKEN_BEDROCK"] = token
        if token:
            return token
        return "aws-iam" if _has_aws_iam_credentials() else ""
    return ""


_AWS_BEDROCK_PREFIX_RE = re.compile(r"^(bedrock_mantle/|bedrock/)")


def require_api_key(component: str, model: str = "") -> str:
    """Return the required provider API key (or 'aws-iam' for AWS IAM auth) or raise loudly."""
    load_env()
    if _AWS_BEDROCK_PREFIX_RE.match(model):
        cred = _resolve_bedrock_credential(model)
        if cred:
            return cred
        env_var = provider_env_var(model)
        hint = (
            f"{env_var}, AWS_BEARER_TOKEN_BEDROCK, or AWS IAM credentials"
            if model.startswith("bedrock_mantle/")
            else f"{env_var} or AWS IAM credentials (AWS_ACCESS_KEY_ID + AWS_SECRET_ACCESS_KEY / AWS_PROFILE)"
        )
        raise MissingCredentialsError(
            f"{component} requires {hint} (set it in the environment or .env; "
            "silent fallback to stub/hashing/regex is disabled)."
        )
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


_PROVIDER_DEFAULTS: tuple[tuple[str, str], ...] = (
    ("OPENAI_API_KEY", "gpt-4o-mini"),
    ("GEMINI_API_KEY", "gemini/gemini-3.5-flash-lite"),
    ("OPENROUTER_API_KEY", "openrouter/openai/gpt-4o-mini"),
    ("GROQ_API_KEY", "groq/openai/gpt-oss-120b"),
    ("BEDROCK_MANTLE_API_KEY", "bedrock_mantle/qwen.qwen3-next-80b-a3b-instruct"),
    ("AWS_BEARER_TOKEN_BEDROCK", "bedrock/amazon.nova-lite-v1:0"),
)


def has_any_api_key() -> bool:
    """Return True if any supported LLM provider API key or AWS IAM credential is present."""
    load_env()
    if any(bool(os.environ.get(env_var, "").strip()) for env_var, _ in _PROVIDER_DEFAULTS):
        return True
    return bool(
        os.environ.get("AWS_ACCESS_KEY_ID", "").strip()
        and os.environ.get("AWS_SECRET_ACCESS_KEY", "").strip()
    )


def resolve_default_model() -> str:
    """Resolve CASEGRAPH_MODEL or the active provider's default model (preferring .env keys)."""
    load_env()
    explicit = os.environ.get("CASEGRAPH_MODEL", "").strip()
    if explicit:
        return explicit
    env_file_vals = dotenv_values(".env") if Path(".env").exists() else {}
    for env_var, model in _PROVIDER_DEFAULTS:
        if os.environ.get(env_var, "").strip() and (env_file_vals.get(env_var) or "").strip():
            return model
    if (
        os.environ.get("AWS_ACCESS_KEY_ID", "").strip()
        and os.environ.get("AWS_SECRET_ACCESS_KEY", "").strip()
        and (env_file_vals.get("AWS_ACCESS_KEY_ID") or "").strip()
    ):
        return "bedrock/amazon.nova-lite-v1:0"
    for env_var, model in _PROVIDER_DEFAULTS:
        if os.environ.get(env_var, "").strip():
            return model
    if (
        os.environ.get("AWS_ACCESS_KEY_ID", "").strip()
        and os.environ.get("AWS_SECRET_ACCESS_KEY", "").strip()
    ):
        return "bedrock/amazon.nova-lite-v1:0"
    return "gpt-4o-mini"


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

