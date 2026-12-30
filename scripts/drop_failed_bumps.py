#!/usr/bin/env scripts/uv-run-script
# -*- mode: python -*-
# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "pyyaml>=6,<7",
#     "ruamel.yaml>=0.17.21",
# ]
# ///
"""Revert the bumped test locks of packages whose CI suites failed.

usage: <"STATE<TAB>check name" lines> | scripts/drop_failed_bumps.py [--base origin/main]

A check name like "dd-gitlab/contrib/fastapi 1/2" is the suite "contrib::fastapi". Every integration with a bumped
environment (lock changed relative to --base) in a failed suite is a failed bump; the locks of every environment of
that integration, in any suite, are restored to --base. Prints the dropped integration names.
Exits with status 75 while a suite check or a suite-generating job is pending. Other checks (manual or
allow_failure jobs, the merge gate) are ignored, so they cannot hold the drop back forever.
Run scripts/integration_registry/update_and_format_registry.py afterwards to regenerate the registry files.
"""

import argparse
from pathlib import Path
import re
import subprocess
import sys


FAILED = {"FAILURE", "ERROR", "TIMED_OUT"}
PENDING = {"PENDING", "EXPECTED", "QUEUED", "IN_PROGRESS"}
EXIT_PENDING = 75
# Jobs that generate the suite jobs: until they finish, absent suite checks do not mean "passed".
GENERATORS = {"dd-gitlab/tests-gen", "dd-gitlab/run-tests-trigger"}
PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from tests.suitespec import LOCK_ROOT  # noqa: E402
from tests.suitespec import get_test_environments  # noqa: E402
from tests.suitespec import suite_job  # noqa: E402


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=PROJECT_ROOT, check=True, text=True, capture_output=True).stdout


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="origin/main")
    base = parser.parse_args().base

    suites = get_test_environments(nightly=False)
    suite_by_job = {"/".join(suite_job(suite)): suite for suite in suites}
    failed_suites = set()
    for line in sys.stdin:
        state, _, name = line.rstrip("\n").partition("\t")
        suite = suite_by_job.get(re.sub(r"^dd-gitlab/| \d+/\d+$", "", name))
        if state in PENDING and (suite or name in GENERATORS):
            sys.exit(EXIT_PENDING)
        if state in FAILED and suite:
            failed_suites.add(suite)
        elif state in FAILED and name.startswith("dd-gitlab/") and name != "dd-gitlab/default-pipeline":
            print(f"::warning::failed check {name!r} matches no suite; its package is not dropped", file=sys.stderr)

    changed = set(git("diff", "--name-only", base, "--", str(LOCK_ROOT)).split())
    environments = [environment for matrix in suites.values() for environment in matrix]
    bumped = {environment.integration_name for environment in environments if str(environment.lockfile) in changed}
    dropped = {
        environment.integration_name
        for suite in failed_suites
        for environment in suites[suite]
        if environment.integration_name in bumped
    }

    for lockfile in sorted({str(e.lockfile) for e in environments if e.integration_name in dropped}):
        if git("ls-tree", base, "--", lockfile).strip():
            git("checkout", base, "--", lockfile)
        elif (PROJECT_ROOT / lockfile).exists():
            git("rm", "-f", "-q", lockfile)

    print("\n".join(sorted(dropped)))


if __name__ == "__main__":
    main()
