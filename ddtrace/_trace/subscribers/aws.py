from types import TracebackType
from typing import Any
from typing import Optional

from ddtrace._trace.aws import AwsApiCallEvent
from ddtrace._trace.aws import AwsMessagingEvent
from ddtrace._trace.subscribers._base import SpanLifecycleSubscriber
from ddtrace.internal import core
from ddtrace.internal.span_bus import span_from_context
from ddtrace.propagation.http import HTTPPropagator


# The tag and span pointer helpers are imported on the first AWS call: they slow down the startup of serverless
# functions, which load this module with ddtrace.


class AwsApiCallSubscriber(SpanLifecycleSubscriber[AwsApiCallEvent]):
    event_names = (AwsApiCallEvent.event_name,)

    @classmethod
    def on_started(cls, ctx: core.ExecutionContext[Any]) -> None:
        from ddtrace._trace.utils_botocore.span_tags import set_aws_request_tags

        event: AwsApiCallEvent = ctx.event
        span = span_from_context(ctx)
        try:
            set_aws_request_tags(span, event)
        finally:
            # Injection triggers sampling, so the tags come first.
            if event.distributed_headers is not None and event.write_message_headers:
                HTTPPropagator.inject(span.context, event.distributed_headers)

    @classmethod
    def on_ended(
        cls,
        ctx: core.ExecutionContext[Any],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        from ddtrace._trace.utils_botocore.span_tags import set_aws_response_tags

        event: AwsApiCallEvent = ctx.event
        span = span_from_context(ctx)

        exc_value = exc_info[1]
        if exc_value is not None:
            if event.error_response is not None:
                status_code = set_aws_response_tags(span, event, event.error_response)
                # A status code that is not an error also means that the exception is not one.
                if status_code and event.is_error_code is not None and not event.is_error_code(int(status_code)):
                    span._ignore_exception(type(exc_value))
            return

        if event.response is not None:
            set_aws_response_tags(span, event, event.response)
            if event.add_span_pointers and event.operation is not None:
                cls._add_span_pointers(span, event, event.operation)

    @staticmethod
    def _add_span_pointers(span: Any, event: AwsApiCallEvent, operation: str) -> None:
        from ddtrace import config
        from ddtrace._trace.utils_botocore.span_pointers import extract_span_pointers_from_successful_botocore_response

        for pointer in extract_span_pointers_from_successful_botocore_response(
            dynamodb_primary_key_names_for_tables=config.botocore.dynamodb_primary_key_names_for_tables,
            endpoint_name=event.endpoint_name,
            operation_name=operation,
            request_parameters=event.params,
            response=event.response,
        ):
            span._add_span_pointer(
                pointer_kind=pointer.pointer_kind,
                pointer_direction=pointer.pointer_direction,
                pointer_hash=pointer.pointer_hash,
                extra_attributes=pointer.extra_attributes,
            )


class AwsMessagingSubscriber(AwsApiCallSubscriber):
    event_names = (AwsMessagingEvent.event_name,)

    @classmethod
    def _on_context_started(cls, ctx: core.ExecutionContext[Any]) -> None:
        event: AwsMessagingEvent = ctx.event
        if event.message_headers is not None:
            # HTTPPropagator.extract has no return annotation in the legacy propagation API.
            parent = HTTPPropagator.extract(event.message_headers)  # type: ignore[no-untyped-call]
            if parent.trace_id is not None:
                event.parent = parent
        super()._on_context_started(ctx)
