import logging
from typing import Any
from typing import Callable
from typing import Union

from wrapt import wrap_function_wrapper as _w

import ddtrace
from ddtrace import config
from ddtrace.contrib.internal.trace_utils import unwrap as _u
from ddtrace.internal.constants import LOG_ATTR_ENV
from ddtrace.internal.constants import LOG_ATTR_SERVICE
from ddtrace.internal.constants import LOG_ATTR_SPAN_ID
from ddtrace.internal.constants import LOG_ATTR_TRACE_ID
from ddtrace.internal.constants import LOG_ATTR_VALUE_EMPTY
from ddtrace.internal.constants import LOG_ATTR_VALUE_ZERO
from ddtrace.internal.constants import LOG_ATTR_VERSION
from ddtrace.internal.utils import get_argument_value


config._add(
    "logging",
    dict(
        tracer=None,
    ),
)


def get_version() -> str:
    return ""


def _supported_versions() -> dict[str, str]:
    return {"logging": "*"}


class DDLogRecord:
    trace_id: Union[int, str]
    span_id: Union[int, str]
    service: str
    version: str
    env: str
    __slots__ = ("trace_id", "span_id", "service", "version", "env")

    def __init__(
        self, trace_id: Union[int, str], span_id: Union[int, str], service: str, version: str, env: str
    ) -> None:
        self.trace_id = trace_id
        self.span_id = span_id
        self.service = service
        self.version = version
        self.env = env


def _w_makeRecord(
    func: Callable[..., logging.LogRecord], instance: logging.Logger, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> logging.LogRecord:
    # Get the LogRecord instance for this log
    record = func(*args, **kwargs)
    if config._logs_injection:
        correlation = ddtrace.tracer.get_log_correlation_context()
        # Values the caller passed through ``extra`` win, like a caller-provided ``dd`` in dd-trace-js/rb.
        extra = get_argument_value(args, kwargs, 8, "extra", optional=True)
        if extra:
            correlation = {key: value for key, value in correlation.items() if key not in extra}
        record.__dict__.update(correlation)
    return record


def _w_StrFormatStyle_format(
    func: Callable[..., str], instance: logging.StrFormatStyle, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> str:
    if not config._logs_injection:
        return func(*args, **kwargs)
    # The format string "dd.service={dd.service}" expects
    # the record to have a "dd" property which is an object that
    # has a "service" property
    # PercentStyle, and StringTemplateStyle both look for
    # a "dd.service" property on the record
    record: Any = get_argument_value(args, kwargs, 0, "record")
    # TODO(munir): The format string does not need to have a period in the property name.
    # We can use "dd.service={dd_service}" instead and still produce the same log message.
    # This is a breaking change, so we will not do it in this PR.
    record.dd = DDLogRecord(
        trace_id=getattr(record, LOG_ATTR_TRACE_ID, LOG_ATTR_VALUE_ZERO),
        span_id=getattr(record, LOG_ATTR_SPAN_ID, LOG_ATTR_VALUE_ZERO),
        service=getattr(record, LOG_ATTR_SERVICE, LOG_ATTR_VALUE_EMPTY),
        version=getattr(record, LOG_ATTR_VERSION, LOG_ATTR_VALUE_EMPTY),
        env=getattr(record, LOG_ATTR_ENV, LOG_ATTR_VALUE_EMPTY),
    )

    try:
        return func(*args, **kwargs)
    finally:
        # We need to remove this extra attribute so it does not pollute other formatters
        # For example: if we format with StrFormatStyle and then  a JSON logger
        # then the JSON logger will have `dd.{service,version,env,trace_id,span_id}` as
        # well as the `record.dd` `DDLogRecord` instance
        del record.dd


def patch() -> None:
    """
    Patch the logging module in the Python Standard Library for injection of
    tracer information by wrapping the base factory method Logger.makeRecord
    """
    if getattr(logging, "_datadog_patch", False):
        return
    setattr(logging, "_datadog_patch", True)

    _w(logging.Logger, "makeRecord", _w_makeRecord)
    _w(logging.StrFormatStyle, "_format", _w_StrFormatStyle_format)


def unpatch() -> None:
    if getattr(logging, "_datadog_patch", False):
        setattr(logging, "_datadog_patch", False)

        _u(logging.Logger, "makeRecord")
        _u(logging.StrFormatStyle, "_format")
