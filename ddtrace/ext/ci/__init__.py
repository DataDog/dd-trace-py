"""Bridge: this module *is* ``_ddtrace_testing.ext.ci``, from the extracted ``ddtrace-testing`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import MutableMapping as MutableMapping  # noqa: F401

    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_testing.ext import git as git  # noqa: F401
    from _ddtrace_testing.ext.ci import _CI_ENV_VARS as _CI_ENV_VARS  # noqa: F401
    from _ddtrace_testing.ext.ci import _RE_URL as _RE_URL  # noqa: F401
    from _ddtrace_testing.ext.ci import CI_APP_TEST_ORIGIN as CI_APP_TEST_ORIGIN  # noqa: F401
    from _ddtrace_testing.ext.ci import GIT_MERGE_COMMIT_SHA as GIT_MERGE_COMMIT_SHA  # noqa: F401
    from _ddtrace_testing.ext.ci import JOB_ID as JOB_ID  # noqa: F401
    from _ddtrace_testing.ext.ci import JOB_NAME as JOB_NAME  # noqa: F401
    from _ddtrace_testing.ext.ci import JOB_URL as JOB_URL  # noqa: F401
    from _ddtrace_testing.ext.ci import LIBRARY_VERSION as LIBRARY_VERSION  # noqa: F401
    from _ddtrace_testing.ext.ci import NODE_LABELS as NODE_LABELS  # noqa: F401
    from _ddtrace_testing.ext.ci import NODE_NAME as NODE_NAME  # noqa: F401
    from _ddtrace_testing.ext.ci import OS_ARCHITECTURE as OS_ARCHITECTURE  # noqa: F401
    from _ddtrace_testing.ext.ci import OS_PLATFORM as OS_PLATFORM  # noqa: F401
    from _ddtrace_testing.ext.ci import OS_VERSION as OS_VERSION  # noqa: F401
    from _ddtrace_testing.ext.ci import PIPELINE_DISPLAY_NAME as PIPELINE_DISPLAY_NAME  # noqa: F401
    from _ddtrace_testing.ext.ci import PIPELINE_ID as PIPELINE_ID  # noqa: F401
    from _ddtrace_testing.ext.ci import PIPELINE_NAME as PIPELINE_NAME  # noqa: F401
    from _ddtrace_testing.ext.ci import PIPELINE_NUMBER as PIPELINE_NUMBER  # noqa: F401
    from _ddtrace_testing.ext.ci import PIPELINE_URL as PIPELINE_URL  # noqa: F401
    from _ddtrace_testing.ext.ci import PROVIDER_NAME as PROVIDER_NAME  # noqa: F401
    from _ddtrace_testing.ext.ci import PROVIDERS as PROVIDERS  # noqa: F401
    from _ddtrace_testing.ext.ci import RUNTIME_NAME as RUNTIME_NAME  # noqa: F401
    from _ddtrace_testing.ext.ci import RUNTIME_VERSION as RUNTIME_VERSION  # noqa: F401
    from _ddtrace_testing.ext.ci import STAGE_NAME as STAGE_NAME  # noqa: F401
    from _ddtrace_testing.ext.ci import WORKSPACE_PATH as WORKSPACE_PATH  # noqa: F401
    from _ddtrace_testing.ext.ci import _filter_sensitive_info as _filter_sensitive_info  # noqa: F401
    from _ddtrace_testing.ext.ci import _get_runtime_and_os_metadata as _get_runtime_and_os_metadata  # noqa: F401
    from _ddtrace_testing.ext.ci import extract_appveyor as extract_appveyor  # noqa: F401
    from _ddtrace_testing.ext.ci import extract_azure_pipelines as extract_azure_pipelines  # noqa: F401
    from _ddtrace_testing.ext.ci import extract_bitbucket as extract_bitbucket  # noqa: F401
    from _ddtrace_testing.ext.ci import extract_bitrise as extract_bitrise  # noqa: F401
    from _ddtrace_testing.ext.ci import extract_buddy as extract_buddy  # noqa: F401
    from _ddtrace_testing.ext.ci import extract_buildkite as extract_buildkite  # noqa: F401
    from _ddtrace_testing.ext.ci import extract_circle_ci as extract_circle_ci  # noqa: F401
    from _ddtrace_testing.ext.ci import extract_codebuild as extract_codebuild  # noqa: F401
    from _ddtrace_testing.ext.ci import extract_codefresh as extract_codefresh  # noqa: F401
    from _ddtrace_testing.ext.ci import extract_drone as extract_drone  # noqa: F401
    from _ddtrace_testing.ext.ci import extract_github_actions as extract_github_actions  # noqa: F401
    from _ddtrace_testing.ext.ci import extract_gitlab as extract_gitlab  # noqa: F401
    from _ddtrace_testing.ext.ci import extract_jenkins as extract_jenkins  # noqa: F401
    from _ddtrace_testing.ext.ci import extract_teamcity as extract_teamcity  # noqa: F401
    from _ddtrace_testing.ext.ci import extract_travis as extract_travis  # noqa: F401
    from _ddtrace_testing.ext.ci import github_actions as github_actions  # noqa: F401
    from _ddtrace_testing.ext.ci import log as log  # noqa: F401
    from _ddtrace_testing.ext.ci import tags as tags  # noqa: F401
else:
    _module = import_module("_ddtrace_testing.ext.ci")
    sys.modules[__name__] = _module

    from ddtrace.internal._package_bridge import alias_submodules

    alias_submodules(__name__, "_ddtrace_testing.ext.ci")
