"""Extracted from dd-trace-py (``ddtrace/testing/internal/git.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

import contextlib
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import random
import re
import shutil
import subprocess  # nosec: B404
import tempfile
import time
import typing as t


try:
    import fcntl

    _FCNTL_AVAILABLE = True
except ImportError:  # pragma: no cover — Windows / restricted environments
    _FCNTL_AVAILABLE = False

from _ddtrace_internal.logger import (
    logger_name,
)  # port-deviation: the ddtrace.testing modules need dd-trace-py#22394's logger_name too
from _ddtrace_testing.internal.telemetry import GitTelemetry
from _ddtrace_testing.internal.telemetry import TelemetryAPI
from _ddtrace_testing.internal.tracer_api import StopWatch


log = logging.getLogger(
    logger_name(__name__)
)  # port-deviation: the ddtrace.testing modules need dd-trace-py#22394's logger_name too


def _contains_in_order(text: str, *parts: str) -> bool:
    # Each part must start at least one character after the previous one ends, like ".+" between them.
    position = 0
    for part in parts:
        index = text.find(part, position)
        if index < 0:
            return False
        position = index + len(part) + 1
    return True


# Matches git lock-contention and shallow-file race errors that can occur when
# multiple processes (e.g. pytest-xdist workers) issue git fetch --update-shallow
# concurrently against the same repository:
#   fatal: Unable to create '/path/.git/shallow.lock': File exists.
#   error: cannot lock ref 'refs/remotes/origin/foo': is at <sha> but expected <sha>
#   fatal: shallow file has changed since we read it
def _is_git_lock_error(stderr: str) -> bool:
    return (
        _contains_in_order(stderr, "Unable to create ", ".lock", "File exists")
        or _contains_in_order(stderr, "cannot lock ref ", " but expected")
        or "shallow file has changed since we read it" in stderr
    )


_LOCK_MAX_RETRIES = 5
_LOCK_BASE_DELAY_SECONDS = 0.5

# Keep this cross-process lock on a stable file beside Git's shared shallow
# file. The timeout, inode, and fallback behavior are part of the
# coordination protocol; changing them can reintroduce concurrent fetch races.
# Every call to unshallow_repository acquires an exclusive flock before issuing
# git fetch --update-shallow, so concurrent xdist workers (or multiple pytest
# controllers sharing a workspace) never race on .git/shallow and remote refs.
_UNSHALLOW_LOCK_FILENAME = "dd-trace-py.unshallow.lock"
_UNSHALLOW_LOCK_TIMEOUT_SECONDS = 120.0
_UNSHALLOW_LOCK_RETRY_INTERVAL_SECONDS = 0.5
_UNSHALLOW_LOCK_TIMEOUT_ERROR = "unshallow lock timeout"


class GitTag:
    CHECKOUT_ROOT = "git.checkout.root"
    CHECKOUT_IS_CUSTOM = "git.checkout.is_custom"

    # Git Repository URL
    REPOSITORY_URL = "git.repository_url"

    # Git Commit SHA
    COMMIT_SHA = "git.commit.sha"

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

    # Git Tag
    TAG = "git.tag"

    # Git Commit Message
    COMMIT_MESSAGE = "git.commit.message"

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


@dataclass
class _GitSubprocessDetails:
    stdout: str
    stderr: str
    return_code: int
    elapsed_seconds: float


@dataclass
class GitUserInfo:
    author_name: str
    author_email: str
    author_date: str
    committer_name: str
    committer_email: str
    committer_date: str


class Git:
    def __init__(self, cwd: t.Optional[str] = None):
        git_command = shutil.which("git")
        if not git_command:
            # Raise this at instantiation time, so that if an instance is successfully initialized, that means `git` is
            # available and we don't have to check for it every time.
            raise RuntimeError("`git` command not found")

        self.git_command: str = git_command
        self.cwd = cwd

    def _call_git(
        self, args: list[str], input_string: t.Optional[str] = None, *, local_only: bool = False
    ) -> _GitSubprocessDetails:
        git_cmd = [self.git_command, *args]
        log.debug("Running git command: %r", git_cmd)

        # Force C locale so git's error messages are predictable; the lock-contention
        # check in _call_git_with_lock_retry matches the English "File exists" string.
        git_env = {**os.environ, "LC_ALL": "C", "LANG": "C"}
        if local_only:
            git_env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")

        with StopWatch() as sw:
            try:
                process = subprocess.Popen(  # nosec: B603
                    git_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    stdin=subprocess.PIPE,
                    cwd=self.cwd,
                    encoding="utf-8",
                    errors="surrogateescape",
                    env=git_env,
                )
            except InterruptedError:
                raise
            except OSError as error:
                return _GitSubprocessDetails("", str(error), 1, sw.elapsed())
            stdout, stderr = process.communicate(input=input_string)

        return _GitSubprocessDetails(
            stdout=stdout.strip(),
            stderr=stderr.strip(),
            return_code=process.returncode,
            elapsed_seconds=sw.elapsed(),
        )

    def _git_output(
        self, args: list[str], telemetry_type: t.Optional[GitTelemetry] = None, *, local_only: bool = False
    ) -> str:
        result = self._call_git(args, local_only=True) if local_only else self._call_git(args)

        if telemetry_type and TelemetryAPI._instance is not None:
            TelemetryAPI.get().record_git_command(telemetry_type, result.elapsed_seconds, result.return_code)

        if result.return_code != 0:
            log.warning("Error calling git %s: %s", " ".join(args), result.stderr)
            return ""
        return result.stdout

    def _call_git_with_lock_retry(
        self,
        args: list[str],
        input_string: t.Optional[str] = None,
        should_retry: t.Optional[t.Callable[[], bool]] = None,
    ) -> _GitSubprocessDetails:
        """Call git with automatic retry on lock-file contention errors.

        In multi-process test environments several workers may issue git
        commands simultaneously.  Commands that write a lock file (e.g.
        git fetch --update-shallow) fail with "File exists" when another
        process holds the lock.  This helper retries such transient failures
        with exponential back-off so callers never need to handle the retry
        logic themselves.

        should_retry is called after each back-off sleep; returning False
        aborts the retry loop so callers can stop once another process has
        completed the same work (e.g. an xdist sibling that finished
        unshallowing while we were waiting on the lock).
        """
        result = self._call_git(args, input_string)
        for attempt in range(_LOCK_MAX_RETRIES):
            if result.return_code == 0 or not _is_git_lock_error(result.stderr):
                break
            delay = _LOCK_BASE_DELAY_SECONDS * (2**attempt) + random.uniform(0, 1)  # nosec: B311
            log.debug(
                "Git lock contention (attempt %d/%d), retrying in %.1fs: %s",
                attempt + 1,
                _LOCK_MAX_RETRIES,
                delay,
                result.stderr,
            )
            time.sleep(delay)
            if should_retry is not None and not should_retry():
                log.debug("Git lock retry aborted: work no longer needed")
                break
            result = self._call_git(args, input_string)
        return result

    def get_git_version(self) -> tuple[int, ...]:
        output = self._git_output(["--version"])  # "git version 1.2.3"
        try:
            version_string = output.split()[2]
            version_tuple = tuple(int(part) for part in version_string.split("."))
            return version_tuple
        except (IndexError, ValueError):
            log.warning("Could not parse git --version output: %s", output)
            return (0, 0, 0)

    def get_repository_url(self) -> str:
        return self._git_output(["ls-remote", "--get-url"], GitTelemetry.GET_REPOSITORY)

    def get_commit_sha(self) -> str:
        return self._git_output(["rev-parse", "HEAD"])

    def get_git_path(self, name: str) -> t.Optional[Path]:
        """Resolve a Git metadata path, including worktree-private and common files."""
        try:
            output = self._git_output(["rev-parse", "--git-path", name])
        except OSError:
            return None
        if not output:
            return None
        path = Path(output)
        if not path.is_absolute():
            path = (Path(self.cwd or ".") / path).absolute()
        return path

    def get_shallow_boundary(self) -> t.Optional[set[str]]:
        """Return shallow-boundary SHAs, an empty set if absent, or None if unreadable.

        Let Git locate the file: linked worktrees share the common Git directory's
        shallow file. Relative paths are resolved against the Git subprocess's cwd.
        """
        path = self.get_git_path("shallow")
        if path is None:
            return None
        try:
            content = path.read_text()
        except FileNotFoundError:
            return set()
        except (OSError, UnicodeError):
            return None
        return {line.strip() for line in content.splitlines() if line.strip()}

    def get_upstream_sha(self) -> _GitSubprocessDetails:
        return self._call_git(["rev-parse", "@{upstream}"])

    def get_branch(self) -> str:
        branch = self._git_output(["rev-parse", "--abbrev-ref", "HEAD"], GitTelemetry.GET_BRANCH)
        return "" if branch == "HEAD" else branch

    def get_tag(self) -> str:
        tags = self._git_output(["tag", "--no-column", "--points-at", "HEAD"]).splitlines()
        return tags[0] if len(tags) == 1 else ""

    def get_commit_message(self, commit_sha: t.Optional[str] = None) -> str:
        command = ["show", "-s", "--no-show-signature", "--format=%s"]
        if commit_sha:
            command.append(commit_sha)

        return self._git_output(command)

    def get_user_info(self, commit_sha: t.Optional[str] = None) -> t.Optional[GitUserInfo]:
        command = [
            "show",
            "-s",
            "--no-show-signature",
            "--format=%an%x00%ae%x00%ad%x00%cn%x00%ce%x00%cd",
            "--date=format:%Y-%m-%dT%H:%M:%S%z",
        ]
        if commit_sha:
            command.append(commit_sha)

        output = self._git_output(command)
        if not output:
            return None

        author_name, author_email, author_date, committer_name, committer_email, committer_date = output.split("\0")
        return GitUserInfo(
            author_name=author_name,
            author_email=author_email,
            author_date=author_date,
            committer_name=committer_name,
            committer_email=committer_email,
            committer_date=committer_date,
        )

    def get_workspace_path(self) -> str:
        return self._git_output(["rev-parse", "--show-toplevel"])

    def get_remote_name(self) -> str:
        return self._git_output(["config", "--default", "origin", "--get", "clone.defaultRemoteName"])

    def get_latest_commits(self, commit_sha: t.Optional[str] = None) -> list[str]:
        if commit_sha and not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", commit_sha):
            return []
        command = ["log", "--format=%H", "-n", "1000", '--since="1 month ago"']
        if commit_sha:
            command.extend([commit_sha, "--"])
        output = self._git_output(command, GitTelemetry.GET_LOCAL_COMMITS, local_only=True)
        commits = output.split("\n") if output else []
        if commit_sha and commit_sha.lower() not in output.lower().splitlines():
            selected = self._call_git(["rev-parse", "--verify", commit_sha + "^{commit}"], local_only=True)
            if selected.return_code != 0 or selected.stdout.lower() != commit_sha.lower():
                return []
            commits.insert(0, commit_sha)
        return commits

    def get_filtered_revisions(
        self, excluded_commits: list[str], included_commits: list[str], commit_sha: t.Optional[str] = None
    ) -> list[str]:
        if commit_sha and not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", commit_sha):
            return []
        if commit_sha:
            selected_details = self._call_git(["rev-parse", "--verify", commit_sha + "^{commit}"], local_only=True)
            if selected_details.return_code != 0 or selected_details.stdout.lower() != commit_sha.lower():
                return []
        exclusions = [f"^{sha}" for sha in excluded_commits]
        output = self._git_output(
            [
                "rev-list",
                "--objects",
                "--filter=blob:none",
                '--since="1 month ago"',
                "--no-object-names",
                commit_sha or "HEAD",
                *exclusions,
                *included_commits,
            ],
            GitTelemetry.GET_OBJECTS,
        )
        if not output and not commit_sha:
            return []
        objects = output.splitlines()
        if commit_sha and commit_sha.lower() not in {sha.lower() for sha in excluded_commits + objects}:
            selected = self._git_output(
                ["rev-list", "--objects", "--filter=blob:none", "--no-object-names", "--no-walk=unsorted", commit_sha],
                GitTelemetry.GET_OBJECTS,
            )
            if not selected:
                return []
            objects.extend(selected.splitlines())
        return objects

    def is_shallow_repository(self) -> bool:
        output = self._git_output(["rev-parse", "--is-shallow-repository"], GitTelemetry.CHECK_SHALLOW)
        return output == "true"

    def has_commit(self, commit_sha: str) -> bool:
        """Return whether commit_sha is available in the local repository."""
        return self._call_git(["cat-file", "-e", f"{commit_sha}^{{commit}}"]).return_code == 0

    def _unshallow_lock_path(self) -> t.Optional[Path]:
        """Keep the fetch lock beside the shallow file, which worktrees share."""
        shallow = self.get_git_path("shallow")
        return shallow.with_name(_UNSHALLOW_LOCK_FILENAME) if shallow is not None else None

    @contextlib.contextmanager
    def _unshallow_lock(self) -> t.Iterator[bool]:
        """Acquire a cross-process exclusive lock around unshallow operations.

        Yields True if the lock was acquired or if locking is unavailable
        (no fcntl, no writable .git directory). Yields False only on timeout,
        meaning a peer is still unshallowing; the caller should skip the fetch
        in that case.
        """
        if not _FCNTL_AVAILABLE:
            yield True
            return

        lock_path = self._unshallow_lock_path()
        if lock_path is None:
            yield True
            return

        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            log.debug("Could not create directory for unshallow lock %s: %s", lock_path, e)
            yield True
            return

        try:
            lock_file = open(lock_path, "w")
        except OSError as e:
            log.debug("Could not open unshallow lock %s: %s", lock_path, e)
            yield True
            return

        try:
            deadline = time.monotonic() + _UNSHALLOW_LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        log.debug(
                            "Unshallow lock timeout after %ss, skipping unshallow (peer is unshallowing)",
                            _UNSHALLOW_LOCK_TIMEOUT_SECONDS,
                        )
                        yield False
                        return
                    time.sleep(_UNSHALLOW_LOCK_RETRY_INTERVAL_SECONDS)
                except OSError as e:
                    log.debug("flock on %s failed: %s", lock_path, e)
                    yield True
                    return
            try:
                yield True
            finally:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            lock_file.close()

    def unshallow_repository(
        self,
        refspec: t.Optional[str] = None,
        parent_only: bool = False,
        required_commit: t.Optional[str] = None,
    ) -> _GitSubprocessDetails:
        # If another process (e.g. a parallel xdist worker) has already completed
        # the requested operation, skip the redundant fetch.
        if required_commit and self.has_commit(required_commit):
            log.debug("Required commit is already available, skipping unshallow")
            return _GitSubprocessDetails(stdout="", stderr="", return_code=0, elapsed_seconds=0.0)
        if not self.is_shallow_repository():
            log.debug("Repository is no longer shallow, skipping unshallow")
            return _GitSubprocessDetails(stdout="", stderr="", return_code=0, elapsed_seconds=0.0)

        with self._unshallow_lock() as lock_acquired:
            if not lock_acquired:
                # A peer is still unshallowing; re-check whether the requested
                # work completed while waiting for the lock.
                if required_commit and self.has_commit(required_commit):
                    log.debug("Required commit became available while waiting for lock")
                    return _GitSubprocessDetails(stdout="", stderr="", return_code=0, elapsed_seconds=0.0)
                if not self.is_shallow_repository():
                    log.debug("Repository was unshallowed by peer while waiting for lock")
                    return _GitSubprocessDetails(stdout="", stderr="", return_code=0, elapsed_seconds=0.0)
                log.debug("Unshallow lock timed out, repo is still shallow — returning failure")
                return _GitSubprocessDetails(
                    stdout="", stderr=_UNSHALLOW_LOCK_TIMEOUT_ERROR, return_code=1, elapsed_seconds=0.0
                )

            # Re-check the requested commit and shallowness under the lock to avoid
            # TOCTOU races and redundant fetches by waiting workers.
            if required_commit and self.has_commit(required_commit):
                log.debug("Required commit is no longer missing, skipping unshallow")
                return _GitSubprocessDetails(stdout="", stderr="", return_code=0, elapsed_seconds=0.0)
            if not self.is_shallow_repository():
                log.debug("Repository is no longer shallow (checked under lock), skipping unshallow")
                return _GitSubprocessDetails(stdout="", stderr="", return_code=0, elapsed_seconds=0.0)

            remote_name = self.get_remote_name()
            command = [
                "fetch",
                "--deepen=1" if parent_only else '--shallow-since="1 month ago"',
                "--update-shallow",
                "--filter=blob:none",
                "--recurse-submodules=no",
                "--no-tags",
                remote_name,
            ]
            if refspec:
                command.append(refspec)

            result = self._call_git_with_lock_retry(command, should_retry=self.is_shallow_repository)
            if result.return_code != 0:
                # The retry loop may have aborted because a sibling worker finished
                # the requested work in the meantime; in that case treat the
                # operation as a success.
                if required_commit and self.has_commit(required_commit):
                    log.debug("Required commit became available during retry")
                    return _GitSubprocessDetails(stdout="", stderr="", return_code=0, elapsed_seconds=0.0)
                if not self.is_shallow_repository():
                    log.debug("Repository was unshallowed by another process during retry")
                    return _GitSubprocessDetails(stdout="", stderr="", return_code=0, elapsed_seconds=0.0)
                log.warning("Error unshallowing repo for refspec %s: %s", refspec, result.stderr)
            return result

    def unshallow_repository_to_local_head(self) -> _GitSubprocessDetails:
        return self.unshallow_repository(self.get_commit_sha())

    def unshallow_repository_to_upstream(self) -> _GitSubprocessDetails:
        upstream_sha_result = self.get_upstream_sha()
        upstream_sha = upstream_sha_result.stdout
        if upstream_sha_result.return_code != 0 or not upstream_sha:
            log.warning("Error unshallowing repo to upstream: no upstream sha")
            return upstream_sha_result

        return self.unshallow_repository(upstream_sha)

    def unshallow_repository_to_default(self) -> _GitSubprocessDetails:
        return self.unshallow_repository(None)

    def try_all_unshallow_repository_methods(self, commit_sha: t.Optional[str] = None) -> bool:
        return_code = 0
        sw = StopWatch()
        sw.start()

        try:
            if commit_sha and commit_sha.lower() != self.get_commit_sha().lower():
                result = self.unshallow_repository(refspec=commit_sha)
                return_code = result.return_code
                return result.return_code == 0
            result = self.unshallow_repository_to_local_head()
            if result.return_code == 0:
                return True
            if result.stderr == _UNSHALLOW_LOCK_TIMEOUT_ERROR:
                return_code = result.return_code
                return False

            result = self.unshallow_repository_to_upstream()
            if result.return_code == 0:
                return True
            if result.stderr == _UNSHALLOW_LOCK_TIMEOUT_ERROR:
                return_code = result.return_code
                return False

            result = self.unshallow_repository_to_default()
            if result.return_code == 0:
                return True
            if result.stderr == _UNSHALLOW_LOCK_TIMEOUT_ERROR:
                return_code = result.return_code
                return False

            log.debug("Unshallow failed")
            return_code = result.return_code
            return False

        finally:
            sw.stop()
            if TelemetryAPI._instance is not None:
                TelemetryAPI.get().record_git_command(GitTelemetry.UNSHALLOW, sw.elapsed(), return_code)

    def get_merge_base(self, sha1: str, sha2: str, warn: bool = True) -> str:
        """Return the best common ancestor commit SHA of sha1 and sha2.

        A failing merge-base is usually expected on shallow clones (the required
        commits may simply be missing from the local history), so callers probing
        before an unshallow pass warn=False to keep the log at debug level.
        """
        result = self._call_git(["merge-base", sha1, sha2])
        if result.return_code != 0:
            (log.warning if warn else log.debug)(
                "Error getting merge-base for %s and %s: %s", sha1, sha2, result.stderr
            )
            return ""
        return result.stdout

    def pack_objects(self, revisions: list[str]) -> t.Iterable[Path]:
        base_name = str(random.randint(1, 1000000))  # nosec: B311
        revisions_text = "\n".join(revisions)

        cwd = Path(self.cwd) if self.cwd is not None else Path.cwd()
        temp_dir_base = Path(tempfile.gettempdir())
        if cwd.stat().st_dev != temp_dir_base.stat().st_dev:
            # `git pack-objects` does not work properly when the target is in a different device.
            # In this case, we create the temporary directory in the current directory as a fallback.
            temp_dir_base = cwd

        with tempfile.TemporaryDirectory(dir=temp_dir_base) as output_dir:
            prefix = f"{output_dir}/{base_name}"
            result = self._call_git(["pack-objects", "--compression=9", "--max-pack-size=3m", prefix], revisions_text)

            if TelemetryAPI._instance is not None:
                TelemetryAPI.get().record_git_command(
                    GitTelemetry.PACK_OBJECTS, result.elapsed_seconds, result.return_code
                )

            if result.return_code != 0:
                log.warning("Error calling git pack-objects: %s", result.stderr)
                return None

            for packfile in Path(output_dir).glob(f"{base_name}*.pack"):
                yield packfile


def get_git_tags_from_git_command() -> dict[str, t.Optional[str]]:
    try:
        git = Git()
    except RuntimeError as e:
        log.warning("Error getting git data: %s", e)
        return {}

    branch = git.get_branch()
    tags: dict[str, t.Optional[str]] = {
        GitTag.REPOSITORY_URL: git.get_repository_url(),
        GitTag.COMMIT_SHA: git.get_commit_sha(),
        GitTag.BRANCH: branch,
        GitTag.TAG: git.get_tag() if not branch else None,
        GitTag.COMMIT_MESSAGE: git.get_commit_message(),
    }

    if tags.get(GitTag.COMMIT_SHA) and (root := git.get_workspace_path()):
        tags[GitTag.CHECKOUT_ROOT] = root

    if user_info := git.get_user_info():
        tags.update(
            {
                GitTag.COMMIT_AUTHOR_NAME: user_info.author_name,
                GitTag.COMMIT_AUTHOR_EMAIL: user_info.author_email,
                GitTag.COMMIT_AUTHOR_DATE: user_info.author_date,
                GitTag.COMMIT_COMMITTER_NAME: user_info.committer_name,
                GitTag.COMMIT_COMMITTER_EMAIL: user_info.committer_email,
                GitTag.COMMIT_COMMITTER_DATE: user_info.committer_date,
            }
        )

    return tags


def get_git_head_tags_from_git_command(head_sha: str, allow_fetch: bool = True) -> dict[str, t.Optional[str]]:
    try:
        git = Git()
    except RuntimeError as e:
        log.warning("Error getting git data: %s", e)
        return {}

    if not git.has_commit(head_sha):
        if not allow_fetch:
            # Git network access is disabled (DD_CIVISIBILITY_GIT_UPLOAD_ENABLED/
            # DD_CIVISIBILITY_GIT_UNSHALLOW_ENABLED): without the deepen fetch the
            # head metadata is unavailable, and querying it would only produce
            # noisy warnings from failing git commands.
            log.debug("Skipping metadata fetch for %s (git fetch disabled)", head_sha)
            return {}
        git.unshallow_repository(parent_only=True, required_commit=head_sha)

    tags: dict[str, t.Optional[str]] = {
        GitTag.COMMIT_HEAD_MESSAGE: git.get_commit_message(head_sha),
    }

    if user_info := git.get_user_info(head_sha):
        tags.update(
            {
                GitTag.COMMIT_HEAD_AUTHOR_NAME: user_info.author_name,
                GitTag.COMMIT_HEAD_AUTHOR_EMAIL: user_info.author_email,
                GitTag.COMMIT_HEAD_AUTHOR_DATE: user_info.author_date,
                GitTag.COMMIT_HEAD_COMMITTER_NAME: user_info.committer_name,
                GitTag.COMMIT_HEAD_COMMITTER_EMAIL: user_info.committer_email,
                GitTag.COMMIT_HEAD_COMMITTER_DATE: user_info.committer_date,
            }
        )

    return tags


def get_workspace_path() -> Path:
    try:
        return Path(Git().get_workspace_path()).absolute()
    except RuntimeError:
        return Path.cwd()


_RE_REFS = re.compile(r"^refs/(heads/)?")
_RE_ORIGIN = re.compile(r"^origin/")
_RE_TAGS = re.compile(r"^tags/")


def normalize_ref(name: t.Optional[str]) -> t.Optional[str]:
    return _RE_TAGS.sub("", _RE_ORIGIN.sub("", _RE_REFS.sub("", name))) if name is not None else None


def is_ref_a_tag(ref: t.Optional[str]) -> bool:
    return "tags/" in ref if ref else False


def get_git_tags_from_dd_variables(env: t.MutableMapping[str, str]) -> dict[str, t.Optional[str]]:
    """Extract git commit metadata from user-provided env vars."""
    branch = normalize_ref(env.get("DD_GIT_BRANCH"))
    tag = normalize_ref(env.get("DD_GIT_TAG"))

    # if DD_GIT_BRANCH is a tag, we associate its value to TAG instead of BRANCH
    if is_ref_a_tag(env.get("DD_GIT_BRANCH")):
        tag = branch
        branch = None

    tags: dict[str, t.Optional[str]] = {
        GitTag.REPOSITORY_URL: env.get("_CI_DD_GIT_REPOSITORY_URL") or env.get("DD_GIT_REPOSITORY_URL"),
        GitTag.COMMIT_SHA: env.get("DD_GIT_COMMIT_SHA"),
        GitTag.BRANCH: branch,
        GitTag.PULL_REQUEST_BASE_BRANCH: normalize_ref(env.get("DD_GIT_PULL_REQUEST_BASE_BRANCH")),
        GitTag.PULL_REQUEST_BASE_BRANCH_SHA: env.get("DD_GIT_PULL_REQUEST_BASE_BRANCH_SHA"),
        GitTag.TAG: tag,
        GitTag.COMMIT_MESSAGE: env.get("DD_GIT_COMMIT_MESSAGE"),
        GitTag.COMMIT_AUTHOR_DATE: env.get("DD_GIT_COMMIT_AUTHOR_DATE"),
        GitTag.COMMIT_AUTHOR_EMAIL: env.get("DD_GIT_COMMIT_AUTHOR_EMAIL"),
        GitTag.COMMIT_AUTHOR_NAME: env.get("DD_GIT_COMMIT_AUTHOR_NAME"),
        GitTag.COMMIT_COMMITTER_DATE: env.get("DD_GIT_COMMIT_COMMITTER_DATE"),
        GitTag.COMMIT_COMMITTER_EMAIL: env.get("DD_GIT_COMMIT_COMMITTER_EMAIL"),
        GitTag.COMMIT_COMMITTER_NAME: env.get("DD_GIT_COMMIT_COMMITTER_NAME"),
    }

    return tags
