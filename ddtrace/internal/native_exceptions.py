"""Keep the legacy import path for :mod:`_ddtrace_internal.native_exceptions`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from _ddtrace_internal.native_exceptions import is_panic_exception as is_panic_exception
    from _ddtrace_internal.native_exceptions import is_recoverable_error as is_recoverable_error
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.native_exceptions")
