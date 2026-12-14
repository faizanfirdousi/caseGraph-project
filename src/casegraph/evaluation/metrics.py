"""Deterministic evaluation metrics (§8.4)."""

from __future__ import annotations

import re
from dataclasses import dataclass

_WS = re.compile(r"\s+")
_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)


def normalize_answer(text: str) -> str:
    text = text.strip().lower()
    text = _PUNCT.sub(" ", text)
    text = _WS.sub(" ", text).strip()
    return text


def answer_correct(pred: str, gold: str) -> bool:
    """Normalized exact match. Null gold uses the dataset phrase."""
    return normalize_answer(pred) == normalize_answer(gold)


def official_correct(pred: str, gold: str) -> bool:
    """MultiHop-RAG's official scorer (qa_evaluate.py ``has_intersection``), verbatim logic:
    correct if the lowercased, whitespace-split prediction shares ANY token with the gold.
    Lenient; reported next to the pre-registered strict exact match, never instead of it."""
    return bool(set(pred.lower().split()).intersection(gold.lower().split()))


@dataclass
class RankingMetrics:
    recall_at_k: float
    precision_at_k: float
    mrr: float
    multi_source_coverage: float | None  # None if not multi-evidence


def evidence_metrics(
    retrieved_docs: list[str],
    gold_docs: list[str],
    *,
    k: int | None = None,
) -> RankingMetrics:
    """Document-level evidence metrics. retrieved_docs are pack order (best first)."""
    if k is not None:
        retrieved_docs = retrieved_docs[:k]
    gold_set = set(gold_docs)
    if not gold_set:
        # Null questions: no gold evidence; recall/precision undefined — report 0 / 0.
        return RankingMetrics(recall_at_k=0.0, precision_at_k=0.0, mrr=0.0, multi_source_coverage=None)

    retrieved_unique = list(dict.fromkeys(retrieved_docs))
    hit = [d for d in retrieved_unique if d in gold_set]
    recall = len(hit) / len(gold_set)
    precision = len(hit) / len(retrieved_unique) if retrieved_unique else 0.0

    mrr = 0.0
    for i, d in enumerate(retrieved_unique, start=1):
        if d in gold_set:
            mrr = 1.0 / i
            break

    multi = None
    if len(gold_set) >= 2:
        multi = 1.0 if gold_set.issubset(set(retrieved_unique)) else 0.0

    return RankingMetrics(
        recall_at_k=recall,
        precision_at_k=precision,
        mrr=mrr,
        multi_source_coverage=multi,
    )


def citation_precision(verified: int, total_cited: int) -> float:
    if total_cited == 0:
        return 0.0
    return verified / total_cited


def null_flags(pred_insufficient: bool, gold_is_null: bool) -> tuple[bool, bool]:
    """Return (true_positive, false_positive) style flags for aggregators."""
    return pred_insufficient and gold_is_null, pred_insufficient and not gold_is_null
