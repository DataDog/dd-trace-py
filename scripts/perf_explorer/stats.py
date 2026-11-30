"""Small, dependency-free statistics used by the oracle.

Everything here is deterministic for a given input and seed so that a verdict can be reproduced
exactly from the same result files.
"""

from __future__ import annotations

from collections.abc import Sequence
import math
import random
import statistics


def mann_whitney_p(a: Sequence[float], b: Sequence[float]) -> float:
    """Two-sided Mann-Whitney U p-value using the normal approximation.

    Includes the tie correction and a continuity correction. The approximation is adequate for
    the 20 or so worker processes pyperf produces per side; it is not meant for very small samples.
    """
    n1, n2 = len(a), len(b)
    if n1 == 0 or n2 == 0:
        raise ValueError("both samples must be non-empty")

    combined = sorted([(v, 0) for v in a] + [(v, 1) for v in b])
    n = n1 + n2
    rank_sum_a = 0.0
    tie_term = 0.0
    i = 0
    while i < n:
        j = i
        while j + 1 < n and combined[j + 1][0] == combined[i][0]:
            j += 1
        rank = (i + j) / 2 + 1
        rank_sum_a += rank * sum(1 for k in range(i, j + 1) if combined[k][1] == 0)
        ties = j - i + 1
        tie_term += ties**3 - ties
        i = j + 1

    u = rank_sum_a - n1 * (n1 + 1) / 2
    mean_u = n1 * n2 / 2
    var_u = n1 * n2 / 12 * ((n + 1) - tie_term / (n * (n - 1)))
    if var_u <= 0:
        # Every value is identical: there is no evidence of a difference.
        return 1.0
    z = max(abs(u - mean_u) - 0.5, 0.0) / math.sqrt(var_u)
    return math.erfc(z / math.sqrt(2))


def median_ratio(base: Sequence[float], cand: Sequence[float]) -> float:
    return statistics.median(cand) / statistics.median(base)


def bootstrap_ratio_ci(
    base: Sequence[float],
    cand: Sequence[float],
    confidence: float = 0.95,
    resamples: int = 2000,
    seed: int = 0,
) -> tuple[float, float]:
    """Percentile bootstrap confidence interval for median(cand) / median(base).

    Resamples each side independently, with replacement, at the process level.
    """
    if not 0 < confidence < 1:
        raise ValueError("confidence must be between 0 and 1")
    rng = random.Random(seed)  # nosec B311 - seeded bootstrap, not security
    base, cand = list(base), list(cand)
    ratios: list[float] = []
    for _ in range(resamples):
        b = [base[rng.randrange(len(base))] for _ in base]
        c = [cand[rng.randrange(len(cand))] for _ in cand]
        ratios.append(statistics.median(c) / statistics.median(b))
    ratios.sort()
    tail = (1 - confidence) / 2
    lo = ratios[int(math.floor(tail * (resamples - 1)))]
    hi = ratios[int(math.ceil((1 - tail) * (resamples - 1)))]
    return lo, hi


def mad(values: Sequence[float]) -> float:
    """Median absolute deviation, unscaled."""
    m = statistics.median(values)
    return statistics.median(abs(v - m) for v in values)
