"""Keep the legacy import path for :mod:`_ddtrace_internal.http_client`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Iterable as Iterable

    from _ddtrace_internal.http_client import HTTPClient as HTTPClient

    from ddtrace.internal.native import HTTPClient as _HTTPClient  # noqa: F401
    from ddtrace.internal.native_runtime import get_native_runtime as get_native_runtime
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.http_client")
