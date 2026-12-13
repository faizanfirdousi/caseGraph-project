"""Controlled graph vocabulary for CaseGraph v1.

Relation types are capped (~15). RELATED_TO may be stored but is excluded from traversal.
Final set is fixed after reading 20 dev documents; this is the starting vocabulary.
"""

from __future__ import annotations

ENTITY_TYPES: frozenset[str] = frozenset(
    {
        "Person",
        "Organization",
        "Location",
        "Event",
        "Product",
    }
)

# Traversable relation types (meaningful hop + evidence trail required).
RELATION_TYPES: frozenset[str] = frozenset(
    {
        "LEADS",
        "EMPLOYED_BY",
        "ACQUIRED",
        "INVESTED_IN",
        "PARTNERED_WITH",
        "COMPETES_WITH",
        "LOCATED_IN",
        "PARTICIPATED_IN",
        "ANNOUNCED",
        "ABOUT_EVENT",
        "CANDIDATE_ALIAS",  # near-match link only; never auto-merged
    }
)

# Stored but never used as a traversal hop.
NON_TRAVERSABLE_RELATIONS: frozenset[str] = frozenset({"RELATED_TO"})

ALL_RELATION_TYPES: frozenset[str] = RELATION_TYPES | NON_TRAVERSABLE_RELATIONS


def is_traversable(rel_type: str) -> bool:
    return rel_type in RELATION_TYPES and rel_type not in NON_TRAVERSABLE_RELATIONS
