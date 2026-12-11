"""Baseline/candidate comparison oracle.

The oracle answers one question for a pair of pyperf result files: is the candidate slower,
faster, or indistinguishable from the baseline, and can the measurement be trusted at all?

Design choices, each backed by the unchanged-code (A/A) runs done before this module existed:

- The unit of evidence is the worker process. pyperf's own t-test treats every value as
  independent and flagged 7 of 20 A/A comparisons; testing per-process means flagged none.
- The effect is a ratio of medians, so one slow worker cannot move it. A single slow process
  moved a mean by 8% in an A/A run while the median did not move.
- A verdict of "invalid" is returned instead of a comparison whenever the run shows signs of
  contamination: a suspended VM or a stall between workers, missing workers, mismatched
  environments, too many outlier workers, or a baseline far from a known reference. A
  contaminated run once produced complete-looking files with values 2.5 to 40 times too slow.
"""

from __future__ import annotations

from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import field
import os
import statistics
from typing import Any
from typing import Optional
from typing import Union

from . import results as results_mod
from . import stats


REGRESSION = "regression"
IMPROVEMENT = "improvement"
NO_CHANGE = "no_change"
INVALID = "invalid"

ORACLE_VERSION = 1


@dataclass
class Settings:
    """Thresholds for the oracle. Defaults are calibrated on a local 4-CPU arm64 VM."""

    alpha: float = 0.05
    # Smallest relative change reported as a regression or improvement, for example 0.01 for 1%.
    min_effect: float = 0.0
    confidence: float = 0.95
    bootstrap_resamples: int = 2000
    seed: int = 0
    min_processes: int = 10
    # Wall-clock time between workers that the VM's uptime did not see means it was suspended.
    suspend_tolerance_s: float = 5.0
    # A gap between workers this many times the typical gap, and at least stall_min_s, is a stall.
    stall_factor: float = 10.0
    stall_min_s: float = 30.0
    # Workers whose mean is further than this many MADs from the median worker are outliers.
    outlier_mads: float = 10.0
    max_outlier_fraction: float = 0.2
    # Warn when the in-VM load average exceeds this multiple of the CPU count. Clean local runs reach
    # about 1.25x, because the load average still carries the build that ran just before.
    high_load_factor: float = 2.0
    # Optional expected baseline median, and how far from it the baseline may be.
    reference_median: Optional[float] = None
    reference_tolerance: float = 0.25


@dataclass
class Issue:
    code: str
    side: str
    message: str
    fatal: bool


@dataclass
class SideSummary:
    path: str
    sha256: str
    name: str
    processes: int
    values: int
    median: float
    median_of_process_means: float
    mean: float
    min: float
    max: float
    max_load_avg_1min: Optional[float]


@dataclass
class Verdict:
    verdict: str
    reason: str
    effect: Optional[float]
    ci_low: Optional[float]
    ci_high: Optional[float]
    p_value: Optional[float]
    baseline: Optional[SideSummary]
    candidate: Optional[SideSummary]
    issues: list[Issue] = field(default_factory=list)
    settings: dict[str, Any] = field(default_factory=dict)
    provenance: dict[str, Any] = field(default_factory=dict)
    oracle_version: int = ORACLE_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _summarize(result: results_mod.Result) -> SideSummary:
    values = result.values
    loads = [p.load_avg_1min for p in result.processes if p.load_avg_1min is not None]
    return SideSummary(
        path=result.path,
        sha256=result.sha256,
        name=result.name,
        processes=len(result.processes),
        values=len(values),
        median=statistics.median(values),
        median_of_process_means=statistics.median(result.process_means),
        mean=statistics.mean(values),
        min=min(values),
        max=max(values),
        max_load_avg_1min=max(loads) if loads else None,
    )


def _timing_issues(result: results_mod.Result, side: str, settings: Settings) -> list[Issue]:
    issues: list[Issue] = []
    timed = [(p, p.date) for p in result.processes if p.date is not None]
    gaps = []
    for (prev, prev_date), (cur, cur_date) in zip(timed, timed[1:]):
        wall = (cur_date - prev_date).total_seconds()
        gaps.append(wall)
        if prev.uptime is not None and cur.uptime is not None:
            unseen = wall - (cur.uptime - prev.uptime)
            if unseen > settings.suspend_tolerance_s:
                issues.append(
                    Issue(
                        "suspended",
                        side,
                        f"{unseen:.0f}s of wall-clock time passed between workers {prev.index} and {cur.index} "
                        "that the VM's uptime did not see; the machine was likely suspended",
                        fatal=True,
                    )
                )
    if gaps:
        typical = statistics.median(gaps)
        limit = max(settings.stall_factor * typical, settings.stall_min_s)
        for ((prev, _), (cur, _)), gap in zip(zip(timed, timed[1:]), gaps):
            if gap > limit:
                issues.append(
                    Issue(
                        "stall",
                        side,
                        f"{gap:.0f}s between workers {prev.index} and {cur.index} (typical gap {typical:.1f}s)",
                        fatal=True,
                    )
                )
    return issues


def _shape_issues(result: results_mod.Result, side: str, settings: Settings) -> list[Issue]:
    issues: list[Issue] = []
    n = len(result.processes)
    if n < settings.min_processes:
        issues.append(
            Issue("too_few_processes", side, f"{n} worker processes, need at least {settings.min_processes}", True)
        )
        return issues

    counts = {len(p.values) for p in result.processes}
    if len(counts) > 1:
        issues.append(Issue("uneven_values", side, f"workers recorded differing value counts {sorted(counts)}", False))

    means = result.process_means
    center = statistics.median(means)
    spread = stats.mad(means)
    if spread > 0:
        outliers = [p.index for p in result.processes if abs(p.mean - center) > settings.outlier_mads * spread]
        if outliers:
            fraction = len(outliers) / n
            fatal = fraction > settings.max_outlier_fraction
            issues.append(
                Issue(
                    "outlier_processes",
                    side,
                    f"{len(outliers)}/{n} workers are more than {settings.outlier_mads:g} MADs from the median: "
                    f"{outliers}",
                    fatal,
                )
            )

    cpu_count = result.environment.get("cpu_count")
    loads = [p.load_avg_1min for p in result.processes if p.load_avg_1min is not None]
    if cpu_count and loads and max(loads) > settings.high_load_factor * cpu_count:
        issues.append(
            Issue("high_load", side, f"1-minute load average reached {max(loads):.2f} on {cpu_count} CPUs", False)
        )
    return issues


def _pair_issues(base: results_mod.Result, cand: results_mod.Result) -> list[Issue]:
    issues: list[Issue] = []
    if base.name != cand.name:
        issues.append(Issue("name_mismatch", "both", f"benchmark names differ: {base.name!r} vs {cand.name!r}", True))
    if base.unit != cand.unit:
        issues.append(Issue("unit_mismatch", "both", f"units differ: {base.unit!r} vs {cand.unit!r}", True))
    for key in results_mod.ENVIRONMENT_KEYS:
        b, c = base.environment.get(key), cand.environment.get(key)
        if b != c:
            issues.append(Issue("environment_mismatch", "both", f"{key} differs: {b!r} vs {c!r}", True))
    if len(base.processes) != len(cand.processes):
        issues.append(
            Issue(
                "process_count_mismatch",
                "both",
                f"{len(base.processes)} baseline workers vs {len(cand.processes)} candidate workers",
                False,
            )
        )
    return issues


def _reference_issues(base: results_mod.Result, settings: Settings) -> list[Issue]:
    # Only the baseline is checked: a candidate far from the reference may be the regression itself.
    if settings.reference_median is None or not base.processes:
        return []
    median = statistics.median(base.process_means)
    deviation = median / settings.reference_median - 1
    if abs(deviation) > settings.reference_tolerance:
        return [
            Issue(
                "baseline_out_of_range",
                "baseline",
                f"baseline median {median:.6g} is {deviation:+.1%} from the reference {settings.reference_median:.6g}",
                True,
            )
        ]
    return []


def compare_results(
    base: results_mod.Result,
    cand: results_mod.Result,
    settings: Optional[Settings] = None,
    provenance: Optional[dict[str, Any]] = None,
) -> Verdict:
    settings = settings or Settings()
    issues: list[Issue] = []
    for side, result in (("baseline", base), ("candidate", cand)):
        issues += _shape_issues(result, side, settings)
        issues += _timing_issues(result, side, settings)
    issues += _pair_issues(base, cand)
    issues += _reference_issues(base, settings)

    settings_dict = asdict(settings)
    provenance_dict = dict(provenance or {})
    have_data = base.processes and cand.processes
    baseline_summary = _summarize(base) if base.processes else None
    candidate_summary = _summarize(cand) if cand.processes else None

    fatal = [i for i in issues if i.fatal]
    if fatal or not have_data:
        reason = "; ".join(f"{i.side}: {i.code}" for i in fatal) or "no measurements"
        return Verdict(
            INVALID,
            reason,
            None,
            None,
            None,
            None,
            baseline_summary,
            candidate_summary,
            issues=issues,
            settings=settings_dict,
            provenance=provenance_dict,
        )

    b, c = base.process_means, cand.process_means
    ratio = stats.median_ratio(b, c)
    effect = ratio - 1
    ci_low, ci_high = stats.bootstrap_ratio_ci(
        b, c, confidence=settings.confidence, resamples=settings.bootstrap_resamples, seed=settings.seed
    )
    p_value = stats.mann_whitney_p(b, c)

    significant = p_value < settings.alpha
    if significant and ci_low > 1 and effect >= settings.min_effect:
        verdict, reason = REGRESSION, f"candidate {effect:+.2%} slower (p={p_value:.3g})"
    elif significant and ci_high < 1 and -effect >= settings.min_effect:
        verdict, reason = IMPROVEMENT, f"candidate {effect:+.2%} faster (p={p_value:.3g})"
    elif significant and (ci_low > 1 or ci_high < 1):
        verdict, reason = NO_CHANGE, f"{effect:+.2%} is below the minimum effect of {settings.min_effect:.2%}"
    elif significant:
        verdict, reason = NO_CHANGE, f"{effect:+.2%}: p={p_value:.3g} but the confidence interval includes no change"
    else:
        verdict, reason = NO_CHANGE, f"{effect:+.2%} is not significant (p={p_value:.3g})"

    return Verdict(
        verdict,
        reason,
        effect,
        ci_low - 1,
        ci_high - 1,
        p_value,
        baseline_summary,
        candidate_summary,
        issues=issues,
        settings=settings_dict,
        provenance=provenance_dict,
    )


def compare_files(
    baseline_path: Union[str, os.PathLike[str]],
    candidate_path: Union[str, os.PathLike[str]],
    settings: Optional[Settings] = None,
    provenance: Optional[dict[str, Any]] = None,
) -> Verdict:
    return compare_results(
        results_mod.load(baseline_path), results_mod.load(candidate_path), settings=settings, provenance=provenance
    )
