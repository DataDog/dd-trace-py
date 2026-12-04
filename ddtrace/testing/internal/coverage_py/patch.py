"""Bridge: this module *is* ``_ddtrace_testing.internal.coverage_py.patch``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.utils.wrappers import unwrap as _u  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.lcov import report_lcov as report_lcov  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import PCT_COVERED_KEY as PCT_COVERED_KEY  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import (
        _cached_coverage_percentage as _cached_coverage_percentage,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.patch import (
        _clear_coverage_current as _clear_coverage_current,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.patch import _coverage_instance as _coverage_instance  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import (
        _is_coverage_available as _is_coverage_available,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.patch import (
        _owns_coverage_instance as _owns_coverage_instance,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.patch import (
        _set_coverage_instance as _set_coverage_instance,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.patch import _supported_versions as _supported_versions  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import (
        clear_coverage_instance as clear_coverage_instance,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.patch import (
        coverage_report_wrapper as coverage_report_wrapper,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.patch import erase_coverage as erase_coverage  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import (
        generate_coverage_report as generate_coverage_report,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.patch import generate_lcov_report as generate_lcov_report  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import get_coverage_data as get_coverage_data  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import get_coverage_instance as get_coverage_instance  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import (
        get_coverage_percentage as get_coverage_percentage,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.patch import get_version as get_version  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import is_coverage_running as is_coverage_running  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import log as log  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import (
        owns_coverage_instance as owns_coverage_instance,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.patch import patch as patch  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import (
        reset_all_coverage_state as reset_all_coverage_state,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.patch import reset_coverage_state as reset_coverage_state  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import run_coverage_report as run_coverage_report  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import set_coverage_instance as set_coverage_instance  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import start_coverage as start_coverage  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import stop_coverage as stop_coverage  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import unpatch as unpatch  # noqa: F401
    from coverage import Coverage as Coverage  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.coverage_py.patch")
