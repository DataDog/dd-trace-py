"""Tests for ddtrace.testing.internal.git module."""

import contextlib
import time
from typing import Optional
from unittest.mock import Mock
from unittest.mock import patch

import pytest

from ddtrace.testing.internal.git import Git
from ddtrace.testing.internal.git import GitTag
from ddtrace.testing.internal.git import GitUserInfo
from ddtrace.testing.internal.git import _GitSubprocessDetails
from ddtrace.testing.internal.git import _is_git_lock_error
from ddtrace.testing.internal.git import get_git_head_tags_from_git_command
from ddtrace.testing.internal.git import get_git_tags_from_git_command
from ddtrace.testing.internal.telemetry import GitTelemetry


_LOCK_STDERR = "fatal: Unable to create '/repo/.git/shallow.lock': File exists."
_CANNOT_LOCK_REF_STDERR = (
    "error: cannot lock ref 'refs/remotes/origin/feature-branch': "
    "is at 694efff54fd2ef7c2b09522a4627ebcd97fc5d69 but expected "
    "8c8c6636710f27d200e0d036a518b360542d1c82"
)
_SHALLOW_FILE_CHANGED_STDERR = "fatal: shallow file has changed since we read it"


class TestGitTag:
    """Tests for GitTag constants."""

    def test_git_tag_constants(self) -> None:
        """Test that GitTag constants are correctly defined."""
        assert GitTag.REPOSITORY_URL == "git.repository_url"
        assert GitTag.COMMIT_SHA == "git.commit.sha"
        assert GitTag.BRANCH == "git.branch"
        assert GitTag.COMMIT_MESSAGE == "git.commit.message"
        assert GitTag.COMMIT_AUTHOR_NAME == "git.commit.author.name"
        assert GitTag.COMMIT_AUTHOR_EMAIL == "git.commit.author.email"
        assert GitTag.COMMIT_AUTHOR_DATE == "git.commit.author.date"
        assert GitTag.COMMIT_COMMITTER_NAME == "git.commit.committer.name"
        assert GitTag.COMMIT_COMMITTER_EMAIL == "git.commit.committer.email"
        assert GitTag.COMMIT_COMMITTER_DATE == "git.commit.committer.date"

    def test_git_tag_constants_unique(self) -> None:
        """Test that all GitTag constants are unique."""
        constants = [
            GitTag.REPOSITORY_URL,
            GitTag.COMMIT_SHA,
            GitTag.BRANCH,
            GitTag.COMMIT_MESSAGE,
            GitTag.COMMIT_AUTHOR_NAME,
            GitTag.COMMIT_AUTHOR_EMAIL,
            GitTag.COMMIT_AUTHOR_DATE,
            GitTag.COMMIT_COMMITTER_NAME,
            GitTag.COMMIT_COMMITTER_EMAIL,
            GitTag.COMMIT_COMMITTER_DATE,
        ]

        # All constants should be unique
        assert len(constants) == len(set(constants)), "GitTag constants are not unique"


class TestGitSubprocessDetails:
    """Tests for _GitSubprocessDetails dataclass."""

    def test_git_subprocess_details_creation(self) -> None:
        """Test that _GitSubprocessDetails can be created with required fields."""
        details = _GitSubprocessDetails(stdout="output", stderr="error", return_code=0, elapsed_seconds=0.0)

        assert details.stdout == "output"
        assert details.stderr == "error"
        assert details.return_code == 0
        assert details.elapsed_seconds == 0.0


class TestGit:
    """Tests for Git class."""

    @patch("shutil.which")
    def test_git_init_with_cwd(self, mock_which: Mock) -> None:
        """Test Git initialization with custom working directory."""
        mock_which.return_value = "/usr/bin/git"

        git = Git(cwd="/custom/path")
        assert git.git_command == "/usr/bin/git"
        assert git.cwd == "/custom/path"

    @patch("shutil.which")
    def test_git_init_git_not_found(self, mock_which: Mock) -> None:
        """Test Git initialization when git command is not found."""
        mock_which.return_value = None

        with pytest.raises(RuntimeError, match="`git` command not found"):
            Git()

    @patch("shutil.which")
    def test_get_repository_url(self, mock_which: Mock) -> None:
        """Test get_repository_url method."""
        mock_which.return_value = "/usr/bin/git"

        git = Git()
        with patch.object(git, "_git_output", return_value="https://github.com/user/repo.git") as mock_git_output:
            result = git.get_repository_url()

        assert result == "https://github.com/user/repo.git"
        mock_git_output.assert_called_once_with(["ls-remote", "--get-url"], GitTelemetry.GET_REPOSITORY)

    @patch("shutil.which")
    def test_get_commit_sha(self, mock_which: Mock) -> None:
        """Test get_commit_sha method."""
        mock_which.return_value = "/usr/bin/git"

        git = Git()
        with patch.object(git, "_git_output", return_value="abc123def456") as mock_git_output:
            result = git.get_commit_sha()

        assert result == "abc123def456"
        mock_git_output.assert_called_once_with(["rev-parse", "HEAD"])

    @patch("shutil.which")
    def test_get_branch(self, mock_which: Mock) -> None:
        """Test get_branch method."""
        mock_which.return_value = "/usr/bin/git"

        git = Git()
        with patch.object(git, "_git_output", return_value="main") as mock_git_output:
            result = git.get_branch()

        assert result == "main"
        mock_git_output.assert_called_once_with(["rev-parse", "--abbrev-ref", "HEAD"], GitTelemetry.GET_BRANCH)

    @pytest.mark.parametrize("output,expected", [("", ""), ("v1.0", "v1.0"), ("latest\nv1.0", "")])
    @patch("shutil.which", return_value="/usr/bin/git")
    def test_get_tag_is_unambiguous(self, mock_which: Mock, output: str, expected: str) -> None:
        git = Git()
        with patch.object(git, "_git_output", return_value=output):
            assert git.get_tag() == expected

    @patch("shutil.which")
    def test_get_commit_message(self, mock_which: Mock) -> None:
        """Test get_commit_message method."""
        mock_which.return_value = "/usr/bin/git"

        git = Git()
        with patch.object(git, "_git_output", return_value="Initial commit") as mock_git_output:
            result = git.get_commit_message()

        assert result == "Initial commit"
        mock_git_output.assert_called_once_with(["show", "-s", "--no-show-signature", "--format=%s"])

    @pytest.mark.parametrize("author_name", ["John Doe", "John, Doe", "John|||Doe"])
    @patch("shutil.which")
    def test_get_user_info_success(self, mock_which: Mock, author_name: str) -> None:
        """Test get_user_info method with valid output."""
        mock_which.return_value = "/usr/bin/git"

        git = Git()
        mock_output = "\0".join(
            (
                author_name,
                "john@example.com",
                "2023-01-01T12:00:00+0000",
                "Jane Committer",
                "jane@example.com",
                "2023-01-01T12:30:00+0000",
            )
        )

        with patch.object(git, "_git_output", return_value=mock_output):
            result = git.get_user_info()

        expected = GitUserInfo(
            author_name=author_name,
            author_email="john@example.com",
            author_date="2023-01-01T12:00:00+0000",
            committer_name="Jane Committer",
            committer_email="jane@example.com",
            committer_date="2023-01-01T12:30:00+0000",
        )
        assert result == expected

    @patch("shutil.which")
    def test_get_user_info_no_output(self, mock_which: Mock) -> None:
        """Test get_user_info method with no output."""
        mock_which.return_value = "/usr/bin/git"

        git = Git()
        with patch.object(git, "_git_output", return_value=""):
            result = git.get_user_info()

        assert result is None

    @patch("shutil.which")
    def test_get_workspace_path(self, mock_which: Mock) -> None:
        """Test get_workspace_path method."""
        mock_which.return_value = "/usr/bin/git"

        git = Git()
        with patch.object(git, "_git_output", return_value="/path/to/repo") as mock_git_output:
            result = git.get_workspace_path()

        assert result == "/path/to/repo"
        mock_git_output.assert_called_once_with(["rev-parse", "--show-toplevel"])

    @patch("shutil.which")
    def test_get_latest_commits_success(self, mock_which: Mock) -> None:
        """Test get_latest_commits method with commits."""
        mock_which.return_value = "/usr/bin/git"

        git = Git()
        mock_output = "abc123\ndef456\nghi789"

        with patch.object(git, "_git_output", return_value=mock_output) as mock_git_output:
            result = git.get_latest_commits()

        assert result == ["abc123", "def456", "ghi789"]
        mock_git_output.assert_called_once_with(
            ["log", "--format=%H", "-n", "1000", '--since="1 month ago"'],
            GitTelemetry.GET_LOCAL_COMMITS,
            local_only=True,
        )

    @patch("shutil.which")
    def test_get_latest_commits_no_output(self, mock_which: Mock) -> None:
        """Test get_latest_commits method with no commits."""
        mock_which.return_value = "/usr/bin/git"

        git = Git()
        with patch.object(git, "_git_output", return_value=""):
            result = git.get_latest_commits()

        assert result == []

    @patch("shutil.which")
    def test_get_filtered_revisions(self, mock_which: Mock) -> None:
        """Test get_filtered_revisions method."""
        mock_which.return_value = "/usr/bin/git"

        git = Git()
        mock_output = "commit1\ncommit2\ncommit3"
        excluded = ["exclude1", "exclude2"]
        included = ["include1"]

        with patch.object(git, "_git_output", return_value=mock_output) as mock_git_output:
            result = git.get_filtered_revisions(excluded, included)

        assert result == ["commit1", "commit2", "commit3"]
        mock_git_output.assert_called_once_with(
            [
                "rev-list",
                "--objects",
                "--filter=blob:none",
                '--since="1 month ago"',
                "--no-object-names",
                "HEAD",
                "^exclude1",
                "^exclude2",
                "include1",
            ],
            GitTelemetry.GET_OBJECTS,
        )


class TestGetGitTags:
    """Tests for get_git_tags_from_git_command function."""

    @pytest.mark.parametrize("branch,tag", [("main", None), ("", "v1.0")])
    @patch("ddtrace.testing.internal.git.Git")
    def test_get_git_tags_success(self, mock_git_class: Mock, branch: str, tag: Optional[str]) -> None:
        """Test get_git_tags_from_git_command with successful Git operations."""
        mock_git = Mock()
        mock_git.get_repository_url.return_value = "https://github.com/user/repo.git"
        mock_git.get_commit_sha.return_value = "abc123"
        mock_git.get_branch.return_value = branch
        mock_git.get_tag.return_value = "v1.0"
        mock_git.get_commit_message.return_value = "Test commit"
        mock_git.get_workspace_path.return_value = "/checkout"
        mock_git.get_user_info.return_value = GitUserInfo(
            author_name="John Doe",
            author_email="john@example.com",
            author_date="2023-01-01T12:00:00+0000",
            committer_name="Jane Committer",
            committer_email="jane@example.com",
            committer_date="2023-01-01T12:30:00+0000",
        )
        mock_git_class.return_value = mock_git

        result = get_git_tags_from_git_command()

        expected = {
            GitTag.CHECKOUT_ROOT: "/checkout",
            GitTag.REPOSITORY_URL: "https://github.com/user/repo.git",
            GitTag.COMMIT_SHA: "abc123",
            GitTag.BRANCH: branch,
            GitTag.TAG: tag,
            GitTag.COMMIT_MESSAGE: "Test commit",
            GitTag.COMMIT_AUTHOR_NAME: "John Doe",
            GitTag.COMMIT_AUTHOR_EMAIL: "john@example.com",
            GitTag.COMMIT_AUTHOR_DATE: "2023-01-01T12:00:00+0000",
            GitTag.COMMIT_COMMITTER_NAME: "Jane Committer",
            GitTag.COMMIT_COMMITTER_EMAIL: "jane@example.com",
            GitTag.COMMIT_COMMITTER_DATE: "2023-01-01T12:30:00+0000",
        }
        assert result == expected

    @patch("ddtrace.testing.internal.git.Git")
    @patch("ddtrace.testing.internal.git.log")
    def test_get_git_tags_git_not_available(self, mock_log: Mock, mock_git_class: Mock) -> None:
        """Test get_git_tags_from_git_command when Git is not available."""
        mock_git_class.side_effect = RuntimeError("git command not found")

        result = get_git_tags_from_git_command()

        assert result == {}
        mock_log.warning.assert_called_once_with("Error getting git data: %s", mock_git_class.side_effect)

    @patch("ddtrace.testing.internal.git.Git")
    def test_get_git_head_tags_success(self, mock_git_class: Mock) -> None:
        """Test get_git_head_tags_from_git_command with successful Git operations."""
        mock_parent_user = GitUserInfo(
            author_name="Parent Doe",
            author_email="parent@example.com",
            author_date="2020-01-01T12:00:00+0000",
            committer_name="Parent Committer",
            committer_email="parent@committer.com",
            committer_date="2020-01-01T12:30:00+0000",
        )

        mock_user = GitUserInfo(
            author_name="John Doe",
            author_email="john@example.com",
            author_date="2023-01-01T12:00:00+0000",
            committer_name="Jane Committer",
            committer_email="jane@example.com",
            committer_date="2023-01-01T12:30:00+0000",
        )

        mock_git = Mock()
        mock_git.get_repository_url.return_value = "https://github.com/user/repo.git"
        mock_git.get_commit_sha.return_value = "abc123"
        mock_git.get_branch.return_value = "main"
        mock_git.get_commit_message.side_effect = lambda sha=None: "Parent commit" if sha else "Test commit"
        mock_git.get_user_info.side_effect = lambda sha=None: mock_parent_user if sha else mock_user
        mock_git.has_commit.return_value = False
        mock_git_class.return_value = mock_git

        result = get_git_head_tags_from_git_command("parent-sha")

        mock_git.unshallow_repository.assert_called_once_with(parent_only=True, required_commit="parent-sha")

        expected = {
            GitTag.COMMIT_HEAD_MESSAGE: "Parent commit",
            GitTag.COMMIT_HEAD_AUTHOR_NAME: "Parent Doe",
            GitTag.COMMIT_HEAD_AUTHOR_EMAIL: "parent@example.com",
            GitTag.COMMIT_HEAD_AUTHOR_DATE: "2020-01-01T12:00:00+0000",
            GitTag.COMMIT_HEAD_COMMITTER_NAME: "Parent Committer",
            GitTag.COMMIT_HEAD_COMMITTER_EMAIL: "parent@committer.com",
            GitTag.COMMIT_HEAD_COMMITTER_DATE: "2020-01-01T12:30:00+0000",
        }
        assert result == expected

    @patch("ddtrace.testing.internal.git.Git")
    def test_get_git_head_tags_with_no_user_info_available(self, mock_git_class: Mock) -> None:
        """Test get_git_head_tags_from_git_command with no user info available."""
        mock_git = Mock()
        mock_git.get_repository_url.return_value = "https://github.com/user/repo.git"
        mock_git.get_commit_sha.return_value = "abc123"
        mock_git.get_branch.return_value = "main"
        mock_git.get_commit_message.side_effect = lambda sha=None: "Parent commit" if sha else "Test commit"
        mock_git.get_user_info.return_value = None
        mock_git.has_commit.return_value = False
        mock_git_class.return_value = mock_git

        result = get_git_head_tags_from_git_command("parent-sha")

        expected = {
            GitTag.COMMIT_HEAD_MESSAGE: "Parent commit",
        }
        assert result == expected

    @patch("ddtrace.testing.internal.git.Git")
    def test_get_git_head_tags_skips_unshallow_when_head_commit_is_available(self, mock_git_class: Mock) -> None:
        mock_git = Mock()
        mock_git.has_commit.return_value = True
        mock_git.get_commit_message.return_value = "Head commit"
        mock_git.get_user_info.return_value = None
        mock_git_class.return_value = mock_git

        result = get_git_head_tags_from_git_command("head-sha")

        assert result == {GitTag.COMMIT_HEAD_MESSAGE: "Head commit"}
        mock_git.unshallow_repository.assert_not_called()

    @patch("ddtrace.testing.internal.git.Git")
    def test_get_git_head_tags_skips_fetch_when_disallowed(self, mock_git_class: Mock) -> None:
        """allow_fetch=False never deepens the clone, even when the head commit is missing locally.

        Without the fetch the head metadata is unavailable, so the function returns
        early instead of issuing git commands that would only produce warnings.
        """
        mock_git = Mock()
        mock_git.has_commit.return_value = False
        mock_git_class.return_value = mock_git

        result = get_git_head_tags_from_git_command("head-sha", allow_fetch=False)

        assert result == {}
        mock_git.unshallow_repository.assert_not_called()
        mock_git.get_commit_message.assert_not_called()
        mock_git.get_user_info.assert_not_called()

    @patch("ddtrace.testing.internal.git.Git")
    def test_get_git_head_tags_fetches_when_allowed(self, mock_git_class: Mock) -> None:
        """The default (allow_fetch=True) keeps the deepen fetch for a missing head commit."""
        mock_git = Mock()
        mock_git.has_commit.return_value = False
        mock_git.get_commit_message.return_value = "Head commit"
        mock_git.get_user_info.return_value = None
        mock_git_class.return_value = mock_git

        result = get_git_head_tags_from_git_command("head-sha")

        mock_git.unshallow_repository.assert_called_once_with(parent_only=True, required_commit="head-sha")
        assert result == {GitTag.COMMIT_HEAD_MESSAGE: "Head commit"}


class TestGitUnshallow:
    """Tests for git unshallow logic."""

    @pytest.mark.parametrize("return_code", [0, 1])
    def test_git_unshallow_repository(self, return_code: int) -> None:
        with (
            patch(
                "ddtrace.testing.internal.git.Git._call_git",
                return_value=_GitSubprocessDetails(stdout="", stderr="", return_code=return_code, elapsed_seconds=0.0),
            ) as call_git_mock,
            patch("ddtrace.testing.internal.git.Git.get_remote_name", return_value="some-remote"),
            patch("ddtrace.testing.internal.git.Git.is_shallow_repository", return_value=True),
            patch("ddtrace.testing.internal.git.Git._unshallow_lock"),
        ):
            result = Git().unshallow_repository("some-sha")

        assert result.return_code == return_code

        assert call_git_mock.call_count == 1
        git_command = call_git_mock.call_args[0][0]
        assert git_command == [
            "fetch",
            '--shallow-since="1 month ago"',
            "--update-shallow",
            "--filter=blob:none",
            "--recurse-submodules=no",
            "--no-tags",
            "some-remote",
            "some-sha",
        ]

    @pytest.mark.parametrize("return_code", [0, 1])
    def test_git_unshallow_repository_parent_only(self, return_code: int) -> None:
        with (
            patch(
                "ddtrace.testing.internal.git.Git._call_git",
                return_value=_GitSubprocessDetails(stdout="", stderr="", return_code=return_code, elapsed_seconds=0.0),
            ) as call_git_mock,
            patch("ddtrace.testing.internal.git.Git.get_remote_name", return_value="some-remote"),
            patch("ddtrace.testing.internal.git.Git.is_shallow_repository", return_value=True),
            patch("ddtrace.testing.internal.git.Git._unshallow_lock"),
        ):
            result = Git().unshallow_repository(parent_only=True)

        assert result.return_code == return_code

        assert call_git_mock.call_count == 1
        git_command = call_git_mock.call_args[0][0]
        assert git_command == [
            "fetch",
            "--deepen=1",
            "--update-shallow",
            "--filter=blob:none",
            "--recurse-submodules=no",
            "--no-tags",
            "some-remote",
        ]

    @pytest.mark.parametrize("return_code", [0, 1])
    def test_git_unshallow_repository_to_local_head(self, return_code: int) -> None:
        with (
            patch(
                "ddtrace.testing.internal.git.Git._call_git",
                return_value=_GitSubprocessDetails(stdout="", stderr="", return_code=return_code, elapsed_seconds=0.0),
            ) as call_git_mock,
            patch("ddtrace.testing.internal.git.Git.get_remote_name", return_value="some-remote"),
            patch("ddtrace.testing.internal.git.Git.get_commit_sha", return_value="head-sha"),
            patch("ddtrace.testing.internal.git.Git.is_shallow_repository", return_value=True),
            patch("ddtrace.testing.internal.git.Git._unshallow_lock"),
        ):
            result = Git().unshallow_repository_to_local_head()

        assert result.return_code == return_code

        assert call_git_mock.call_count == 1
        git_command = call_git_mock.call_args[0][0]
        assert git_command == [
            "fetch",
            '--shallow-since="1 month ago"',
            "--update-shallow",
            "--filter=blob:none",
            "--recurse-submodules=no",
            "--no-tags",
            "some-remote",
            "head-sha",
        ]

    @pytest.mark.parametrize("return_code", [0, 1])
    def test_git_unshallow_repository_to_upstream(self, return_code: int) -> None:
        with (
            patch(
                "ddtrace.testing.internal.git.Git._call_git",
                return_value=_GitSubprocessDetails(stdout="", stderr="", return_code=return_code, elapsed_seconds=0.0),
            ) as call_git_mock,
            patch("ddtrace.testing.internal.git.Git.get_remote_name", return_value="some-remote"),
            patch(
                "ddtrace.testing.internal.git.Git.get_upstream_sha",
                return_value=_GitSubprocessDetails(
                    stdout="upstream-sha", stderr="", return_code=0, elapsed_seconds=0.0
                ),
            ),
            patch("ddtrace.testing.internal.git.Git.is_shallow_repository", return_value=True),
            patch("ddtrace.testing.internal.git.Git._unshallow_lock"),
        ):
            result = Git().unshallow_repository_to_upstream()

        assert result.return_code == return_code

        assert call_git_mock.call_count == 1
        git_command = call_git_mock.call_args[0][0]
        assert git_command == [
            "fetch",
            '--shallow-since="1 month ago"',
            "--update-shallow",
            "--filter=blob:none",
            "--recurse-submodules=no",
            "--no-tags",
            "some-remote",
            "upstream-sha",
        ]

    def test_git_try_all_unshallow_methods_1st_suceeds(self) -> None:
        call_git_results = [
            _GitSubprocessDetails(stdout="", stderr="", return_code=0, elapsed_seconds=0.0),
        ]

        with (
            patch("ddtrace.testing.internal.git.Git._call_git", side_effect=call_git_results) as call_git_mock,
            patch("ddtrace.testing.internal.git.Git.get_remote_name", return_value="some-remote"),
            patch("ddtrace.testing.internal.git.Git.get_commit_sha", return_value="head-sha"),
            patch(
                "ddtrace.testing.internal.git.Git.get_upstream_sha",
                return_value=_GitSubprocessDetails(
                    stdout="upstream-sha", stderr="", return_code=0, elapsed_seconds=0.0
                ),
            ),
            patch("ddtrace.testing.internal.git.Git.is_shallow_repository", return_value=True),
            patch("ddtrace.testing.internal.git.Git._unshallow_lock"),
        ):
            result = Git().try_all_unshallow_repository_methods()

        assert result

        git_commands = [call_args[0][0] for call_args in call_git_mock.call_args_list]
        assert git_commands == [
            [
                "fetch",
                '--shallow-since="1 month ago"',
                "--update-shallow",
                "--filter=blob:none",
                "--recurse-submodules=no",
                "--no-tags",
                "some-remote",
                "head-sha",
            ]
        ]

    def test_git_try_all_unshallow_methods_2nd_suceeds(self) -> None:
        call_git_results = [
            _GitSubprocessDetails(stdout="", stderr="", return_code=1, elapsed_seconds=0.0),
            _GitSubprocessDetails(stdout="", stderr="", return_code=0, elapsed_seconds=0.0),
        ]

        with (
            patch("ddtrace.testing.internal.git.Git._call_git", side_effect=call_git_results) as call_git_mock,
            patch("ddtrace.testing.internal.git.Git.get_remote_name", return_value="some-remote"),
            patch("ddtrace.testing.internal.git.Git.get_commit_sha", return_value="head-sha"),
            patch(
                "ddtrace.testing.internal.git.Git.get_upstream_sha",
                return_value=_GitSubprocessDetails(
                    stdout="upstream-sha", stderr="", return_code=0, elapsed_seconds=0.0
                ),
            ),
            patch("ddtrace.testing.internal.git.Git.is_shallow_repository", return_value=True),
            patch("ddtrace.testing.internal.git.Git._unshallow_lock"),
        ):
            result = Git().try_all_unshallow_repository_methods()

        assert result

        git_commands = [call_args[0][0] for call_args in call_git_mock.call_args_list]
        assert git_commands == [
            [
                "fetch",
                '--shallow-since="1 month ago"',
                "--update-shallow",
                "--filter=blob:none",
                "--recurse-submodules=no",
                "--no-tags",
                "some-remote",
                "head-sha",
            ],
            [
                "fetch",
                '--shallow-since="1 month ago"',
                "--update-shallow",
                "--filter=blob:none",
                "--recurse-submodules=no",
                "--no-tags",
                "some-remote",
                "upstream-sha",
            ],
        ]

    def test_git_try_all_unshallow_methods_3rd_suceeds(self) -> None:
        call_git_results = [
            _GitSubprocessDetails(stdout="", stderr="", return_code=1, elapsed_seconds=0.0),
            _GitSubprocessDetails(stdout="", stderr="", return_code=1, elapsed_seconds=0.0),
            _GitSubprocessDetails(stdout="", stderr="", return_code=0, elapsed_seconds=0.0),
        ]

        with (
            patch("ddtrace.testing.internal.git.Git._call_git", side_effect=call_git_results) as call_git_mock,
            patch("ddtrace.testing.internal.git.Git.get_remote_name", return_value="some-remote"),
            patch("ddtrace.testing.internal.git.Git.get_commit_sha", return_value="head-sha"),
            patch(
                "ddtrace.testing.internal.git.Git.get_upstream_sha",
                return_value=_GitSubprocessDetails(
                    stdout="upstream-sha", stderr="", return_code=0, elapsed_seconds=0.0
                ),
            ),
            patch("ddtrace.testing.internal.git.Git.is_shallow_repository", return_value=True),
            patch("ddtrace.testing.internal.git.Git._unshallow_lock"),
        ):
            result = Git().try_all_unshallow_repository_methods()

        assert result

        git_commands = [call_args[0][0] for call_args in call_git_mock.call_args_list]
        assert git_commands == [
            [
                "fetch",
                '--shallow-since="1 month ago"',
                "--update-shallow",
                "--filter=blob:none",
                "--recurse-submodules=no",
                "--no-tags",
                "some-remote",
                "head-sha",
            ],
            [
                "fetch",
                '--shallow-since="1 month ago"',
                "--update-shallow",
                "--filter=blob:none",
                "--recurse-submodules=no",
                "--no-tags",
                "some-remote",
                "upstream-sha",
            ],
            [
                "fetch",
                '--shallow-since="1 month ago"',
                "--update-shallow",
                "--filter=blob:none",
                "--recurse-submodules=no",
                "--no-tags",
                "some-remote",
            ],
        ]

    def test_git_try_all_unshallow_methods_all_fail(self) -> None:
        call_git_results = [
            _GitSubprocessDetails(stdout="", stderr="", return_code=1, elapsed_seconds=0.0),
            _GitSubprocessDetails(stdout="", stderr="", return_code=1, elapsed_seconds=0.0),
            _GitSubprocessDetails(stdout="", stderr="", return_code=1, elapsed_seconds=0.0),
        ]

        with (
            patch("ddtrace.testing.internal.git.Git._call_git", side_effect=call_git_results) as call_git_mock,
            patch("ddtrace.testing.internal.git.Git.get_remote_name", return_value="some-remote"),
            patch("ddtrace.testing.internal.git.Git.get_commit_sha", return_value="head-sha"),
            patch(
                "ddtrace.testing.internal.git.Git.get_upstream_sha",
                return_value=_GitSubprocessDetails(
                    stdout="upstream-sha", stderr="", return_code=0, elapsed_seconds=0.0
                ),
            ),
            patch("ddtrace.testing.internal.git.Git.is_shallow_repository", return_value=True),
            patch("ddtrace.testing.internal.git.Git._unshallow_lock"),
        ):
            result = Git().try_all_unshallow_repository_methods()

        assert not result

        git_commands = [call_args[0][0] for call_args in call_git_mock.call_args_list]
        assert git_commands == [
            [
                "fetch",
                '--shallow-since="1 month ago"',
                "--update-shallow",
                "--filter=blob:none",
                "--recurse-submodules=no",
                "--no-tags",
                "some-remote",
                "head-sha",
            ],
            [
                "fetch",
                '--shallow-since="1 month ago"',
                "--update-shallow",
                "--filter=blob:none",
                "--recurse-submodules=no",
                "--no-tags",
                "some-remote",
                "upstream-sha",
            ],
            [
                "fetch",
                '--shallow-since="1 month ago"',
                "--update-shallow",
                "--filter=blob:none",
                "--recurse-submodules=no",
                "--no-tags",
                "some-remote",
            ],
        ]

    def test_git_try_all_unshallow_methods_stops_after_lock_timeout(self) -> None:
        timeout = _GitSubprocessDetails(stdout="", stderr="unshallow lock timeout", return_code=1, elapsed_seconds=0.0)

        with (
            patch.object(Git, "unshallow_repository_to_local_head", return_value=timeout) as local_head,
            patch.object(Git, "unshallow_repository_to_upstream") as upstream,
            patch.object(Git, "unshallow_repository_to_default") as default,
        ):
            result = Git().try_all_unshallow_repository_methods()

        assert not result
        local_head.assert_called_once()
        upstream.assert_not_called()
        default.assert_not_called()


class TestGitLockRetry:
    """Tests for _call_git_with_lock_retry and the commands that use it."""

    @patch("shutil.which")
    def test_no_retry_on_success(self, mock_which: Mock) -> None:
        """A successful first call returns immediately without retrying."""
        mock_which.return_value = "/usr/bin/git"
        success = _GitSubprocessDetails(stdout="abc123", stderr="", return_code=0, elapsed_seconds=0.0)

        with (
            patch("ddtrace.testing.internal.git.Git._call_git", return_value=success) as mock_call,
            patch("time.sleep") as mock_sleep,
        ):
            result = Git()._call_git_with_lock_retry(["merge-base", "sha1", "sha2"])

        assert result.return_code == 0
        assert result.stdout == "abc123"
        mock_call.assert_called_once()
        mock_sleep.assert_not_called()

    @patch("shutil.which")
    def test_no_retry_on_non_lock_error(self, mock_which: Mock) -> None:
        """A non-lock error is returned immediately without retrying."""
        mock_which.return_value = "/usr/bin/git"
        failure = _GitSubprocessDetails(
            stdout="", stderr="fatal: not a git repository", return_code=128, elapsed_seconds=0.0
        )

        with (
            patch("ddtrace.testing.internal.git.Git._call_git", return_value=failure) as mock_call,
            patch("time.sleep") as mock_sleep,
        ):
            result = Git()._call_git_with_lock_retry(["rev-parse", "HEAD"])

        assert result.return_code == 128
        mock_call.assert_called_once()
        mock_sleep.assert_not_called()

    @patch("shutil.which")
    def test_retry_on_lock_error_then_succeed(self, mock_which: Mock) -> None:
        """A lock-contention failure is retried and succeeds on the next attempt."""
        mock_which.return_value = "/usr/bin/git"
        lock_failure = _GitSubprocessDetails(stdout="", stderr=_LOCK_STDERR, return_code=128, elapsed_seconds=0.0)
        success = _GitSubprocessDetails(stdout="", stderr="", return_code=0, elapsed_seconds=0.0)

        with (
            patch("ddtrace.testing.internal.git.Git._call_git", side_effect=[lock_failure, success]) as mock_call,
            patch("time.sleep") as mock_sleep,
        ):
            result = Git()._call_git_with_lock_retry(["fetch", "--update-shallow"])

        assert result.return_code == 0
        assert mock_call.call_count == 2
        mock_sleep.assert_called_once()

    @patch("shutil.which")
    def test_retry_exhausted_returns_last_failure(self, mock_which: Mock) -> None:
        """After _LOCK_MAX_RETRIES attempts the final failure result is returned."""
        mock_which.return_value = "/usr/bin/git"
        lock_failure = _GitSubprocessDetails(stdout="", stderr=_LOCK_STDERR, return_code=128, elapsed_seconds=0.0)

        import ddtrace.testing.internal.git as git_module

        with (
            patch(
                "ddtrace.testing.internal.git.Git._call_git",
                side_effect=[lock_failure] * (git_module._LOCK_MAX_RETRIES + 1),
            ) as mock_call,
            patch("time.sleep"),
        ):
            result = Git()._call_git_with_lock_retry(["fetch", "--update-shallow"])

        assert result.return_code == 128
        assert mock_call.call_count == git_module._LOCK_MAX_RETRIES + 1

    @patch("shutil.which")
    def test_unshallow_repository_retries_on_lock(self, mock_which: Mock) -> None:
        """unshallow_repository retries when git reports a shallow.lock contention."""
        mock_which.return_value = "/usr/bin/git"
        lock_failure = _GitSubprocessDetails(stdout="", stderr=_LOCK_STDERR, return_code=128, elapsed_seconds=0.0)
        success = _GitSubprocessDetails(stdout="", stderr="", return_code=0, elapsed_seconds=0.0)

        with (
            patch("ddtrace.testing.internal.git.Git._call_git", side_effect=[lock_failure, success]) as mock_call,
            patch("ddtrace.testing.internal.git.Git.get_remote_name", return_value="origin"),
            patch("ddtrace.testing.internal.git.Git.is_shallow_repository", return_value=True),
            patch("ddtrace.testing.internal.git.Git._unshallow_lock") as mock_lock,
            patch("time.sleep"),
        ):
            mock_lock.return_value.__enter__ = Mock(return_value=True)
            mock_lock.return_value.__exit__ = Mock(return_value=False)
            result = Git().unshallow_repository("some-sha")

        assert result.return_code == 0
        assert mock_call.call_count == 2

    @patch("shutil.which")
    def test_retry_on_cannot_lock_ref_error(self, mock_which: Mock) -> None:
        """A 'cannot lock ref' error is retried by _call_git_with_lock_retry."""
        mock_which.return_value = "/usr/bin/git"
        ref_lock_failure = _GitSubprocessDetails(
            stdout="", stderr=_CANNOT_LOCK_REF_STDERR, return_code=128, elapsed_seconds=0.0
        )
        success = _GitSubprocessDetails(stdout="", stderr="", return_code=0, elapsed_seconds=0.0)

        with (
            patch("ddtrace.testing.internal.git.Git._call_git", side_effect=[ref_lock_failure, success]) as mock_call,
            patch("time.sleep") as mock_sleep,
        ):
            result = Git()._call_git_with_lock_retry(["fetch", "--update-shallow"])

        assert result.return_code == 0
        assert mock_call.call_count == 2
        mock_sleep.assert_called_once()

    @patch("shutil.which")
    def test_retry_on_shallow_file_changed_error(self, mock_which: Mock) -> None:
        """A 'shallow file has changed since we read it' error is retried."""
        mock_which.return_value = "/usr/bin/git"
        shallow_changed_failure = _GitSubprocessDetails(
            stdout="", stderr=_SHALLOW_FILE_CHANGED_STDERR, return_code=128, elapsed_seconds=0.0
        )
        success = _GitSubprocessDetails(stdout="", stderr="", return_code=0, elapsed_seconds=0.0)

        with (
            patch(
                "ddtrace.testing.internal.git.Git._call_git", side_effect=[shallow_changed_failure, success]
            ) as mock_call,
            patch("time.sleep") as mock_sleep,
        ):
            result = Git()._call_git_with_lock_retry(["fetch", "--update-shallow"])

        assert result.return_code == 0
        assert mock_call.call_count == 2
        mock_sleep.assert_called_once()

    @patch("shutil.which")
    def test_get_merge_base_success(self, mock_which: Mock) -> None:
        """get_merge_base returns the common ancestor SHA on success."""
        mock_which.return_value = "/usr/bin/git"
        success = _GitSubprocessDetails(stdout="deadbeef", stderr="", return_code=0, elapsed_seconds=0.0)

        with patch("ddtrace.testing.internal.git.Git._call_git", return_value=success):
            result = Git().get_merge_base("sha1", "sha2")

        assert result == "deadbeef"

    @patch("shutil.which")
    def test_get_merge_base_logs_warning_on_failure(self, mock_which: Mock) -> None:
        """get_merge_base logs a warning including both SHAs when it fails."""
        mock_which.return_value = "/usr/bin/git"
        failure = _GitSubprocessDetails(
            stdout="", stderr="fatal: Not a valid object name sha1", return_code=128, elapsed_seconds=0.0
        )

        with (
            patch("ddtrace.testing.internal.git.Git._call_git", return_value=failure),
            patch("ddtrace.testing.internal.git.log") as mock_log,
        ):
            result = Git().get_merge_base("sha1", "sha2")

        assert result == ""
        mock_log.warning.assert_called_once()
        warning_args = mock_log.warning.call_args[0]
        assert "sha1" in warning_args
        assert "sha2" in warning_args

    @patch("shutil.which")
    def test_get_merge_base_quiet_failure_logs_debug(self, mock_which: Mock) -> None:
        """With warn=False, a failing merge-base logs at debug level instead of warning.

        The pre-unshallow probe uses this: failing locally is expected on shallow
        clones, so it must not pollute the warning log before the fetch and retry.
        """
        mock_which.return_value = "/usr/bin/git"
        failure = _GitSubprocessDetails(
            stdout="", stderr="fatal: Not a valid object name sha1", return_code=128, elapsed_seconds=0.0
        )

        with (
            patch("ddtrace.testing.internal.git.Git._call_git", return_value=failure),
            patch("ddtrace.testing.internal.git.log") as mock_log,
        ):
            result = Git().get_merge_base("sha1", "sha2", warn=False)

        assert result == ""
        mock_log.warning.assert_not_called()
        mock_log.debug.assert_called_once()
        debug_args = mock_log.debug.call_args[0]
        assert "sha1" in debug_args
        assert "sha2" in debug_args

    @patch("shutil.which")
    def test_unshallow_repository_skips_when_repo_not_shallow(self, mock_which: Mock) -> None:
        """unshallow_repository returns success without fetching when the repo is already non-shallow."""
        mock_which.return_value = "/usr/bin/git"

        with (
            patch("ddtrace.testing.internal.git.Git._call_git") as mock_call,
            patch("ddtrace.testing.internal.git.Git.is_shallow_repository", return_value=False),
            patch("ddtrace.testing.internal.git.Git.get_remote_name") as mock_remote,
        ):
            result = Git().unshallow_repository("some-sha")

        assert result.return_code == 0
        mock_call.assert_not_called()
        mock_remote.assert_not_called()

    @patch("shutil.which")
    def test_unshallow_repository_aborts_retry_when_unshallowed_concurrently(self, mock_which: Mock) -> None:
        """If a sibling worker unshallows while we wait for the unshallow lock,
        the re-check under the lock sees the repo as no longer shallow and we skip.
        """
        mock_which.return_value = "/usr/bin/git"
        lock_failure = _GitSubprocessDetails(stdout="", stderr=_LOCK_STDERR, return_code=128, elapsed_seconds=0.0)

        # First is_shallow check (entry guard) sees a shallow repo; the re-check
        # under the lock sees the repo as no longer shallow (sibling finished while
        # we waited for the lock).
        with (
            patch("ddtrace.testing.internal.git.Git._call_git", return_value=lock_failure) as mock_call,
            patch(
                "ddtrace.testing.internal.git.Git.is_shallow_repository",
                side_effect=[True, False],
            ),
            patch("ddtrace.testing.internal.git.Git.get_remote_name", return_value="origin"),
            patch("ddtrace.testing.internal.git.Git._unshallow_lock") as mock_ulock,
            patch("time.sleep"),
        ):
            mock_ulock.return_value.__enter__ = Mock(return_value=True)
            mock_ulock.return_value.__exit__ = Mock(return_value=False)
            result = Git().unshallow_repository("some-sha")

        assert result.return_code == 0
        assert mock_call.call_count == 0  # no git fetch needed — repo was unshallowed by peer

    @patch("shutil.which")
    def test_call_git_with_lock_retry_should_retry_callback(self, mock_which: Mock) -> None:
        """should_retry returning False after a lock error aborts the retry loop."""
        mock_which.return_value = "/usr/bin/git"
        lock_failure = _GitSubprocessDetails(stdout="", stderr=_LOCK_STDERR, return_code=128, elapsed_seconds=0.0)

        with (
            patch("ddtrace.testing.internal.git.Git._call_git", return_value=lock_failure) as mock_call,
            patch("time.sleep"),
        ):
            result = Git()._call_git_with_lock_retry(["fetch", "--update-shallow"], should_retry=lambda: False)

        assert result.return_code == 128
        assert mock_call.call_count == 1

    @patch("shutil.which")
    @patch("ddtrace.testing.internal.git.subprocess.Popen")
    def test_call_git_forces_c_locale(self, mock_popen: Mock, mock_which: Mock) -> None:
        """_call_git overrides LC_ALL and LANG so git's error output is in English."""
        mock_which.return_value = "/usr/bin/git"
        process = Mock()
        process.communicate.return_value = ("", "")
        process.returncode = 0
        mock_popen.return_value = process

        Git()._call_git(["--version"])

        env = mock_popen.call_args.kwargs["env"]
        assert env["LC_ALL"] == "C"
        assert env["LANG"] == "C"


class TestGitUnshallowLock:
    """Tests for the cross-process unshallow lock in Git.unshallow_repository."""

    @patch("shutil.which")
    def test_unshallow_lock_path_uses_actual_git_directory(self, mock_which: Mock, tmp_path) -> None:
        mock_which.return_value = "/usr/bin/git"
        git_dir = tmp_path / "git-dir"
        git = Git(cwd=str(tmp_path / "checkout"))

        with patch.object(git, "_git_output", return_value=str(git_dir / "shallow")) as mock_git_output:
            assert git._unshallow_lock_path() == git_dir / "dd-trace-py.unshallow.lock"

        mock_git_output.assert_called_once_with(["rev-parse", "--git-path", "shallow"])

    def test_worktrees_share_fetch_lock(self, tmp_path) -> None:
        common = tmp_path / "common.git"
        locks = []
        for name in ("first", "second"):
            git = Git(cwd=str(tmp_path / name))

            def git_output(args):
                if args == ["rev-parse", "--git-path", "shallow"]:
                    return str(common / "shallow")
                return str(common / "worktrees" / name)

            with patch.object(git, "_git_output", side_effect=git_output):
                locks.append(git._unshallow_lock_path())

        assert locks == [common / "dd-trace-py.unshallow.lock"] * 2

    @patch("shutil.which")
    def test_unshallow_lock_acquired_before_fetch(self, mock_which: Mock, tmp_path) -> None:
        """unshallow_repository acquires the unshallow lock before issuing git fetch."""
        mock_which.return_value = "/usr/bin/git"
        success = _GitSubprocessDetails(stdout="", stderr="", return_code=0, elapsed_seconds=0.0)
        lock_entered = []

        @contextlib.contextmanager
        def fake_lock():
            lock_entered.append(True)
            yield True

        with (
            patch("ddtrace.testing.internal.git.Git._call_git", return_value=success) as mock_call,
            patch("ddtrace.testing.internal.git.Git.get_remote_name", return_value="origin"),
            patch("ddtrace.testing.internal.git.Git.is_shallow_repository", return_value=True),
            patch("ddtrace.testing.internal.git.Git._unshallow_lock", side_effect=fake_lock),
        ):
            result = Git().unshallow_repository("some-sha")

        assert result.return_code == 0
        assert len(lock_entered) == 1, "unshallow lock must be acquired before fetch"
        assert mock_call.call_count == 1

    @patch("shutil.which")
    def test_unshallow_lock_timeout_skips_fetch(self, mock_which: Mock) -> None:
        """When the unshallow lock times out, the fetch is skipped."""
        mock_which.return_value = "/usr/bin/git"

        @contextlib.contextmanager
        def fake_lock_timeout():
            yield False

        with (
            patch("ddtrace.testing.internal.git.Git._call_git") as mock_call,
            patch("ddtrace.testing.internal.git.Git.is_shallow_repository", return_value=True),
            patch("ddtrace.testing.internal.git.Git._unshallow_lock", side_effect=fake_lock_timeout),
        ):
            result = Git().unshallow_repository("some-sha")

        assert result.return_code == 1, "lock timeout should return failure when repo is still shallow"
        mock_call.assert_not_called(), "no git fetch should happen when lock times out"

    @patch("shutil.which")
    def test_unshallow_lock_timeout_success_if_peer_unshallowed(self, mock_which: Mock) -> None:
        """When the unshallow lock times out but a peer has already unshallowed, return success."""
        mock_which.return_value = "/usr/bin/git"

        @contextlib.contextmanager
        def fake_lock_timeout():
            yield False

        with (
            patch("ddtrace.testing.internal.git.Git._call_git") as mock_call,
            patch(
                "ddtrace.testing.internal.git.Git.is_shallow_repository",
                side_effect=[True, False],  # initial: shallow; after lock timeout: not shallow
            ),
            patch("ddtrace.testing.internal.git.Git._unshallow_lock", side_effect=fake_lock_timeout),
        ):
            result = Git().unshallow_repository("some-sha")

        assert result.return_code == 0, "should return success if peer unshallowed during lock wait"
        mock_call.assert_not_called()

    @patch("shutil.which")
    def test_unshallow_lock_rechecks_required_commit_under_lock(self, mock_which: Mock) -> None:
        """A waiting worker skips fetching when the requested commit is now available."""
        mock_which.return_value = "/usr/bin/git"

        @contextlib.contextmanager
        def fake_lock():
            yield True

        with (
            patch("ddtrace.testing.internal.git.Git._call_git") as mock_call,
            patch(
                "ddtrace.testing.internal.git.Git.has_commit",
                side_effect=[False, True],  # missing before lock; available after peer finishes
            ),
            patch("ddtrace.testing.internal.git.Git.is_shallow_repository", return_value=True),
            patch("ddtrace.testing.internal.git.Git._unshallow_lock", side_effect=fake_lock),
        ):
            result = Git().unshallow_repository(required_commit="head-sha")

        assert result.return_code == 0
        mock_call.assert_not_called()

    @patch("shutil.which")
    def test_unshallow_lock_rechecks_shallowness_under_lock(self, mock_which: Mock) -> None:
        """The shallowness re-check under the lock prevents redundant fetches."""
        mock_which.return_value = "/usr/bin/git"
        lock_entered = []

        @contextlib.contextmanager
        def fake_lock():
            lock_entered.append(True)
            yield True

        with (
            patch("ddtrace.testing.internal.git.Git._call_git") as mock_call,
            patch(
                "ddtrace.testing.internal.git.Git.is_shallow_repository",
                side_effect=[True, False],  # initial: shallow; re-check under lock: not shallow
            ),
            patch("ddtrace.testing.internal.git.Git._unshallow_lock", side_effect=fake_lock),
        ):
            result = Git().unshallow_repository("some-sha")

        assert result.return_code == 0
        assert len(lock_entered) == 1
        mock_call.assert_not_called(), "no fetch needed — repo was unshallowed by peer before we got the lock"


class TestGitShallowBoundary:
    """Tests for Git.get_shallow_boundary (marker validation input)."""

    @pytest.mark.parametrize(
        "error", [PermissionError(), IsADirectoryError(), UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")]
    )
    def test_unreadable_boundary_is_unknown(self, tmp_path, error) -> None:
        git = Git(cwd=str(tmp_path))
        with (
            patch.object(git, "_git_output", return_value=".git/shallow"),
            patch("pathlib.Path.read_text", side_effect=error),
        ):
            assert git.get_shallow_boundary() is None

    @patch("shutil.which")
    def test_resolves_relative_git_path(self, mock_which: Mock, tmp_path) -> None:
        """``--git-path`` can return a path relative to the subprocess cwd; it is resolved."""
        mock_which.return_value = "/usr/bin/git"
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "shallow").write_text("boundary-1\nboundary-2\n")
        git = Git(cwd=str(tmp_path))

        with patch.object(git, "_git_output", return_value=".git/shallow") as mock_git_output:
            assert git.get_shallow_boundary() == {"boundary-1", "boundary-2"}

        mock_git_output.assert_called_once_with(["rev-parse", "--git-path", "shallow"])

    @patch("shutil.which")
    def test_absolute_path_used_as_is(self, mock_which: Mock, tmp_path) -> None:
        """Absolute ``--git-path`` output (e.g. a linked worktree's common dir) is used as-is.

        Linked worktrees keep ``shallow`` in the *common* git directory while
        ``--absolute-git-dir`` points at the worktree-private one, which is why
        the boundary must be resolved through ``--git-path``.
        """
        mock_which.return_value = "/usr/bin/git"
        common = tmp_path / "common.git"
        common.mkdir()
        (common / "shallow").write_text("boundary-1\n")
        git = Git(cwd=str(tmp_path))

        with patch.object(git, "_git_output", return_value=str(common / "shallow")):
            assert git.get_shallow_boundary() == {"boundary-1"}

    @patch("shutil.which")
    def test_empty_when_not_shallow(self, mock_which: Mock, tmp_path) -> None:
        """A missing shallow file (repo not shallow) is an empty boundary."""
        mock_which.return_value = "/usr/bin/git"
        git = Git(cwd=str(tmp_path))

        with patch.object(git, "_git_output", return_value=str(tmp_path / ".git" / "shallow")):
            assert git.get_shallow_boundary() == set()

    @patch("shutil.which")
    def test_none_when_unresolvable(self, mock_which: Mock, tmp_path) -> None:
        """When the path cannot be resolved the boundary is unknown (None)."""
        mock_which.return_value = "/usr/bin/git"
        git = Git(cwd=str(tmp_path))

        with patch.object(git, "_git_output", return_value=""):
            assert git.get_shallow_boundary() is None


@pytest.mark.parametrize("error", [FileNotFoundError, NotADirectoryError, PermissionError])
def test_git_process_filesystem_errors(error: type[OSError]) -> None:
    git = Git()
    with patch("ddtrace.testing.internal.git.subprocess.Popen", side_effect=error("unavailable workspace")):
        assert git.get_commit_sha() == ""
        assert git.get_merge_base("a" * 40, "b" * 40) == ""


@pytest.mark.parametrize("error", [KeyboardInterrupt, InterruptedError])
def test_git_process_interruption_propagates(error: type[BaseException]) -> None:
    git = Git()
    with (
        patch("ddtrace.testing.internal.git.subprocess.Popen", side_effect=error),
        pytest.raises(error),
    ):
        git.get_commit_sha()


class TestIsGitLockError:
    @pytest.mark.parametrize(
        "stderr,expected",
        [
            ("fatal: Unable to create '/path/.git/shallow.lock': File exists.", True),
            ("error: cannot lock ref 'refs/remotes/origin/foo': is at abc but expected def", True),
            ("fatal: shallow file has changed since we read it", True),
            ("fatal: Unable to create '/path/.git/shallow': File exists.", False),
            ("error: cannot lock ref 'refs/remotes/origin/foo'", False),
            ("Unable to create x.lockxFile exists", True),
            ("cannot lock ref x but expected", True),
            ("Unable to create .lock File exists", False),
            ("cannot lock ref  but expected", False),
            ("", False),
        ],
    )
    def test_is_git_lock_error(self, stderr: str, expected: bool) -> None:
        assert _is_git_lock_error(stderr) is expected

    def test_is_git_lock_error_takes_linear_time(self) -> None:
        start = time.perf_counter()
        _is_git_lock_error("cannot lock ref " * 30_000)
        assert time.perf_counter() - start < 1
