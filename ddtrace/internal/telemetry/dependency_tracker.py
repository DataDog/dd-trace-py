"""Keep the legacy import path for :mod:`_ddtrace_internal.telemetry.dependency_tracker`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Iterable as Iterable
    from functools import lru_cache as lru_cache
    import re as re
    from typing import Any as Any
    from typing import Optional as Optional

    from _ddtrace_internal.telemetry.dependency_tracker import _NORMALIZE_RE as _NORMALIZE_RE
    from _ddtrace_internal.telemetry.dependency_tracker import DependencyTracker as DependencyTracker
    from _ddtrace_internal.telemetry.dependency_tracker import _library_dep_key as _library_dep_key
    from _ddtrace_internal.telemetry.dependency_tracker import _normalize_dep_name as _normalize_dep_name
    from _ddtrace_internal.telemetry.dependency_tracker import log as log
    from _ddtrace_internal.telemetry.dependency_tracker import (
        update_imported_dependencies as update_imported_dependencies,
    )

    from ddtrace.internal.logger import get_logger as get_logger
    from ddtrace.internal.packages import get_module_distribution_versions as get_module_distribution_versions
    from ddtrace.internal.packages import get_version_for_package as get_version_for_package
    from ddtrace.internal.settings._telemetry import config as telemetry_config  # noqa: F401
    from ddtrace.internal.telemetry.inputs import get_library as get_library
    from ddtrace.internal.threads import Lock as Lock

    from . import modules as modules
    from .dependency import DependencyEntry as DependencyEntry
    from .dependency import attach_reachability_metadata as attach_reachability_metadata
    from .dependency import register_cve_metadata as register_cve_metadata
    from .inputs import dependency_metadata_enabled as dependency_metadata_enabled
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.dependency_tracker")
