"""Command line interface for the comparison oracle."""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from dataclasses import asdict
import json
from pathlib import Path
import sys
from typing import Any
from typing import Optional

from . import oracle


def _parse_provenance(pairs: list[str]) -> dict[str, Any]:
    provenance: dict[str, Any] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise SystemExit(f"--meta expects key=value, got {pair!r}")
        provenance[key] = value
    return provenance


def iter_run_dir(run_dir: Path) -> Iterator[tuple[str, str, Path, Path]]:
    """Yield (scenario, config, baseline file, candidate file) for every pair in a run directory.

    A directory counts as a scenario only if it has both baseline and candidate subdirectories,
    so anything else left in the run directory is ignored instead of being read as a scenario.
    """
    for scenario_dir in sorted(p for p in run_dir.iterdir() if p.is_dir()):
        base_dir, cand_dir = scenario_dir / "baseline", scenario_dir / "candidate"
        if not (base_dir.is_dir() and cand_dir.is_dir()):
            continue
        for base_file in sorted(base_dir.glob("results.*.json")):
            config = base_file.name[len("results.") : -len(".json")]
            yield scenario_dir.name, config, base_file, cand_dir / base_file.name


def _settings(args: argparse.Namespace) -> oracle.Settings:
    return oracle.Settings(
        alpha=args.alpha,
        min_effect=args.min_effect,
        seed=args.seed,
        min_processes=args.min_processes,
        reference_median=args.reference_median,
    )


def _missing_candidate(cand_file: Path, settings: oracle.Settings, provenance: dict[str, Any]) -> oracle.Verdict:
    issue = oracle.Issue("missing_result", "candidate", f"{cand_file} does not exist", True)
    return oracle.Verdict(
        oracle.INVALID,
        "candidate: missing_result",
        None,
        None,
        None,
        None,
        None,
        None,
        issues=[issue],
        settings=asdict(settings),
        provenance=provenance,
    )


def _format(entry: dict[str, Any]) -> str:
    label = f"{entry['scenario']}/{entry['config']}" if "scenario" in entry else entry["baseline"]["path"]
    line = f"{label}: {entry['verdict'].upper()} - {entry['reason']}"
    if entry["effect"] is not None:
        line += f" [CI {entry['ci_low']:+.2%} to {entry['ci_high']:+.2%}]"
    for issue in entry["issues"]:
        marker = "error" if issue["fatal"] else "warning"
        line += f"\n    {marker}: {issue['side']} {issue['code']}: {issue['message']}"
    return line


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="perf-oracle", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--alpha", type=float, default=0.05, help="significance level (default 0.05)")
    common.add_argument(
        "--min-effect", type=float, default=0.0, help="smallest relative change to report, e.g. 0.01 for 1%%"
    )
    common.add_argument("--seed", type=int, default=0, help="bootstrap seed (default 0)")
    common.add_argument("--min-processes", type=int, default=10, help="minimum worker processes per side")
    common.add_argument("--reference-median", type=float, help="expected baseline median in seconds")
    common.add_argument("--baseline-ref", help="baseline revision, recorded in the output")
    common.add_argument("--candidate-ref", help="candidate revision, recorded in the output")
    common.add_argument("--meta", action="append", default=[], help="extra key=value recorded in the output")
    common.add_argument("--json", action="store_true", help="print JSON instead of text")

    p_compare = sub.add_parser("compare", parents=[common], help="compare two pyperf result files")
    p_compare.add_argument("baseline", type=Path)
    p_compare.add_argument("candidate", type=Path)

    p_run = sub.add_parser("run-dir", parents=[common], help="compare every scenario and config in a run directory")
    p_run.add_argument("run_dir", type=Path)

    args = parser.parse_args(argv)
    settings = _settings(args)
    provenance = _parse_provenance(args.meta)
    for key in ("baseline_ref", "candidate_ref"):
        if getattr(args, key):
            provenance[key] = getattr(args, key)

    entries: list[dict[str, Any]] = []
    if args.command == "compare":
        entries.append(oracle.compare_files(args.baseline, args.candidate, settings, provenance).to_dict())
    else:
        if not args.run_dir.is_dir():
            raise SystemExit(f"perf-oracle: {args.run_dir} is not a directory")
        for scenario, config, base_file, cand_file in iter_run_dir(args.run_dir):
            run_provenance = dict(provenance, run_dir=str(args.run_dir), scenario=scenario, config=config)
            if cand_file.exists():
                verdict = oracle.compare_files(base_file, cand_file, settings, run_provenance)
            else:
                verdict = _missing_candidate(cand_file, settings, run_provenance)
            entries.append(dict(verdict.to_dict(), scenario=scenario, config=config))
        if not entries:
            raise SystemExit(f"perf-oracle: no baseline/candidate result pairs found in {args.run_dir}")

    if args.json:
        json.dump(entries if args.command == "run-dir" else entries[0], sys.stdout, indent=2, default=str)
        sys.stdout.write("\n")
    else:
        for entry in entries:
            print(_format(entry))
    return 0
