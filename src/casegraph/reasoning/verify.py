"""Deterministic online citation verifier (§7.5). No LLM."""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher


@dataclass
class CitedClaim:
    text: str
    document_id: str
    quote: str
    published_at: str | None = None


@dataclass
class VerifyResult:
    ok_claims: list[CitedClaim]
    rejected: list[tuple[CitedClaim, str]]
    status: str  # supported | partially_supported | insufficient


def _fuzzy_ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def quote_in_passage(quote: str, passage: str, *, fuzzy_threshold: float = 0.9) -> bool:
    if not quote:
        return False
    if quote in passage:
        return True
    # Normalize whitespace for near-exact containment.
    q = re.sub(r"\s+", " ", quote.strip())
    p = re.sub(r"\s+", " ", passage)
    if q in p:
        return True
    # Sliding window fuzzy match on similar length.
    if len(q) > len(p):
        return _fuzzy_ratio(q, p) >= fuzzy_threshold
    window = len(q)
    best = 0.0
    step = max(1, window // 8)
    for i in range(0, len(p) - window + 1, step):
        best = max(best, _fuzzy_ratio(q, p[i : i + window]))
        if best >= fuzzy_threshold:
            return True
    return best >= fuzzy_threshold


def published_satisfies(published_at: str | None, constraint: str | None) -> bool:
    """Minimal ISO prefix check. constraint examples: 'before:2023-10-01', 'after:2023-09-01'."""
    if not constraint:
        return True
    if not published_at:
        return True  # degrade, don't drop on missing time
    if constraint.startswith("before:"):
        return published_at[: len(constraint) - 7] < constraint.split(":", 1)[1]
    if constraint.startswith("after:"):
        return published_at[: len(constraint) - 6] > constraint.split(":", 1)[1]
    if constraint.startswith("on:"):
        return published_at.startswith(constraint.split(":", 1)[1])
    return True


def verify_claims(
    claims: list[CitedClaim],
    *,
    passages_by_doc: dict[str, list[str]],
    known_document_ids: set[str],
    time_constraint: str | None = None,
    prior_status: str = "supported",
) -> VerifyResult:
    ok: list[CitedClaim] = []
    rejected: list[tuple[CitedClaim, str]] = []

    for claim in claims:
        if claim.document_id not in known_document_ids:
            rejected.append((claim, "document_missing"))
            continue
        passages = passages_by_doc.get(claim.document_id) or []
        if not any(quote_in_passage(claim.quote, p) for p in passages):
            rejected.append((claim, "quote_not_in_passage"))
            continue
        if not published_satisfies(claim.published_at, time_constraint):
            rejected.append((claim, "time_constraint"))
            continue
        ok.append(claim)

    if not claims:
        status = "insufficient"
    elif not rejected:
        status = prior_status if prior_status in {"supported", "partially_supported"} else "supported"
    elif not ok:
        status = "insufficient"
    else:
        status = "partially_supported"

    return VerifyResult(ok_claims=ok, rejected=rejected, status=status)
