"""Extracted from dd-trace-py (``ddtrace/testing/internal/env_tags.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

import json
import logging
import os
import typing as t

from _ddtrace_internal.logger import (
    logger_name,
)  # port-deviation: the ddtrace.testing modules need dd-trace-py#22394's logger_name too
from _ddtrace_internal.settings import env
from _ddtrace_testing.ext.git import _get_ci_merge_commit_sha
from _ddtrace_testing.ext.git import _get_git_operation_tags
from _ddtrace_testing.ext.git import _normalize_commit_sha
from _ddtrace_testing.ext.git import _select_checkout_tags
from _ddtrace_testing.internal import ci
from _ddtrace_testing.internal import git
from _ddtrace_testing.internal.ci import CITag
from _ddtrace_testing.internal.constants import DD_CIVISIBILITY_GIT_UNSHALLOW_ENABLED
from _ddtrace_testing.internal.constants import DD_CIVISIBILITY_GIT_UPLOAD_ENABLED
from _ddtrace_testing.internal.constants import DD_TEST_OPTIMIZATION_ENV_DATA_FILE
from _ddtrace_testing.internal.git import GitTag
from _ddtrace_testing.internal.git import get_workspace_path
from _ddtrace_testing.internal.offline_mode import get_offline_mode
from _ddtrace_testing.internal.offline_mode import resolve_rlocation
from _ddtrace_testing.internal.telemetry import TelemetryAPI
from _ddtrace_testing.internal.utils import _filter_sensitive_info
from _ddtrace_testing.internal.utils import asbool


log = logging.getLogger(
    logger_name(__name__)
)  # port-deviation: the ddtrace.testing modules need dd-trace-py#22394's logger_name too


_TagDict = dict[str, t.Optional[str]]

# Provider name constants used in commit SHA consistency telemetry
_PROVIDER_USER_SUPPLIED = "user_supplied"
_PROVIDER_CI = "ci_provider"
_PROVIDER_GIT_CLIENT = "git_client"


def merge_tags(target: _TagDict, *tag_dicts: _TagDict) -> None:
    """
    Overwrite tags in the `target` dictionary with tags from the `tag_dicts`.

    Tags in `tag_dicts` that have a None or empty value are ignored. If the same tag appears in multiple `tag_dicts`,
    the last non-empty occurrence wins.
    """
    for tag_dict in tag_dicts:
        for k, v in tag_dict.items():
            if v:  # not None or empty string
                target[k] = v


def _read_env_data_file() -> dict[str, str]:
    """Read CI/Git tags from the environmental data file if available.

    The Bazel rule provides pre-computed CI and Git context via
    ``DD_TEST_OPTIMIZATION_ENV_DATA_FILE``.  This replaces local Git CLI
    enrichment in payload-files mode.
    """

    path = env.get(DD_TEST_OPTIMIZATION_ENV_DATA_FILE)
    if not path:
        return {}
    path = resolve_rlocation(path)
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}
    except (OSError, json.JSONDecodeError, ValueError) as e:
        log.warning("Error reading env data file %s: %s", path, e)
    return {}


def _check_commit_sha_consistency(
    user_supplied_tags: _TagDict,
    ci_provider_tags: _TagDict,
    git_client_tags: _TagDict,
) -> None:
    """Compare git.commit.sha and git.repository_url across all provider pairs and emit telemetry.

    Emits git.commit_sha_discrepancy for each pair where both sides have a value and they differ.
    Always emits exactly one git.commit_sha_match metric.
    """
    if TelemetryAPI._instance is None:
        return

    telemetry = TelemetryAPI.get()

    provider_pairs = [
        (_PROVIDER_GIT_CLIENT, git_client_tags, _PROVIDER_CI, ci_provider_tags),
        (_PROVIDER_USER_SUPPLIED, user_supplied_tags, _PROVIDER_GIT_CLIENT, git_client_tags),
        (_PROVIDER_USER_SUPPLIED, user_supplied_tags, _PROVIDER_CI, ci_provider_tags),
    ]
    fields = [
        (GitTag.COMMIT_SHA, "commit_discrepancy"),
        (GitTag.REPOSITORY_URL, "repository_discrepancy"),
    ]

    has_mismatch = False
    for expected_name, expected_tags, discrepant_name, discrepant_tags in provider_pairs:
        for tag_key, discrepancy_type in fields:
            left = expected_tags.get(tag_key)
            right = discrepant_tags.get(tag_key)
            if left and right and left != right:
                has_mismatch = True
                telemetry.record_commit_sha_discrepancy(expected_name, discrepant_name, discrepancy_type)

    telemetry.record_commit_sha_match(not has_mismatch)


def _git_fetch_allowed() -> bool:
    """Whether git fetches may run during tag collection.

    Both git kill switches default to enabled. Setting either to false opts the
    repository out of any git network access (deepen/unshallow fetches), including
    the PR-head metadata enrichment during SessionManager initialization — which
    runs before the upload path gets a chance to check the switches.
    """
    return asbool(env.get(DD_CIVISIBILITY_GIT_UPLOAD_ENABLED, "true")) and asbool(
        env.get(DD_CIVISIBILITY_GIT_UNSHALLOW_ENABLED, "true")
    )


def get_env_tags() -> dict[str, str]:
    # NOTE: In payload-files mode (Bazel sandbox output), CI/Git/OS/runtime tags
    # must NOT be populated from the local environment or git CLI. Instead, the
    # Bazel rule provides pre-computed context via DD_TEST_OPTIMIZATION_ENV_DATA_FILE.

    offline = get_offline_mode()
    if offline.payload_files_enabled:
        log.debug("Payload-files mode active: reading tags from env data file instead of local git")
        env_data_tags = _read_env_data_file()
        # Bazel provider fallback: if no CI provider was detected, tag as "bazel"
        if CITag.PROVIDER_NAME not in env_data_tags:
            env_data_tags[CITag.PROVIDER_NAME] = "bazel"
        return env_data_tags

    tags: _TagDict = {}

    local_git_tags = git.get_git_tags_from_git_command()
    ci_provider_tags = ci.get_ci_tags(os.environ)
    user_supplied_tags = git.get_git_tags_from_dd_variables(os.environ)

    if merge_sha := _get_ci_merge_commit_sha(os.environ, ci_provider_tags.get(CITag.PROVIDER_NAME)):
        ci_provider_tags[CITag.GIT_MERGE_COMMIT_SHA] = merge_sha
    tags = _select_checkout_tags(local_git_tags, ci_provider_tags)
    explicit_sha = user_supplied_tags.get(GitTag.COMMIT_SHA)
    if explicit_sha and explicit_sha.lower() != (tags.get(GitTag.COMMIT_SHA) or "").lower():
        if git.is_ref_a_tag(tags.get(GitTag.BRANCH)):
            tags.pop(GitTag.BRANCH, None)
        tags = {
            key: value
            for key, value in tags.items()
            if key != GitTag.TAG
            and not (
                key.startswith("git.commit.") and key != GitTag.COMMIT_SHA and not key.startswith("git.commit.head.")
            )
        }
    if (
        local_git_tags.get(GitTag.COMMIT_SHA)
        and user_supplied_tags.get(GitTag.BRANCH)
        and not user_supplied_tags.get(GitTag.TAG)
    ):
        tags.pop(GitTag.TAG, None)
    elif (
        local_git_tags.get(GitTag.COMMIT_SHA)
        and user_supplied_tags.get(GitTag.TAG)
        and not user_supplied_tags.get(GitTag.BRANCH)
    ):
        tags.pop(GitTag.BRANCH, None)
    merge_tags(tags, user_supplied_tags, get_custom_dd_tags(os.environ))

    _check_commit_sha_consistency(user_supplied_tags, ci_provider_tags, local_git_tags)

    operation_tags = _get_git_operation_tags(tags, ci_provider_tags, user_supplied_tags)
    if head_sha := operation_tags.get(GitTag.COMMIT_HEAD_SHA):
        merge_tags(tags, git.get_git_head_tags_from_git_command(head_sha, allow_fetch=_git_fetch_allowed()))

    normalize_git_tags(tags)

    if workspace_path := tags.get(CITag.WORKSPACE_PATH):
        # DEV: expanduser() requires HOME to be correctly set, so there is no point in accepting the environment as a
        # parameter in this function, the variables have to be in os.environ.
        tags[CITag.WORKSPACE_PATH] = os.path.expanduser(workspace_path)
    else:
        tags[CITag.WORKSPACE_PATH] = str(get_workspace_path())

    # Allow JOB_ID environment variable to override job ID from any provider
    if job_id := env.get("JOB_ID"):
        tags[CITag.JOB_ID] = job_id

    # Bazel provider fallback (manifest-only mode without payload-files).
    # Only for a manifest an external tool gave us. A manifest we generated ourselves for pytest-xdist
    # workers carries no information about the environment: inferring "bazel" from it would mislabel every worker
    # event in a plain `pytest -n auto` run on a machine with no recognized CI provider.
    if offline.manifest_enabled and not offline.manifest_self_generated and not tags.get(CITag.PROVIDER_NAME):
        tags[CITag.PROVIDER_NAME] = "bazel"

    return {k: v for k, v in tags.items() if v}


def get_git_operation_tags(tags: dict[str, str]) -> dict[str, str]:
    if get_offline_mode().payload_files_enabled:
        return tags
    provider = ci.get_ci_tags(os.environ)
    if merge_sha := _get_ci_merge_commit_sha(os.environ, provider.get(CITag.PROVIDER_NAME)):
        provider[CITag.GIT_MERGE_COMMIT_SHA] = merge_sha
    return _get_git_operation_tags(tags, provider, git.get_git_tags_from_dd_variables(os.environ))


def normalize_git_tags(tags: _TagDict) -> None:
    for key in (
        GitTag.COMMIT_SHA,
        GitTag.COMMIT_HEAD_SHA,
        GitTag.PULL_REQUEST_BASE_BRANCH_SHA,
        GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA,
    ):
        if key in tags:
            tags[key] = _normalize_commit_sha(tags[key])
    # if git.BRANCH is a tag, we associate its value to TAG instead of BRANCH
    branch = tags.get(GitTag.BRANCH)
    tag = tags.get(GitTag.TAG)

    if branch and git.is_ref_a_tag(branch):
        if tag:
            tags[GitTag.TAG] = git.normalize_ref(tag)
        else:
            tags[GitTag.TAG] = git.normalize_ref(branch)
        del tags[GitTag.BRANCH]
    else:
        tags[GitTag.BRANCH] = git.normalize_ref(branch)
        tags[GitTag.TAG] = git.normalize_ref(tag)

    tags[GitTag.PULL_REQUEST_BASE_BRANCH] = git.normalize_ref(tags.get(GitTag.PULL_REQUEST_BASE_BRANCH))
    tags[GitTag.REPOSITORY_URL] = _filter_sensitive_info(tags.get(GitTag.REPOSITORY_URL))


def parse_tags_str(tags_str: t.Optional[str]) -> dict[str, str]:
    """
    Parses a string containing key-value pairs and returns a dictionary.
    Key-value pairs are delimited by ':', and pairs are separated by whitespace, comma, OR BOTH.

    This implementation aligns with the way tags are parsed by the Agent and other Datadog SDKs

    :param tags_str: A string of the above form to parse tags from.
    :return: A dict containing the tags that were parsed.
    """
    tags: dict[str, str] = {}
    if not tags_str:
        return tags

    # falling back to comma as separator
    separator = "," if "," in tags_str else " "

    for tag in tags_str.split(separator):
        tag = tag.strip()
        if not tag:
            # skip empty tags
            continue
        elif ":" in tag:
            # if tag contains a colon, split on the first colon
            key, val = tag.split(":", 1)
        else:
            # if tag does not contain a colon, use the whole string as the key
            key, val = tag, ""
        key, val = key.strip(), val.strip()
        if key:
            # only add the tag if the key is not empty
            tags[key] = val
    return tags


def get_custom_dd_tags(env: t.MutableMapping[str, str]) -> _TagDict:
    tags: _TagDict = {}
    tags.update(parse_tags_str(env.get("DD_TAGS")))
    tags.update(parse_tags_str(env.get("_CI_DD_TAGS")))
    return tags
