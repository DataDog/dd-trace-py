from dataclasses import dataclass
from typing import Any
from typing import Callable
from typing import Optional

from ddtrace._trace.events import ServiceMode
from ddtrace._trace.events import TracingEvent
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.internal.core.events import event_field
from ddtrace.internal.core.events.aws import AwsApiCallBaseEvent


@dataclass
class AwsApiCallEvent(AwsApiCallBaseEvent, TracingEvent):
    """A traced call of an AWS SDK client. AwsApiCallSubscriber derives the request and response tags from it."""

    event_name = "aws.api_call"
    span_type = SpanTypes.HTTP
    span_kind = SpanKind.CLIENT

    service_mode: ServiceMode = event_field(default=ServiceMode.RESOLVE_ONCE)

    # Integrations pass the schematized name.
    operation_name: str = event_field()
    agent: str = event_field()
    region_name: Optional[str] = event_field(default=None)

    # Whether to tag the resource named in the request parameters.
    tag_params: bool = event_field(default=False)
    # Whether to tag request and response payloads, for services with payload tagging enabled.
    tag_payloads: bool = event_field(default=True)
    add_span_pointers: bool = event_field(default=False)

    # Trace headers are injected into it when the span starts. None: the call propagates no trace context.
    distributed_headers: Optional[dict[str, Any]] = event_field(default=None)

    # The response of a call that raised, for SDKs whose exceptions have one.
    error_response: Optional[dict[str, Any]] = event_field(default=None)
    # Decides from the status code whether the call failed. None: a call without exception did not fail.
    is_error_code: Optional[Callable[[int], bool]] = event_field(default=None)


@dataclass
class AwsMessagingEvent(AwsApiCallEvent):
    """A traced call of an AWS service whose messages carry trace headers."""

    event_name = "aws.messaging"

    # The headers of the first received message, if they name the parent of the span.
    message_headers: Optional[dict[str, Any]] = event_field(default=None)
