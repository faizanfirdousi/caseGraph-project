"""Answerability gate (§7.6). LLM-free.

A question is flagged insufficient when it leaves significant terms ungrounded, or
when it names entities/publishers for which the pack has no passage. The gate is
an ablation: it can be switched off.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from casegraph.retrieval.packer import PackedContext

_STOP = frozenset(
    {
        "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "was", "were", "are",
        "be", "by", "with", "as", "at", "that", "this", "which", "who", "whom", "whose", "what",
        "when", "where", "why", "how", "did", "does", "do", "from", "than", "then", "but", "not",
        "no", "yes", "it", "its", "their", "his", "her", "they", "them", "we", "you", "i", "he",
        "she", "has", "have", "had", "will", "would", "can", "could", "should", "may", "might",
        "must", "about", "into", "over", "under", "more", "most", "many", "much", "also", "after",
        "before", "between", "during", "such", "been", "other", "some", "any", "all", "both",
        "each", "few", "own", "same", "so", "too", "very", "just", "now", "new",
    }
)

_WORD = re.compile(r"[A-Za-z][A-Za-z0-9\-]{2,}")


@dataclass
class AnswerabilityReport:
    insufficient: bool
    missing: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)


def significant_terms(text: str) -> list[str]:
    terms: list[str] = []
    for token in _WORD.findall(text):
        low = token.lower()
        if low in _STOP or len(low) < 4:
            continue
        terms.append(token)
    return list(dict.fromkeys(terms))


class AnswerabilityGate:
    def __init__(self, *, enabled: bool = True, max_missing: int = 1) -> None:
        self.enabled = enabled
        self.max_missing = max_missing

    def evaluate(
        self,
        question: str,
        packed: PackedContext,
        *,
        named_terms: list[str] | None = None,
    ) -> AnswerabilityReport:
        if not self.enabled:
            return AnswerabilityReport(insufficient=False)

        haystack = packed.context_text.lower()
        missing = [t for t in significant_terms(question) if t.lower() not in haystack]
        reasons: list[str] = []
        if missing:
            reasons.append("ungrounded terms: " + ", ".join(missing))

        if named_terms:
            absent = [t for t in named_terms if t and t.lower() not in haystack]
            if absent:
                reasons.append("no passage for: " + ", ".join(absent))
                missing.extend(absent)

        if not packed.passages:
            return AnswerabilityReport(insufficient=True, missing=missing, reasons=reasons + ["empty pack"])

        return AnswerabilityReport(
            insufficient=len(missing) > self.max_missing,
            missing=list(dict.fromkeys(missing)),
            reasons=reasons,
        )
