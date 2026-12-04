"""Bridge: this module *is* ``_ddtrace_testing.ext.ci.github_actions``.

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
    from _ddtrace_testing.ext.ci.github_actions import _CI_ENV_VARS as _CI_ENV_VARS  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import _JOB_ID as _JOB_ID  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import _JOB_NAME as _JOB_NAME  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import _JOB_URL as _JOB_URL  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import _PIPELINE_ID as _PIPELINE_ID  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import _PIPELINE_NAME as _PIPELINE_NAME  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import _PIPELINE_NUMBER as _PIPELINE_NUMBER  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import _PIPELINE_URL as _PIPELINE_URL  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import _PROVIDER_NAME as _PROVIDER_NAME  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import _RE_URL as _RE_URL  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import _WORKSPACE_PATH as _WORKSPACE_PATH  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import CHECK_RUN_ID_REGEX as CHECK_RUN_ID_REGEX  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import DIAG_DIRS_DARWIN as DIAG_DIRS_DARWIN  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import DIAG_DIRS_LINUX as DIAG_DIRS_LINUX  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import JOB_CHECK_RUN_ID_ENV as JOB_CHECK_RUN_ID_ENV  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import MAX_DIAG_FILE_SIZE as MAX_DIAG_FILE_SIZE  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import _filter_sensitive_info as _filter_sensitive_info  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import _get_diag_dirs as _get_diag_dirs  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import _get_job_id as _get_job_id  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import (
        _try_extract_job_id_from_diag as _try_extract_job_id_from_diag,  # noqa: F401
    )
    from _ddtrace_testing.ext.ci.github_actions import (
        _try_extract_job_id_from_file as _try_extract_job_id_from_file,  # noqa: F401
    )
    from _ddtrace_testing.ext.ci.github_actions import extract_github_actions as extract_github_actions  # noqa: F401
    from _ddtrace_testing.ext.ci.github_actions import log as log  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.ext.ci.github_actions")
