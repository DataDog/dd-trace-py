"""Keep the legacy import path for :mod:`_ddtrace_internal.excepthook`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import sys as sys
    from types import TracebackType as TracebackType
    from typing import Any as Any
    from typing import Callable as Callable
    from typing import Optional as Optional

    from _ddtrace_internal.excepthook import ExceptHookType as ExceptHookType
    from _ddtrace_internal.excepthook import _ddtrace_excepthook as _ddtrace_excepthook
    from _ddtrace_internal.excepthook import _hooks as _hooks
    from _ddtrace_internal.excepthook import _install_locked as _install_locked
    from _ddtrace_internal.excepthook import _installed as _installed
    from _ddtrace_internal.excepthook import _lock as _lock
    from _ddtrace_internal.excepthook import _previous_excepthook as _previous_excepthook
    from _ddtrace_internal.excepthook import log as log
    from _ddtrace_internal.excepthook import register as register
    from _ddtrace_internal.excepthook import unregister as unregister

    from ddtrace.internal.logger import get_logger as get_logger
    from ddtrace.internal.threads import Lock as Lock
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.excepthook")
