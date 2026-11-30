"""Bridge to the extracted ``ddtrace-coverage`` package: this module *is*
``_ddtrace_coverage.import_instrumentation_py3_12``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. (``import_module``, not ``import x.y as z``: a package attribute can shadow
a submodule, as ``settings.env`` does.) The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from typing import Any

    from _ddtrace_coverage.import_instrumentation_py3_12 import _INJECTION_ASSEMBLY as _INJECTION_ASSEMBLY  # noqa: F401
    from _ddtrace_coverage.import_instrumentation_py3_12 import CoverageHookArg as CoverageHookArg  # noqa: F401
    from _ddtrace_coverage.import_instrumentation_py3_12 import ImportEvent as ImportEvent  # noqa: F401
    from _ddtrace_coverage.import_instrumentation_py3_12 import ImportName as ImportName  # noqa: F401
    from _ddtrace_coverage.import_instrumentation_py3_12 import ImportNamesByLine as ImportNamesByLine  # noqa: F401
    from _ddtrace_coverage.import_instrumentation_py3_12 import PendingImportHook as PendingImportHook  # noqa: F401
    from _ddtrace_coverage.import_instrumentation_py3_12 import (
        _decoded_arg_for_history as _decoded_arg_for_history,  # noqa: F401
    )
    from _ddtrace_coverage.import_instrumentation_py3_12 import (
        _decoded_import_depth as _decoded_import_depth,  # noqa: F401
    )
    from _ddtrace_coverage.import_instrumentation_py3_12 import (
        _resolve_import_package as _resolve_import_package,  # noqa: F401
    )
    from _ddtrace_coverage.import_instrumentation_py3_12 import (
        import_names_by_line as import_names_by_line,  # noqa: F401
    )
    from _ddtrace_coverage.import_instrumentation_py3_12 import inject_import_hooks as inject_import_hooks  # noqa: F401
    from _ddtrace_coverage.import_instrumentation_py3_12 import iter_import_events as iter_import_events  # noqa: F401

    def __getattr__(name: str) -> Any: ...

else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.import_instrumentation_py3_12")
