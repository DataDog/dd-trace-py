"""Bridge: this module *is* ``_ddtrace_testing.test_visibility.coverage_report_utils``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_internal.utils.cache import cached as cached  # noqa: F401
    from _ddtrace_testing.test_visibility.coverage_report_utils import (
        _CODE_COVERAGE_FLAGS_ENV_VAR as _CODE_COVERAGE_FLAGS_ENV_VAR,
    )  # noqa: F401
    from _ddtrace_testing.test_visibility.coverage_report_utils import (
        _MAX_CODE_COVERAGE_FLAGS as _MAX_CODE_COVERAGE_FLAGS,
    )  # noqa: F401
    from _ddtrace_testing.test_visibility.coverage_report_utils import (
        _get_code_coverage_flags as _get_code_coverage_flags,
    )  # noqa: F401
    from _ddtrace_testing.test_visibility.coverage_report_utils import (
        _parse_code_coverage_flags as _parse_code_coverage_flags,
    )  # noqa: F401
    from _ddtrace_testing.test_visibility.coverage_report_utils import (
        create_coverage_report_event as create_coverage_report_event,
    )  # noqa: F401
    from _ddtrace_testing.test_visibility.coverage_report_utils import log as log  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.test_visibility.coverage_report_utils")
