"""Bootstrap statistics (§8.7).

1,000 resamples over questions for 95% confidence intervals on every metric, and
a paired bootstrap on per-question correctness for differences between systems.
A difference is called meaningful only if its paired interval excludes zero.
"""

from __future__ import annotations

import numpy as np


def bootstrap_ci(
    values: list[float],
    *,
    n: int = 1000,
    alpha: float = 0.05,
    seed: int = 42,
) -> tuple[float, float]:
    """95% bootstrap CI for the mean of ``values`` (percentile method)."""
    arr = np.asarray(values, dtype=float)
    if arr.size == 0:
        return (0.0, 0.0)
    if arr.size == 1:
        return (float(arr[0]), float(arr[0]))
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, arr.size, size=(n, arr.size))
    means = arr[idx].mean(axis=1)
    lo, hi = np.percentile(means, [100 * alpha / 2, 100 * (1 - alpha / 2)])
    return (float(lo), float(hi))


def paired_bootstrap_diff(
    a: list[float],
    b: list[float],
    *,
    n: int = 1000,
    alpha: float = 0.05,
    seed: int = 42,
) -> tuple[float, float, float]:
    """Paired bootstrap for mean(a) - mean(b). Returns (diff, lo, hi).

    The interval excluding zero is the criterion for a meaningful difference.
    """
    arr_a = np.asarray(a, dtype=float)
    arr_b = np.asarray(b, dtype=float)
    if arr_a.size != arr_b.size:
        raise ValueError("paired bootstrap requires equal-length samples")
    if arr_a.size == 0:
        return (0.0, 0.0, 0.0)
    diff = arr_a - arr_b
    if diff.size == 1:
        d = float(diff[0])
        return (d, d, d)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, diff.size, size=(n, diff.size))
    means = diff[idx].mean(axis=1)
    lo, hi = np.percentile(means, [100 * alpha / 2, 100 * (1 - alpha / 2)])
    return (float(diff.mean()), float(lo), float(hi))
