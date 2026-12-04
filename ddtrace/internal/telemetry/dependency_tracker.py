"""Bridge: this module *is* ``_ddtrace_internal.telemetry.dependency_tracker``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Iterable as Iterable  # noqa: F401
    from functools import lru_cache as lru_cache  # noqa: F401

    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.packages import (
        get_module_distribution_versions as get_module_distribution_versions,  # noqa: F401
    )
    from _ddtrace_internal.packages import get_version_for_package as get_version_for_package  # noqa: F401
    from _ddtrace_internal.settings._telemetry import config as telemetry_config  # noqa: F401
    from _ddtrace_internal.telemetry import modules as modules  # noqa: F401
    from _ddtrace_internal.telemetry.dependency import DependencyEntry as DependencyEntry  # noqa: F401
    from _ddtrace_internal.telemetry.dependency import (
        attach_reachability_metadata as attach_reachability_metadata,  # noqa: F401
    )
    from _ddtrace_internal.telemetry.dependency import register_cve_metadata as register_cve_metadata  # noqa: F401
    from _ddtrace_internal.telemetry.dependency_tracker import _NORMALIZE_RE as _NORMALIZE_RE  # noqa: F401
    from _ddtrace_internal.telemetry.dependency_tracker import DependencyTracker as DependencyTracker  # noqa: F401
    from _ddtrace_internal.telemetry.dependency_tracker import _library_dep_key as _library_dep_key  # noqa: F401
    from _ddtrace_internal.telemetry.dependency_tracker import _normalize_dep_name as _normalize_dep_name  # noqa: F401
    from _ddtrace_internal.telemetry.dependency_tracker import log as log  # noqa: F401
    from _ddtrace_internal.telemetry.dependency_tracker import (
        update_imported_dependencies as update_imported_dependencies,
    )  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import (
        dependency_metadata_enabled as dependency_metadata_enabled,  # noqa: F401
    )
    from _ddtrace_internal.telemetry.inputs import get_library as get_library  # noqa: F401
    from _ddtrace_internal.threads import Lock as Lock  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.dependency_tracker")
