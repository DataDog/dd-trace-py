"""Command line interface for exploration campaigns."""

from __future__ import annotations

import argparse
import datetime
import json
from pathlib import Path
import signal
import sys
from typing import Any
from typing import Optional

from . import agent
from . import oracle
from . import strategies
from . import workloads
from .campaign import Budget
from .campaign import Campaign
from .session import Session


CAMPAIGNS_DIR = Path(".perf-explorer") / "campaigns"


def run_campaign(root: Path, args: argparse.Namespace) -> dict[str, Any]:
    name = args.campaign or datetime.datetime.now().strftime(f"%Y%m%d-%H%M%S-{args.strategy}-{args.target}")
    directory = root / CAMPAIGNS_DIR / name
    if (directory / "ledger.jsonl").exists():
        raise SystemExit(f"campaign {name!r} already exists; choose another --campaign name")
    with Session(root, args.baseline, args.candidate) as session:
        campaign = Campaign(
            session,
            args.target,
            directory,
            Budget(args.budget),
            strategy=args.strategy,
            settings=oracle.Settings(alpha=args.alpha, min_effect=args.min_effect),
            processes=args.processes,
            confirm_repeats=args.confirm_repeats,
        )
        config = {
            "campaign": name,
            "target": args.target,
            "strategy": args.strategy,
            "budget": args.budget,
            "seed": args.seed,
            "processes": args.processes,
            "confirm_repeats": args.confirm_repeats,
            "session": session.describe(),
        }
        (directory / "campaign.json").write_text(json.dumps(config, indent=2) + "\n")
        summary: dict[str, Any]
        if args.strategy == "agent":
            summary = agent.run_agent(
                campaign, root, args, candidate_diff=session.manifests["candidate"].get("diff") or ""
            )
        else:
            strategy_cls = {"random": strategies.RandomStrategy, "heuristic": strategies.HeuristicStrategy}
            strategy = strategy_cls[args.strategy](args.target, args.seed)
            summary = strategies.run_search(campaign, strategy, stop_after_findings=args.stop_after)
    summary.update(campaign=name, directory=str(directory), elapsed_s=round(campaign_elapsed(campaign), 1))
    (directory / "summary.json").write_text(json.dumps(summary, indent=2, default=str) + "\n")
    return summary


def campaign_elapsed(campaign: Campaign) -> float:
    import time

    return time.monotonic() - campaign.started


def _exit_on_signal(signum: int, frame: Any) -> None:
    # Turn termination into an exception so the session's context manager removes its container.
    raise SystemExit(128 + signum)


def main(argv: Optional[list[str]] = None, root: Optional[Path] = None) -> int:
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _exit_on_signal)
    parser = argparse.ArgumentParser(prog="perf-explore", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_schema = sub.add_parser("schema", help="print the workload schema for a target")
    p_schema.add_argument("--target", required=True, choices=sorted(workloads.TARGETS))

    p_run = sub.add_parser("run", help="run one campaign")
    p_run.add_argument("--target", required=True, choices=sorted(workloads.TARGETS))
    p_run.add_argument("--baseline", required=True, help="baseline wheel label")
    p_run.add_argument("--candidate", required=True, help="candidate wheel label")
    p_run.add_argument("--strategy", required=True, choices=("random", "heuristic", "agent"))
    p_run.add_argument("--budget", type=int, default=30, help="maximum measurements, including confirmations")
    p_run.add_argument("--seed", type=int, default=0, help="strategy seed")
    p_run.add_argument("--campaign", help="campaign name (default: timestamp, strategy and target)")
    p_run.add_argument("--processes", type=int, default=20, help="worker process pairs per measurement")
    p_run.add_argument("--confirm-repeats", type=int, default=3)
    p_run.add_argument("--alpha", type=float, default=0.05)
    p_run.add_argument(
        "--min-effect",
        type=float,
        default=0.05,
        help="smallest slowdown counted as a regression (default 0.05: rebuilding a module with no "
        "behavior change shifted unrelated workloads by up to about 4%%)",
    )
    p_run.add_argument("--stop-after", type=int, default=1, help="stop after this many confirmed findings")
    p_run.add_argument("--model", default="claude-opus-5-5", help="model for the agent strategy")
    p_run.add_argument("--effort", default="high", help="effort for the agent strategy")
    p_run.add_argument("--show-diff", action="store_true", help="give the agent the candidate's source diff")
    p_run.add_argument("--no-fallbacks", action="store_true", help="do not send the server-side fallback option")
    p_run.add_argument("--max-turns", type=int, help="maximum agent turns (default: 3 per measurement + 10)")
    p_run.add_argument(
        "--api-header",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help=f"extra header on every model request, repeatable; also read from {agent.HEADERS_ENV}",
    )

    args = parser.parse_args(argv)
    root = root or Path(__file__).resolve().parents[2]
    if args.command == "schema":
        json.dump(workloads.describe(args.target), sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    summary = run_campaign(root, args)
    json.dump(summary, sys.stdout, indent=2, default=str)
    sys.stdout.write("\n")
    return 0
