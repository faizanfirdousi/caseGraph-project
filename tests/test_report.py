"""Report rendering: primary comparisons (paired bootstrap) appear and are decided correctly."""

from __future__ import annotations

from casegraph.evaluation.report import render_report
from casegraph.evaluation.runner import build_comparisons


def _correct(**systems: list[int]) -> dict[str, dict[str, float]]:
    return {
        name: {f"q{i}": float(v) for i, v in enumerate(values)}
        for name, values in systems.items()
    }


def test_build_comparisons_flags_a_clear_win_as_meaningful() -> None:
    # D answers all 8 correctly, A none -> D-A excludes zero.
    correct = _correct(D=[1] * 8, A=[0] * 8)
    (comp,) = build_comparisons(correct, [f"q{i}" for i in range(8)], pairs=(("D", "A"),))
    assert comp["diff"] == 1.0
    assert comp["lo"] > 0.0
    assert comp["meaningful"] is True


def test_build_comparisons_identical_systems_are_not_meaningful() -> None:
    correct = _correct(E=[1, 0, 1, 0], F=[1, 0, 1, 0])
    (comp,) = build_comparisons(correct, ["q0", "q1", "q2", "q3"], pairs=(("F", "E"),))
    assert comp["diff"] == 0.0
    assert comp["lo"] == 0.0 and comp["hi"] == 0.0
    assert comp["meaningful"] is False


def test_build_comparisons_skips_absent_or_incomplete_systems() -> None:
    # Missing systems and questions are skipped rather than raising.
    correct = _correct(D=[1, 1], A=[0, 0])
    assert build_comparisons(correct, ["q0", "q1"]) != []  # D-A present
    assert build_comparisons(_correct(D=[1, 1]), ["q0", "q1"]) == []  # A absent
    assert build_comparisons(correct, ["q0", "q1", "q2"]) == []  # q2 unposted


def test_render_report_includes_primary_comparisons_section() -> None:
    comparisons = [
        {"a": "D", "b": "A", "diff": 0.25, "lo": 0.10, "hi": 0.40, "meaningful": True},
        {"a": "F", "b": "E", "diff": 0.0, "lo": -0.05, "hi": 0.05, "meaningful": False},
    ]
    data = {
        "meta": {
            "split": "dev",
            "run_id": "r1",
            "created_at": "2026-01-01T00:00:00+00:00",
            "systems": ["A", "D", "E", "F"],
            "n_questions": 2,
            "config_hash": "abc",
        },
        "overall": {},
        "by_type": {},
        "comparisons": comparisons,
    }
    rendered = render_report(data)
    assert "## Primary comparisons" in rendered
    assert "| D − A | +0.250 | [+0.100, +0.400] | yes |" in rendered
    assert "| F − E | +0.000 | [-0.050, +0.050] | no |" in rendered


def test_render_report_omits_section_when_no_comparisons() -> None:
    data = {
        "meta": {
            "split": "dev",
            "run_id": "r1",
            "created_at": "2026-01-01T00:00:00+00:00",
            "systems": ["A"],
            "n_questions": 1,
            "config_hash": "abc",
        },
        "overall": {},
        "by_type": {},
        "comparisons": [],
    }
    assert "## Primary comparisons" not in render_report(data)
