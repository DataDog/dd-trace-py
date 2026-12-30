"""Keep the legacy import path for :mod:`_ddtrace_internal.service`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import abc as abc
    import enum as enum
    import typing as typing

    from _ddtrace_internal.service import Service as Service
    from _ddtrace_internal.service import ServiceStatus as ServiceStatus
    from _ddtrace_internal.service import ServiceStatusError as ServiceStatusError

    from ddtrace.internal import forksafe as forksafe
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.service")
