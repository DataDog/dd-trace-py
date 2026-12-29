"""Keep the legacy import path for :mod:`_ddtrace_internal.locks`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from _ddtrace_internal.locks import Lock as Lock
    from _ddtrace_internal.locks import RLock as RLock
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.locks")
