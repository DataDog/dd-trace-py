"""Bridge to the extracted ``ddtrace-coverage`` package: this module *is* ``_ddtrace_coverage.instrumentation_py3_12``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. (``import_module``, not ``import x.y as z``: a package attribute can shadow
a submodule, as ``settings.env`` does.) The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from typing import Any

    from _ddtrace_coverage.instrumentation_py3_12 import log as log  # noqa: F401

    if sys.version_info >= (3, 12):  # pragma: no cover
        from _ddtrace_coverage.instrumentation_py3_12 import _CODE_HOOKS as _CODE_HOOKS  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import _DD_CANDIDATE_SLOTS as _DD_CANDIDATE_SLOTS  # noqa: F401
        from _ddtrace_coverage.instrumentation_py3_12 import (
            _USE_FILE_LEVEL_COVERAGE as _USE_FILE_LEVEL_COVERAGE,  # noqa: F401
        )
        from _ddtrace_coverage.instrumentation_py3_12 import _event_handler as _event_handler  # noqa: F401

    def __getattr__(name: str) -> Any: ...

else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.instrumentation_py3_12")
