"""Automated claim, entity, and relation validation (§6.2 step 5)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from casegraph.graph.vocabulary import ALL_RELATION_TYPES, ENTITY_TYPES

VALID_TIME_PRECISIONS: frozenset[str] = frozenset(
    {"exact", "day", "month", "year", "inferred_from_pub", "unknown"}
)
VALID_SLOT_TYPES: frozenset[str] = frozenset({"entity", "numeric", "temporal", "attribution"})

_WS = re.compile(r"\s+")


class ClaimValidationError(ValueError):
    """Raised when an extracted claim or relation violates §6.2 invariants."""


@dataclass(frozen=True)
class ValidatedEntity:
    entity_id: str
    entity_type: str
    name: str


@dataclass(frozen=True)
class ValidatedRelation:
    source_id: str
    subject_id: str
    predicate: str
    object_id: str
    quote: str
    event_time: str | None


@dataclass(frozen=True)
class ValidatedClaim:
    claim_key: str
    version_id: str
    subject_id: str
    subject_name: str
    subject_type: str
    predicate: str
    slot_type: str
    value_raw: str
    value_norm: str
    attributed_to: str | None
    quote: str
    char_start: int
    char_end: int
    event_time: str | None
    time_precision: str
    extraction_confidence: float


def locate_quote_span(body: str, quote: str) -> tuple[int, int] | None:
    """Locate ``quote`` inside ``body`` (exact match first, whitespace-folded fallback)."""
    if not quote or not body:
        return None
    idx = body.find(quote)
    if idx != -1:
        return (idx, idx + len(quote))

    # Case-insensitive exact substring fallback
    low_idx = body.lower().find(quote.lower())
    if low_idx != -1:
        return (low_idx, low_idx + len(quote))

    # Whitespace-collapsed match mapped back roughly to start/end bounds
    norm_quote = _WS.sub(" ", quote).strip().lower()
    if not norm_quote:
        return None
    norm_body = _WS.sub(" ", body).strip().lower()
    if norm_quote in norm_body:
        # Map first token and last token to body offsets
        tokens = norm_quote.split()
        first = body.lower().find(tokens[0])
        if first != -1:
            last = body.lower().find(tokens[-1], first)
            if last != -1:
                return (first, last + len(tokens[-1]))
    return None


def validate_extraction(
    *,
    version_id: str,
    body: str,
    entities: list[ValidatedEntity],
    relations: list[ValidatedRelation],
    claims: list[ValidatedClaim],
) -> None:
    """Enforce §6.2 validation rules on every extracted unit before commit."""
    if not version_id:
        raise ClaimValidationError("version_id / source_id is required")

    for ent in entities:
        if ent.entity_type not in ENTITY_TYPES:
            raise ClaimValidationError(
                f"invalid entity_type {ent.entity_type!r}; expected one of {sorted(ENTITY_TYPES)}"
            )
        if not ent.entity_id or ":" not in ent.entity_id:
            raise ClaimValidationError(f"explicit SelfGraph entity_id required; got {ent.entity_id!r}")

    for rel in relations:
        if not rel.source_id or rel.source_id != version_id:
            raise ClaimValidationError(
                f"relation source_id {rel.source_id!r} must match version_id {version_id!r}"
            )
        if rel.predicate not in ALL_RELATION_TYPES:
            raise ClaimValidationError(
                f"relation predicate {rel.predicate!r} not in controlled vocabulary"
            )
        if not rel.quote or locate_quote_span(body, rel.quote) is None:
            raise ClaimValidationError(f"relation quote not found in document body: {rel.quote!r}")

    for claim in claims:
        if claim.version_id != version_id:
            raise ClaimValidationError("claim version_id mismatch")
        if claim.subject_type not in ENTITY_TYPES:
            raise ClaimValidationError(f"invalid claim subject_type {claim.subject_type!r}")
        if not claim.subject_id or ":" not in claim.subject_id:
            raise ClaimValidationError(f"explicit subject_id required; got {claim.subject_id!r}")
        if claim.slot_type not in VALID_SLOT_TYPES:
            raise ClaimValidationError(f"invalid slot_type {claim.slot_type!r}")
        if claim.time_precision not in VALID_TIME_PRECISIONS:
            raise ClaimValidationError(f"invalid time_precision {claim.time_precision!r}")
        if claim.char_start < 0 or claim.char_end <= claim.char_start or claim.char_end > len(body):
            raise ClaimValidationError(
                f"invalid char offsets ({claim.char_start}, {claim.char_end}) for body len {len(body)}"
            )
        if not claim.quote or locate_quote_span(body, claim.quote) is None:
            raise ClaimValidationError(f"claim quote not in passage body: {claim.quote!r}")


def validate_fact_dict(fact: dict[str, Any], body: str, version_id: str) -> None:
    """Validate raw dict fields before normalization."""
    if not fact.get("quote") or locate_quote_span(body, str(fact["quote"])) is None:
        raise ClaimValidationError(f"quote missing from body (version={version_id}): {fact.get('quote')!r}")

