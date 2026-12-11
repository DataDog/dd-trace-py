"""Statistics helpers: Mann-Whitney, bootstrap interval, MAD."""

from perf_explorer import stats
import pytest


def test_mann_whitney_identical_samples_is_not_significant():
    assert stats.mann_whitney_p([1.0] * 10, [1.0] * 10) == 1.0


def test_mann_whitney_complete_separation_is_significant():
    a = [float(i) for i in range(20)]
    b = [float(i) + 100 for i in range(20)]
    assert stats.mann_whitney_p(a, b) < 1e-6


def test_mann_whitney_is_symmetric():
    a = [1.0, 2.0, 3.5, 4.0, 7.0]
    b = [2.5, 3.0, 5.0, 6.0, 8.0, 9.0]
    assert stats.mann_whitney_p(a, b) == pytest.approx(stats.mann_whitney_p(b, a))


def test_mann_whitney_matches_reference_value():
    # Ranks of a are 1, 2, 3, 5, 7, so U = 3. With mean 12.5 and variance 25/12 * 11, the
    # continuity-corrected z is 9 / 4.787 = 1.880, giving a two-sided p of about 0.0601.
    a = [1.0, 2.0, 3.0, 4.0, 5.0]
    b = [3.5, 4.5, 6.0, 7.0, 8.0]
    assert stats.mann_whitney_p(a, b) == pytest.approx(0.0601, abs=1e-3)


def test_mann_whitney_rejects_empty_sample():
    with pytest.raises(ValueError):
        stats.mann_whitney_p([], [1.0])


def test_bootstrap_interval_is_deterministic_and_contains_estimate():
    base = [1.0 + i * 0.001 for i in range(20)]
    cand = [1.05 + i * 0.001 for i in range(20)]
    first = stats.bootstrap_ratio_ci(base, cand, seed=3)
    assert first == stats.bootstrap_ratio_ci(base, cand, seed=3)
    low, high = first
    assert low <= stats.median_ratio(base, cand) <= high
    assert low > 1


def test_bootstrap_rejects_bad_confidence():
    with pytest.raises(ValueError):
        stats.bootstrap_ratio_ci([1.0], [1.0], confidence=1.0)


def test_mad():
    assert stats.mad([1.0, 2.0, 3.0, 4.0, 100.0]) == 1.0
