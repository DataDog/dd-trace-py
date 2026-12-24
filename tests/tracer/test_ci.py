from collections import Counter
from contextlib import nullcontext
import glob
import json
import os
import tempfile
from unittest import mock

import pytest

from ddtrace.ext import ci
from ddtrace.ext import git
from ddtrace.ext.ci import _filter_sensitive_info


def _ci_fixtures():
    basepath = os.path.join(os.path.dirname(__file__), "fixtures", "ci")
    for filename in glob.glob(os.path.join(basepath, "*.json")):
        with open(filename) as fp:
            for i, item in enumerate(json.load(fp)):
                yield os.path.basename(filename)[:-5] + ":" + str(i), item[0], item[1]


def _updateenv(monkeypatch, env):
    for k, v in env.items():
        # monkeypatch logs a warning if values passed to setenv are not strings
        monkeypatch.setenv(str(k), str(v))


@pytest.mark.parametrize("name,environment,tags", _ci_fixtures())
def test_ci_providers(monkeypatch, name, environment, tags):
    """Make sure all provided environment variables from each CI provider are tagged correctly."""
    _updateenv(monkeypatch, environment)
    with mock.patch("ddtrace.ext.ci.git.extract_git_metadata", return_value={}):
        extracted_tags = ci.tags(environment)

    # Verify ci.job.id is in the expected tags for providers that support it
    provider = name.split(":")[0]
    if provider in ("gitlab", "azurepipelines", "buildkite") or environment.get("JOB_ID"):
        assert ci.JOB_ID in tags, f"ci.job.id must be in expected tags for {name} (fixture is missing it)"

    for key, value in tags.items():
        if key == ci.NODE_LABELS:
            assert Counter(json.loads(extracted_tags[key])) == Counter(json.loads(value))
        elif key == ci._CI_ENV_VARS:
            assert json.loads(extracted_tags[key]) == json.loads(value)
        else:
            assert extracted_tags[key] == value, f"wrong tags in {name} for {environment}"


def test_git_extract_user_info(git_repo):
    """Make sure that git commit author/committer name, email, and date are extracted and tagged correctly."""
    expected_author = ("John Doe", "john@doe.com", "2021-01-19T09:24:53-0400")
    expected_committer = ("Jane Doe", "jane@doe.com", "2021-01-20T04:37:21-0400")
    extracted_users = git.extract_user_info(cwd=git_repo)

    assert extracted_users["author"] == expected_author
    assert extracted_users["committer"] == expected_committer


@pytest.mark.parametrize("author,committer", [("Do, Jo", "Do, Ja"), ("Do|||Jo", "Do|||Ja")])
def test_git_extract_user_info_with_separators(author, committer):
    fields = (author, "jo@do.com", "2021-01-19T09:24:53-0400", committer, "ja@do.com", "2021-01-20T04:37:21-0400")
    with mock.patch("ddtrace.ext.git._git_subprocess_cmd", return_value="\0".join(fields)):
        extracted_users = git.extract_user_info()
        assert extracted_users["author"] == fields[:3]
        assert extracted_users["committer"] == fields[3:]


def test_git_extract_user_info_error(git_repo_empty):
    """On error, the author/committer tags should not be extracted, and should internally raise an error."""
    with pytest.raises(ValueError):
        git.extract_user_info(cwd=git_repo_empty)


def test_git_extract_repository_url(git_repo):
    """Make sure that the git repository url is extracted properly."""
    expected_repository_url = "git@github.com:test-repo-url.git"
    assert git.extract_repository_url(cwd=git_repo) == expected_repository_url


def test_git_filter_repository_url_valid():
    """Make sure that valid git repository urls are not filtered."""
    valid_url_1 = "https://github.com/DataDog/dd-trace-py.git"
    valid_url_2 = "git@github.com:DataDog/dd-trace-py.git"
    valid_url_3 = "ssh://github.com/Datadog/dd-trace-py.git"

    assert _filter_sensitive_info(valid_url_1) == valid_url_1
    assert _filter_sensitive_info(valid_url_2) == valid_url_2
    assert _filter_sensitive_info(valid_url_3) == valid_url_3


def test_git_filter_repository_url_invalid():
    """Make sure that valid git repository urls are not filtered."""
    invalid_url_1 = "https://username:password@github.com/DataDog/dd-trace-py.git"
    invalid_url_2 = "https://username@github.com/DataDog/dd-trace-py.git"

    invalid_url_3 = "ssh://username:password@github.com/DataDog/dd-trace-py.git"
    invalid_url_4 = "ssh://username@github.com/DataDog/dd-trace-py.git"

    assert _filter_sensitive_info(invalid_url_1) == "https://github.com/DataDog/dd-trace-py.git"
    assert _filter_sensitive_info(invalid_url_2) == "https://github.com/DataDog/dd-trace-py.git"

    assert _filter_sensitive_info(invalid_url_3) == "ssh://github.com/DataDog/dd-trace-py.git"
    assert _filter_sensitive_info(invalid_url_4) == "ssh://github.com/DataDog/dd-trace-py.git"


def test_git_extract_repository_url_error(git_repo_empty):
    """On error, the repository url tag should not be extracted, and should internally raise an error."""
    with pytest.raises(ValueError):
        git.extract_repository_url(cwd=git_repo_empty)


def test_git_extract_commit_message(git_repo):
    """Make sure that the git commit message is extracted properly."""
    expected_msg = "this is a commit msg"
    assert git.extract_commit_message(cwd=git_repo) == expected_msg


def test_git_extract_commit_message_error(git_repo_empty):
    """On error, the commit message tag should not be extracted, and should internally raise an error."""
    with pytest.raises(ValueError):
        git.extract_commit_message(cwd=git_repo_empty)


def test_git_extract_workspace_path(git_repo):
    """Make sure that workspace path is correctly extracted."""
    assert git.extract_workspace_path(cwd=git_repo) == git_repo


def test_git_extract_workspace_path_error(tmpdir):
    """On error, workspace path should not be extracted, and should internally raise an error."""
    with pytest.raises(ValueError):
        git.extract_workspace_path(cwd=str(tmpdir))


def test_extract_git_metadata(git_repo):
    """Test that extract_git_metadata() sets all tags correctly."""
    extracted_tags = git.extract_git_metadata(cwd=git_repo)
    assert extracted_tags["git.repository_url"] == "git@github.com:test-repo-url.git"
    assert extracted_tags["git.commit.message"] == "this is a commit msg"
    assert extracted_tags["git.commit.author.name"] == "John Doe"
    assert extracted_tags["git.commit.author.email"] == "john@doe.com"
    assert extracted_tags["git.commit.author.date"] == "2021-01-19T09:24:53-0400"
    assert extracted_tags["git.commit.committer.name"] == "Jane Doe"
    assert extracted_tags["git.commit.committer.email"] == "jane@doe.com"
    assert extracted_tags["git.commit.committer.date"] == "2021-01-20T04:37:21-0400"
    assert extracted_tags["git.branch"] == "master"
    assert extracted_tags.get("git.commit.sha") is not None  # Commit hash will always vary, just ensure a value is set


def test_tag_metadata_ignores_forced_column_formatting(git_repo):
    git._git_subprocess_cmd(["config", "column.ui", "always"], cwd=git_repo)
    git._git_subprocess_cmd(["config", "column.tag", "always"], cwd=git_repo)
    git._git_subprocess_cmd(["update-ref", "refs/tags/v1", "HEAD"], cwd=git_repo)
    assert "git.tag" not in git.extract_git_metadata(cwd=git_repo)

    git._git_subprocess_cmd(["checkout", "--detach", "HEAD"], cwd=git_repo)
    assert git.extract_git_metadata(cwd=git_repo)["git.tag"] == "v1"

    git._git_subprocess_cmd(["update-ref", "refs/tags/stable", "HEAD"], cwd=git_repo)
    assert "git.tag" not in git.extract_git_metadata(cwd=git_repo)


@pytest.fixture
def git_command(monkeypatch):
    captured = {}

    def fake_run_command(args, **kwargs):
        captured["args"] = args
        captured["timeout"] = kwargs["timeout"]
        return 0, b"", b""

    monkeypatch.setattr(git, "run_command", fake_run_command)
    monkeypatch.setattr(git, "_get_executable_path", lambda name, mode=None: "/usr/bin/git")
    return captured


def test_git_safe_directory_override_added_for_repo_root(tmp_path, git_command):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    subdir = repo / "subdir"
    subdir.mkdir()

    git._git_subprocess_cmd_with_details("status", cwd=str(subdir))

    assert git_command["args"][:3] == ["/usr/bin/git", "-c", f"safe.directory={str(repo)}"]


def test_git_safe_directory_override_uses_start_dir_without_repo(git_command, tmp_path):
    git._git_subprocess_cmd_with_details("status", cwd=str(tmp_path))

    assert git_command["args"] == [
        "/usr/bin/git",
        "-c",
        f"safe.directory={os.path.realpath(str(tmp_path))}",
        "status",
    ]


def test_git_safe_directory_override_uses_realpath_for_symlinked_repo(git_command, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    subdir = repo / "subdir"
    subdir.mkdir()
    symlink = tmp_path / "repo-link"
    try:
        os.symlink(repo, symlink)
    except OSError:
        pytest.skip("Symlinks not supported on this platform")

    git._git_subprocess_cmd_with_details("status", cwd=str(symlink / "subdir"))

    assert git_command["args"][:3] == [
        "/usr/bin/git",
        "-c",
        f"safe.directory={os.path.realpath(str(repo))}",
    ]


def test_git_safe_directory_override_uses_bare_repo_root(git_command, tmp_path):
    repo = tmp_path / "repo.git"
    repo.mkdir()
    (repo / "objects").mkdir()
    (repo / "refs").mkdir()
    (repo / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    subdir = repo / "objects" / "pack"
    subdir.mkdir(parents=True)

    git._git_subprocess_cmd_with_details("status", cwd=str(subdir))

    assert git_command["args"][:3] == ["/usr/bin/git", "-c", f"safe.directory={str(repo)}"]


def test_git_command_timeout_is_a_failure(monkeypatch):
    def timed_out(args, **kwargs):
        raise TimeoutError("command timed out after 30s")

    monkeypatch.setattr(git, "run_command", timed_out)
    monkeypatch.setattr(git, "_get_executable_path", lambda name, mode=None: "/usr/bin/git")

    details = git._git_subprocess_cmd_with_details("status")

    assert details.returncode == -1
    assert details.stderr == "command timed out after 30s"


def test_git_commands_use_the_default_timeout(git_command, tmp_path):
    git._git_subprocess_cmd_with_details("rev-parse", "HEAD", cwd=str(tmp_path))

    assert git_command["timeout"] == git._GIT_TIMEOUT


def test_git_fetch_uses_the_long_timeout(git_command, tmp_path):
    git._unshallow_repository_with_details(cwd=str(tmp_path))

    assert git_command["timeout"] == git._GIT_LONG_TIMEOUT


def test_git_pack_objects_uses_the_long_timeout(git_command, tmp_path):
    with git._build_git_packfiles_with_details("HEAD", cwd=str(tmp_path)):
        pass

    assert git_command["timeout"] == git._GIT_LONG_TIMEOUT


def test_extract_git_user_provided_metadata_overwrites_ci(git_repo):
    """Test that user-provided git metadata overwrites CI provided env vars."""
    ci_env = {
        "DD_GIT_REPOSITORY_URL": "https://github.com/user-repo-name.git",
        "DD_GIT_COMMIT_SHA": "1234",
        "DD_GIT_BRANCH": "branch",
        "DD_GIT_COMMIT_MESSAGE": "message",
        "DD_GIT_COMMIT_AUTHOR_NAME": "author name",
        "DD_GIT_COMMIT_AUTHOR_EMAIL": "author email",
        "DD_GIT_COMMIT_AUTHOR_DATE": "author date",
        "DD_GIT_COMMIT_COMMITTER_NAME": "committer name",
        "DD_GIT_COMMIT_COMMITTER_EMAIL": "committer email",
        "DD_GIT_COMMIT_COMMITTER_DATE": "committer date",
        "APPVEYOR": "true",
        "APPVEYOR_BUILD_FOLDER": "/foo/bar",
        "APPVEYOR_BUILD_ID": "appveyor-build-id",
        "APPVEYOR_BUILD_NUMBER": "appveyor-pipeline-number",
        "APPVEYOR_REPO_BRANCH": "master",
        "APPVEYOR_REPO_COMMIT": "appveyor-repo-commit",
        "APPVEYOR_REPO_NAME": "appveyor-repo-name",
        "APPVEYOR_REPO_PROVIDER": "github",
        "APPVEYOR_REPO_COMMIT_MESSAGE": "this is the correct commit message",
        "APPVEYOR_REPO_COMMIT_AUTHOR": "John Jack",
        "APPVEYOR_REPO_COMMIT_AUTHOR_EMAIL": "john@jack.com",
    }
    extracted_tags = ci.tags(environ=ci_env, cwd=git_repo)

    assert extracted_tags["git.repository_url"] == "https://github.com/user-repo-name.git"
    assert extracted_tags["git.commit.sha"] == "1234"
    assert extracted_tags["git.branch"] == "branch"
    assert extracted_tags["git.commit.message"] == "message"
    assert extracted_tags["git.commit.author.name"] == "author name"
    assert extracted_tags["git.commit.author.email"] == "author email"
    assert extracted_tags["git.commit.author.date"] == "author date"
    assert extracted_tags["git.commit.committer.name"] == "committer name"
    assert extracted_tags["git.commit.committer.email"] == "committer email"
    assert extracted_tags["git.commit.committer.date"] == "committer date"


def test_git_executable_not_found_error(git_repo_empty):
    """If git executable not available, should raise internally, log, and not extract any tags."""
    with mock.patch("ddtrace.ext.ci.git.log") as log:
        with mock.patch("ddtrace.ext.git.run_command", side_effect=FileNotFoundError()):
            extracted_tags = git.extract_git_metadata(cwd=git_repo_empty)
        log.error.assert_called_with("Git executable not found, cannot extract git metadata.")

    assert extracted_tags == {}


def test_git_executable_overwrites_conflicting_ci_provider_tags(git_repo):
    """A readable checkout supplies standard Git metadata even when provider values are populated."""
    ci_provider_env = {
        "APPVEYOR": "true",
        "APPVEYOR_BUILD_FOLDER": "/foo/bar",
        "APPVEYOR_BUILD_ID": "appveyor-build-id",
        "APPVEYOR_BUILD_NUMBER": "appveyor-pipeline-number",
        "APPVEYOR_REPO_BRANCH": "master",
        "APPVEYOR_REPO_COMMIT": "appveyor-repo-commit",
        "APPVEYOR_REPO_NAME": "appveyor-repo-name",
        "APPVEYOR_REPO_PROVIDER": "github",
        "APPVEYOR_REPO_COMMIT_MESSAGE": "this is the correct commit message",
        "APPVEYOR_REPO_COMMIT_AUTHOR": "John Jack",
        "APPVEYOR_REPO_COMMIT_AUTHOR_EMAIL": "john@jack.com",
    }

    extracted_tags = ci.tags(environ=ci_provider_env, cwd=git_repo)

    assert extracted_tags["git.repository_url"] == "git@github.com:test-repo-url.git"
    assert extracted_tags["git.commit.sha"] == git.extract_commit_sha(cwd=git_repo)
    assert extracted_tags["git.commit.message"] == "this is a commit msg"
    assert extracted_tags["git.commit.author.name"] == "John Doe"
    assert extracted_tags["git.commit.author.email"] == "john@doe.com"
    assert extracted_tags["ci.pipeline.id"] == "appveyor-build-id"


def test_falsey_ci_provider_values_overwritten_by_git_executable(git_repo):
    """If no or None or empty string values from CI provider env, should be overwritten by extracted git metadata."""
    ci_provider_env = {
        "APPVEYOR": "true",
        "APPVEYOR_BUILD_FOLDER": "",
        "APPVEYOR_BUILD_ID": "appveyor-build-id",
        "APPVEYOR_BUILD_NUMBER": "appveyor-pipeline-number",
        "APPVEYOR_REPO_BRANCH": "master",
        "APPVEYOR_REPO_COMMIT": "appveyor-repo-commit",
        "APPVEYOR_REPO_NAME": "appveyor-repo-name",
        "APPVEYOR_REPO_PROVIDER": "not-github",
        "APPVEYOR_REPO_COMMIT_MESSAGE": None,
        "APPVEYOR_REPO_COMMIT_AUTHOR": "",
    }

    extracted_tags = ci.tags(environ=ci_provider_env, cwd=git_repo)

    assert extracted_tags["git.repository_url"] == "git@github.com:test-repo-url.git"
    assert extracted_tags["git.commit.message"] == "this is a commit msg"
    assert extracted_tags["git.commit.author.name"] == "John Doe"
    assert extracted_tags["git.commit.author.email"] == "john@doe.com"
    assert extracted_tags["ci.workspace_path"] == git_repo


def test_os_runtime_metadata_tagging():
    """Ensure that OS and runtime metadata are added as tags."""
    os_runtime_tags = ci._get_runtime_and_os_metadata()
    assert os_runtime_tags.get(ci.OS_ARCHITECTURE) is not None
    assert os_runtime_tags.get(ci.OS_PLATFORM) is not None
    assert os_runtime_tags.get(ci.OS_VERSION) is not None
    assert os_runtime_tags.get(ci.RUNTIME_NAME) is not None
    assert os_runtime_tags.get(ci.RUNTIME_VERSION) is not None

    extracted_tags = ci.tags()
    assert extracted_tags.get(ci.OS_ARCHITECTURE) is not None
    assert extracted_tags.get(ci.OS_PLATFORM) is not None
    assert extracted_tags.get(ci.OS_VERSION) is not None
    assert extracted_tags.get(ci.RUNTIME_NAME) is not None
    assert extracted_tags.get(ci.RUNTIME_VERSION) is not None


def test_get_rev_list_no_args_git_ge_223(git_repo):
    with (
        mock.patch(
            "ddtrace.ext.git._git_subprocess_cmd_with_details",
            return_value=git._GitSubprocessDetails("commithash1\ncommithash2\n", "", 10, 0),
        ) as mock_git_subprocess_cmd_with_details,
        mock.patch("ddtrace.ext.git.extract_git_version", return_value=(2, 23, 0)),
    ):
        assert git._get_rev_list(cwd=git_repo) == "commithash1\ncommithash2\n"
        mock_git_subprocess_cmd_with_details.assert_called_once_with(
            "rev-list",
            "--objects",
            "--filter=blob:none",
            '--since="1 month ago"',
            "--no-object-names",
            "HEAD",
            cwd=git_repo,
            timeout=git._GIT_LONG_TIMEOUT,
        )


def test_get_rev_list_git_lt_223(git_repo):
    with (
        mock.patch(
            "ddtrace.ext.git._git_subprocess_cmd_with_details",
            return_value=git._GitSubprocessDetails("commithash1\ncommithash2\n", "", 10, 0),
        ) as mock_git_subprocess_cmd_with_details,
        mock.patch("ddtrace.ext.git.extract_git_version", return_value=(2, 22, 0)),
    ):
        assert (
            git._get_rev_list(
                excluded_commit_shas=["exclude1", "exclude2"],
                included_commit_shas=["include1", "include2"],
                cwd=git_repo,
            )
            == "commithash1\ncommithash2\n"
        )
        mock_git_subprocess_cmd_with_details.assert_called_once_with(
            "rev-list",
            "--objects",
            "--filter=blob:none",
            "HEAD",
            "^exclude1",
            "^exclude2",
            "include1",
            "include2",
            cwd=git_repo,
            timeout=git._GIT_LONG_TIMEOUT,
        )


def test_valid_git_version(git_repo):
    with mock.patch("ddtrace.ext.git._git_subprocess_cmd", return_value="git version 2.6.13 (Apple 256)"):
        assert git.extract_git_version(cwd=git_repo) == (2, 6, 13)
    with mock.patch("ddtrace.ext.git._git_subprocess_cmd", return_value="git version 2.6.13"):
        assert git.extract_git_version(cwd=git_repo) == (2, 6, 13)


def test_invalid_git_version(git_repo):
    with mock.patch("ddtrace.ext.git._git_subprocess_cmd", return_value="git version 2.6.13a (invalid)"):
        assert git.extract_git_version(cwd=git_repo) == (0, 0, 0)
    with mock.patch("ddtrace.ext.git._git_subprocess_cmd", return_value="git version (invalid)"):
        assert git.extract_git_version(cwd=git_repo) == (0, 0, 0)


def test_is_shallow_repository_true(git_repo):
    with mock.patch(
        "ddtrace.ext.git._git_subprocess_cmd_with_details", return_value=git._GitSubprocessDetails("true", "", 10, 0)
    ) as mock_git_subprocess_cmd_with_details:
        is_shallow, duration, returncode = git._is_shallow_repository_with_details(cwd=git_repo)
        assert is_shallow is True
        assert duration == 10
        assert returncode == 0
        mock_git_subprocess_cmd_with_details.assert_called_once_with(
            "rev-parse", "--is-shallow-repository", cwd=git_repo
        )


def test_is_shallow_repository_false(git_repo):
    with mock.patch(
        "ddtrace.ext.git._git_subprocess_cmd_with_details", return_value=git._GitSubprocessDetails("false", "", 10, 0)
    ) as mock_git_subprocess_cmd_with_details:
        is_shallow, duration, returncode = git._is_shallow_repository_with_details(cwd=git_repo)
        assert is_shallow is False
        assert duration == 10
        assert returncode == 0
        mock_git_subprocess_cmd_with_details.assert_called_once_with(
            "rev-parse", "--is-shallow-repository", cwd=git_repo
        )


def test_unshallow_repository_bare(git_repo):
    with mock.patch(
        "ddtrace.ext.git._git_subprocess_cmd_with_details", return_value=git._GitSubprocessDetails("", "", 10, 0)
    ) as mock_git_subprocess_cmd_with_details:
        git._unshallow_repository(cwd=git_repo)
        mock_git_subprocess_cmd_with_details.assert_called_once_with(
            "fetch",
            '--shallow-since="1 month ago"',
            "--update-shallow",
            "--filter=blob:none",
            "--recurse-submodules=no",
            "--no-tags",
            cwd=git_repo,
            timeout=git._GIT_LONG_TIMEOUT,
        )


def test_unshallow_repository_bare_repo(git_repo):
    with mock.patch(
        "ddtrace.ext.git._git_subprocess_cmd_with_details", return_value=git._GitSubprocessDetails("", "", 10, 0)
    ) as mock_git_subprocess_cmd_with_details:
        git._unshallow_repository(cwd=git_repo, repo="myremote")
        mock_git_subprocess_cmd_with_details.assert_called_once_with(
            "fetch",
            '--shallow-since="1 month ago"',
            "--update-shallow",
            "--filter=blob:none",
            "--recurse-submodules=no",
            "--no-tags",
            "myremote",
            cwd=git_repo,
            timeout=git._GIT_LONG_TIMEOUT,
        )


def test_unshallow_repository_bare_repo_refspec(git_repo):
    with mock.patch(
        "ddtrace.ext.git._git_subprocess_cmd_with_details", return_value=git._GitSubprocessDetails("", "", 10, 0)
    ) as mock_git_subprocess_cmd_with_details:
        git._unshallow_repository(cwd=git_repo, repo="myremote", refspec="mycommitshaaaaaaaaaaaa123")
        mock_git_subprocess_cmd_with_details.assert_called_once_with(
            "fetch",
            '--shallow-since="1 month ago"',
            "--update-shallow",
            "--filter=blob:none",
            "--recurse-submodules=no",
            "--no-tags",
            "myremote",
            "mycommitshaaaaaaaaaaaa123",
            cwd=git_repo,
            timeout=git._GIT_LONG_TIMEOUT,
        )


def test_extract_clone_defaultremotename():
    with mock.patch(
        "ddtrace.ext.git._git_subprocess_cmd_with_details",
        return_value=git._GitSubprocessDetails("default_remote_name", "", 10, 0),
    ) as mock_git_subprocess_cmd_with_details:
        remote_name, _, duration, returncode = git._extract_clone_defaultremotename_with_details(cwd="repo")
        assert remote_name == "default_remote_name"
        assert duration == 10
        assert returncode == 0
        mock_git_subprocess_cmd_with_details.assert_called_once_with(
            "config", "--default", "origin", "--get", "clone.defaultRemoteName", cwd="repo"
        )


def test_build_git_packfiles(git_repo):
    found_rand = found_idx = found_pack = False
    with git.build_git_packfiles("b3672ea5cbc584124728c48a443825d2940e0ddd\n", cwd=git_repo) as packfiles_path:
        assert packfiles_path
        parts = packfiles_path.split("/")
        directory = "/".join(parts[:-1])
        rand = parts[-1]
        assert os.path.isdir(directory)
        for filename in os.listdir(directory):
            if rand in filename:
                found_rand = True
                if filename.endswith(".idx"):
                    found_idx = True
                elif filename.endswith(".pack"):
                    found_pack = True
            if found_rand and found_idx and found_pack:
                break
        else:
            pytest.fail()
    assert not os.path.isdir(directory)


@mock.patch("ddtrace.ext.git._get_device_for_path", side_effect=[1, 2])
def test_build_git_packfiles_temp_dir_value_error(_temp_dir_mock, git_repo):
    found_rand = found_idx = found_pack = False
    with git.build_git_packfiles("b3672ea5cbc584124728c48a443825d2940e0ddd\n", cwd=git_repo) as packfiles_path:
        assert packfiles_path
        parts = packfiles_path.split("/")
        directory = "/".join(parts[:-1])
        rand = parts[-1]
        assert os.path.isdir(directory)
        for filename in os.listdir(directory):
            if rand in filename:
                found_rand = True
                if filename.endswith(".idx"):
                    found_idx = True
                elif filename.endswith(".pack"):
                    found_pack = True
            if found_rand and found_idx and found_pack:
                break
        else:
            pytest.fail()
    # CWD is not a temporary dir, so no deleted after using it.
    assert os.path.isdir(directory)


def test_github_pull_request_head_sha():
    fake_event_data = {"pull_request": {"head": {"sha": "headCommitSha"}}}
    with tempfile.NamedTemporaryFile(mode="w+", delete=False) as event_file:
        json.dump(fake_event_data, event_file)
        event_file_path = event_file.name

    env = {
        "GITHUB_JOB": "test_job",
        "GITHUB_EVENT_PATH": event_file_path,
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "DataDog/dd-trace-py",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_HEAD_REF": "main",
        "GITHUB_SHA": "mainCommitSha",
        "GITHUB_RUN_ID": "12345",
        "GITHUB_RUN_NUMBER": "1",
        "GITHUB_WORKFLOW": "CI",
        "GITHUB_WORKSPACE": "/workspace",
    }

    tags = ci.extract_github_actions(environ=env)

    os.remove(event_file_path)

    assert tags[git.BRANCH] == "main"
    assert tags[git.COMMIT_SHA] == "mainCommitSha"
    assert tags[git.REPOSITORY_URL] == "https://github.com/DataDog/dd-trace-py.git"
    assert tags[git.COMMIT_HEAD_SHA] == "headCommitSha"
    assert tags[ci.JOB_URL] == "https://github.com/DataDog/dd-trace-py/commit/mainCommitSha/checks"
    assert tags[ci.PIPELINE_ID] == "12345"
    assert tags[ci.PIPELINE_NAME] == "CI"
    assert tags[ci.PIPELINE_NUMBER] == "1"
    assert tags[ci.PIPELINE_URL] == "https://github.com/DataDog/dd-trace-py/actions/runs/12345"
    assert tags[ci.JOB_NAME] == "test_job"
    assert tags[ci.PROVIDER_NAME] == "github"
    assert tags[ci.WORKSPACE_PATH] == "/workspace"
    assert (
        tags[ci._CI_ENV_VARS] == '{"GITHUB_SERVER_URL":"https://github.com","GITHUB_REPOSITORY":'
        '"DataDog/dd-trace-py","GITHUB_RUN_ID":"12345"}'
    )


def test_pull_request_base_branch_normalized_when_branch_is_tag():
    with (
        mock.patch("ddtrace.ext.ci.git.extract_git_metadata", return_value={}),
        mock.patch("ddtrace.ext.ci.git.extract_user_git_metadata", return_value={}),
    ):
        tags = ci.tags(
            environ={
                "APPVEYOR": "true",
                "APPVEYOR_REPO_PROVIDER": "github",
                "APPVEYOR_REPO_BRANCH": "refs/heads/main",
                "APPVEYOR_REPO_TAG_NAME": "refs/tags/v1.2.3",
                "APPVEYOR_PULL_REQUEST_HEAD_REPO_BRANCH": "refs/tags/v1.2.3",
            }
        )

    assert tags[git.TAG] == "v1.2.3"
    assert git.BRANCH not in tags
    assert tags[git.PULL_REQUEST_BASE_BRANCH] == "main"


def test_extract_git_head_metadata():
    fake_user_info = {
        "author": ("Author", "a@author.com", "date1"),
        "committer": ("Committer", "c@committer.com", "date2"),
    }

    with (
        mock.patch(
            "ddtrace.ext.git._is_shallow_repository_with_details", return_value=(True, 0.1, 0)
        ) as mock_is_shallow,
        mock.patch("ddtrace.ext.git._unshallow_repository") as mock_unshallow_repository,
        mock.patch("ddtrace.ext.git.extract_user_info", return_value=fake_user_info),
        mock.patch("ddtrace.ext.git._git_subprocess_cmd", return_value="commit message") as mock_git_subprocess_cmd,
    ):
        tags = git.extract_git_head_metadata("sha123", cwd="/repo")

    mock_is_shallow.assert_called_once()
    mock_unshallow_repository.assert_called_once()
    mock_git_subprocess_cmd.assert_called_once_with("log -n 1 --format=%B sha123", "/repo")

    assert tags[git.COMMIT_HEAD_AUTHOR_NAME] == "Author"
    assert tags[git.COMMIT_HEAD_AUTHOR_EMAIL] == "a@author.com"
    assert tags[git.COMMIT_HEAD_AUTHOR_DATE] == "date1"
    assert tags[git.COMMIT_HEAD_COMMITTER_NAME] == "Committer"
    assert tags[git.COMMIT_HEAD_COMMITTER_EMAIL] == "c@committer.com"
    assert tags[git.COMMIT_HEAD_COMMITTER_DATE] == "date2"
    assert tags[git.COMMIT_HEAD_MESSAGE] == "commit message"


@pytest.mark.parametrize("source", ["git", "provider", "override", "partial", "sha-only"])
def test_git_metadata_precedence(monkeypatch, source):
    keys = [
        "git.commit.sha",
        "git.repository_url",
        "git.branch",
        "git.tag",
        "git.commit.message",
        "git.commit.author.name",
        "git.commit.author.email",
        "git.commit.author.date",
        "git.commit.committer.name",
        "git.commit.committer.email",
        "git.commit.committer.date",
    ]
    local = {key: "local-" + key for key in keys}
    local["git.commit.sha"] = "a" * 40
    provider = {key: "provider-" + key for key in keys}
    provider.update({"ci.provider.name": "github", "ci.job.name": "tests", "git.commit.head.sha": "head-sha"})
    environment = {"GITHUB_SHA": "b" * 40}
    if source == "override":
        environment.update({"DD_" + key.upper().replace(".", "_"): "user-" + key for key in keys})
    elif source == "sha-only":
        environment["DD_GIT_COMMIT_SHA"] = "c" * 40
    if source == "provider":
        local = {}
    elif source == "partial":
        local = {"git.commit.sha": "a" * 40}
    monkeypatch.setattr(ci, "PROVIDERS", [("GITHUB_SHA", lambda env: provider)])
    with (
        mock.patch("ddtrace.ext.ci.git.extract_git_metadata", return_value=local),
        mock.patch("ddtrace.ext.ci.git.extract_git_head_metadata", return_value={}),
    ):
        tags = ci.tags(environment)
    for key in keys:
        if source == "override":
            assert tags[key] == "user-" + key
        elif source == "provider":
            assert tags[key] == provider[key]
        elif source == "sha-only" and key == git.COMMIT_SHA:
            assert tags[key] == "c" * 40
        elif source == "sha-only" and (key == git.TAG or key.startswith("git.commit.")):
            assert key not in tags
        elif key in local:
            assert tags[key] == local[key]
        else:
            assert key not in tags
    assert tags["ci.job.name"] == "tests"
    assert tags["git.commit.head.sha"] == "head-sha"


@pytest.mark.parametrize(
    "tag,branch,expected_tag",
    [(None, None, None), ("explicit-tag", None, "explicit-tag"), (None, "refs/tags/explicit-tag", "explicit-tag")],
)
def test_sha_override_does_not_restore_inferred_provider_tag(monkeypatch, tag, branch, expected_tag):
    environment = {"GITHUB_SHA": "b" * 40, "DD_GIT_COMMIT_SHA": "c" * 40}
    if tag:
        environment["DD_GIT_TAG"] = tag
    if branch:
        environment["DD_GIT_BRANCH"] = branch
    provider = {
        git.COMMIT_SHA: "b" * 40,
        git.BRANCH: "refs/tags/provider-tag",
        "ci.job.name": "tests",
        git.COMMIT_HEAD_SHA: "head-sha",
    }
    monkeypatch.setattr(ci, "PROVIDERS", [("GITHUB_SHA", lambda env: provider)])
    with (
        mock.patch("ddtrace.ext.ci.git.extract_git_metadata", return_value={}),
        mock.patch("ddtrace.ext.ci.git.extract_git_head_metadata", return_value={}),
    ):
        tags = ci.tags(environment)
    assert tags[git.COMMIT_SHA] == "c" * 40
    assert tags.get(git.TAG) == expected_tag
    assert git.BRANCH not in tags
    assert tags["ci.job.name"] == "tests"
    assert tags[git.COMMIT_HEAD_SHA] == "head-sha"


@pytest.mark.parametrize("engine", ["legacy", "current"])
@pytest.mark.parametrize("checkout", ["matched", "pr-head", "nested", "different-revision", "attached", "symlink"])
def test_tested_checkout_identity(monkeypatch, git_repo, tmp_path, engine, checkout):
    from ddtrace.testing.internal.env_tags import get_env_tags

    monkeypatch.chdir(git_repo)
    mirror = "https://mirror.example.com/tools.git"
    git._git_subprocess_cmd(["remote", "set-url", "origin", mirror], cwd=git_repo)
    sha = git.extract_commit_sha(cwd=git_repo)
    checkout_root = git.extract_workspace_path(cwd=git_repo)
    trace = tmp_path / "git.trace"
    if checkout != "attached":
        git._git_subprocess_cmd(["checkout", "--detach", "HEAD"], cwd=git_repo)
    workspace = git_repo
    if checkout == "nested":
        workspace = os.path.dirname(git_repo)
    elif checkout == "symlink":
        link = tmp_path / "workspace-link"
        link.symlink_to(git_repo, target_is_directory=True)
        workspace = str(link)
    environment = {
        "GITHUB_ACTIONS": "true",
        "GIT_TRACE": str(trace),
        "GITHUB_WORKSPACE": workspace,
        "GITHUB_SHA": sha if checkout not in ("pr-head", "different-revision") else "b" * 40,
        "GITHUB_REPOSITORY": "example/workflow",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REF": "refs/heads/topic",
    }
    if checkout == "pr-head":
        event = tmp_path / "event.json"
        event.write_text(json.dumps({"pull_request": {"head": {"sha": sha}, "base": {"ref": "main"}}}))
        environment.update(
            {
                "GITHUB_REF": "refs/pull/123/merge",
                "GITHUB_HEAD_REF": "topic",
                "GITHUB_EVENT_PATH": str(event),
            }
        )
    monkeypatch.setenv("GIT_TRACE", str(trace))
    monkeypatch.setattr(os, "environ", environment)
    with mock.patch("ddtrace.testing.internal.env_tags.get_offline_mode") as offline:
        offline.return_value.payload_files_enabled = False
        offline.return_value.manifest_enabled = False
        tags = ci.tags(environment, cwd=git_repo) if engine == "legacy" else get_env_tags()

    matched = checkout in ("matched", "pr-head", "symlink")
    expected = {
        "git.commit.sha": sha,
        "git.checkout.root": checkout_root,
        "ci.workspace_path": workspace,
        "git.checkout.is_custom": "true" if checkout == "nested" else None,
        "git.branch": "topic" if matched else ("master" if checkout == "attached" else None),
        "git.repository_url": "https://github.com/example/workflow.git" if matched else mirror,
        "ci.git.merge_commit_sha": "b" * 40 if checkout == "pr-head" else None,
    }
    assert {key: tags.get(key) for key in expected} == expected

    assert trace.read_text().count("built-in: git rev-parse --show-toplevel") == 1


@pytest.mark.parametrize("engine", ["legacy", "current"])
@pytest.mark.parametrize(
    "scenario",
    [
        "different-root",
        "different-root-ssh-url",
        "missing-workspace",
        "different-revision",
        "different-root-tag",
        "different-revision-tag",
        "different-repo",
    ],
)
def test_detached_checkout_same_repo_restores_provider_branch(monkeypatch, git_repo, tmp_path, engine, scenario):
    from ddtrace.testing.internal.env_tags import get_env_tags

    monkeypatch.chdir(git_repo)
    local_url = (
        "git@github.com:Example/Workflow.git"
        if scenario == "different-root-ssh-url"
        else (
            "https://github.com/example/other-repo.git"
            if scenario == "different-repo"
            else "https://github.com/example/workflow.git"
        )
    )
    git._git_subprocess_cmd(["remote", "set-url", "origin", local_url], cwd=git_repo)
    sha = git.extract_commit_sha(cwd=git_repo)
    checkout_root = git.extract_workspace_path(cwd=git_repo)
    git._git_subprocess_cmd(["checkout", "--detach", "HEAD"], cwd=git_repo)

    other_root = str(tmp_path / "host-workspace")
    workspace = (
        None
        if scenario == "missing-workspace"
        else (git_repo if scenario in ("different-revision", "different-revision-tag") else other_root)
    )
    is_tag = scenario in ("different-root-tag", "different-revision-tag")
    environment = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_SHA": "b" * 40 if scenario in ("different-revision", "different-revision-tag") else sha,
        "GITHUB_REPOSITORY": "example/workflow",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REF": "refs/tags/v1.2.3" if is_tag else "refs/heads/topic",
    }
    if workspace is not None:
        environment["GITHUB_WORKSPACE"] = workspace
    monkeypatch.setattr(os, "environ", environment)
    with mock.patch("ddtrace.testing.internal.env_tags.get_offline_mode") as offline:
        offline.return_value.payload_files_enabled = False
        offline.return_value.manifest_enabled = False
        tags = ci.tags(environment, cwd=git_repo) if engine == "legacy" else get_env_tags()

    expected_branch = (
        "topic"
        if scenario in ("different-root", "different-root-ssh-url", "missing-workspace", "different-revision")
        else None
    )
    expected_tag = "v1.2.3" if scenario == "different-root-tag" else None
    assert tags.get(git.BRANCH) == expected_branch
    assert tags.get(git.TAG) == expected_tag
    assert tags.get(git.REPOSITORY_URL) == local_url
    assert tags.get(git.COMMIT_SHA) == sha
    assert tags.get(git.CHECKOUT_ROOT) == checkout_root
    if scenario == "missing-workspace":
        assert tags.get(ci.WORKSPACE_PATH) == checkout_root
        assert tags.get(git.CHECKOUT_IS_CUSTOM) is None
    elif workspace != git_repo:
        assert tags.get(ci.WORKSPACE_PATH) == other_root
        assert tags.get(git.CHECKOUT_IS_CUSTOM) == "true"
    else:
        assert tags.get(git.CHECKOUT_IS_CUSTOM) is None


@pytest.mark.parametrize(
    "left,right,expected",
    [
        ("https://github.com/Example/Workflow.git", "https://github.com/example/workflow.git", True),
        ("git@github.com:Example/Workflow.git", "https://github.com/example/workflow", True),
        ("ssh://git@github.com:22/example/workflow.git/", "https://github.com/example/workflow.git", True),
        (
            "https://git@gitlab.com/group/sub/repo.git",
            "git@gitlab.com:group/sub/repo.git",
            True,
        ),
        (
            "ssh://ssh.dev.azure.com/v3/org/project/repo",
            "https://dev.azure.com/org/project/_git/repo",
            True,
        ),
        ("https://github.com/example/workflow.git", "https://github.com/example/other.git", False),
        ("https://mirror.example.com/example/workflow.git", "https://github.com/example/workflow.git", False),
        ("None/None.git", "https://github.com/example/workflow.git", False),
        ("/tmp/repo", "https://github.com/example/workflow.git", False),
        (None, "https://github.com/example/workflow.git", False),
        ("", "", False),
    ],
)
def test_same_repository_url(left, right, expected):
    assert git._same_repository_url(left, right) is expected


def test_detached_checkout_gitlab_tag_pipeline_different_sha_does_not_borrow_tag():
    from typing import Optional

    local: dict[str, Optional[str]] = {
        git.COMMIT_SHA: "a" * 40,
        git.REPOSITORY_URL: "https://gitlab.com/example/workflow.git",
        git.CHECKOUT_ROOT: "/app",
    }
    provider: dict[str, Optional[str]] = {
        git.COMMIT_SHA: "b" * 40,
        git.REPOSITORY_URL: "https://git@gitlab.com/example/workflow.git",
        git.BRANCH: "v1.2.3",
        git.TAG: "v1.2.3",
        ci.WORKSPACE_PATH: "/builds/example/workflow",
    }
    tags = git._select_checkout_tags(local, provider)
    assert git.BRANCH not in tags
    assert git.TAG not in tags


@pytest.mark.parametrize("engine", ["legacy", "current"])
def test_upload_requires_selected_commit(git_repo, engine):
    from pathlib import Path

    from ddtrace.internal.ci_visibility.git_client import CIVisibilityGitClient
    from ddtrace.testing.internal.session_manager import SessionManager

    assert git.extract_commit_sha(cwd=git_repo)
    if engine == "legacy":
        with mock.patch.object(CIVisibilityGitClient, "_search_commits", return_value=None) as search:
            CIVisibilityGitClient._run_protocol(
                mock.Mock(), mock.Mock(), "http://localhost", mock.Mock(), _tags={}, cwd=git_repo
            )
            search.assert_not_called()
    else:
        manager = SessionManager.__new__(SessionManager)
        manager.env_tags = {}
        manager.workspace_path = Path(git_repo)
        manager.api_client = mock.Mock()
        manager.api_client.get_known_commits.return_value = None
        with mock.patch("ddtrace.testing.internal.session_manager.TelemetryAPI"):
            manager._do_upload_git_data()
        manager.api_client.get_known_commits.assert_not_called()


@pytest.mark.parametrize("engine", ["legacy", "current"])
@pytest.mark.parametrize(
    "checkout", ["nested", "different-revision", "override", "override-base", "proven-head", "unreadable-override"]
)
def test_checkout_excludes_foreign_pr_operations(monkeypatch, git_repo, tmp_path, engine, checkout):
    from ddtrace.testing.internal.ci import get_ci_tags
    from ddtrace.testing.internal.env_tags import get_env_tags

    monkeypatch.chdir(git_repo)
    sha = git.extract_commit_sha(cwd=git_repo)
    event = tmp_path / "event.json"
    head = sha if checkout == "proven-head" else "f" * 40
    event.write_text(
        json.dumps({"pull_request": {"head": {"sha": head}, "base": {"ref": "outer-main", "sha": "e" * 40}}})
    )
    environment = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_WORKSPACE": os.path.dirname(git_repo) if checkout in ("nested", "override-base") else git_repo,
        "GITHUB_SHA": "b" * 40 if checkout in ("different-revision", "proven-head") else sha,
        "GITHUB_REPOSITORY": "example/workflow",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REF": "refs/pull/123/merge",
        "GITHUB_HEAD_REF": "topic",
        "GITHUB_EVENT_PATH": str(event),
    }
    if checkout in ("override", "unreadable-override"):
        environment["DD_GIT_COMMIT_SHA"] = "c" * 40
    if checkout == "override-base":
        environment["DD_GIT_PULL_REQUEST_BASE_BRANCH_SHA"] = "d" * 40
    monkeypatch.setattr(os, "environ", environment)
    target = (
        "ddtrace.ext.git.extract_git_head_metadata"
        if engine == "legacy"
        else "ddtrace.testing.internal.git.get_git_head_tags_from_git_command"
    )
    source = (
        "ddtrace.ext.git.extract_git_metadata"
        if engine == "legacy"
        else "ddtrace.testing.internal.git.get_git_tags_from_git_command"
    )
    unreadable = mock.patch(source, return_value={}) if checkout == "unreadable-override" else nullcontext()
    with (
        unreadable,
        mock.patch(target, return_value={}) as metadata,
        mock.patch("ddtrace.testing.internal.env_tags.get_offline_mode") as offline,
    ):
        offline.return_value.payload_files_enabled = False
        offline.return_value.manifest_enabled = False
        tags = ci.tags(environment, cwd=git_repo) if engine == "legacy" else get_env_tags()
    assert tags[git.COMMIT_HEAD_SHA] == head  # Keep workflow relationships on events.
    with mock.patch("ddtrace.testing.internal.env_tags.get_offline_mode") as offline:
        offline.return_value.payload_files_enabled = False
        if engine == "current":
            from ddtrace.testing.internal.env_tags import get_git_operation_tags

            operation_tags = get_git_operation_tags(tags)
        else:
            operation_tags = git._get_git_operation_tags(
                tags, get_ci_tags(environment), git.extract_user_git_metadata(environment)
            )
    if checkout == "proven-head":
        assert metadata.call_count == 1
        assert operation_tags[git.COMMIT_HEAD_SHA] == sha
        assert operation_tags[git.PULL_REQUEST_BASE_BRANCH_HEAD_SHA] == "e" * 40
    else:
        metadata.assert_not_called()
        assert git.COMMIT_HEAD_SHA not in operation_tags
        assert git.PULL_REQUEST_BASE_BRANCH_HEAD_SHA not in operation_tags
        assert operation_tags.get(git.PULL_REQUEST_BASE_BRANCH_SHA) == (
            "d" * 40 if checkout == "override-base" else None
        )
    assert operation_tags[git.COMMIT_SHA] == ("c" * 40 if checkout in ("override", "unreadable-override") else sha)


@pytest.mark.parametrize("engine", ["legacy", "current"])
@pytest.mark.parametrize("setting", ["DD_GIT_BRANCH", "DD_GIT_TAG"])
def test_checkout_explicit_ref_priority(monkeypatch, git_repo, engine, setting):
    from ddtrace.testing.internal.env_tags import get_env_tags

    monkeypatch.chdir(git_repo)
    git._git_subprocess_cmd(["tag", "local-tag"], cwd=git_repo)
    if setting == "DD_GIT_BRANCH":
        git._git_subprocess_cmd(["checkout", "--detach", "HEAD"], cwd=git_repo)
    monkeypatch.setattr(os, "environ", {setting: "explicit-ref"})
    tags = ci.tags(os.environ, cwd=git_repo) if engine == "legacy" else get_env_tags()
    chosen, other = (git.BRANCH, git.TAG) if setting == "DD_GIT_BRANCH" else (git.TAG, git.BRANCH)
    assert tags[chosen] == "explicit-ref"
    assert not tags.get(other)


@pytest.mark.parametrize(
    "provider,environment,expected",
    [
        ("github", {"GITHUB_REF": "refs/pull/123/merge", "GITHUB_SHA": "A" * 40}, "a" * 40),
        ("github", {"GITHUB_REF": "refs/heads/main", "GITHUB_SHA": "a" * 40}, None),
        ("github", {"GITHUB_REF": "refs/pull/123/merge", "GITHUB_SHA": "invalid"}, None),
        (
            "gitlab",
            {"CI_MERGE_REQUEST_IID": "12", "CI_MERGE_REQUEST_EVENT_TYPE": "merged_result", "CI_COMMIT_SHA": "a" * 40},
            "a" * 40,
        ),
        (
            "gitlab",
            {"CI_MERGE_REQUEST_IID": "12", "CI_MERGE_REQUEST_EVENT_TYPE": "merge_train", "CI_COMMIT_SHA": "a" * 40},
            "a" * 40,
        ),
        (
            "gitlab",
            {"CI_MERGE_REQUEST_IID": "12", "CI_MERGE_REQUEST_EVENT_TYPE": "detached", "CI_COMMIT_SHA": "a" * 40},
            None,
        ),
        (
            "azurepipelines",
            {
                "BUILD_REASON": "PullRequest",
                "BUILD_SOURCEBRANCH": "refs/pull/12/merge",
                "BUILD_SOURCEVERSION": "a" * 40,
            },
            "a" * 40,
        ),
        (
            "azurepipelines",
            {"BUILD_REASON": "Manual", "BUILD_SOURCEBRANCH": "refs/pull/12/merge", "BUILD_SOURCEVERSION": "a" * 40},
            None,
        ),
        (
            "travisci",
            {"TRAVIS_EVENT_TYPE": "pull_request", "TRAVIS_PULL_REQUEST": "12", "TRAVIS_COMMIT": "a" * 40},
            "a" * 40,
        ),
        (
            "travisci",
            {"TRAVIS_EVENT_TYPE": "pull_request", "TRAVIS_PULL_REQUEST": "false", "TRAVIS_COMMIT": "a" * 40},
            None,
        ),
    ],
)
def test_only_identified_provider_merges_are_tagged(provider, environment, expected):
    assert git._get_ci_merge_commit_sha(environment, provider) == expected
