from typing import Any
from typing import Callable
from typing import cast

import logbook
from wrapt import wrap_function_wrapper as _w

import ddtrace
from ddtrace import config
from ddtrace.contrib.internal.trace_utils import unwrap as _u
from ddtrace.internal.utils import get_argument_value


config._add(
    "logbook",
    dict(),
)


def get_version() -> str:
    return getattr(logbook, "__version__", "")


def _supported_versions() -> dict[str, str]:
    return {"logbook": ">=1.0.0"}


def _w_process_record(
    func: Callable[..., Any], instance: logbook.base.RecordDispatcher, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    # patch logger to include datadog info before logging
    if config._logs_injection:
        record = cast(logbook.LogRecord, get_argument_value(args, kwargs, 0, "record"))
        record.extra.update(ddtrace.tracer.get_log_correlation_context())
    return func(*args, **kwargs)


def patch() -> None:
    """
    Patch ``logbook`` module for injection of tracer information
    by editing a log record created via ``logbook.base.RecordDispatcher.process_record``
    """
    if getattr(logbook, "_datadog_patch", False):
        return
    logbook._datadog_patch = True

    _w(logbook.base.RecordDispatcher, "process_record", _w_process_record)


def unpatch() -> None:
    if getattr(logbook, "_datadog_patch", False):
        logbook._datadog_patch = False

        _u(logbook.base.RecordDispatcher, "process_record")
