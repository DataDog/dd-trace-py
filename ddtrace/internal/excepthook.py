"""Bridge: this module *is* ``_ddtrace_internal.excepthook``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from types import TracebackType as TracebackType  # noqa: F401

    from _ddtrace_internal.excepthook import ExceptHookType as ExceptHookType  # noqa: F401
    from _ddtrace_internal.excepthook import _ddtrace_excepthook as _ddtrace_excepthook  # noqa: F401
    from _ddtrace_internal.excepthook import _hooks as _hooks  # noqa: F401
    from _ddtrace_internal.excepthook import _install_locked as _install_locked  # noqa: F401
    from _ddtrace_internal.excepthook import _installed as _installed  # noqa: F401
    from _ddtrace_internal.excepthook import _lock as _lock  # noqa: F401
    from _ddtrace_internal.excepthook import _previous_excepthook as _previous_excepthook  # noqa: F401
    from _ddtrace_internal.excepthook import log as log  # noqa: F401
    from _ddtrace_internal.excepthook import register as register  # noqa: F401
    from _ddtrace_internal.excepthook import unregister as unregister  # noqa: F401
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.threads import Lock as Lock  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.excepthook")
