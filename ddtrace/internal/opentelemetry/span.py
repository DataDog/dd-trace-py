from __future__ import annotations

from time import time_ns
import traceback
from types import TracebackType
from typing import TYPE_CHECKING
from typing import Any
from typing import Protocol

from opentelemetry.trace import Span as OtelSpan
from opentelemetry.trace import SpanContext
from opentelemetry.trace import SpanKind
from opentelemetry.trace import Status
from opentelemetry.trace import StatusCode
from opentelemetry.trace.span import TraceFlags
from opentelemetry.trace.span import TraceState

from ddtrace import config
from ddtrace.constants import ERROR_MSG
from ddtrace.constants import ERROR_STACK
from ddtrace.constants import ERROR_TYPE
from ddtrace.constants import SPAN_KIND
from ddtrace.internal import core
from ddtrace.internal.compat import ensure_text
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native._native import Context
from ddtrace.internal.utils.formats import flatten_key_value
from ddtrace.internal.utils.formats import is_sequence


if TYPE_CHECKING:
    from collections.abc import Mapping  # noqa:F401
    from typing import Optional  # noqa:F401
    from typing import Union  # noqa:F401

    from opentelemetry.util.types import Attributes  # noqa:F401
    from opentelemetry.util.types import AttributeValue  # noqa:F401

    from ddtrace.internal.compat import NumericType  # noqa:F401


log = get_logger(__name__)


class _DDSpanProtocol(Protocol):
    """Structural span interface the OpenTelemetry span shim needs.

    Lets this module type-annotate the wrapped Datadog span without a runtime dependency on the
    concrete ddtrace._trace.span.Span class.
    """

    name: str
    resource: str
    error: int
    start_ns: int

    @property
    def finished(self) -> bool: ...

    @property
    def context(self) -> Context: ...

    @property
    def span_id(self) -> int: ...

    @property
    def trace_id(self) -> int: ...

    @property
    def _local_root(self) -> _DDSpanProtocol: ...

    def get_tag(self, key: str) -> Optional[str]: ...

    def set_tag(self, key: str, value: Optional[str] = None) -> None: ...

    def _get_ctx_item(self, key: str) -> Optional[Any]: ...

    def _set_ctx_item(self, key: str, val: Any) -> None: ...

    def _finish_ns(self, finish_time_ns: int) -> None: ...

    def _get_str_attribute(self, key: str) -> Optional[str]: ...

    def _set_attribute(self, key: str, value: Any) -> None: ...

    def _remove_attribute(self, key: str) -> None: ...

    def _add_event(self, name: str, attributes: Optional[Any] = None, time_unix_nano: Optional[int] = None) -> None: ...


def _ddmap(span: _DDSpanProtocol, attribute: str, value: Union[str, bytes, NumericType]) -> _DDSpanProtocol:
    if attribute.startswith("meta") or attribute.startswith("metrics"):
        meta_key = attribute.split("'")[1] if len(attribute.split("'")) == 3 else None
        if meta_key:
            if meta_key == "http.status_code":
                if isinstance(value, (int, float)):
                    value = str(value)

            if isinstance(value, (str, bytes)):
                span.set_tag(meta_key, ensure_text(value))
            # DEV: Check bool before int/float since bool subclasses from int
            elif isinstance(value, bool):
                span.set_tag(meta_key, str(value))
            elif isinstance(value, (int, float)):
                span._set_attribute(meta_key, value)
    else:
        setattr(span, attribute, value)
    return span


_OTelDatadogMapping = {
    "service.name": "service",
    "resource.name": "resource",
    "span.type": "span_type",
    "http.response.status_code": "meta['http.status_code']",
}


class Span(OtelSpan):
    """Initializes an OpenTelemetry compatible shim for a Datadog span

    TODO: Add mapping table from otel to datadog
    """

    def __init__(
        self,
        datadog_span: _DDSpanProtocol,
        record_exception: Optional[bool] = None,
        set_status_on_exception: Optional[bool] = None,
    ) -> None:
        self._ddspan = datadog_span
        if record_exception is not None:
            self._record_exception = record_exception
        if set_status_on_exception is not None:
            self._set_status_on_exception = set_status_on_exception

    @staticmethod
    def _normalize_attributes(
        attributes: Mapping[str, AttributeValue],
    ) -> tuple[dict[str, AttributeValue], dict[str, AttributeValue]]:
        """Return Datadog tags and span options without changing the input mapping."""
        tags: dict[str, AttributeValue] = {}
        span_kwargs: dict[str, AttributeValue] = {}
        for key, value in attributes.items():
            if not config._otel_trace_semantics_enabled:
                mapped = _OTelDatadogMapping.get(key)
                # service.name already updates the service through Datadog tag handling.
                if mapped in ("resource", "span_type"):
                    span_kwargs[mapped] = value
                    continue
                if mapped == "meta['http.status_code']":
                    if not isinstance(value, (str, bytes, int, float)):
                        continue
                    key = "http.status_code"
            if is_sequence(value):
                tags.update(flatten_key_value(key, value))
            elif key == "http.status_code" and isinstance(value, (int, float)):
                tags[key] = str(value)
            elif isinstance(value, (str, bytes)):
                tags[key] = ensure_text(value)
            elif isinstance(value, bool):
                tags[key] = int(value)
            else:
                tags[key] = value
        return tags, span_kwargs

    @property
    def _record_exception(self) -> bool:
        # default value is True, if record exception key is not set return True
        return self._ddspan._get_ctx_item("_dd.otel.record_exception") is not False

    @_record_exception.setter
    def _record_exception(self, value: bool) -> None:
        self._ddspan._set_ctx_item("_dd.otel.record_exception", value)

    @property
    def _set_status_on_exception(self) -> bool:
        # default value is True, if set status on exception key is not set return True
        return self._ddspan._get_ctx_item("_dd.otel.set_status_on_exception") is not False

    @_set_status_on_exception.setter
    def _set_status_on_exception(self, value: bool) -> None:
        self._ddspan._set_ctx_item("_dd.otel.set_status_on_exception", value)

    def end(self, end_time: Optional[int] = None) -> None:
        """
        Marks the end time of a span. This method should be called once.

        :param end_time: The end time of the span, in nanoseconds. Defaults to ``now``.
        """
        if end_time is None:
            end_time = time_ns()
        override_name = self._datadog_operation_name
        if override_name:
            self._ddspan.name = override_name
        self._ddspan._finish_ns(end_time)

    @property
    def kind(self) -> str:
        """Gets span kind attribute"""
        # BUG: Span.kind is required by the otel library instrumentation (ex: flask, asgi, django) but
        # this property is only defined in the opentelemetry-sdk and NOT defined the opentelemetry-api.
        # TODO: Propose a fix in opentelemetry-python-contrib project
        return self._ddspan._get_str_attribute(SPAN_KIND) or SpanKind.INTERNAL.name.lower()

    def get_span_context(self) -> SpanContext:
        """Returns an OpenTelemetry SpanContext"""
        if self._ddspan.context.sampling_priority is None:
            # With the introduction of lazy sampling, spans are now sampled on serialization. With this change
            # a spans trace flags could be propagated before a sampling
            # decision is made. Since the default sampling decision is to unsample spans this can result
            # in missing spans. To resolve this issue, a sampling decision must be made the first time
            # the span context is accessed.
            core.root.get_item("tracer").sample(self._ddspan._local_root)

        context = self._ddspan.context
        tf = TraceFlags(context._trace_flags)
        # Consume canonical tracestate entries directly. Formatting an HTTP
        # header only for TraceState.from_header() to split it again is measurable here.
        ts = TraceState(context._tracestate_entries(self._ddspan.span_id))

        return SpanContext(self._ddspan.trace_id, self._ddspan.span_id, False, tf, ts)

    def set_attributes(self, attributes: Mapping[str, AttributeValue]) -> None:
        """Sets attributes/tags"""
        for k, v in attributes.items():
            self.set_attribute(k, v)

    def set_attribute(self, key: str, value: AttributeValue) -> None:
        """Sets an attribute or service name on a tag"""
        if not self.is_recording():
            return

        # Override reserved OTel span attributes unless OTel trace semantics is enabled
        if not config._otel_trace_semantics_enabled:
            ddattribute = _OTelDatadogMapping.get(key)
            if ddattribute is not None:
                _ddmap(self._ddspan, ddattribute, value)
                return

        if is_sequence(value):
            for k, v in flatten_key_value(key, value).items():
                self._ddspan.set_tag(k, v)
            return
        if key == "http.status_code":
            if isinstance(value, (int, float)):
                value = str(value)
        if isinstance(value, (str, bytes)):
            value = ensure_text(value)
            self._ddspan.set_tag(key, value)
        elif isinstance(value, (int, float)):
            self._ddspan._set_attribute(key, value)
        else:
            # TODO: get rid of this usage, `set_tag` only takes str values
            self._ddspan.set_tag(key, value)

    def add_event(self, name: str, attributes: Optional[Attributes] = None, timestamp: Optional[int] = None) -> None:
        """Records an event"""
        if not self.is_recording():
            return

        if timestamp:
            # timestamp arg is in micoseconds we must convert it to nanoseconds
            timestamp = timestamp * 1000

        self._ddspan._add_event(name, attributes, timestamp)

    def update_name(self, name: str) -> None:
        """Updates the name of a span"""
        if not self.is_recording():
            return
        self._ddspan.resource = name

    def is_recording(self) -> bool:
        """Returns False if Span.end() is called."""
        return not self._ddspan.finished

    def set_status(self, status: Union[Status, StatusCode], description: Optional[str] = None) -> None:
        """
        Updates a Span from StatusCode.OK to StatusCode.ERROR.
        Note - The default status is OK. Setting the status to StatusCode.UNSET or updating the
        status from StatusCode.ERROR to StatusCode.OK is not supported.
        """
        if not self.is_recording():
            return

        if isinstance(status, Status):
            if description is not None and description != status.description:
                log.warning(
                    "Conflicting descriptions detected. The following description will not be set on the %s span: %s. "
                    "Ensure `Span.set_status(...)` is called with `(Status(status_code, description), None)` "
                    "or `(status_code, description)`",
                    self._ddspan.name,
                    description,
                )
            status_code = status.status_code
            message = status.description
        else:
            status_code = status
            message = description

        if status_code is StatusCode.ERROR:
            self._ddspan.error = 1
            if message:
                self.set_attribute(ERROR_MSG, message)
            elif config._otel_trace_semantics_enabled:
                # When OTel trace semantics mode is enabled, the error message should reflect the description of the
                # latest span status.
                self._ddspan._remove_attribute(ERROR_MSG)

    def record_exception(
        self,
        exception: BaseException,
        attributes: Optional[Attributes] = None,
        timestamp: Optional[int] = None,
        escaped: bool = False,
    ) -> None:
        """
        Records an exception as an event
        """
        if not self.is_recording():
            return
        if config._otel_trace_semantics_enabled:
            # Set exception attributes in a manner that is consistent with the opentelemetry sdk
            # https://github.com/open-telemetry/opentelemetry-python/blob/v1.25.0/opentelemetry-sdk/src/opentelemetry/sdk/trace/__init__.py#L1018
            module = type(exception).__module__
            qualname = type(exception).__qualname__
            exception_type = f"{module}.{qualname}" if module and module != "builtins" else qualname
        else:
            exception_type = "%s.%s" % (exception.__class__.__module__, exception.__class__.__name__)
        attrs = {
            "exception.type": exception_type,
            "exception.message": str(exception),
            "exception.escaped": str(escaped),
        }
        if attributes:
            # User provided attributes must take precedence over atrrs
            attrs.update(attributes)

        if config._otel_trace_semantics_enabled:
            if "exception.stacktrace" not in attrs:
                attrs["exception.stacktrace"] = "".join(
                    traceback.format_exception(
                        type(exception), exception, exception.__traceback__, limit=config._span_traceback_max_size
                    )
                )
        else:
            # Set the error type, error message and error stacktrace tags on the span
            self._ddspan._set_attribute(ERROR_MSG, attrs["exception.message"])
            self._ddspan._set_attribute(ERROR_TYPE, attrs["exception.type"])
            if "exception.stacktrace" in attrs:
                self._ddspan._set_attribute(ERROR_STACK, attrs["exception.stacktrace"])
            else:
                self._ddspan._set_attribute(
                    ERROR_STACK,
                    "".join(
                        traceback.format_exception(
                            type(exception), exception, exception.__traceback__, limit=config._span_traceback_max_size
                        )
                    ),
                )
        self.add_event(name="exception", attributes=attrs, timestamp=timestamp)

    def __enter__(self) -> Span:
        """Invoked when `Span` is used as a context manager.
        Returns the `Span` itself.
        """
        return self

    def __exit__(
        self, exc_type: Optional[type[BaseException]], exc_val: Optional[BaseException], exc_tb: Optional[TracebackType]
    ) -> None:
        """Ends Span context manager"""
        if exc_val:
            if self._record_exception:
                # Generates a span event for the exception
                self.record_exception(exc_val, escaped=True)
            if self._set_status_on_exception:
                # Set the status of to Error, this will NOT set the `error.message` tag on the span
                self.set_status(StatusCode.ERROR)
        self.end()

    @property
    def _datadog_operation_name(self) -> str:
        # Adapted from https://github.com/DataDog/dd-trace-java/blob/4131e509a94db430b47104769800ec14de5f0a0d/dd-java-agent/instrumentation/opentelemetry/opentelemetry-1.4/src/main/java/datadog/trace/instrumentation/opentelemetry14/trace/OtelConventions.java#L107  # noqa: E501
        ddspan = self._ddspan
        span_kind = self.kind

        operation_name = ddspan.get_tag("operation.name")
        if operation_name:
            return operation_name

        if ddspan.get_tag("http.request.method"):
            if span_kind == SpanKind.SERVER:
                return "http.server.request"
            if span_kind == SpanKind.CLIENT:
                return "http.client.request"

        db_system = ddspan.get_tag("db.system")
        if db_system and span_kind == SpanKind.CLIENT:
            return f"{db_system}.query"

        messaging_system = ddspan.get_tag("messaging.system")
        messaging_operation = ddspan.get_tag("messaging.operation")
        if (
            messaging_system
            and messaging_operation
            and (
                span_kind == SpanKind.CONSUMER
                or span_kind == SpanKind.PRODUCER
                or span_kind == SpanKind.CLIENT
                or span_kind == SpanKind.SERVER
            )
        ):
            return messaging_system + "." + messaging_operation

        rpc_system = ddspan.get_tag("rpc.system")
        if span_kind == SpanKind.CLIENT and rpc_system == "aws-api":
            rpc_service = ddspan.get_tag("rpc.service")
            if not rpc_service:
                return "aws.client.request"
            return f"aws.{rpc_service}.request"
        if span_kind == SpanKind.CLIENT and rpc_system:
            return f"{rpc_system}.client.request"
        if span_kind == SpanKind.SERVER and rpc_system:
            return f"{rpc_system}.server.request"

        faas_invoked_provider = ddspan.get_tag("faas.invoked_provider")
        faas_invoked_name = ddspan.get_tag("faas.invoked_name")
        if span_kind == SpanKind.CLIENT and faas_invoked_provider and faas_invoked_name:
            return f"{faas_invoked_provider}.{faas_invoked_name}.invoke"
        faas_trigger = ddspan.get_tag("faas.trigger")
        if span_kind == SpanKind.SERVER and faas_trigger:
            return f"{faas_trigger}.invoke"

        graphql_operation_type = ddspan.get_tag("graphql.operation.type")
        if graphql_operation_type:
            return "graphql.server.request"

        network_protocol_name = ddspan.get_tag("network.protocol.name")
        if span_kind == SpanKind.SERVER:
            if network_protocol_name:
                return f"{network_protocol_name}.server.request"
            else:
                return "server.request"
        if span_kind == SpanKind.CLIENT:
            if network_protocol_name:
                return f"{network_protocol_name}.client.request"
            else:
                return "client.request"

        return span_kind
