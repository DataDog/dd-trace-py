"""perf-explore: the tracer's cost on realistic request workloads.

  perf-explore costs [<ref>]                 what the tracer costs in one build, broken down
                                             (default: the newest release tag)
  perf-explore compare [<baseline>] <candidate>
                                             is the candidate slower or bigger? (default baseline:
                                             where the candidate branched from main)
  perf-explore workloads                     list the workloads

A ref is a wheel label, a branch, tag or SHA, or a PR as #<number>. Missing wheels are built (the
first build of a commit takes several minutes; later runs reuse it).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess  # nosec B404 - runs git
import sys
from typing import Any
from typing import Optional

from . import build
from . import calibrate
from . import compare
from . import costs
from . import workloads


PR_REF = re.compile(r"^(?:#|pr/|pull/)(\d+)$")


def progress(message: str) -> None:
    """Progress goes to stderr, so stdout carries only the result."""
    print(f"perf-explore: {message}", file=sys.stderr, flush=True)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(  # nosec B603 B607
        ["git", *args], cwd=root, capture_output=True, text=True, check=True
    ).stdout.strip()


def _manifests(root: Path) -> dict[str, dict[str, Any]]:
    out = {}
    for path in sorted((root / build.WHEELS_DIR).glob("*/manifest.json")):
        try:
            out[path.parent.name] = json.loads(path.read_text())
        except ValueError:
            continue
    return out


def resolve_sha(root: Path, ref: str) -> str:
    pr = PR_REF.match(ref)
    if pr:
        _git(root, "fetch", "-q", "origin", f"pull/{pr.group(1)}/head")
        return _git(root, "rev-parse", "FETCH_HEAD^{commit}")
    try:
        return _git(root, "rev-parse", "--verify", f"{ref}^{{commit}}")
    except subprocess.CalledProcessError:
        raise SystemExit(f"perf-explore: unknown ref {ref!r}; use a branch, tag, SHA, #<PR> or a wheel label") from None


def wheel_for(root: Path, ref: str) -> str:
    """The wheel label to measure for ref, building it if no wheel of that commit exists."""
    manifests = _manifests(root)
    if ref in manifests:
        return ref
    sha = resolve_sha(root, ref)
    for label, m in manifests.items():
        if m.get("head") == sha and m.get("source") == "git-ref":
            return label
    label = ref if re.fullmatch(r"v\d[\w.]*", ref) else f"ref-{sha[:12]}"
    progress(f"building {ref} ({sha[:12]}) as {label}; the first build of a commit takes several minutes")
    build.build_ref(root, label, sha)
    return label


def merge_base(root: Path, ref: str) -> str:
    """Where ref branched from main: the baseline a PR review compares against."""
    _git(root, "fetch", "-q", "origin", "main")
    return _git(root, "merge-base", "origin/main", resolve_sha(root, ref))


def latest_release_tag(root: Path) -> str:
    tags = _git(root, "tag", "--list", "v[0-9]*", "--sort=-v:refname").splitlines()
    if not tags:
        raise SystemExit("perf-explore: no release tags found; pass a ref (or run git fetch --tags)")
    return tags[0]


def main(argv: Optional[list[str]] = None, root: Optional[Path] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="perf-explore", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p_costs = sub.add_parser("costs", help="what the tracer costs in one build, broken down")
    p_costs.add_argument("ref", nargs="?", help="the build (default: the newest release tag)")
    p_costs.add_argument("--workload", action="append", help="only this workload (repeatable; see workloads)")
    p_costs.add_argument("--rounds", type=int, default=10, help="rounds per condition (default 10)")
    p_costs.add_argument("--name", help="output name (default: the builds and a timestamp)")
    p_costs.add_argument("--agent", action="store_true", help="also measure bytes forwarded by a local Datadog Agent")
    p_costs.add_argument("--env-file", type=Path, default=calibrate.default_env_file(), help="Agent credentials")
    p_costs.add_argument("-v", "--verbose", action="store_true", help="print the full report, not the summary")
    p_cmp = sub.add_parser("compare", help="is a candidate build slower or bigger than a baseline?")
    p_cmp.add_argument("refs", nargs="+", metavar="ref", help="[baseline] candidate")
    p_cmp.add_argument("--workload", action="append", help="only this workload (repeatable; see workloads)")
    p_cmp.add_argument("--rounds", type=int, default=10, help="rounds per build (default 10)")
    p_cmp.add_argument("--name", help="output name (default: the builds and a timestamp)")
    p_cmp.add_argument("-v", "--verbose", action="store_true", help="print the full report, not the summary")
    sub.add_parser("workloads", help="list the workloads")
    sub.add_parser("schema", help="print the workload fields as JSON")

    args = parser.parse_args(argv)
    root = (root or Path(__file__).resolve().parents[2]).resolve()

    if args.command == "workloads":
        width = max(len(w.name) for w in workloads.WORKLOADS)
        for w in workloads.WORKLOADS:
            sys.stdout.write(f"{w.name:{width}s}  {w.description}\n")
        return 0
    if args.command == "schema":
        json.dump(workloads.describe("request"), sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0

    try:
        selected = [workloads.workload(name) for name in args.workload] if args.workload else None
    except KeyError as e:
        raise SystemExit(f"perf-explore: {e.args[0]}") from None

    if args.command == "compare":
        if len(args.refs) > 2:
            parser.error("compare takes a baseline and a candidate, or just a candidate")
        refs = args.refs if len(args.refs) == 2 else [merge_base(root, args.refs[0]), args.refs[0]]
        base_label, cand_label = (wheel_for(root, ref) for ref in refs)
        result = compare.run(
            root, base_label, cand_label, selected=selected, rounds=args.rounds, name=args.name, progress=progress
        )
        if args.verbose:
            sys.stdout.write(Path(result["report"]).read_text())
        sys.stdout.write(compare.summarize(root, result))
        return 0

    output = costs.run(
        root,
        wheel_for(root, args.ref or latest_release_tag(root)),
        selected=selected,
        rounds=args.rounds,
        name=args.name,
        agent_env_file=args.env_file if args.agent else None,
        progress=progress,
    )
    if args.verbose:
        sys.stdout.write(Path(output["report"]).read_text())
    sys.stdout.write(costs.summarize(root, output))
    return 0


if __name__ == "__main__":
    sys.exit(main())
