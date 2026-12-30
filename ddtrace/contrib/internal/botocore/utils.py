"""
Trace queries monitoring to aws api done via botocore client
"""

import base64
import json
from typing import Any
from typing import Callable
from typing import Optional
from typing import TypeVar

import botocore.exceptions

from ddtrace import config
from ddtrace._trace.aws import AwsApiCallEvent
from ddtrace._trace.aws import AwsMessagingEvent
from ddtrace.contrib.internal.trace_utils import ext_service
from ddtrace.internal import core
from ddtrace.internal.core.events.aws import AwsMessageSendEvent
from ddtrace.internal.logger import get_logger
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.utils.formats import deep_getattr


log = get_logger(__name__)

TWOFIFTYSIX_KB = 1 << 18
MAX_EVENTBRIDGE_DETAIL_SIZE = TWOFIFTYSIX_KB
LINE_BREAK = "\n"

ApiCallEventType = TypeVar("ApiCallEventType", bound=AwsApiCallEvent)


def create_api_call_event(
    event_type: type[ApiCallEventType],
    instance: Any,
    args: tuple[Any, ...],
    function_vars: dict[str, Any],
    **fields: Any,
) -> ApiCallEventType:
    """Describe a client call. The fields replace the defaults, which are those of botocore."""
    endpoint_name = function_vars["endpoint_name"]
    operation = function_vars["operation"]
    defaults: dict[str, Any] = {
        "component": config.botocore.integration_name,
        "integration_config": config.botocore,
        "operation_name": function_vars["trace_operation"],
        "service": schematize_service_name(f"{ext_service(None, int_config=config.botocore)}.{endpoint_name}"),
        # Calls that pass the operation by keyword are named after the service only.
        "resource": f"{endpoint_name}.{str(operation).lower()}" if args else endpoint_name,
        "tags": {"aws_service": endpoint_name},
        "agent": "botocore",
        "endpoint_name": endpoint_name,
        "operation": operation,
        "params": function_vars["params"],
        "region_name": deep_getattr(instance, "meta.region_name"),
        "tag_params": not config.botocore["tag_no_params"],
        "add_span_pointers": config.botocore.add_span_pointers,
    }
    return event_type(**{**defaults, **fields})


def make_api_call(
    event: AwsApiCallEvent, original_func: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    """Call the client. A ClientError has a response too, whose status code can mean that it is not an error."""
    try:
        event.response = original_func(*args, **kwargs)
        return event.response
    except botocore.exceptions.ClientError as e:
        event.error_response = e.response
        event.is_error_code = config.botocore.operations[event.resource].is_error_code
        raise


def receive_messages(
    event: AwsMessagingEvent,
    original_func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    read_messages: Callable[[AwsMessagingEvent], bool],
) -> Any:
    """Call the client, then trace the call, since the first message can name the parent of the span.

    read_messages puts the headers of the messages on the event, and returns whether there were any messages.
    """
    received = False
    error = None
    try:
        make_api_call(event, original_func, args, kwargs)
        received = read_messages(event)
    except Exception as e:
        error = e

    if not (received or error or config.botocore.empty_poll_enabled):
        return event.response
    with core.context_with_event(event):
        if error:
            raise error
        return event.response


def get_json_from_str(data_str: str) -> tuple[str, Optional[dict[str, Any]]]:
    data_obj = json.loads(data_str)

    if data_str.endswith(LINE_BREAK):
        return LINE_BREAK, data_obj
    return None, data_obj


def get_kinesis_data_object(data: str) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    """
    :data: the data from a kinesis stream
    The data from a kinesis stream comes as a string (could be json, base64 encoded, etc.)
    We support injecting our trace context in the following three cases:
    - json string
    - byte encoded json string
    - base64 encoded json string
    If it's none of these, then we return None
    """
    # check if data is a json string
    try:
        return get_json_from_str(data)
    except Exception:
        log.debug("Kinesis data is not a JSON string. Trying Byte encoded JSON string.")

    # check if data is an encoded json string
    try:
        data_str = data.decode("ascii")
        return get_json_from_str(data_str)
    except Exception:
        log.debug("Kinesis data is not a JSON string encoded. Trying Base64 encoded JSON string.")

    # check if data is a base64 encoded json string
    try:
        data_str = base64.b64decode(data).decode("ascii")
        return get_json_from_str(data_str)
    except Exception:
        log.debug("Unable to parse payload, unable to inject trace context.")

    return None, None


def update_eventbridge_detail(event: AwsApiCallEvent) -> None:
    if "Entries" not in event.params:
        log.warning("Unable to inject context. The Event Bridge event had no Entries.")
        return

    for entry in event.params["Entries"]:
        detail = {}
        if "Detail" in entry:
            try:
                detail = json.loads(entry["Detail"])
            except ValueError:
                log.warning("Detail is not a valid JSON string")
                continue

        detail["_datadog"] = dict(event.distributed_headers or {})
        core.dispatch_event(AwsMessageSendEvent(call=event, message=entry, carrier=detail["_datadog"]))
        detail_json = json.dumps(detail)

        # check if detail size will exceed max size with headers
        detail_size = len(detail_json)
        if detail_size >= MAX_EVENTBRIDGE_DETAIL_SIZE:
            log.warning("Detail with trace injection (%s) exceeds limit (%s)", detail_size, MAX_EVENTBRIDGE_DETAIL_SIZE)
            continue

        entry["Detail"] = detail_json


def update_client_context(event: AwsApiCallEvent) -> None:
    client_context_object = {}
    params = event.params
    if "ClientContext" in params:
        try:
            client_context_json = base64.b64decode(params["ClientContext"]).decode("utf-8")
            client_context_object = json.loads(client_context_json)
        except Exception:
            log.warning("malformed client_context=%s", params["ClientContext"], exc_info=True)
            return
    modify_client_context(client_context_object, event.distributed_headers)
    try:
        json_context = json.dumps(client_context_object).encode("utf-8")
    except Exception:
        log.warning("unable to encode modified client context as json: %s", client_context_object, exc_info=True)
        return
    params["ClientContext"] = base64.b64encode(json_context).decode("utf-8")


def modify_client_context(client_context_object, trace_headers):
    if config.botocore["invoke_with_legacy_context"]:
        trace_headers = {"_datadog": trace_headers}

    if "custom" in client_context_object:
        client_context_object["custom"].update(trace_headers)
    else:
        client_context_object["custom"] = trace_headers


def extract_DD_json(message):
    context_json = None
    try:
        if message and message.get("Type") == "Notification":
            # This is potentially a DSM SNS notification
            if (
                "MessageAttributes" in message
                and "_datadog" in message["MessageAttributes"]
                and message["MessageAttributes"]["_datadog"]["Type"] == "Binary"
            ):
                context_json = json.loads(base64.b64decode(message["MessageAttributes"]["_datadog"]["Value"]).decode())
        elif (
            "MessageAttributes" in message
            and "_datadog" in message["MessageAttributes"]
            and "StringValue" in message["MessageAttributes"]["_datadog"]
        ):
            # The message originated from SQS
            context_json = json.loads(message["MessageAttributes"]["_datadog"]["StringValue"])
        elif (
            "MessageAttributes" in message
            and "_datadog" in message["MessageAttributes"]
            and "BinaryValue" in message["MessageAttributes"]["_datadog"]
        ):
            # Raw message delivery
            context_json = json.loads(message["MessageAttributes"]["_datadog"]["BinaryValue"].decode())
        # this is a kinesis message
        elif "Data" in message:
            # Raw message delivery
            _, data = get_kinesis_data_object(message["Data"])
            if "_datadog" in data:
                context_json = data["_datadog"]

        if context_json is None:
            # AWS SNS holds attributes within message body
            if "Body" in message:
                try:
                    body = json.loads(message["Body"])
                    return extract_DD_json(body)
                except ValueError:
                    log.debug("Unable to parse AWS message body.")
    except Exception:
        log.debug("Unable to parse AWS message attributes for Datadog Context.")
    return context_json
