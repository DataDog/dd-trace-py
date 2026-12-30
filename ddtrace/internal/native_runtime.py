"""Keep the legacy import path for :mod:`_ddtrace_internal.native_runtime`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from functools import cache as cache
    import logging as logging
    import sys as sys
    from typing import Any as Any
    from typing import Callable as Callable
    from typing import Generator as Generator
    from typing import Optional as Optional

    from _ddtrace_internal.native_runtime import _DEFAULT_SHUTDOWN_TIMEOUT_MS as _DEFAULT_SHUTDOWN_TIMEOUT_MS
    from _ddtrace_internal.native_runtime import NativeRuntime as NativeRuntime
    from _ddtrace_internal.native_runtime import _is_darwin as _is_darwin
    from _ddtrace_internal.native_runtime import get_native_runtime as get_native_runtime
    from _ddtrace_internal.native_runtime import log as log

    from ddtrace.internal import atexit as atexit
    from ddtrace.internal import forksafe as forksafe
    from ddtrace.internal.logger import logger_name as logger_name
    from ddtrace.internal.native import SharedRuntime as SharedRuntime
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.native_runtime")
