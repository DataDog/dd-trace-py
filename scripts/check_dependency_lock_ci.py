#!/usr/bin/env scripts/uv-run-script
# -*- mode: python -*-
# /// script
# requires-python = ">=3.9"
# dependencies = ["ruamel.yaml>=0.17.21"]
# ///
"""Wait for the GitLab test suites affected by a generated lock update."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Optional


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.ddtest_jobs import ddtest_k  # noqa: E402
from tests.suitespec import LOCK_ROOT  # noqa: E402
from tests.suitespec import get_suites  # noqa: E402
from tests.suitespec import get_test_environments  # noqa: E402
from tests.suitespec import suite_job  # noqa: E402


FAILED_STATES = {"FAILURE", "ERROR"}
SHARD = re.compile(r"([1-9]\d*)/([1-9]\d*)")
STATUS_QUERY = """
query($owner: String!, $repo: String!, $sha: GitObjectID!) {
  repository(owner: $owner, name: $repo) {
    object(oid: $sha) {
      ... on Commit {
        status { contexts { context state } }
      }
    }
  }
}
"""


def gh_api(*args: str):
    return json.loads(subprocess.check_output(["gh", "api", *args], text=True, timeout=30))


def changed_locks(repo: str, pr: int, sha: str) -> set[Path]:
    path = f"repos/{repo}/pulls/{pr}"
    pages = gh_api("--paginate", "--slurp", f"{path}/files?per_page=100")
    pull = gh_api(path)
    if pull["head"]["sha"] != sha:
        raise ValueError("The PR head changed while reading its files. Use the check for the new head.")
    changed = [entry for page in pages for entry in page]
    if len(changed) != pull["changed_files"]:
        raise ValueError("Could not read the complete PR diff.")
    return {
        file
        for entry in changed
        if entry["status"] != "removed"
        and (file := Path(entry["filename"])).parent == LOCK_ROOT
        and file.suffix == ".txt"
    }


def affected_jobs(lockfiles: set[Path]) -> dict[str, Optional[int]]:
    """Map job names to their matrix size, or None for ordinary GitLab shards."""
    suites = get_suites()
    remaining = lockfiles.copy()
    jobs: dict[str, Optional[int]] = {}
    for suite, environments in get_test_environments(nightly=False).items():
        config = suites[suite]
        matching = lockfiles.intersection(env.lockfile for env in environments)
        remaining.difference_update(matching)
        if not matching or config.get("skip"):
            continue
        stage, name = suite_job(suite)
        prefix = f"dd-gitlab/{stage}/{name}"
        if config.get("ddtest"):
            jobs[f"{prefix}::ddtest-plan"] = None
            for python, count in Counter(env.python for env in environments).items():
                jobs[f"{prefix}::ddtest-run-{python}"] = count * ddtest_k(config)
        else:
            jobs[prefix] = None
    if remaining:
        raise ValueError("No test environments own these updated locks: " + ", ".join(sorted(map(str, remaining))))
    return jobs


def check_jobs(jobs: dict[str, Optional[int]], statuses: dict[str, str]) -> tuple[list[str], list[str]]:
    """Return failed checks and job groups still missing a complete passing result."""
    failed = []
    waiting = []
    for name, matrix_size in jobs.items():
        if matrix_size is not None:
            matches = {context: state for context, state in statuses.items() if context.startswith(f"{name}: [")}
            complete = len(matches) == matrix_size
        elif name in statuses:
            matches = {name: statuses[name]}
            complete = True
        else:
            matches = {}
            shards = set()
            totals = set()
            for context, state in statuses.items():
                if context.startswith(f"{name} ") and (shard := SHARD.fullmatch(context[len(name) + 1 :])):
                    index, total = map(int, shard.groups())
                    matches[context] = state
                    shards.add(index)
                    totals.add(total)
            complete = False
            if len(totals) == 1:
                total = next(iter(totals))
                complete = len(shards) == total and min(shards) == 1 and max(shards) == total
        failed.extend(context for context, state in matches.items() if state in FAILED_STATES)
        if not complete or any(state != "SUCCESS" for state in matches.values()):
            waiting.append(name)
    return failed, waiting


def commit_statuses(repo: str, sha: str) -> dict[str, str]:
    owner, name = repo.split("/")
    response = gh_api(
        "graphql", "-f", f"query={STATUS_QUERY}", "-f", f"owner={owner}", "-f", f"repo={name}", "-f", f"sha={sha}"
    )
    commit = response["data"]["repository"]["object"]
    if commit is None:
        raise ValueError(f"GitHub could not find the PR head {sha}.")
    return {entry["context"]: entry["state"] for entry in (commit["status"] or {}).get("contexts", [])}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pr", type=int)
    parser.add_argument("sha")
    args = parser.parse_args()
    repo = os.environ["GH_REPO"]

    try:
        lockfiles = changed_locks(repo, args.pr, args.sha)
        jobs = affected_jobs(lockfiles) if lockfiles else {}
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    if not lockfiles:
        print("No updated test locks.")
        return 0
    if not jobs:
        print("Updated locks do not belong to an active test suite.")
        return 0

    print(f"Waiting for {len(jobs)} affected GitLab job groups on {args.sha}.", flush=True)
    deadline = time.monotonic() + 90 * 60
    waiting = sorted(jobs)
    while True:
        try:
            statuses = commit_statuses(repo, args.sha)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            print("Could not read GitLab check results from GitHub. Retrying.", flush=True)
        else:
            failed, waiting = check_jobs(jobs, statuses)
            if failed:
                print("Affected test checks failed: " + ", ".join(sorted(failed)), file=sys.stderr)
                return 1
            if not waiting:
                print("All affected test checks passed.")
                return 0

        if time.monotonic() >= deadline:
            print("Timed out waiting for affected GitLab checks: " + ", ".join(sorted(waiting)), file=sys.stderr)
            return 1
        time.sleep(30)


if __name__ == "__main__":
    sys.exit(main())
