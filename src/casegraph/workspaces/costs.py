"""Model pricing, token/cost estimation, and unknown-price error handling (Phase 2 B1)."""

from __future__ import annotations

import json
import logging
import os
import re

from casegraph.config import UnknownModelPriceError

__all__ = [
    "MODEL_PRICING_PER_MTOK",
    "UnknownModelPriceError",
    "compute_cost_usd",
    "estimate_tokens",
    "get_model_rates",
    "worst_case_call_cost_usd",
]

log = logging.getLogger(__name__)

# Input/output USD pricing per 1,000,000 tokens for pinned and standard models.
MODEL_PRICING_PER_MTOK: dict[str, tuple[float, float]] = {
    "gpt-4o-mini": (0.15, 0.60),
    "openai/gpt-4o-mini": (0.15, 0.60),
    "openrouter/openai/gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "openai/gpt-4o": (2.50, 10.00),
    "openrouter/openai/gpt-4o": (2.50, 10.00),
    "gemini/gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini/gemini-flash-lite-latest": (0.30, 2.50),
    "gemini/gemini-3.5-flash": (0.30, 2.50),
    "groq/openai/gpt-oss-120b": (0.15, 0.60),
    "bedrock_mantle/qwen.qwen3-next-80b-a3b-instruct": (0.14, 1.20),
    "bedrock_mantle/nvidia.nemotron-super-3-120b": (0.15, 0.65),
    "bedrock_mantle/nvidia.nemotron-nano-3-30b": (0.06, 0.24),
    "bedrock_mantle/nvidia.nemotron-nano-12b-v2": (0.20, 0.60),
    "bedrock_mantle/nvidia.nemotron-nano-9b-v2": (0.06, 0.23),
    "bedrock_mantle/deepseek.v3.2": (0.62, 1.85),
    "bedrock_mantle/google.gemma-3-27b-it": (0.23, 0.38),
    "bedrock/amazon.nova-micro-v1:0": (0.035, 0.14),
    "bedrock/amazon.nova-lite-v1:0": (0.06, 0.24),
    "bedrock/amazon.nova-2-lite-v1:0": (0.33, 2.75),
    "bedrock/amazon.nova-pro-v1:0": (0.80, 3.20),
    "bedrock/anthropic.claude-haiku-4-5": (1.00, 5.00),
    "bedrock/deepseek.v3.2": (0.62, 1.85),
    "bedrock/nvidia.nemotron-super-3-120b": (0.15, 0.65),
    "bedrock/qwen.qwen3-next-80b-a3b": (0.14, 1.20),
    "bedrock/amazon.titan-embed-text-v2:0": (0.02, 0.0),
}

_BEDROCK_NORMALIZE_RE = re.compile(
    r"^(bedrock_mantle|bedrock)/(?:(?:converse|chat_completions)/)?(?:[a-z]{2}(?:-gov)?-[a-z]+-\d+/)?(.+)$"
)


def _normalize_bedrock_model_name(model_name: str) -> str | None:
    match = _BEDROCK_NORMALIZE_RE.match(model_name)
    if not match:
        return None
    return f"{match.group(1)}/{match.group(2)}"


def get_model_rates(model_name: str) -> tuple[float, float] | None:
    """Return (input_per_1M, output_per_1M) USD rates, or None if unknown."""
    override_raw = os.environ.get("CASEGRAPH_MODEL_PRICING_JSON", "").strip()
    if override_raw:
        try:
            custom = json.loads(override_raw)
            if isinstance(custom, dict) and model_name in custom:
                pair = custom[model_name]
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    return float(pair[0]), float(pair[1])
        except (ValueError, TypeError):
            log.warning("Ignoring invalid CASEGRAPH_MODEL_PRICING_JSON")
    rates = MODEL_PRICING_PER_MTOK.get(model_name)
    if rates is not None:
        return rates
    normalized = _normalize_bedrock_model_name(model_name)
    if normalized and normalized != model_name:
        return MODEL_PRICING_PER_MTOK.get(normalized)
    return None


def estimate_tokens(text: str) -> int:
    """Conservative token heuristic (~4 chars per token, minimum 1 for non-empty)."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def compute_cost_usd(model_name: str, in_tokens: int, out_tokens: int) -> float | None:
    """Compute exact USD cost for tokens at known rates, returning None if model price is unknown."""
    rates = get_model_rates(model_name)
    if rates is None:
        return None
    in_rate, out_rate = rates
    return round((max(0, in_tokens) / 1_000_000.0) * in_rate + (max(0, out_tokens) / 1_000_000.0) * out_rate, 8)


def worst_case_call_cost_usd(
    model_name: str,
    system_prompt: str,
    user_prompt: str,
    *,
    max_out_tokens: int = 1024,
) -> float | None:
    """Compute conservative worst-case cost before making an LLM call (None if price unknown)."""
    in_est = estimate_tokens(system_prompt) + estimate_tokens(user_prompt) + 64
    return compute_cost_usd(model_name, in_est, max_out_tokens)
