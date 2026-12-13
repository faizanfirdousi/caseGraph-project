"""Model pricing, token/cost estimation, and unknown-price error handling (Phase 2 B1)."""

from __future__ import annotations

import json
import logging
import os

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
}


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
    return MODEL_PRICING_PER_MTOK.get(model_name)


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
