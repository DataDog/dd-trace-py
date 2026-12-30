from typing import Any
from typing import Optional
from typing import Union
from typing import cast
from uuid import UUID

from azure.eventhub import EventData
from azure.eventhub import EventDataBatch
from azure.eventhub.amqp import AmqpAnnotatedMessage

from ddtrace import config
from ddtrace._trace.span import Span
from ddtrace.contrib.trace_utils import ext_service
from ddtrace.ext import SpanTypes
from ddtrace.ext import azure_eventhubs as azure_eventhubsx
from ddtrace.internal import core
from ddtrace.internal.span_bus import span_from_context
from ddtrace.internal.utils import get_argument_value
from ddtrace.propagation.http import HTTPPropagator
from ddtrace.trace import Context


def create_context(
    context_name: str,
    operation_name: str,
    resource: Optional[str] = None,
    integration_config: Optional[dict[str, Any]] = None,
) -> core.ExecutionContext[core.Event]:
    return core.context_with_data(
        context_name,
        span_name=operation_name,
        resource=resource,
        service=ext_service(None, config.azure_eventhubs),
        span_type=SpanTypes.WORKER,
        integration_config=integration_config,
    )


def handle_event_hubs_event_data_context(
    span: Span,
    event_data_arg_value: Union[
        EventData, AmqpAnnotatedMessage, list[Union[EventData, AmqpAnnotatedMessage]], EventDataBatch
    ],
) -> None:
    if isinstance(event_data_arg_value, (EventData, AmqpAnnotatedMessage)):
        inject_context(span, event_data_arg_value)
    elif (
        isinstance(event_data_arg_value, list)
        and event_data_arg_value
        and isinstance(event_data_arg_value[0], (EventData, AmqpAnnotatedMessage))
    ):
        for event in event_data_arg_value:
            inject_context(span, event)
    elif isinstance(event_data_arg_value, EventDataBatch):
        for event_data in event_data_arg_value._internal_events:
            parent_context = extract_context(event_data)
            if (
                parent_context is not None
                and parent_context.trace_id is not None
                and parent_context.span_id is not None
            ):
                span.link_span(parent_context)


def extract_context(event_data: Union[EventData, AmqpAnnotatedMessage]) -> Context:
    msg = event_data if isinstance(event_data, AmqpAnnotatedMessage) else event_data._message
    return cast(Context, HTTPPropagator.extract(msg.application_properties))


def inject_context(span: Span, event_data: Union[EventData, AmqpAnnotatedMessage]) -> None:
    """
    EventData.properties is of type Dict[str | bytes, Any] | None
    AmqpAnnotatedMessage.application_properties is of type Dict[str | bytes, Any] | None
    while HTTPPropagator.inject expects type of Dict[str, str].

    Inject the context into an empty dictionary and merge it with properties or application_properties
    to preserve the original type.
    """
    inject_carrier: dict[str, str] = {}
    HTTPPropagator.inject(span.context, inject_carrier)

    if isinstance(event_data, EventData):
        # Set properties to empty dictionary if None
        if not event_data.properties:
            event_data.properties = {}

        event_data.properties.update(inject_carrier)
    elif isinstance(event_data, AmqpAnnotatedMessage):
        # Set application_properties to empty dictionary if None
        if not event_data.application_properties:
            event_data.application_properties = {}

        event_data.application_properties.update(inject_carrier)


def handle_event_data_attributes(
    event_data_arg_value: Union[
        EventData, AmqpAnnotatedMessage, list[Union[EventData, AmqpAnnotatedMessage]], EventDataBatch
    ],
) -> tuple[Union[str, None], Union[str, None]]:
    if isinstance(event_data_arg_value, EventData):
        batch_count = None
        message_id = event_data_arg_value.message_id
    elif isinstance(event_data_arg_value, AmqpAnnotatedMessage):
        batch_count = None
        message_id_raw: Union[str, bytes, UUID, None] = getattr(event_data_arg_value.properties, "message_id", None)

        # stringify bytes/UUID, strip whitespace in strings, and map empty strings to None
        if message_id_raw:
            message_id = str(message_id_raw).strip() or None
        else:
            message_id = None
    elif isinstance(event_data_arg_value, EventDataBatch):
        batch_count = str(len(event_data_arg_value._internal_events))
        message_id = None
    elif isinstance(event_data_arg_value, list):
        batch_count = str(len(event_data_arg_value))
        message_id = None
    return message_id, batch_count


def dispatch_message_modifier(
    ctx: core.ExecutionContext[core.Event],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    message_operation: str,
    resource_name: str,
    fully_qualified_namespace: str,
    event_data_arg: str,
) -> None:
    event_data_arg_value = get_argument_value(args, kwargs, 0, event_data_arg, True)
    if event_data_arg_value is None:
        return

    message_id, batch_count = handle_event_data_attributes(event_data_arg_value)

    if config.azure_eventhubs.distributed_tracing:
        handle_event_hubs_event_data_context(span_from_context(ctx), event_data_arg_value)

    core.dispatch(
        "azure.eventhubs.message_modifier",
        (
            ctx,
            config.azure_eventhubs,
            message_operation,
            azure_eventhubsx.SERVICE,
            resource_name,
            fully_qualified_namespace,
            message_id,
            batch_count,
        ),
    )
