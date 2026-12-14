"""Unit tests for the failure funnel core (§8.6). No graph or corpus needed."""

from __future__ import annotations

import json
from pathlib import Path

from casegraph.evaluation.funnel import (
    CLASSES,
    FunnelRow,
    classify_answer,
    load_run_rows,
    render_funnel,
    summarize,
)

CORPUS = {"d1", "d2", "d3"}


def test_classify_correct_and_null() -> None:
    assert classify_answer(
        is_null=False, correct=True, gold_docs=["d1"], candidate_docs=["d1"],
        packed_docs=["d1"], corpus_docs=CORPUS,
    ) == "correct"
    assert classify_answer(
        is_null=True, correct=True, gold_docs=[], candidate_docs=[],
        packed_docs=[], corpus_docs=CORPUS,
    ) == "null_correct"
    assert classify_answer(
        is_null=True, correct=False, gold_docs=[], candidate_docs=[],
        packed_docs=[], corpus_docs=CORPUS,
    ) == "null_wrong"


def test_classify_no_gold_and_extraction_miss() -> None:
    # Non-null question with no resolvable gold documents.
    assert classify_answer(
        is_null=False, correct=False, gold_docs=[], candidate_docs=["d1"],
        packed_docs=["d1"], corpus_docs=CORPUS,
    ) == "no_gold"
    # Gold document is not in the ingested corpus at all.
    assert classify_answer(
        is_null=False, correct=False, gold_docs=["d9"], candidate_docs=["d1"],
        packed_docs=["d1"], corpus_docs=CORPUS,
    ) == "extraction_miss"


def test_classify_not_reached_dropped_and_in_context() -> None:
    # Gold is in the corpus but the retriever never returned it.
    assert classify_answer(
        is_null=False, correct=False, gold_docs=["d2"], candidate_docs=["d1"],
        packed_docs=["d1"], corpus_docs=CORPUS,
    ) == "not_reached"
    # Gold was retrieved but the packer left it out of the context.
    assert classify_answer(
        is_null=False, correct=False, gold_docs=["d2"], candidate_docs=["d1", "d2"],
        packed_docs=["d1"], corpus_docs=CORPUS,
    ) == "dropped_by_packer"
    # Gold reached the context but the answer is still wrong.
    assert classify_answer(
        is_null=False, correct=False, gold_docs=["d2"], candidate_docs=["d2"],
        packed_docs=["d2"], corpus_docs=CORPUS,
    ) == "in_context_wrong"


def test_summarize_counts_and_reachability() -> None:
    rows = [
        FunnelRow("D", "comparison_query", False, True, ["d1"], ["d1"], ["d1"]),
        FunnelRow("D", "comparison_query", False, False, ["d2"], ["d1"], ["d1"]),  # not_reached
        FunnelRow("D", "temporal_query", False, False, ["d2"], ["d1", "d2"], ["d1"]),  # dropped
        FunnelRow("D", "null_query", True, True, [], [], []),  # null_correct
        FunnelRow("A", "comparison_query", False, False, ["d1", "d2"], ["d1"], ["d1"]),  # in_context
    ]
    summary = summarize(rows, CORPUS)
    d = summary.overall["D"]
    assert d["n"] == 4
    assert d["correct"] == 1
    assert d["not_reached"] == 1
    assert d["dropped_by_packer"] == 1
    assert d["null_correct"] == 1
    # Buckets are mutually exclusive and cover every row.
    assert sum(d[c] for c in CLASSES) == d["n"]
    # Reachability: D has 3 non-null questions with gold. Rows 1 (correct) and 3
    # (dropped_by_packer) both retrieved every gold doc; row 2 did not.
    assert summary.reachability["D"]["n"] == 3
    assert summary.reachability["D"]["ceiling_full"] == 2 / 3
    assert summary.reachability["D"]["ceiling_any"] == 2 / 3
    # A: gold {d1,d2} with candidates {d1} -> any hit yes, full no.
    assert summary.reachability["A"]["ceiling_full"] == 0.0
    assert summary.reachability["A"]["ceiling_any"] == 1.0
    # by_type mirrors overall.
    assert summary.by_type["comparison_query"]["D"]["n"] == 2


def test_render_contains_systems_and_reachability() -> None:
    rows = [FunnelRow("D", "comparison_query", False, True, ["d1"], ["d1"], ["d1"])]
    text = render_funnel(summarize(rows, CORPUS))
    assert "| System | n |" in text
    assert "| D |" in text
    assert "Reachability ceiling" in text


def test_load_run_rows_filters_systems(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "results.jsonl").write_text(
        "\n".join(
            json.dumps(r)
            for r in [
                {"query_id": "0", "system": "D", "correct": 1, "retrieved_documents": ["d1"]},
                {"query_id": "0", "system": "ORACLE", "correct": 1, "retrieved_documents": ["d1"]},
                {"query_id": "1", "system": "D", "correct": 0, "retrieved_documents": []},
            ]
        )
        + "\n"
    )
    rows = load_run_rows(run_dir, ["D"])
    assert set(rows) == {("0", "D"), ("1", "D")}
    assert rows[("0", "D")]["correct"] == 1
