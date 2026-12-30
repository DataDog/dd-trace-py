import json
from typing import Any
from typing import Optional

from ddtrace import config
from ddtrace._trace.aws import AwsApiCallEvent
from ddtrace._trace.aws import AwsMessagingEvent
from ddtrace.internal import core
from ddtrace.internal.core.events.aws import AwsMessageSendEvent
from ddtrace.internal.core.events.aws import AwsMessagesReceivedEvent
from ddtrace.internal.core.events.aws import request_message_header_attribute
from ddtrace.internal.logger import get_logger
from ddtrace.internal.schema import schematize_cloud_messaging_operation
from ddtrace.internal.schema.span_attribute_schema import SpanDirection

from ..utils import create_api_call_event
from ..utils import extract_DD_json
from ..utils import make_api_call
from ..utils import receive_messages


log = get_logger(__name__)
MAX_INJECTION_DATA_ATTRIBUTES = 10
SERVICE_TYPES = {
    # Use String since changing this to Binary would be a breaking change as other tracers expect this to be a String.
    "sqs": "String",
    # Use Binary since SNS subscription filter policies fail silently with JSON strings
    # https://github.com/DataDog/datadog-lambda-js/pull/269 AWS will encode our value if it sees "Binary"
    "sns": "Binary",
}


def _encode_data(data):
    # NB This method exists solely to enable us to patch the value in tests, since
    # moto doesn't support auto-encoded SNS -> SQS as binary with RawDelivery enabled
    return json.dumps(data)


def add_dd_attributes_to_message(
    data_to_add: dict[str, str], entry: dict[str, Any], endpoint_service: Optional[str] = None
) -> None:
    entry.setdefault("MessageAttributes", {})
    if len(entry["MessageAttributes"]) >= MAX_INJECTION_DATA_ATTRIBUTES:
        log.warning(
            "skipping trace injection, max number (%d) of MessageAttributes exceeded", MAX_INJECTION_DATA_ATTRIBUTES
        )
        return
    if endpoint_service not in ("sqs", "sns"):
        log.debug(
            "skipping trace injection, endpoint service is not SNS or SQS.",
            extra=dict(endpoint_service=endpoint_service),
        )
        return
    data_type = SERVICE_TYPES.get(endpoint_service)
    if data_type is not None:
        entry["MessageAttributes"]["_datadog"] = {"DataType": data_type, f"{data_type}Value": _encode_data(data_to_add)}


def _select_messages_for_injection(params: dict[str, Any]) -> list[dict[str, Any]]:
    if "Entries" in params or "PublishBatchRequestEntries" in params:
        entries = params.get("Entries", params.get("PublishBatchRequestEntries", []))
        if len(entries) == 0:
            log.warning("Skipping injecting Datadog attributes to records, no records available")
        # The library reports entries that are not valid.
        return [entry for entry in entries if entry is not None]
    return [params]


def update_messages(event: AwsApiCallEvent) -> None:
    # The messages of a batch share one carrier, also for the headers that products add to it.
    carrier = event.distributed_headers or {}
    for message in _select_messages_for_injection(event.params):
        core.dispatch_event(AwsMessageSendEvent(call=event, message=message, carrier=carrier))
        add_dd_attributes_to_message(carrier, message, event.endpoint_name)


def read_received_messages(event: AwsMessagingEvent) -> bool:
    core.dispatch_event(AwsMessagesReceivedEvent(call=event))
    # Stubbed clients can return anything.
    messages = event.response.get("Messages") if isinstance(event.response, dict) else None
    if not messages or not isinstance(messages, (list, tuple)):
        return False
    if config.botocore.propagation_enabled:
        event.message_headers = extract_DD_json(messages[0])
    return True


def patched_sqs_api_call(original_func, instance, args, kwargs, function_vars):
    params = function_vars["params"]
    operation = function_vars["operation"]
    is_receive = operation == "ReceiveMessage"
    is_send = operation in ("SendMessage", "SendMessageBatch")

    if is_receive:
        request_message_header_attribute(params)

    call_name = function_vars["trace_operation"]
    if is_receive or is_send:
        call_name = schematize_cloud_messaging_operation(
            call_name,
            cloud_provider="aws",
            cloud_service="sqs",
            direction=SpanDirection.INBOUND if is_receive else SpanDirection.OUTBOUND,
        )
    event = create_api_call_event(
        AwsMessagingEvent,
        instance,
        args,
        function_vars,
        operation_name=call_name,
    )
    if is_receive:
        return receive_messages(event, original_func, args, kwargs, read_received_messages)

    if is_send and args and config.botocore["distributed_tracing"]:
        event.distributed_headers = {}
    with core.context_with_event(event):
        if event.distributed_headers is not None:
            update_messages(event)
        return make_api_call(event, original_func, args, kwargs)
