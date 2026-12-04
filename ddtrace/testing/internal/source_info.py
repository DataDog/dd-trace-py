"""Bridge: this module *is* ``_ddtrace_testing.internal.source_info``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from dis import findlinestarts as findlinestarts  # noqa: F401
    from functools import lru_cache as lru_cache  # noqa: F401
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_internal.utils.paths import relative_path as relative_path  # noqa: F401
    from _ddtrace_testing.internal.source_info import _CO_LINES_SUPPORTED as _CO_LINES_SUPPORTED  # noqa: F401
    from _ddtrace_testing.internal.source_info import _max_line_in_code as _max_line_in_code  # noqa: F401
    from _ddtrace_testing.internal.source_info import get_relative_path as get_relative_path  # noqa: F401
    from _ddtrace_testing.internal.source_info import (
        get_source_lines_for_test_method as get_source_lines_for_test_method,
    )  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.source_info")
