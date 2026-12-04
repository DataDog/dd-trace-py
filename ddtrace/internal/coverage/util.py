"""Bridge: this module *is* ``_ddtrace_coverage.util``, from the extracted ``ddtrace-coverage`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_coverage.util import _import_data_disabled_warned as _import_data_disabled_warned  # noqa: F401
    from _ddtrace_coverage.util import collapse_ranges as collapse_ranges  # noqa: F401
    from _ddtrace_coverage.util import is_file_level_coverage_enabled as is_file_level_coverage_enabled  # noqa: F401
    from _ddtrace_coverage.util import is_import_data_enabled as is_import_data_enabled  # noqa: F401
    from _ddtrace_coverage.util import log as log  # noqa: F401
    from _ddtrace_coverage.util import resolved_path as resolved_path  # noqa: F401
    from _ddtrace_coverage.util import warn_import_data_disabled as warn_import_data_disabled  # noqa: F401
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.settings.env import dd_environ as env  # noqa: F401
    from _ddtrace_internal.utils.formats import asbool as asbool  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.util")
