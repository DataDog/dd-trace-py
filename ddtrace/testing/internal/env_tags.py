"""Bridge: this module *is* ``_ddtrace_testing.internal.env_tags``, from the extracted ``ddtrace-testing`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_testing.ext.git import _get_ci_merge_commit_sha as _get_ci_merge_commit_sha  # noqa: F401
    from _ddtrace_testing.ext.git import _get_git_operation_tags as _get_git_operation_tags  # noqa: F401
    from _ddtrace_testing.ext.git import _normalize_commit_sha as _normalize_commit_sha  # noqa: F401
    from _ddtrace_testing.ext.git import _select_checkout_tags as _select_checkout_tags  # noqa: F401
    from _ddtrace_testing.internal import ci as ci  # noqa: F401
    from _ddtrace_testing.internal import git as git  # noqa: F401
    from _ddtrace_testing.internal.ci import CITag as CITag  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        DD_CIVISIBILITY_GIT_UNSHALLOW_ENABLED as DD_CIVISIBILITY_GIT_UNSHALLOW_ENABLED,
    )  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        DD_CIVISIBILITY_GIT_UPLOAD_ENABLED as DD_CIVISIBILITY_GIT_UPLOAD_ENABLED,
    )  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        DD_TEST_OPTIMIZATION_ENV_DATA_FILE as DD_TEST_OPTIMIZATION_ENV_DATA_FILE,
    )  # noqa: F401
    from _ddtrace_testing.internal.env_tags import _PROVIDER_CI as _PROVIDER_CI  # noqa: F401
    from _ddtrace_testing.internal.env_tags import _PROVIDER_GIT_CLIENT as _PROVIDER_GIT_CLIENT  # noqa: F401
    from _ddtrace_testing.internal.env_tags import _PROVIDER_USER_SUPPLIED as _PROVIDER_USER_SUPPLIED  # noqa: F401
    from _ddtrace_testing.internal.env_tags import (
        _check_commit_sha_consistency as _check_commit_sha_consistency,  # noqa: F401
    )
    from _ddtrace_testing.internal.env_tags import _git_fetch_allowed as _git_fetch_allowed  # noqa: F401
    from _ddtrace_testing.internal.env_tags import _read_env_data_file as _read_env_data_file  # noqa: F401
    from _ddtrace_testing.internal.env_tags import _TagDict as _TagDict  # noqa: F401
    from _ddtrace_testing.internal.env_tags import get_custom_dd_tags as get_custom_dd_tags  # noqa: F401
    from _ddtrace_testing.internal.env_tags import get_env_tags as get_env_tags  # noqa: F401
    from _ddtrace_testing.internal.env_tags import get_git_operation_tags as get_git_operation_tags  # noqa: F401
    from _ddtrace_testing.internal.env_tags import log as log  # noqa: F401
    from _ddtrace_testing.internal.env_tags import merge_tags as merge_tags  # noqa: F401
    from _ddtrace_testing.internal.env_tags import normalize_git_tags as normalize_git_tags  # noqa: F401
    from _ddtrace_testing.internal.env_tags import parse_tags_str as parse_tags_str  # noqa: F401
    from _ddtrace_testing.internal.git import GitTag as GitTag  # noqa: F401
    from _ddtrace_testing.internal.git import get_workspace_path as get_workspace_path  # noqa: F401
    from _ddtrace_testing.internal.offline_mode import get_offline_mode as get_offline_mode  # noqa: F401
    from _ddtrace_testing.internal.offline_mode import resolve_rlocation as resolve_rlocation  # noqa: F401
    from _ddtrace_testing.internal.telemetry import TelemetryAPI as TelemetryAPI  # noqa: F401
    from _ddtrace_testing.internal.utils import _filter_sensitive_info as _filter_sensitive_info  # noqa: F401
    from _ddtrace_testing.internal.utils import asbool as asbool  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.env_tags")
