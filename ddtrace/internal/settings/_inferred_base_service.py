"""Bridge: this module *is* ``_ddtrace_internal.settings._inferred_base_service``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_internal.settings._inferred_base_service import ALL_PY_FILES as ALL_PY_FILES  # noqa: F401
    from _ddtrace_internal.settings._inferred_base_service import CACHE as CACHE  # noqa: F401
    from _ddtrace_internal.settings._inferred_base_service import INIT_PY as INIT_PY  # noqa: F401
    from _ddtrace_internal.settings._inferred_base_service import PythonDetector as PythonDetector  # noqa: F401
    from _ddtrace_internal.settings._inferred_base_service import ServiceMetadata as ServiceMetadata  # noqa: F401
    from _ddtrace_internal.settings._inferred_base_service import _is_executable as _is_executable  # noqa: F401
    from _ddtrace_internal.settings._inferred_base_service import _module_exists as _module_exists  # noqa: F401
    from _ddtrace_internal.settings._inferred_base_service import detect_service as detect_service  # noqa: F401
    from _ddtrace_internal.settings._inferred_base_service import log as log  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.settings._inferred_base_service")
