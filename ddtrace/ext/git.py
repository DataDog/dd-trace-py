"""
tags for common git attributes
"""

from collections.abc import Generator  # noqa:F401
from collections.abc import MutableMapping  # noqa:F401
import contextlib
import logging
import os
import random
import re
from shutil import which
from tempfile import TemporaryDirectory
from typing import NamedTuple  # noqa:F401
from typing import Optional  # noqa:F401
from typing import TypeVar
from typing import Union  # noqa:F401
from urllib import parse

from ddtrace.internal import compat
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native import run_command
from ddtrace.internal.settings import env
from ddtrace.internal.utils.cache import cached
from ddtrace.internal.utils.time import StopWatch


GitNotFoundError = FileNotFoundError

# Git Branch
BRANCH = "git.branch"

# Git Pull Request Base Branch
PULL_REQUEST_BASE_BRANCH = "git.pull_request.base_branch"

# Git Pull Request Base Branch SHA
PULL_REQUEST_BASE_BRANCH_SHA = "git.pull_request.base_branch_sha"

# Git Pull Request Base Branch Head SHA
PULL_REQUEST_BASE_BRANCH_HEAD_SHA = "git.pull_request.base_branch_head_sha"

# Pull Request Number
PULL_REQUEST_NUMBER = "pr.number"

# Git Commit SHA
COMMIT_SHA = "git.commit.sha"

# Git Commit HEAD SHA
COMMIT_HEAD_SHA = "git.commit.head.sha"

# Git Commit HEAD message
COMMIT_HEAD_MESSAGE = "git.commit.head.message"

# Git Commit HEAD author date
COMMIT_HEAD_AUTHOR_DATE = "git.commit.head.author.date"

# Git Commit HEAD author email
COMMIT_HEAD_AUTHOR_EMAIL = "git.commit.head.author.email"

# Git Commit HEAD author name
COMMIT_HEAD_AUTHOR_NAME = "git.commit.head.author.name"

# Git Commit HEAD committer date
COMMIT_HEAD_COMMITTER_DATE = "git.commit.head.committer.date"

# Git Commit HEAD committer email
COMMIT_HEAD_COMMITTER_EMAIL = "git.commit.head.committer.email"

# Git Commit HEAD committer name
COMMIT_HEAD_COMMITTER_NAME = "git.commit.head.committer.name"

# Git Repository URL
REPOSITORY_URL = "git.repository_url"

# Git Tag
TAG = "git.tag"

# Git Commit Author Name
COMMIT_AUTHOR_NAME = "git.commit.author.name"

# Git Commit Author Email
COMMIT_AUTHOR_EMAIL = "git.commit.author.email"

# Git Commit Author Date (UTC)
COMMIT_AUTHOR_DATE = "git.commit.author.date"

# Git Commit Committer Name
COMMIT_COMMITTER_NAME = "git.commit.committer.name"

# Git Commit Committer Email
COMMIT_COMMITTER_EMAIL = "git.commit.committer.email"

# Git Commit Committer Date (UTC)
COMMIT_COMMITTER_DATE = "git.commit.committer.date"

# Git Commit Message
COMMIT_MESSAGE = "git.commit.message"

# Tested checkout, independent of the CI workspace.
CHECKOUT_ROOT = "git.checkout.root"
CHECKOUT_IS_CUSTOM = "git.checkout.is_custom"
CI_MERGE_COMMIT_SHA = "ci.git.merge_commit_sha"

# Python main package
MAIN_PACKAGE = "python_main_package"

_GIT_TIMEOUT = 30.0
_GIT_LONG_TIMEOUT = 300.0

_RE_REFS = re.compile(r"^refs/(heads/)?")
_RE_ORIGIN = re.compile(r"^origin/")
_RE_TAGS = re.compile(r"^tags/")
_RE_SCP_URL = re.compile(r"^[^/@:\s]+@([^/@:\s]+):(.+)$")

log = get_logger(__name__)


def _normalize_commit_sha(value: Optional[str]) -> Optional[str]:
    if value and re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", value):
        return value.lower()
    return value


def _get_ci_merge_commit_sha(environ: MutableMapping[str, str], provider: Optional[str]) -> Optional[str]:
    sha = None
    if provider == "github" and re.fullmatch(r"refs/pull/[0-9]+/merge", environ.get("GITHUB_REF", "")):
        sha = environ.get("GITHUB_SHA")
    elif (
        provider == "gitlab"
        and environ.get("CI_MERGE_REQUEST_IID")
        and environ.get("CI_MERGE_REQUEST_EVENT_TYPE") in ("merged_result", "merge_train")
    ):
        sha = environ.get("CI_COMMIT_SHA")
    elif (
        provider == "azurepipelines"
        and environ.get("BUILD_REASON") == "PullRequest"
        and re.fullmatch(r"refs/pull/[0-9]+/merge", environ.get("BUILD_SOURCEBRANCH", ""))
    ):
        sha = environ.get("BUILD_SOURCEVERSION")
    elif (
        provider == "travisci"
        and environ.get("TRAVIS_EVENT_TYPE") == "pull_request"
        and re.fullmatch(r"[0-9]+", environ.get("TRAVIS_PULL_REQUEST", ""))
    ):
        sha = environ.get("TRAVIS_COMMIT")
    return _normalize_commit_sha(sha) if sha and re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", sha) else None


def _same_checkout_path(left: str, right: str) -> bool:
    return os.path.normcase(os.path.realpath(os.path.expanduser(left))) == os.path.normcase(
        os.path.realpath(os.path.expanduser(right))
    )


def _matches_provider_revision(sha: Optional[str], provider: dict[str, Optional[str]]) -> bool:
    return bool(sha) and _normalize_commit_sha(sha) in (
        _normalize_commit_sha(provider.get(key)) for key in (COMMIT_SHA, COMMIT_HEAD_SHA, CI_MERGE_COMMIT_SHA)
    )


def _normalize_repository_identity(url: Optional[str]) -> Optional[tuple[str, str]]:
    if not url:
        return None
    url = url.strip()
    if not url:
        return None
    match = _RE_SCP_URL.match(url)
    if match:
        host, path = match.group(1).lower(), match.group(2)
    else:
        try:
            parsed = parse.urlsplit(url)
        except ValueError:
            return None
        if parsed.scheme.lower() not in ("http", "https", "git", "ssh") or not parsed.hostname:
            return None
        host, path = parsed.hostname.lower(), parsed.path
    path = path.strip("/").lower()
    if path.endswith(".git"):
        path = path[:-4].rstrip("/")
    if not host or not path:
        return None
    if host == "ssh.dev.azure.com":
        parts = path.split("/")
        if len(parts) == 4 and parts[0] == "v3":
            host = "dev.azure.com"
            path = f"{parts[1]}/{parts[2]}/_git/{parts[3]}"
    return (host, path)


def _same_repository_url(left: Optional[str], right: Optional[str]) -> bool:
    left_id = _normalize_repository_identity(left)
    return left_id is not None and left_id == _normalize_repository_identity(right)


def _select_checkout_tags(
    local: dict[str, Optional[str]], provider: dict[str, Optional[str]]
) -> dict[str, Optional[str]]:
    if not local.get(COMMIT_SHA):
        tags = provider.copy()
        tags.update({key: value for key, value in local.items() if value and not tags.get(key)})
        return tags

    tags = {
        key: value
        for key, value in provider.items()
        if not key.startswith("git.") or key.startswith(("git.commit.head.", "git.pull_request."))
    }
    tags.update({key: value for key, value in local.items() if value})
    root, workspace = local.get(CHECKOUT_ROOT), provider.get("ci.workspace_path")
    matched_path = False
    if root:
        if not workspace:
            tags["ci.workspace_path"] = root
        elif not _same_checkout_path(root, workspace):
            tags[CHECKOUT_IS_CUSTOM] = "true"
        else:
            matched_path = True

    if not local.get(BRANCH):
        matches_revision = _matches_provider_revision(local.get(COMMIT_SHA), provider)
        if matched_path and matches_revision:
            # Only a positively matched detached checkout may borrow canonical CI identity.
            for key in (BRANCH, TAG, REPOSITORY_URL):
                if provider.get(key):
                    tags[key] = provider[key]
            if provider.get(BRANCH) and not provider.get(TAG):
                tags.pop(TAG, None)
        elif _same_repository_url(local.get(REPOSITORY_URL), provider.get(REPOSITORY_URL)):
            provider_branch = provider.get(BRANCH)
            provider_tag = provider.get(TAG)
            if provider_branch and (
                matches_revision or (not is_ref_a_tag(provider_branch) and provider_branch != provider_tag)
            ):
                tags[BRANCH] = provider_branch
                if not provider_tag:
                    tags.pop(TAG, None)
            if matches_revision and provider_tag:
                tags[TAG] = provider_tag
    return tags


_TagValue = TypeVar("_TagValue", bound=Optional[str])


def _get_git_operation_tags(
    tags: dict[str, _TagValue], provider: dict[str, Optional[str]], user: dict[str, Optional[str]]
) -> dict[str, _TagValue]:
    known_revision = any(provider.get(key) for key in (COMMIT_SHA, COMMIT_HEAD_SHA, CI_MERGE_COMMIT_SHA))
    unidentified_fallback = (
        not tags.get(CHECKOUT_ROOT) and not user.get(COMMIT_SHA) and (not tags.get(COMMIT_SHA) or not known_revision)
    )
    if tags.get(CHECKOUT_IS_CUSTOM) != "true" and (
        _matches_provider_revision(tags.get(COMMIT_SHA), provider) or unidentified_fallback
    ):
        return tags
    return {
        key: value
        for key, value in tags.items()
        if not key.startswith(("git.commit.head.", "git.pull_request.")) or user.get(key)
    }


class _GitSubprocessDetails(NamedTuple):
    stdout: str
    stderr: str
    duration: float
    returncode: int


def normalize_ref(name: Optional[str]) -> Optional[str]:
    return _RE_TAGS.sub("", _RE_ORIGIN.sub("", _RE_REFS.sub("", name))) if name is not None else None


def is_ref_a_tag(ref: Optional[str]) -> bool:
    return "tags/" in ref if ref else False


@cached()
def _get_executable_path(executable_name: str) -> Optional[str]:
    """Return the path to an executable.

    NOTE: cached() requires an argument which is why executable_name is passed in, even though it's really only ever
    used to find the git executable at this point.
    """
    return which(executable_name, mode=os.X_OK)


def _git_subprocess_cmd_with_details(
    *cmd: str,
    cwd: Optional[str] = None,
    std_in: Optional[bytes] = None,
    local_only: bool = False,
    timeout: float = _GIT_TIMEOUT,
) -> _GitSubprocessDetails:
    """Helper for invoking the git CLI binary

    Returns a tuple containing:
        - a str representation of stdout
        - a str representation of stderr
        - the time it took to execute the command, in milliseconds
        - the exit code
    """
    git_cmd = _get_executable_path("git")
    if git_cmd is None:
        raise FileNotFoundError("Git executable not found")
    git_cmd = [git_cmd]
    git_cmd.extend(_add_safe_directory_override(list(cmd), cwd))

    log.debug("Executing git command: %s", git_cmd)

    with StopWatch() as stopwatch:
        try:
            returncode, stdout, stderr = run_command(
                git_cmd,
                timeout=timeout,
                cwd=cwd,
                input=std_in,
                env={"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""} if local_only else None,
            )
        except FileNotFoundError:
            raise
        except OSError as e:
            returncode, stdout, stderr = -1, b"", str(e).encode()

    return _GitSubprocessDetails(
        compat.ensure_text(stdout).strip(),
        compat.ensure_text(stderr).strip(),
        stopwatch.elapsed() * 1000,  # StopWatch measures elapsed time in seconds
        returncode,
    )


def _git_subprocess_cmd(cmd: Union[str, list[str]], cwd: Optional[str] = None, std_in: Optional[bytes] = None) -> str:
    """Helper for invoking the git CLI binary."""
    if isinstance(cmd, str):
        cmd = cmd.split(" ")

    stdout, stderr, _, returncode = _git_subprocess_cmd_with_details(*cmd, cwd=cwd, std_in=None)

    if returncode == 0:
        return stdout
    raise ValueError(stderr)


def _is_bare_git_root(path: str) -> bool:
    return (
        os.path.isfile(os.path.join(path, "HEAD"))
        and os.path.isdir(os.path.join(path, "objects"))
        and os.path.isdir(os.path.join(path, "refs"))
    )


@cached(maxsize=256)
def _resolve_git_root_cached(start_dir: str) -> str:
    """Cached implementation of git root resolution.

    Args:
        start_dir: Absolute path to start searching from

    Returns:
        The git repository root path
    """
    current = os.path.realpath(start_dir)
    log.debug("Finding git repository root for %s", current)
    while current:
        git_marker = os.path.join(current, ".git")
        if os.path.isdir(git_marker) or os.path.isfile(git_marker):
            log.debug("Git repository root found as %s", current)
            return current
        if _is_bare_git_root(current):
            log.debug("Bare git repository root found as %s", current)
            return current
        parent = os.path.dirname(current)
        if parent == current:
            log.debug("No .git found for repository root, defaulting to original starting directory")
            return os.path.realpath(start_dir)
        current = parent
    return os.path.realpath(start_dir)


def _resolve_git_root(cwd: Optional[str]) -> str:
    """Resolve the git repository root from a given directory.

    Args:
        cwd: Directory to start searching from, or None to use current directory

    Returns:
        The git repository root path
    """
    # Normalize to absolute path for consistent caching
    start_dir = os.path.abspath(cwd or os.getcwd())
    return _resolve_git_root_cached(start_dir)


def _add_safe_directory_override(cmd: list[str], cwd: Optional[str]) -> list[str]:
    root = _resolve_git_root(cwd)
    return ["-c", f"safe.directory={root}", *cmd]


def _extract_clone_defaultremotename_with_details(cwd: Optional[str]) -> _GitSubprocessDetails:
    return _git_subprocess_cmd_with_details(
        "config", "--default", "origin", "--get", "clone.defaultRemoteName", cwd=cwd
    )


def _extract_upstream_sha(cwd: Optional[str] = None) -> str:
    output = _git_subprocess_cmd("rev-parse @{upstream}", cwd=cwd)
    return output


def _is_shallow_repository_with_details(cwd: Optional[str] = None) -> tuple[bool, float, int]:
    stdout, _, duration, returncode = _git_subprocess_cmd_with_details("rev-parse", "--is-shallow-repository", cwd=cwd)
    is_shallow = stdout.strip() == "true"
    return (is_shallow, duration, returncode)


def _get_device_for_path(path: str) -> int:
    return os.stat(path).st_dev


def _unshallow_repository_with_details(
    cwd: Optional[str] = None, repo: Optional[str] = None, refspec: Optional[str] = None, parent_only: bool = False
) -> _GitSubprocessDetails:
    cmd = [
        "fetch",
        "--deepen=1" if parent_only else '--shallow-since="1 month ago"',
        "--update-shallow",
        "--filter=blob:none",
        "--recurse-submodules=no",
        "--no-tags",
    ]
    if repo is not None:
        cmd.append(repo)
    if refspec is not None:
        cmd.append(refspec)

    return _git_subprocess_cmd_with_details(*cmd, cwd=cwd, timeout=_GIT_LONG_TIMEOUT)


def _unshallow_repository(
    cwd: Optional[str] = None,
    repo: Optional[str] = None,
    refspec: Optional[str] = None,
    parent_only: bool = False,
) -> None:
    _unshallow_repository_with_details(cwd, repo, refspec, parent_only)


def extract_user_info(cwd: Optional[str] = None, commit_sha: Optional[str] = None) -> dict[str, tuple[str, str, str]]:
    """Extract commit author info from the git repository in the current directory or one specified by ``cwd``."""
    # Note: `git show -s --format... --date...` is supported since git 2.1.4 onwards
    cmd = (
        "show -s --no-show-signature --format=%an%x00%ae%x00%ad%x00%cn%x00%ce%x00%cd --date=format:%Y-%m-%dT%H:%M:%S%z"
    )
    if commit_sha:
        cmd += " " + commit_sha
    stdout = _git_subprocess_cmd(cmd=cmd, cwd=cwd)
    author_name, author_email, author_date, committer_name, committer_email, committer_date = stdout.split("\0")
    return {
        "author": (author_name, author_email, author_date),
        "committer": (committer_name, committer_email, committer_date),
    }


def extract_git_version(cwd: Optional[str] = None) -> tuple[int, int, int]:
    output = _git_subprocess_cmd("--version")
    try:
        parts = [int(part) for part in output.split()[2].split(".")]
    except ValueError:
        log.error("Git version not found, it is not following the desired version format: %s", output)
        return 0, 0, 0
    # Callers compare against (major, minor, patch), so pad or trim the version to three parts.
    major, minor, patch = (parts + [0, 0, 0])[:3]
    return major, minor, patch


def _extract_remote_url_with_details(cwd: Optional[str] = None) -> _GitSubprocessDetails:
    return _git_subprocess_cmd_with_details("config", "--get", "remote.origin.url", cwd=cwd)


def extract_remote_url(cwd: Optional[str] = None) -> str:
    remote_url, error, _, returncode = _extract_remote_url_with_details(cwd=cwd)
    if returncode == 0:
        return remote_url
    raise ValueError(error)


def _extract_latest_commits_with_details(
    cwd: Optional[str] = None, commit_sha: Optional[str] = None
) -> _GitSubprocessDetails:
    if commit_sha and not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", commit_sha):
        return _GitSubprocessDetails("", "Invalid selected commit SHA", 0, 1)
    command = ["log", "--format=%H", "-n", "1000", '--since="1 month ago"']
    if not commit_sha:
        return _git_subprocess_cmd_with_details(*command, cwd=cwd)
    result = _git_subprocess_cmd_with_details(*command, commit_sha, "--", cwd=cwd, local_only=True)
    if result.returncode == 0 and commit_sha.lower() not in result.stdout.lower().splitlines():
        selected = _git_subprocess_cmd_with_details(
            "rev-parse", "--verify", commit_sha + "^{commit}", cwd=cwd, local_only=True
        )
        if selected.returncode != 0 or selected.stdout.lower() != commit_sha.lower():
            return _GitSubprocessDetails("", selected.stderr, result.duration + selected.duration, 1)
        return _GitSubprocessDetails(
            commit_sha + ("\n" + result.stdout if result.stdout else ""),
            "",
            result.duration + selected.duration,
            0,
        )
    return result


def extract_latest_commits(cwd: Optional[str] = None) -> list[str]:
    latest_commits, error, _, returncode = _extract_latest_commits_with_details(cwd=cwd)
    if returncode == 0:
        return latest_commits.split("\n") if latest_commits else []
    raise ValueError(error)


def get_rev_list_excluding_commits(commit_shas, cwd=None):
    return _get_rev_list_with_details(excluded_commit_shas=commit_shas, cwd=cwd)[0]


def _get_rev_list_with_details(
    excluded_commit_shas: Optional[list[str]] = None,
    included_commit_shas: Optional[list[str]] = None,
    cwd: Optional[str] = None,
    commit_sha: Optional[str] = None,
) -> _GitSubprocessDetails:
    if commit_sha and not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", commit_sha):
        return _GitSubprocessDetails("", "Invalid selected commit SHA", 0, 1)
    if commit_sha:
        selected = _git_subprocess_cmd_with_details(
            "rev-parse", "--verify", commit_sha + "^{commit}", cwd=cwd, local_only=True
        )
        if selected.returncode != 0 or selected.stdout.lower() != commit_sha.lower():
            return _GitSubprocessDetails("", selected.stderr, selected.duration, 1)
    command = ["rev-list", "--objects", "--filter=blob:none"]
    if extract_git_version(cwd=cwd) >= (2, 23, 0):
        command.append('--since="1 month ago"')
        command.append("--no-object-names")
    command.append(commit_sha or "HEAD")
    if excluded_commit_shas:
        exclusions = ["^%s" % sha for sha in excluded_commit_shas]
        command.extend(exclusions)
    if included_commit_shas:
        inclusions = ["%s" % sha for sha in included_commit_shas]
        command.extend(inclusions)
    if not commit_sha:
        return _git_subprocess_cmd_with_details(*command, cwd=cwd, timeout=_GIT_LONG_TIMEOUT)
    result = _git_subprocess_cmd_with_details(*command, cwd=cwd, timeout=_GIT_LONG_TIMEOUT)
    excluded = {sha.lower() for sha in excluded_commit_shas or []}
    objects = {line.split(" ", 1)[0].lower() for line in result.stdout.splitlines()}
    if result.returncode == 0 and commit_sha.lower() not in excluded and commit_sha.lower() not in objects:
        selected = _git_subprocess_cmd_with_details(
            "rev-list",
            "--objects",
            "--filter=blob:none",
            "--no-object-names",
            "--no-walk=unsorted",
            commit_sha,
            cwd=cwd,
            timeout=_GIT_LONG_TIMEOUT,
        )
        if selected.returncode != 0:
            return selected
        selected_objects = result.stdout + "\n" + selected.stdout if result.stdout else selected.stdout
        return _GitSubprocessDetails(selected_objects, "", result.duration + selected.duration, 0)
    return result


def _get_rev_list(
    excluded_commit_shas: Optional[list[str]] = None,
    included_commit_shas: Optional[list[str]] = None,
    cwd: Optional[str] = None,
) -> str:
    return _get_rev_list_with_details(
        excluded_commit_shas=excluded_commit_shas, included_commit_shas=included_commit_shas, cwd=cwd
    )[0]


def _extract_repository_url_with_details(cwd: Optional[str] = None) -> _GitSubprocessDetails:
    """Extract the repository url from the git repository in the current directory or one specified by ``cwd``."""

    return _git_subprocess_cmd_with_details("ls-remote", "--get-url", cwd=cwd)


def extract_repository_url(cwd: Optional[str] = None) -> str:
    """Extract the repository url from the git repository in the current directory or one specified by ``cwd``."""
    stdout, stderr, _, returncode = _extract_repository_url_with_details(cwd=cwd)
    if returncode == 0:
        return stdout
    raise ValueError(stderr)


def extract_commit_message(cwd: Optional[str] = None) -> str:
    """Extract git commit message from the git repository in the current directory or one specified by ``cwd``."""
    # Note: `git show -s --format... --date...` is supported since git 2.1.4 onwards
    commit_message = _git_subprocess_cmd("show -s --no-show-signature --format=%s", cwd=cwd)
    return commit_message


def extract_workspace_path(cwd: Optional[str] = None) -> str:
    """Extract the root directory path from the git repository in the current directory or one specified by ``cwd``."""
    workspace_path = _git_subprocess_cmd("rev-parse --show-toplevel", cwd=cwd)
    return workspace_path


def extract_branch(cwd: Optional[str] = None) -> str:
    """Extract git branch from the git repository in the current directory or one specified by ``cwd``."""
    branch = _git_subprocess_cmd("rev-parse --abbrev-ref HEAD", cwd=cwd)
    return branch


def extract_commit_sha(cwd: Optional[str] = None) -> str:
    """Extract git commit SHA from the git repository in the current directory or one specified by ``cwd``."""
    commit_sha = _git_subprocess_cmd("rev-parse HEAD", cwd=cwd)
    return commit_sha


def extract_git_head_metadata(head_commit_sha: str, cwd: Optional[str] = None) -> dict[str, Optional[str]]:
    tags: dict[str, Optional[str]] = {}

    is_shallow, *_ = _is_shallow_repository_with_details(cwd=cwd)
    if is_shallow:
        _unshallow_repository(cwd=cwd, repo=None, refspec=None, parent_only=True)

    try:
        users = extract_user_info(cwd=cwd, commit_sha=head_commit_sha)
        tags[COMMIT_HEAD_AUTHOR_NAME] = users["author"][0]
        tags[COMMIT_HEAD_AUTHOR_EMAIL] = users["author"][1]
        tags[COMMIT_HEAD_AUTHOR_DATE] = users["author"][2]
        tags[COMMIT_HEAD_COMMITTER_NAME] = users["committer"][0]
        tags[COMMIT_HEAD_COMMITTER_EMAIL] = users["committer"][1]
        tags[COMMIT_HEAD_COMMITTER_DATE] = users["committer"][2]
        tags[COMMIT_HEAD_MESSAGE] = _git_subprocess_cmd(" ".join(("log -n 1 --format=%B", head_commit_sha)), cwd)
    except GitNotFoundError:
        log.error("Git executable not found, cannot extract git metadata.")
    except ValueError as e:
        debug_mode = log.isEnabledFor(logging.DEBUG)
        stderr = str(e)
        log.error("Error extracting git metadata: %s", stderr, exc_info=debug_mode)

    return tags


def extract_git_metadata(cwd: Optional[str] = None) -> dict[str, Optional[str]]:
    """Extract git commit metadata."""
    tags: dict[str, Optional[str]] = {}
    try:
        tags[COMMIT_SHA] = extract_commit_sha(cwd=cwd)
        tags[COMMIT_MESSAGE] = extract_commit_message(cwd=cwd)
        users = extract_user_info(cwd=cwd)
        tags[COMMIT_AUTHOR_NAME] = users["author"][0]
        tags[COMMIT_AUTHOR_EMAIL] = users["author"][1]
        tags[COMMIT_AUTHOR_DATE] = users["author"][2]
        tags[COMMIT_COMMITTER_NAME] = users["committer"][0]
        tags[COMMIT_COMMITTER_EMAIL] = users["committer"][1]
        tags[COMMIT_COMMITTER_DATE] = users["committer"][2]
        branch = extract_branch(cwd=cwd)
        if branch != "HEAD":
            tags[BRANCH] = branch
        if branch == "HEAD":
            local_tags = _git_subprocess_cmd(["tag", "--no-column", "--points-at", "HEAD"], cwd=cwd).splitlines()
            if len(local_tags) == 1:
                tags[TAG] = local_tags[0]
        tags[REPOSITORY_URL] = extract_repository_url(cwd=cwd)
    except GitNotFoundError:
        log.error("Git executable not found, cannot extract git metadata.")
    except ValueError as e:
        debug_mode = log.isEnabledFor(logging.DEBUG)
        stderr = str(e)
        log.error("Error extracting git metadata: %s", stderr, exc_info=debug_mode)

    return tags


def extract_user_git_metadata(environ: Optional[MutableMapping[str, str]] = None) -> dict[str, Optional[str]]:
    """Extract git commit metadata from user-provided env vars."""
    environ = env if environ is None else environ

    branch = normalize_ref(environ.get("DD_GIT_BRANCH"))
    pull_request_base_branch = normalize_ref(environ.get("DD_GIT_PULL_REQUEST_BASE_BRANCH"))
    tag = normalize_ref(environ.get("DD_GIT_TAG"))

    # if DD_GIT_BRANCH is a tag, we associate its value to TAG instead of BRANCH
    if is_ref_a_tag(environ.get("DD_GIT_BRANCH")):
        tag = branch
        branch = None

    tags = {}
    tags[REPOSITORY_URL] = environ.get("DD_GIT_REPOSITORY_URL")
    tags[COMMIT_SHA] = environ.get("DD_GIT_COMMIT_SHA")
    tags[BRANCH] = branch
    tags[PULL_REQUEST_BASE_BRANCH] = pull_request_base_branch
    tags[PULL_REQUEST_BASE_BRANCH_SHA] = environ.get("DD_GIT_PULL_REQUEST_BASE_BRANCH_SHA")
    tags[TAG] = tag
    tags[COMMIT_MESSAGE] = environ.get("DD_GIT_COMMIT_MESSAGE")
    tags[COMMIT_AUTHOR_DATE] = environ.get("DD_GIT_COMMIT_AUTHOR_DATE")
    tags[COMMIT_AUTHOR_EMAIL] = environ.get("DD_GIT_COMMIT_AUTHOR_EMAIL")
    tags[COMMIT_AUTHOR_NAME] = environ.get("DD_GIT_COMMIT_AUTHOR_NAME")
    tags[COMMIT_COMMITTER_DATE] = environ.get("DD_GIT_COMMIT_COMMITTER_DATE")
    tags[COMMIT_COMMITTER_EMAIL] = environ.get("DD_GIT_COMMIT_COMMITTER_EMAIL")
    tags[COMMIT_COMMITTER_NAME] = environ.get("DD_GIT_COMMIT_COMMITTER_NAME")

    return tags


@contextlib.contextmanager
def _build_git_packfiles_with_details(revisions: str, cwd: Optional[str] = None, use_tempdir: bool = True) -> Generator:
    basename = str(random.randint(1, 1000000))

    # check that the tempdir and cwd are on the same filesystem, otherwise git pack-objects will fail
    cwd = cwd if cwd else os.getcwd()
    tempdir = TemporaryDirectory()
    if _get_device_for_path(cwd) == _get_device_for_path(tempdir.name):
        basepath = tempdir.name
    else:
        log.debug("tempdir %s and cwd %s are on different filesystems, using cwd", tempdir.name, cwd)
        basepath = cwd

    prefix = f"{basepath}/{basename}"

    log.debug("Building packfiles in prefix path: %s", prefix)

    try:
        process_details = _git_subprocess_cmd_with_details(
            "pack-objects",
            "--compression=9",
            "--max-pack-size=3m",
            prefix,
            cwd=cwd,
            std_in=revisions.encode("utf-8"),
            timeout=_GIT_LONG_TIMEOUT,
        )
        yield prefix, process_details
    finally:
        if isinstance(tempdir, TemporaryDirectory):
            log.debug("Cleaning up temporary directory: %s", basepath)
            tempdir.cleanup()


@contextlib.contextmanager
def build_git_packfiles(revisions: str, cwd: Optional[str] = None) -> Generator:
    with _build_git_packfiles_with_details(revisions, cwd=cwd) as (prefix, process_details):
        if process_details.returncode == 0:
            yield prefix
            return
        log.debug(
            "Failed to pack objects, command return code: %s, error: %s",
            process_details.returncode,
            process_details.stderr,
        )
        raise ValueError(process_details.stderr)
