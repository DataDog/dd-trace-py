"""Bridge to the extracted ``ddtrace-coverage`` package: this module *is* ``_ddtrace_coverage.code``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. (``import_module``, not ``import x.y as z``: a package attribute can shadow
a submodule, as ``settings.env`` does.) The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from typing import Any

    from _ddtrace_coverage.code import _DEFAULT_EXCLUDE_PATHS as _DEFAULT_EXCLUDE_PATHS  # noqa: F401
    from _ddtrace_coverage.code import (
        _FILE_LEVEL_COVERED_PATHS_CACHE_MAX_SIZE as _FILE_LEVEL_COVERED_PATHS_CACHE_MAX_SIZE,  # noqa: F401
    )
    from _ddtrace_coverage.code import _SITE_PACKAGES_DIRNAMES as _SITE_PACKAGES_DIRNAMES  # noqa: F401
    from _ddtrace_coverage.code import ModuleCodeCollector as ModuleCodeCollector  # noqa: F401
    from _ddtrace_coverage.code import _is_site_packages_path as _is_site_packages_path  # noqa: F401
    from _ddtrace_coverage.code import _original_exec as _original_exec  # noqa: F401
    from _ddtrace_coverage.code import log as log  # noqa: F401
    from _ddtrace_coverage.context_state import _get_ctx_covered_files as _get_ctx_covered_files  # noqa: F401
    from _ddtrace_coverage.context_state import _get_ctx_covered_lines as _get_ctx_covered_lines  # noqa: F401
    from _ddtrace_coverage.context_state import ctx_collectors as ctx_collectors  # noqa: F401

    def __getattr__(name: str) -> Any: ...

else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.code")
