"""Bridge: this module *is* ``_ddtrace_testing.ext.git``, from the extracted ``ddtrace-testing`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Generator as Generator  # noqa: F401
    from collections.abc import MutableMapping as MutableMapping  # noqa: F401
    from shutil import which as which  # noqa: F401
    from tempfile import TemporaryDirectory as TemporaryDirectory  # noqa: F401

    from _ddtrace_internal import compat as compat  # noqa: F401
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_internal.utils.cache import cached as cached  # noqa: F401
    from _ddtrace_internal.utils.time import StopWatch as StopWatch  # noqa: F401
    from _ddtrace_testing.ext.git import _RE_ORIGIN as _RE_ORIGIN  # noqa: F401
    from _ddtrace_testing.ext.git import _RE_REFS as _RE_REFS  # noqa: F401
    from _ddtrace_testing.ext.git import _RE_TAGS as _RE_TAGS  # noqa: F401
    from _ddtrace_testing.ext.git import BRANCH as BRANCH  # noqa: F401
    from _ddtrace_testing.ext.git import CHECKOUT_IS_CUSTOM as CHECKOUT_IS_CUSTOM  # noqa: F401
    from _ddtrace_testing.ext.git import CHECKOUT_ROOT as CHECKOUT_ROOT  # noqa: F401
    from _ddtrace_testing.ext.git import CI_MERGE_COMMIT_SHA as CI_MERGE_COMMIT_SHA  # noqa: F401
    from _ddtrace_testing.ext.git import COMMIT_AUTHOR_DATE as COMMIT_AUTHOR_DATE  # noqa: F401
    from _ddtrace_testing.ext.git import COMMIT_AUTHOR_EMAIL as COMMIT_AUTHOR_EMAIL  # noqa: F401
    from _ddtrace_testing.ext.git import COMMIT_AUTHOR_NAME as COMMIT_AUTHOR_NAME  # noqa: F401
    from _ddtrace_testing.ext.git import COMMIT_COMMITTER_DATE as COMMIT_COMMITTER_DATE  # noqa: F401
    from _ddtrace_testing.ext.git import COMMIT_COMMITTER_EMAIL as COMMIT_COMMITTER_EMAIL  # noqa: F401
    from _ddtrace_testing.ext.git import COMMIT_COMMITTER_NAME as COMMIT_COMMITTER_NAME  # noqa: F401
    from _ddtrace_testing.ext.git import COMMIT_HEAD_AUTHOR_DATE as COMMIT_HEAD_AUTHOR_DATE  # noqa: F401
    from _ddtrace_testing.ext.git import COMMIT_HEAD_AUTHOR_EMAIL as COMMIT_HEAD_AUTHOR_EMAIL  # noqa: F401
    from _ddtrace_testing.ext.git import COMMIT_HEAD_AUTHOR_NAME as COMMIT_HEAD_AUTHOR_NAME  # noqa: F401
    from _ddtrace_testing.ext.git import COMMIT_HEAD_COMMITTER_DATE as COMMIT_HEAD_COMMITTER_DATE  # noqa: F401
    from _ddtrace_testing.ext.git import COMMIT_HEAD_COMMITTER_EMAIL as COMMIT_HEAD_COMMITTER_EMAIL  # noqa: F401
    from _ddtrace_testing.ext.git import COMMIT_HEAD_COMMITTER_NAME as COMMIT_HEAD_COMMITTER_NAME  # noqa: F401
    from _ddtrace_testing.ext.git import COMMIT_HEAD_MESSAGE as COMMIT_HEAD_MESSAGE  # noqa: F401
    from _ddtrace_testing.ext.git import COMMIT_HEAD_SHA as COMMIT_HEAD_SHA  # noqa: F401
    from _ddtrace_testing.ext.git import COMMIT_MESSAGE as COMMIT_MESSAGE  # noqa: F401
    from _ddtrace_testing.ext.git import COMMIT_SHA as COMMIT_SHA  # noqa: F401
    from _ddtrace_testing.ext.git import MAIN_PACKAGE as MAIN_PACKAGE  # noqa: F401
    from _ddtrace_testing.ext.git import PULL_REQUEST_BASE_BRANCH as PULL_REQUEST_BASE_BRANCH  # noqa: F401
    from _ddtrace_testing.ext.git import (
        PULL_REQUEST_BASE_BRANCH_HEAD_SHA as PULL_REQUEST_BASE_BRANCH_HEAD_SHA,  # noqa: F401
    )
    from _ddtrace_testing.ext.git import PULL_REQUEST_BASE_BRANCH_SHA as PULL_REQUEST_BASE_BRANCH_SHA  # noqa: F401
    from _ddtrace_testing.ext.git import PULL_REQUEST_NUMBER as PULL_REQUEST_NUMBER  # noqa: F401
    from _ddtrace_testing.ext.git import REPOSITORY_URL as REPOSITORY_URL  # noqa: F401
    from _ddtrace_testing.ext.git import TAG as TAG  # noqa: F401
    from _ddtrace_testing.ext.git import GitNotFoundError as GitNotFoundError  # noqa: F401
    from _ddtrace_testing.ext.git import _add_safe_directory_override as _add_safe_directory_override  # noqa: F401
    from _ddtrace_testing.ext.git import (
        _build_git_packfiles_with_details as _build_git_packfiles_with_details,  # noqa: F401
    )
    from _ddtrace_testing.ext.git import (
        _extract_clone_defaultremotename_with_details as _extract_clone_defaultremotename_with_details,
    )  # noqa: F401
    from _ddtrace_testing.ext.git import (
        _extract_latest_commits_with_details as _extract_latest_commits_with_details,  # noqa: F401
    )
    from _ddtrace_testing.ext.git import (
        _extract_remote_url_with_details as _extract_remote_url_with_details,  # noqa: F401
    )
    from _ddtrace_testing.ext.git import (
        _extract_repository_url_with_details as _extract_repository_url_with_details,  # noqa: F401
    )
    from _ddtrace_testing.ext.git import _extract_upstream_sha as _extract_upstream_sha  # noqa: F401
    from _ddtrace_testing.ext.git import _get_ci_merge_commit_sha as _get_ci_merge_commit_sha  # noqa: F401
    from _ddtrace_testing.ext.git import _get_device_for_path as _get_device_for_path  # noqa: F401
    from _ddtrace_testing.ext.git import _get_executable_path as _get_executable_path  # noqa: F401
    from _ddtrace_testing.ext.git import _get_git_operation_tags as _get_git_operation_tags  # noqa: F401
    from _ddtrace_testing.ext.git import _get_rev_list as _get_rev_list  # noqa: F401
    from _ddtrace_testing.ext.git import _get_rev_list_with_details as _get_rev_list_with_details  # noqa: F401
    from _ddtrace_testing.ext.git import _git_subprocess_cmd as _git_subprocess_cmd  # noqa: F401
    from _ddtrace_testing.ext.git import (
        _git_subprocess_cmd_with_details as _git_subprocess_cmd_with_details,  # noqa: F401
    )
    from _ddtrace_testing.ext.git import _GitSubprocessDetails as _GitSubprocessDetails  # noqa: F401
    from _ddtrace_testing.ext.git import _is_bare_git_root as _is_bare_git_root  # noqa: F401
    from _ddtrace_testing.ext.git import (
        _is_shallow_repository_with_details as _is_shallow_repository_with_details,  # noqa: F401
    )
    from _ddtrace_testing.ext.git import _matches_provider_revision as _matches_provider_revision  # noqa: F401
    from _ddtrace_testing.ext.git import _normalize_commit_sha as _normalize_commit_sha  # noqa: F401
    from _ddtrace_testing.ext.git import _resolve_git_root as _resolve_git_root  # noqa: F401
    from _ddtrace_testing.ext.git import _resolve_git_root_cached as _resolve_git_root_cached  # noqa: F401
    from _ddtrace_testing.ext.git import _same_checkout_path as _same_checkout_path  # noqa: F401
    from _ddtrace_testing.ext.git import _select_checkout_tags as _select_checkout_tags  # noqa: F401
    from _ddtrace_testing.ext.git import _TagValue as _TagValue  # noqa: F401
    from _ddtrace_testing.ext.git import _unshallow_repository as _unshallow_repository  # noqa: F401
    from _ddtrace_testing.ext.git import (
        _unshallow_repository_with_details as _unshallow_repository_with_details,  # noqa: F401
    )
    from _ddtrace_testing.ext.git import build_git_packfiles as build_git_packfiles  # noqa: F401
    from _ddtrace_testing.ext.git import extract_branch as extract_branch  # noqa: F401
    from _ddtrace_testing.ext.git import extract_commit_message as extract_commit_message  # noqa: F401
    from _ddtrace_testing.ext.git import extract_commit_sha as extract_commit_sha  # noqa: F401
    from _ddtrace_testing.ext.git import extract_git_head_metadata as extract_git_head_metadata  # noqa: F401
    from _ddtrace_testing.ext.git import extract_git_metadata as extract_git_metadata  # noqa: F401
    from _ddtrace_testing.ext.git import extract_git_version as extract_git_version  # noqa: F401
    from _ddtrace_testing.ext.git import extract_latest_commits as extract_latest_commits  # noqa: F401
    from _ddtrace_testing.ext.git import extract_remote_url as extract_remote_url  # noqa: F401
    from _ddtrace_testing.ext.git import extract_repository_url as extract_repository_url  # noqa: F401
    from _ddtrace_testing.ext.git import extract_user_git_metadata as extract_user_git_metadata  # noqa: F401
    from _ddtrace_testing.ext.git import extract_user_info as extract_user_info  # noqa: F401
    from _ddtrace_testing.ext.git import extract_workspace_path as extract_workspace_path  # noqa: F401
    from _ddtrace_testing.ext.git import get_rev_list_excluding_commits as get_rev_list_excluding_commits  # noqa: F401
    from _ddtrace_testing.ext.git import is_ref_a_tag as is_ref_a_tag  # noqa: F401
    from _ddtrace_testing.ext.git import log as log  # noqa: F401
    from _ddtrace_testing.ext.git import normalize_ref as normalize_ref  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.ext.git")
