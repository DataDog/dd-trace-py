"""Keep the legacy import path for :mod:`_ddtrace_internal.utils.signals`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import signal as signal

    from _ddtrace_internal.utils.signals import _install_exit_handler as _install_exit_handler
    from _ddtrace_internal.utils.signals import _raise_default as _raise_default
    from _ddtrace_internal.utils.signals import handle_signal as handle_signal
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.utils.signals")
