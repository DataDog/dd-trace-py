"""Keep the legacy import path for :mod:`_ddtrace_internal.hostname`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import socket as socket

    from _ddtrace_internal.hostname import _hostname as _hostname
    from _ddtrace_internal.hostname import _reset as _reset
    from _ddtrace_internal.hostname import get_hostname as get_hostname

    from ddtrace.internal.settings import env as env
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.hostname")
