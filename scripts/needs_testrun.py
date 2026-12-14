#!/usr/bin/env scripts/uv-run-script
# -*- mode: python -*-
# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "lxml==5.3.0",
#   "ruamel.yaml==0.18.6",
#   "vcrpy==6.0.2",
# ]
# ///

from argparse import ArgumentParser
from base64 import b64decode
import fnmatch
from functools import cache
from http.client import HTTPException
from itertools import count
import json
import logging
import os
from pathlib import Path
import re
from subprocess import DEVNULL
from subprocess import CalledProcessError
from subprocess import check_output
import sys
import typing as t
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request
from urllib.request import urlopen

from lxml import html


sys.path.insert(0, str(Path(__file__).parents[1]))

from tests.suitespec import get_patterns  # noqa


logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")

LOGGER = logging.getLogger(__name__)


@cache
def get_base_branch(pr_number: int) -> str:
    """Get the base branch of a PR

    >>> import vcr
    >>> with vcr.use_cassette(
    ...   "scripts/vcr/needs_testrun.yaml",
    ...   filter_headers=["authorization", "user-agent"],
    ...   record_mode="none"):
    ...     get_base_branch(6412)
    ...     get_base_branch(11534)
    ...     get_base_branch(11690)
    '1.x'
    '2.15'
    'main'
    """

    pr_page_content = urlopen(f"https://github.com/DataDog/dd-trace-py/pull/{pr_number}").read().decode("utf-8")

    tree = html.fromstring(pr_page_content)
    base_ref = tree.find_class("base-ref")
    if base_ref:
        ref = base_ref[0].text_content().strip()
        # We might have `DataDog:1.x` or `DataDog:main` so we need to strip the prefix
        _, _, ref = ref.rpartition(":")
        return ref.strip()
    return "main"


@cache
def get_merge_base(pr_number: int) -> str:
    """Get the merge base of a PR."""
    return (
        check_output(
            [
                "git",
                "merge-base",
                "HEAD",
                get_base_branch(pr_number),
            ]
        )
        .decode("utf-8")
        .strip()
    )


@cache
def get_latest_commit_message() -> str:
    """Get the commit message of the last commit."""
    try:
        return check_output(["git", "log", "-1", "--pretty=%B"]).decode("utf-8").strip()
    except Exception:
        pass
    return ""


GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", os.environ.get("GH_TOKEN"))
if not GITHUB_TOKEN:
    try:
        GITHUB_TOKEN = check_output(["gh", "auth", "token"], text=True).strip()
        LOGGER.info("GitHub token retrieved from gh auth token")
    except Exception:
        LOGGER.warning("No GitHub token available. Changes may not be detected accurately.", exc_info=True)
else:
    LOGGER.info("GitHub token retrieved from environment")


def github_api(path: str, query: t.Optional[dict] = None, *, timeout: t.Optional[float] = None) -> t.Any:
    url = f"https://api.github.com/repos/datadog/dd-trace-py{path}"
    headers = {"Accept": "application/vnd.github+json"}
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    if query is not None:
        url += "?" + urlencode(query)
    request = Request(url, headers=headers)
    response = urlopen(request) if timeout is None else urlopen(request, timeout=timeout)
    return json.load(response)


def _git_changed_paths(base: str, head: str) -> set[str]:
    # Show renames as a deletion and an addition so both paths can select tests.
    changed = check_output(["git", "diff", "--name-only", "--no-renames", "-z", base, head, "--"])
    return set(changed.decode("utf-8", "surrogateescape").split("\0")) - {""}


def _github_changed_paths(entries: list[dict]) -> set[str]:
    paths = {entry["filename"] for entry in entries}
    paths.update(entry["previous_filename"] for entry in entries if entry.get("previous_filename"))
    return paths


@cache
def _get_github_changed_files(pr_number: int) -> set[str]:
    files = set()
    for page in count(1):
        result = github_api(f"/pulls/{pr_number}/files", {"page": page})
        if not result:
            return files
        files.update(_github_changed_paths(result))


def _compare_github_changes(base: str, head: str) -> tuple[set[str], str]:
    comparison = github_api(f"/compare/{base}...{head}", {"per_page": 1}, timeout=10)
    files = comparison["files"]
    # GitHub caps this list at 300 files, even when paginating commits.
    if len(files) >= 300:
        raise ValueError("GitHub commit comparison may have omitted changed files")
    return _github_changed_paths(files), comparison["merge_base_commit"]["sha"]


@cache
def get_changed_files(pr_number: int, sha: t.Optional[str] = None) -> set[str]:
    """Get the files changed in a PR

    Try with the GitHub REST API for the most accurate result. If that fails,
    or if there is a specific SHA given, use the less accurate method of
    diffing against a base commit, either the given SHA or the merge-base.

    >>> import vcr
    >>> with vcr.use_cassette(
    ...   "scripts/vcr/needs_testrun.yaml",
    ...   filter_headers=["authorization", "user-agent"],
    ...   record_mode="none"):
    ...     sorted(get_changed_files(6388))  # doctest: +NORMALIZE_WHITESPACE
    ['ddtrace/debugging/_expressions.py',
    'releasenotes/notes/fix-debugger-expressions-none-literal-30f3328d2e386f40.yaml',
    'tests/debugging/test_expressions.py']
    """
    if sha is None:
        try:
            return _get_github_changed_files(pr_number)
        except Exception:
            LOGGER.warning("Failed to get changed files from GitHub API", exc_info=True)

    diff_base = sha or get_merge_base(pr_number)
    LOGGER.info("Checking changed files against commit %s", diff_base)
    return _git_changed_paths(diff_base, "HEAD")


@cache
def needs_testrun(suite: str, pr_number: int, sha: t.Optional[str] = None) -> bool:
    """Check if a testrun is needed for a suite and PR

    >>> import vcr
    >>> with vcr.use_cassette(
    ...   "scripts/vcr/needs_testrun.yaml",
    ...   filter_headers=["authorization", "user-agent"],
    ...   record_mode="none"):
    ...     needs_testrun("debugger", 6485)
    ...     needs_testrun("debugger", 6388)
    ...     needs_testrun("foobar", 6412)
    ...     needs_testrun("profiling::profile", 11690)
    True
    True
    True
    False
    """
    if "itr:noskip" in get_latest_commit_message().lower():
        return True
    try:
        patterns = get_patterns(suite)
    except Exception as exc:
        LOGGER.error("Failed to get patterns")
        LOGGER.error(exc)
        return True
    if not patterns:
        # We don't have patterns so we run the tests
        LOGGER.info("No patterns for suite '%s', running all tests", suite)
        return True

    try:
        changed_files = get_changed_files(pr_number, sha=sha)
    except Exception:
        LOGGER.error("Failed to get changed files")
        return True
    if not changed_files:
        # No files changed, no need to run the tests
        LOGGER.info("No files changed, not running tests")
        return False

    matches = [_ for p in patterns for _ in fnmatch.filter(changed_files, p)]

    LOGGER.info("Changed files:")
    for f in changed_files:
        LOGGER.info("  %s", f)
    LOGGER.info("Patterns for suite '%s':", suite)
    for p in patterns:
        LOGGER.info("  %s", p)
    if matches:
        LOGGER.info("Changed files matching patterns:")
        for m in matches:
            LOGGER.info("  %s", m)
    else:
        LOGGER.info("No changed files match patterns")

    return bool(matches)


@cache
def _get_open_prs(target_branch: t.Optional[str]) -> list[dict]:
    # GitLab
    ref_name = os.environ.get("CI_COMMIT_REF_NAME")
    if ref_name is not None:
        query = {"head": f"datadog:{ref_name}"}
        if target_branch:
            query["base"] = target_branch
        return github_api("/pulls", query, timeout=10)
    return []


def _get_pr_number() -> t.Optional[int]:
    pulls = _get_open_prs(None)
    return int(pulls[0]["number"]) if pulls else None


def for_each_testrun_needed(suites: list[str], action: t.Callable[[str], None], git_selections: set[str]):
    try:
        pr_number = _get_pr_number()
    except Exception:
        pr_number = None

    for suite in suites:
        # If we don't have a valid PR number we run all tests
        # or "all" or current suite is annotated in git commit we run the suite
        # or the suite needs to be run based on the changed files
        if pr_number is None or (git_selections & {"all", suite}) or needs_testrun(suite, pr_number):
            action(suite)


# Can be set externally to override changed file detection (used for local testing via --file)
_changed_files_override: t.Optional[set[str]] = None


def get_pr_changed_files() -> set[str]:
    """Return paths changed in the open PR."""
    if _changed_files_override is not None:
        return _changed_files_override
    pr_number = _get_pr_number()
    if pr_number is None:
        raise RuntimeError("Could not determine PR number")
    return get_changed_files(pr_number)


def get_checkout_changes(
    *,
    branch_base: t.Optional[str] = None,
    target_branch: t.Optional[str] = None,
) -> tuple[set[str], str, t.Optional[str]]:
    """Return changed paths, their comparison base, and the resolved target branch."""
    branch_base = target_branch or branch_base
    if _changed_files_override is not None:
        return _changed_files_override, "HEAD", branch_base
    base_sha = None
    resolved_target = target_branch
    try:
        pulls = _get_open_prs(target_branch)
        if pulls:
            pr = next((pull for pull in pulls if pull.get("base", {}).get("ref") == branch_base), pulls[0])
            pr_base = pr.get("base", {})
            resolved_target = pr_base.get("ref") or resolved_target
            branch_base = resolved_target or branch_base
            base_sha = pr_base.get("sha")
            if base_sha and re.fullmatch(r"[0-9a-f]{40}", base_sha):
                # The open PR's head can advance while GitLab is testing an earlier commit.
                checkout = check_output(["git", "rev-parse", "HEAD"], text=True).strip()
                paths, base = _compare_github_changes(base_sha, checkout)
                return paths, base, resolved_target
        else:
            # A branch with no open PR can use the default branch. A failed
            # lookup leaves the target unknown even if Git can compute a diff.
            resolved_target = branch_base
    except (OSError, HTTPException, CalledProcessError, KeyError, ValueError):
        if not branch_base:
            raise
        LOGGER.warning("PR diff unavailable. Trying the Git diff against %s.", branch_base)
    if not branch_base:
        raise RuntimeError("Could not determine the base branch")
    base = _branch_merge_base(branch_base, base_sha=base_sha)
    return _git_changed_paths(base, "HEAD"), base, resolved_target


def _fetch_merge_base_target(fetch: list[str], target: str, remote_base: str) -> str:
    if target != remote_base:
        try:
            check_output([*fetch, target], timeout=30)
            return target
        except CalledProcessError:
            LOGGER.warning("Could not fetch target commit %s. Trying the target branch.", target)
    check_output(fetch, timeout=30)
    return remote_base


@cache
def _branch_merge_base(branch_base: str, *, base_sha: t.Optional[str] = None) -> str:
    remote_base = f"refs/remotes/origin/{branch_base}"
    target = base_sha if base_sha and re.fullmatch(r"[0-9a-f]{40}", base_sha) else remote_base
    merge_base = ["git", "merge-base", "HEAD"]
    is_shallow = ["git", "rev-parse", "--is-shallow-repository"]

    def checked_merge_base(target_ref: str) -> str:
        base = check_output([*merge_base, target_ref], text=True, stderr=DEVNULL).strip()
        if check_output(is_shallow, text=True).strip() == "true":
            # A shallow boundary outside this base can hide a newer common ancestor.
            roots = check_output(["git", "rev-list", "--max-parents=0", "HEAD", target_ref, f"^{base}"])
            if roots.strip():
                raise ValueError("Shallow history may hide a newer merge base")
        return base

    if target != remote_base:
        try:
            return checked_merge_base(target)
        except (CalledProcessError, ValueError):
            pass

    # Refresh the target ref before using it as a base. The checkout may also be shallow.
    options = ["--no-tags"]
    refs = [f"+refs/heads/{branch_base}:{remote_base}"]
    if check_output(is_shallow, text=True).strip() == "true":
        options.append("--deepen=50")
        refs.append(check_output(["git", "rev-parse", "HEAD"], text=True).strip())
    target = _fetch_merge_base_target(["git", "fetch", *options, "origin", *refs], target, remote_base)
    try:
        return checked_merge_base(target)
    except (CalledProcessError, ValueError):
        if check_output(is_shallow, text=True).strip() != "true":
            raise
        target = _fetch_merge_base_target(
            ["git", "fetch", "--no-tags", "--unshallow", "origin", *refs], target, remote_base
        )
        return checked_merge_base(target)


def get_file_at_commit(path: str, base: str) -> t.Optional[str]:
    """Read a file at the comparison base, including commits missing from the CI mirror."""
    try:
        exists = check_output(["git", "ls-tree", "--full-tree", "--name-only", base, "--", path], stderr=DEVNULL)
    except CalledProcessError:
        if not re.fullmatch(r"[0-9a-f]{40}", base):
            raise
        try:
            file = github_api(f"/contents/{path}", {"ref": base}, timeout=10)
        except HTTPError as exc:
            if exc.code != 404:
                raise
            return None
        return b64decode(file["content"]).decode("utf-8")

    if not exists:
        return None
    return check_output(["git", "show", f"{base}:{path}"], text=True)


@cache
def _merge_queue_changes() -> tuple[set[str], str]:
    """Return changed paths and commit messages for the queued candidate."""
    base = os.environ.get("DDCI_PULL_REQUEST_TARGET_SHA", "")
    head = os.environ.get("DDCI_PULL_REQUEST_SOURCE_SHA", "")
    if base == head or not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (base, head)):
        raise ValueError("Invalid merge queue target or candidate SHA")
    checkout, target_parent = check_output(["git", "rev-parse", "HEAD", "HEAD^1"], text=True).splitlines()
    if checkout != head:
        raise ValueError("Merge queue candidate SHA differs from the checkout")

    # A source-side parent would omit the PR changes from the diff.
    check_output(["git", "merge-base", "--is-ancestor", base, target_parent])
    commit_range = f"{base}..{head}"
    is_shallow = check_output(["git", "rev-parse", "--is-shallow-repository"], text=True).strip() == "true"
    # Git treats shallow boundary commits as roots. Only roots in the candidate
    # range can hide commit messages that would request additional coverage.
    if is_shallow and check_output(["git", "rev-list", "--max-parents=0", commit_range]).strip():
        raise ValueError("Merge queue commit history may be incomplete")

    messages = check_output(["git", "log", "--format=%B", commit_range])
    return _git_changed_paths(base, head), messages.decode("utf-8", "replace")


def pr_matches_patterns(patterns: set[str], *, merge_queue_suite: t.Optional[str] = None) -> bool:
    try:
        ref = os.environ.get("CI_COMMIT_REF_NAME", "")
        if (
            _changed_files_override is None
            and merge_queue_suite
            and ref.startswith(("mq-working-branch-", "gh-readonly-queue/"))
        ):
            changed_files, messages = _merge_queue_changes()
            # The synthetic commit's message may omit the source PR's CI selections.
            if "itr:noskip" in messages.lower() or extract_git_commit_selections(messages) & {"all", merge_queue_suite}:
                return True
        else:
            changed_files = get_pr_changed_files()
    except Exception:
        LOGGER.error("Failed to get changed files. Assuming the PR matches for precaution.")
        return True
    return bool([_ for p in patterns for _ in fnmatch.filter(changed_files, p)])


def extract_git_commit_selections(git_commit_message: str) -> set[str]:
    """Extract the selected suites from git commit message."""
    suites = set()
    for token in git_commit_message.split():
        if token.lower().startswith("ci:"):
            suites.update(token[len("ci:") :].lower().split(","))
    return suites


def main() -> bool:
    argp = ArgumentParser()

    try:
        default_pr_number = _get_pr_number()
    except RuntimeError:
        default_pr_number = None

    argp.add_argument("suite", help="The suite to use", type=str)
    argp.add_argument("--pr", help="The PR number", type=int, default=default_pr_number)
    argp.add_argument(
        "--sha", help="Commit hash to use as diff base (defaults to PR merge root)", type=lambda v: v or None
    )
    argp.add_argument("--verbose", "-v", action="store_true", help="Verbose output")

    args = argp.parse_args()

    if args.verbose:
        LOGGER.setLevel(logging.INFO)

    if not args.pr:
        raise RuntimeError("Could not determine PR number")

    return needs_testrun(args.suite, args.pr, sha=args.sha)


if __name__ == "__main__":
    sys.exit(not main())
