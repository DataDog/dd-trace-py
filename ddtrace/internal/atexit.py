"""Keep the legacy import path for :mod:`_ddtrace_internal.atexit`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import atexit as atexit
    import logging as logging
    import signal as signal
    import typing as typing

    from _ddtrace_internal.atexit import _atexit_wrapped as _atexit_wrapped
    from _ddtrace_internal.atexit import _make_safe_wrapper as _make_safe_wrapper
    from _ddtrace_internal.atexit import log as log
    from _ddtrace_internal.atexit import register as register
    from _ddtrace_internal.atexit import register_on_exit_signal as register_on_exit_signal
    from _ddtrace_internal.atexit import unregister as unregister

    from ddtrace.internal.logger import logger_name as logger_name
    from ddtrace.internal.native import config as _native_config  # noqa: F401
    from ddtrace.internal.threads import is_main_thread as is_main_thread
    from ddtrace.internal.utils import signals as signals
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.atexit")
