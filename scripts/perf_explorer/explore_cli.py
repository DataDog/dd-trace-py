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
from . import replay
from . import report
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


# Interactive campaigns: a long-lived session container plus campaign state that each command
# reattaches to, so an investigator (a person, or a coding assistant running one command at a time)
# can measure, think and measure again.


def _open(root: Path, name: str) -> tuple[Path, dict[str, Any], Session, Campaign]:
    directory = root / CAMPAIGNS_DIR / name
    config_path = directory / "campaign.json"
    if not config_path.exists():
        raise SystemExit(f"perf-explore: no campaign {name!r}; start one with perf-explore start")
    config = json.loads(config_path.read_text())
    if config.get("stopped"):
        raise SystemExit(f"perf-explore: campaign {name!r} is stopped; start a new one")
    session = Session.attach(root, config["session"]["session"])
    campaign = Campaign(
        session,
        config["target"],
        directory,
        Budget(config["budget"]),
        strategy=config["strategy"],
        settings=oracle.Settings(min_effect=config.get("min_effect", 0.05)),
        processes=config["processes"],
        confirm_repeats=config["confirm_repeats"],
    ).resume()
    return directory, config, session, campaign


def start_campaign(root: Path, args: argparse.Namespace) -> dict[str, Any]:
    name = args.campaign or datetime.datetime.now().strftime(f"%Y%m%d-%H%M%S-interactive-{args.target}")
    directory = root / CAMPAIGNS_DIR / name
    if (directory / "campaign.json").exists():
        raise SystemExit(f"perf-explore: campaign {name!r} already exists; choose another --campaign name")
    session = Session(root, args.baseline, args.candidate).start()
    directory.mkdir(parents=True, exist_ok=True)
    config = {
        "campaign": name,
        "target": args.target,
        "strategy": args.strategy_label,
        "budget": args.budget,
        "processes": args.processes,
        "confirm_repeats": args.confirm_repeats,
        "min_effect": args.min_effect,
        "interactive": True,
        "session": session.describe(),
    }
    (directory / "campaign.json").write_text(json.dumps(config, indent=2) + "\n")
    return {"campaign": name, "directory": str(directory), "budget": args.budget, "session": session.id}


def _parse_spec(raw: str) -> dict[str, Any]:
    try:
        spec = json.loads(raw)
    except ValueError as e:
        raise SystemExit(f"perf-explore: --spec must be a JSON object: {e}") from None
    if not isinstance(spec, dict):
        raise SystemExit("perf-explore: --spec must be a JSON object")
    return spec


def interactive(root: Path, args: argparse.Namespace) -> Any:
    if args.command == "start":
        return start_campaign(root, args)
    if args.command == "report":
        directory = root / CAMPAIGNS_DIR / args.campaign
        text = report.render(directory)
        (directory / "report.md").write_text(text)
        return text
    directory, config, session, campaign = _open(root, args.campaign)
    if args.command == "measure":
        return campaign.measure(_parse_spec(args.spec), purpose="explore", note=args.hypothesis)
    if args.command == "investigate":
        return campaign.investigate(_parse_spec(args.spec), hypothesis=args.hypothesis)
    if args.command == "status":
        return {
            "campaign": config["campaign"],
            "target": config["target"],
            "budget": {"used": campaign.budget.used, "remaining": campaign.budget.remaining},
            "findings": [f.to_dict() for f in campaign.findings],
            "experiments": [
                {
                    "index": e["index"],
                    "purpose": e["purpose"],
                    "spec_id": e["spec_id"],
                    "note": e.get("note"),
                    **{k: e["result"].get(k) for k in ("verdict", "effect", "ci_low", "ci_high")},
                }
                for e in campaign.history
            ],
        }
    # stop
    session.close()
    summary = {
        "strategy": config["strategy"],
        "measurements": campaign.budget.used,
        "findings": [f.to_dict() for f in campaign.findings],
        "summary": args.summary,
        "campaign": config["campaign"],
        "directory": str(directory),
    }
    (directory / "summary.json").write_text(json.dumps(summary, indent=2, default=str) + "\n")
    config["stopped"] = True
    (directory / "campaign.json").write_text(json.dumps(config, indent=2) + "\n")
    text = report.render(directory)
    (directory / "report.md").write_text(text)
    return {**summary, "report": str(directory / "report.md")}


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

    p_start = sub.add_parser("start", help="start an interactive campaign and leave its session running")
    p_start.add_argument("--target", required=True, choices=sorted(workloads.TARGETS))
    p_start.add_argument("--baseline", required=True, help="baseline wheel label")
    p_start.add_argument("--candidate", required=True, help="candidate wheel label")
    p_start.add_argument("--budget", type=int, default=30, help="maximum measurements, including confirmations")
    p_start.add_argument("--campaign", help="campaign name (default: timestamp and target)")
    p_start.add_argument("--processes", type=int, default=20)
    p_start.add_argument("--confirm-repeats", type=int, default=3)
    p_start.add_argument("--min-effect", type=float, default=0.05)
    p_start.add_argument("--strategy-label", default="interactive", help="recorded as the campaign's strategy")
    for name, help_text in (
        ("measure", "measure one workload spec in an interactive campaign"),
        ("investigate", "confirm and minimize a suspected regression in an interactive campaign"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--campaign", required=True)
        p.add_argument("--spec", required=True, help="workload spec as JSON, for example '{\"rules\": 8}'")
        p.add_argument("--hypothesis", required=True, help="what this experiment tests, and why")
    p_status = sub.add_parser("status", help="show an interactive campaign's budget, experiments and findings")
    p_status.add_argument("--campaign", required=True)
    p_stop = sub.add_parser("stop", help="end an interactive campaign, remove its container, write the report")
    p_stop.add_argument("--campaign", required=True)
    p_stop.add_argument("--summary", default="", help="the investigator's conclusion, included in the report")
    p_report = sub.add_parser("report", help="write and print a Markdown report for any campaign")
    p_report.add_argument("--campaign", required=True)
    p_replay = sub.add_parser(
        "replay", help="re-run a campaign from its recordings (no measurement, no model calls) and compare"
    )
    p_replay.add_argument("--campaign", required=True)
    p_replay.add_argument("--into", help="name for the replayed campaign (default: <campaign>-replay)")
    p_reproduce = sub.add_parser("reproduce", help="re-confirm a campaign's finding on fresh measurements")
    p_reproduce.add_argument("--campaign", required=True)
    p_reproduce.add_argument("--finding", type=int, default=0, help="0-based index into the campaign's findings")
    p_reproduce.add_argument("--repeats", type=int, default=3)

    args = parser.parse_args(argv)
    root = root or Path(__file__).resolve().parents[2]
    if args.command == "replay":
        output: Any = replay.replay(root, args.campaign, into=args.into)
        json.dump(output, sys.stdout, indent=2, default=str)
        sys.stdout.write("\n")
        return 0 if output["comparison"]["identical"] else 1
    if args.command == "reproduce":
        output = replay.reproduce(root, args.campaign, finding=args.finding, repeats=args.repeats)
        json.dump(output, sys.stdout, indent=2, default=str)
        sys.stdout.write("\n")
        return 0 if output["reproduced"] else 1
    if args.command in ("start", "measure", "investigate", "status", "stop", "report"):
        output = interactive(root, args)
        if isinstance(output, str):
            sys.stdout.write(output)
        else:
            json.dump(output, sys.stdout, indent=2, default=str)
            sys.stdout.write("\n")
        return 0
    if args.command == "schema":
        json.dump(workloads.describe(args.target), sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    summary = run_campaign(root, args)
    json.dump(summary, sys.stdout, indent=2, default=str)
    sys.stdout.write("\n")
    return 0
