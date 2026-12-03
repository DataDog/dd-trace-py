"""Identify traceback files owned by dd-trace-py for the telemetry error hook."""

from importlib.util import find_spec
import os
from typing import Optional


def _normalize_path(path: str) -> str:
    return os.path.normcase(os.path.abspath(path.replace("\\", "/")))


_PACKAGE_ROOT = _normalize_path(os.path.dirname(__file__)) + os.sep
# The top-level packages split out of ddtrace that a ddtrace install depends on (package-split doc). Their code is
# the tracer's own even though it lives outside ddtrace/.
_SPLIT_PACKAGES = ("_ddtrace_internal", "_ddtrace_coverage", "_ddtrace_native", "_ddtrace_testing")


def is_library_code(filename: str) -> bool:
    """Return whether filename is inside an installed tracer package."""
    filename = _normalize_path(filename)
    if filename.startswith(_PACKAGE_ROOT):
        return True

    directories = filename.split(os.sep)[:-1]
    for name in _SPLIT_PACKAGES:
        if name not in directories:
            continue
        try:
            spec = find_spec(name)
        except (ImportError, ValueError):
            continue
        if spec and spec.submodule_search_locations:
            if any(filename.startswith(_normalize_path(root) + os.sep) for root in spec.submodule_search_locations):
                return True
    return False


def integration_of(filename: str) -> Optional[str]:
    """Return the integration that owns filename."""
    filename = _normalize_path(filename)
    contrib_root = _PACKAGE_ROOT + "contrib" + os.sep
    if not filename.startswith(contrib_root):
        return None

    parts = filename[len(contrib_root) :].split(os.sep)
    if parts[0] == "internal":
        parts = parts[1:]
    return parts[0] if len(parts) >= 2 else None
