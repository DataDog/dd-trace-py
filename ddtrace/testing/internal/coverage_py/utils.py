"""Bridge: this module *is* ``_ddtrace_testing.internal.coverage_py.utils``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_internal.utils.formats import asbool as asbool  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.data import (
        _original_sys_argv_command as _original_sys_argv_command,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.lcov import report_lcov as report_lcov  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import get_coverage_instance as get_coverage_instance  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import is_coverage_running as is_coverage_running  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import (
        owns_coverage_instance as owns_coverage_instance,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.utils import _build_path_aliases as _build_path_aliases  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.utils import _cleanup_temp_file as _cleanup_temp_file  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.utils import (
        _combine_delegated_coverage_data as _combine_delegated_coverage_data,
    )  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.utils import (
        _command_invokes_coverage_run as _command_invokes_coverage_run,
    )  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.utils import (
        _find_pytest_cov_instance as _find_pytest_cov_instance,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.utils import _generate_lcov_report as _generate_lcov_report  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.utils import (
        _is_coverage_invoked_by_coverage_run as _is_coverage_invoked_by_coverage_run,
    )  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.utils import _is_coverage_patched as _is_coverage_patched  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.utils import (
        _is_pytest_cov_available as _is_pytest_cov_available,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.utils import (
        _is_pytest_cov_enabled as _is_pytest_cov_enabled,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.utils import (
        _register_pytest_cov_instance as _register_pytest_cov_instance,
    )  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.utils import _remap_lcov_paths as _remap_lcov_paths  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.utils import _save_pytest_cov_data as _save_pytest_cov_data  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.utils import (
        _stop_coverage_if_needed as _stop_coverage_if_needed,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.utils import (
        _validate_and_read_report as _validate_and_read_report,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.utils import (
        handle_coverage_report as handle_coverage_report,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.utils import is_coverage_loaded as is_coverage_loaded  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.utils import log as log  # noqa: F401
    from coverage import Coverage as _Coverage  # noqa: F401
    from coverage.files import PathAliases as _PathAliases  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.coverage_py.utils")
