"""Seeded stratified MultiHop-RAG splits. No official split exists (Gate 0)."""

from __future__ import annotations

import json
import random
from collections import defaultdict
from pathlib import Path
from typing import Any

QUERY_TYPES = (
    "inference_query",
    "comparison_query",
    "temporal_query",
    "null_query",
)


def build_splits(
    questions: list[dict[str, Any]],
    *,
    seed: int = 42,
    dev_per_type: int = 25,
    test_per_type: int = 100,
) -> dict[str, Any]:
    by_type: dict[str, list[int]] = defaultdict(list)
    for i, q in enumerate(questions):
        by_type[q["question_type"]].append(i)

    rng = random.Random(seed)
    dev: list[int] = []
    test: list[int] = []
    unused: list[int] = []

    for qtype in QUERY_TYPES:
        ids = list(by_type.get(qtype, []))
        rng.shuffle(ids)
        need = dev_per_type + test_per_type
        if len(ids) < need:
            raise ValueError(
                f"{qtype}: need {need} questions, have {len(ids)}. "
                "Lower test_per_type or revisit D4."
            )
        dev.extend(ids[:dev_per_type])
        test.extend(ids[dev_per_type : dev_per_type + test_per_type])
        unused.extend(ids[dev_per_type + test_per_type :])

    # Stable sort for readability; membership is what matters.
    return {
        "seed": seed,
        "dev_per_type": dev_per_type,
        "test_per_type": test_per_type,
        "note": (
            "Self-defined stratified split of MultiHop-RAG. "
            "The upstream release has no official train/dev/test split (Gate 0)."
        ),
        "dev": sorted(dev),
        "test": sorted(test),
        "unused": sorted(unused),
        "counts": {
            "dev": _counts(questions, dev),
            "test": _counts(questions, test),
        },
    }


def _counts(questions: list[dict[str, Any]], ids: list[int]) -> dict[str, int]:
    c: dict[str, int] = defaultdict(int)
    for i in ids:
        c[questions[i]["question_type"]] += 1
    return dict(c)


def write_splits(path: str | Path, splits: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(splits, indent=2) + "\n")


def load_splits(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text())


def select_split(
    questions: list[dict[str, Any]],
    splits: dict[str, Any],
    split: str,
    *,
    limit: int | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """Return (query_id, question) pairs. query_id is the integer index as string."""
    if split == "fast":
        # First `limit` from dev, stratified preference: take from committed split order.
        ids = list(splits["dev"])
        if limit is not None:
            ids = ids[:limit]
    elif split in ("dev", "test"):
        ids = list(splits[split])
        if limit is not None:
            ids = ids[:limit]
    else:
        raise ValueError(f"unknown split {split!r}")
    return [(str(i), questions[i]) for i in ids]
