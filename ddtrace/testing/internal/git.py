"""Bridge: this module *is* ``_ddtrace_testing.internal.git``, from the extracted ``ddtrace-testing`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from dataclasses import dataclass as dataclass  # noqa: F401
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.utils.time import StopWatch as StopWatch  # noqa: F401
    from _ddtrace_testing.internal.git import _FCNTL_AVAILABLE as _FCNTL_AVAILABLE  # noqa: F401
    from _ddtrace_testing.internal.git import _LOCK_BASE_DELAY_SECONDS as _LOCK_BASE_DELAY_SECONDS  # noqa: F401
    from _ddtrace_testing.internal.git import _LOCK_MAX_RETRIES as _LOCK_MAX_RETRIES  # noqa: F401
    from _ddtrace_testing.internal.git import _RE_ORIGIN as _RE_ORIGIN  # noqa: F401
    from _ddtrace_testing.internal.git import _RE_REFS as _RE_REFS  # noqa: F401
    from _ddtrace_testing.internal.git import _RE_TAGS as _RE_TAGS  # noqa: F401
    from _ddtrace_testing.internal.git import _UNSHALLOW_LOCK_FILENAME as _UNSHALLOW_LOCK_FILENAME  # noqa: F401
    from _ddtrace_testing.internal.git import (
        _UNSHALLOW_LOCK_RETRY_INTERVAL_SECONDS as _UNSHALLOW_LOCK_RETRY_INTERVAL_SECONDS,
    )  # noqa: F401
    from _ddtrace_testing.internal.git import (
        _UNSHALLOW_LOCK_TIMEOUT_ERROR as _UNSHALLOW_LOCK_TIMEOUT_ERROR,  # noqa: F401
    )
    from _ddtrace_testing.internal.git import (
        _UNSHALLOW_LOCK_TIMEOUT_SECONDS as _UNSHALLOW_LOCK_TIMEOUT_SECONDS,  # noqa: F401
    )
    from _ddtrace_testing.internal.git import Git as Git  # noqa: F401
    from _ddtrace_testing.internal.git import GitTag as GitTag  # noqa: F401
    from _ddtrace_testing.internal.git import GitUserInfo as GitUserInfo  # noqa: F401
    from _ddtrace_testing.internal.git import _contains_in_order as _contains_in_order  # noqa: F401
    from _ddtrace_testing.internal.git import _GitSubprocessDetails as _GitSubprocessDetails  # noqa: F401
    from _ddtrace_testing.internal.git import _is_git_lock_error as _is_git_lock_error  # noqa: F401
    from _ddtrace_testing.internal.git import (
        get_git_head_tags_from_git_command as get_git_head_tags_from_git_command,  # noqa: F401
    )
    from _ddtrace_testing.internal.git import (
        get_git_tags_from_dd_variables as get_git_tags_from_dd_variables,  # noqa: F401
    )
    from _ddtrace_testing.internal.git import (
        get_git_tags_from_git_command as get_git_tags_from_git_command,  # noqa: F401
    )
    from _ddtrace_testing.internal.git import get_workspace_path as get_workspace_path  # noqa: F401
    from _ddtrace_testing.internal.git import is_ref_a_tag as is_ref_a_tag  # noqa: F401
    from _ddtrace_testing.internal.git import log as log  # noqa: F401
    from _ddtrace_testing.internal.git import normalize_ref as normalize_ref  # noqa: F401
    from _ddtrace_testing.internal.telemetry import GitTelemetry as GitTelemetry  # noqa: F401
    from _ddtrace_testing.internal.telemetry import TelemetryAPI as TelemetryAPI  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.git")
