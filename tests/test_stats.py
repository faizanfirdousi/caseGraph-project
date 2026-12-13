from casegraph.evaluation.stats import bootstrap_ci, paired_bootstrap_diff


def test_bootstrap_ci_constant():
    lo, hi = bootstrap_ci([0.5] * 10)
    assert lo == hi == 0.5


def test_bootstrap_ci_empty():
    assert bootstrap_ci([]) == (0.0, 0.0)


def test_bootstrap_ci_bounds_mean():
    values = [0.0, 1.0] * 25
    lo, hi = bootstrap_ci(values, seed=7)
    assert lo <= 0.5 <= hi
    assert 0.0 <= lo and hi <= 1.0


def test_paired_bootstrap_identical_is_zero():
    samples = [1.0, 0.0, 1.0, 1.0, 0.0]
    diff, lo, hi = paired_bootstrap_diff(samples, samples, seed=1)
    assert diff == 0.0
    assert lo <= 0.0 <= hi


def test_paired_bootstrap_detects_positive_shift():
    a = [1.0] * 30
    b = [0.0] * 30
    diff, lo, _hi = paired_bootstrap_diff(a, b, seed=3)
    assert diff == 1.0
    assert lo > 0.0  # interval excludes zero -> meaningful difference


def test_paired_bootstrap_rejects_mismatched_lengths():
    import pytest

    with pytest.raises(ValueError):
        paired_bootstrap_diff([1.0, 2.0], [1.0])
