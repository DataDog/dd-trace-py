"""Bridge: this module *is* ``_ddtrace_internal.http_client``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Iterable as Iterable  # noqa: F401

    from _ddtrace_internal.http_client import HTTPClient as HTTPClient  # noqa: F401
    from _ddtrace_internal.native_runtime import get_native_runtime as get_native_runtime  # noqa: F401
    from _ddtrace_native import HTTPClient as _HTTPClient  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.http_client")
