"""Bridge: this module *is* ``_ddtrace_testing.internal.pytest.xdist``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        DD_GIT_PULL_REQUEST_BASE_BRANCH_SHA as DD_GIT_PULL_REQUEST_BASE_BRANCH_SHA,
    )  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        DD_TEST_OPTIMIZATION_MANIFEST_FILE as DD_TEST_OPTIMIZATION_MANIFEST_FILE,
    )  # noqa: F401
    from _ddtrace_testing.internal.constants import XDIST_MANIFEST_DIR_PREFIX as XDIST_MANIFEST_DIR_PREFIX  # noqa: F401
    from _ddtrace_testing.internal.git import GitTag as GitTag  # noqa: F401
    from _ddtrace_testing.internal.manifest import write_manifest_cache as write_manifest_cache  # noqa: F401
    from _ddtrace_testing.internal.offline_mode import get_offline_mode as get_offline_mode  # noqa: F401
    from _ddtrace_testing.internal.offline_mode import reset_offline_mode as reset_offline_mode  # noqa: F401
    from _ddtrace_testing.internal.pytest.xdist import XDIST_AUTO as XDIST_AUTO  # noqa: F401
    from _ddtrace_testing.internal.pytest.xdist import XDIST_LOGICAL as XDIST_LOGICAL  # noqa: F401
    from _ddtrace_testing.internal.pytest.xdist import XDIST_UNSET as XDIST_UNSET  # noqa: F401
    from _ddtrace_testing.internal.pytest.xdist import XdistManifest as XdistManifest  # noqa: F401
    from _ddtrace_testing.internal.pytest.xdist import (
        _cleanup_exported_git_metadata as _cleanup_exported_git_metadata,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.xdist import (
        _export_git_metadata_for_workers as _export_git_metadata_for_workers,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest.xdist import (
        _generated_manifest_owner_pid as _generated_manifest_owner_pid,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.xdist import cleanup_xdist_manifest as cleanup_xdist_manifest  # noqa: F401
    from _ddtrace_testing.internal.pytest.xdist import generate_xdist_manifest as generate_xdist_manifest  # noqa: F401
    from _ddtrace_testing.internal.pytest.xdist import (
        is_xdist_enabled_from_args as is_xdist_enabled_from_args,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.xdist import is_xdist_worker_process as is_xdist_worker_process  # noqa: F401
    from _ddtrace_testing.internal.pytest.xdist import log as log  # noqa: F401
    from _ddtrace_testing.internal.pytest.xdist import parse_worker_value as parse_worker_value  # noqa: F401
    from _ddtrace_testing.internal.pytest.xdist import (
        parse_xdist_args_from_cmd as parse_xdist_args_from_cmd,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.xdist import (
        resolve_inherited_manifest_env as resolve_inherited_manifest_env,  # noqa: F401
    )
    from _ddtrace_testing.internal.session_manager import SessionManager as SessionManager  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.pytest.xdist")
