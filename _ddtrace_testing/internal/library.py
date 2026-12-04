"""This package's telemetry provider, declared in the ``ddtrace_internal.library`` entry-point group.

Telemetry reports for the first trusted provider it finds, in the trust policy's preference order, so with
``ddtrace`` installed it keeps reporting ``ddtrace``; standalone, it reports ``ddtrace-testing`` and this
package's version (both read from the distribution metadata, without importing this module).
"""

from importlib.util import find_spec
import os


# The packages a standalone ddtrace-testing install runs, whose tracebacks are the library's own.
_PACKAGES = ("_ddtrace_testing", "_ddtrace_internal", "_ddtrace_coverage", "_ddtrace_native")


def _normalize_path(path: str) -> str:
    return os.path.normcase(os.path.abspath(path.replace("\\", "/")))  # noqa: PTH100 - like ddtrace._error_attribution


def _roots() -> tuple[str, ...]:
    roots: list[str] = []
    for name in _PACKAGES:
        try:
            spec = find_spec(name)
        except (ImportError, ValueError):
            continue
        if spec and spec.submodule_search_locations:
            roots.extend(_normalize_path(root) + os.sep for root in spec.submodule_search_locations)
    return tuple(roots)


def is_library_code(filename: str) -> bool:
    """Return whether filename is inside one of the packages this install runs."""
    filename = _normalize_path(filename)
    return any(filename.startswith(root) for root in _roots())
