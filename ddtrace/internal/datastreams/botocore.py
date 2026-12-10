from __future__ import annotations

import base64
import json
from typing import Any
from typing import Optional
from typing import cast
from urllib import parse

from ddtrace.ext import aws
from ddtrace.internal import core
from ddtrace.internal import datastreams as _datastreams
from ddtrace.internal.datastreams.processor import DsmPathwayCodec
from ddtrace.internal.datastreams.utils import _calculate_byte_size
from ddtrace.internal.logger import get_logger


log = get_logger(__name__)


def get_queue_name(params: dict[str, Any]) -> str:
    """
    :params: contains the params for the current botocore action

    Return the name of the queue given the params
    """
    queue_url = params["QueueUrl"]
    url = parse.urlparse(queue_url)
    return url.path.rsplit("/", 1)[-1]


def get_topic_arn(params: dict[str, Any]) -> str:
    """
    :params: contains the params for the current botocore action

    Return the name of the topic given the params
    """
    sns_arn = params["TopicArn"]
    return sns_arn


def get_stream(params: dict[str, Any]) -> str:
    """
    :params: contains the params for the current botocore action

    Return the name of the stream given the params
    """
    stream = params.get("StreamARN", params.get("StreamName", ""))
    return stream


def get_eventbridge_bus_name(event_entry: dict[str, Any]) -> str:
    """
    :event_entry: contains the EventBridge entry for the current botocore action

    Return the EventBridge bus name for a PutEvents entry.
    """
    return event_entry.get("EventBusName", "default")


def get_eventbridge_detail_type(event_entry: dict[str, Any]) -> str:
    """
    :event_entry: contains the EventBridge entry for the current botocore action

    Return the EventBridge detail type for a PutEvents entry.
    """
    return event_entry.get("DetailType", "")


def eventbridge_edge_tags(event_entry: dict[str, Any]) -> list[str]:
    """
    :event_entry: contains the EventBridge entry for the current botocore action

    Return the DSM edge tags for a PutEvents entry.
    """
    return [
        "direction:out",
        f"exchange:{get_eventbridge_bus_name(event_entry)}",
        f"topic:{get_eventbridge_detail_type(event_entry)}",
        "type:eventbridge",
    ]


def set_produce_checkpoint(trace_data: dict[str, Any], pathway_tags: list[str], payload_size: int) -> None:
    if (p := _datastreams.data_streams_processor()) is not None:
        ctx = p.set_checkpoint(pathway_tags, payload_size=payload_size)
        DsmPathwayCodec.encode(ctx, trace_data)


def inject_context(
    trace_data: dict[str, Any], endpoint_service: str, dsm_identifier: Optional[str], message: dict[str, Any]
) -> None:
    """
    :endpoint_service: the name  of the service (i.e. 'sns', 'sqs', 'kinesis')
    :dsm_identifier: the identifier for the topic/queue/stream/etc

    Set the data streams monitoring checkpoint and inject context to carrier
    """
    path_type = f"type:{endpoint_service}"

    payload_size = 0
    if endpoint_service == "sqs":
        payload_size = calculate_sqs_payload_size(message, trace_data)
    elif endpoint_service == "sns":
        payload_size = calculate_sns_payload_size(message, trace_data)
    elif endpoint_service == "kinesis":
        payload_size = calculate_kinesis_payload_size(message, trace_data)
    elif endpoint_service == "eventbridge":
        payload_size = calculate_eventbridge_payload_size(message, trace_data)

    if not dsm_identifier:
        log.debug("pathway being generated with unrecognized service: %r", dsm_identifier)
    set_produce_checkpoint(
        trace_data,
        ["direction:out", f"topic:{dsm_identifier}", path_type],
        payload_size,
    )


def calculate_sqs_payload_size(message: dict[str, Any], trace_data: Optional[Any] = None) -> int:
    payload_size = _calculate_byte_size(message.get("MessageBody", ""))
    payload_size += _calculate_byte_size(message.get("MessageAttributes", {}))
    if trace_data:
        # we should count datadog message attributes which aren't yet added to the message
        payload_size += _calculate_byte_size({"_datadog": {"DataType": "String", "StringValue": trace_data}})
    payload_size += _calculate_byte_size(message.get("MessageSystemAttributes", {}))
    payload_size += _calculate_byte_size(message.get("MessageGroupId", ""))
    return payload_size


def calculate_sns_payload_size(message: dict[str, Any], trace_data: Any) -> int:
    payload_size = _calculate_byte_size(message.get("Message", ""))
    payload_size += _calculate_byte_size(message.get("MessageAttributes", {}))
    # we should count datadog message attributes which aren't yet added to the message
    payload_size += _calculate_byte_size({"_datadog": {"DataType": "Binary", "BinaryValue": trace_data}})
    payload_size += _calculate_byte_size(message.get("Subject", ""))
    payload_size += _calculate_byte_size(message.get("MessageGroupId", ""))
    return payload_size


def calculate_kinesis_payload_size(message: dict[str, Any], trace_data: Optional[Any] = None) -> int:
    payload_size = _calculate_byte_size(message.get("Data", ""))
    payload_size += _calculate_byte_size(message.get("ExplicitHashKey", ""))
    payload_size += _calculate_byte_size(message.get("PartitionKey", ""))
    # if we don't have trace context data its because we are receiving and its within the message
    if trace_data:
        # we should count datadog message attributes which aren't yet added to the message
        payload_size += _calculate_byte_size({"_datadog": trace_data})
    return payload_size


def calculate_eventbridge_payload_size(message: dict[str, Any], trace_data: Optional[Any] = None) -> int:
    payload_size = _calculate_byte_size(message)
    if trace_data:
        # we should count datadog detail fields which aren't yet added to the serialized Detail payload
        payload_size += _calculate_byte_size({"_datadog": trace_data})
    return payload_size


def handle_kinesis_produce(
    ctx: Any, stream: str, dd_ctx_json: dict[str, Any], record: dict[str, Any], *args: Any
) -> None:
    if _datastreams.data_streams_processor() is None:
        return
    if "_datadog" not in dd_ctx_json:
        dd_ctx_json["_datadog"] = {}
    if stream:  # If stream ARN / stream name isn't specified, we give up (it is not a required param)
        inject_context(dd_ctx_json["_datadog"], "kinesis", stream, record)


def eventbridgev2_edge_tags(event_bus_arn: Optional[str], topic: str) -> list[str]:
    """Return the DSM edge tags for an EventBridgeV2 PutEvents or PutRawEvents entry."""
    tags = ["direction:out"]
    bus_name = aws.parse_eventbridgev2_bus_name(event_bus_arn)
    if bus_name:
        tags.append(f"exchange:{bus_name}")
    tags.append(f"topic:{topic}")
    tags.append("type:eventbridge")
    return tags


def _eventbridgev2_fallback_payload_size_and_topic(operation: str, event_entry: dict[str, Any]) -> tuple[int, str]:
    if operation == "PutEvents":
        detail = event_entry.get("Detail")
        payload_size = _calculate_byte_size(detail) if isinstance(detail, str) else 0
        detail_type = event_entry.get("DetailType")
        topic = detail_type if isinstance(detail_type, str) else ""
        return payload_size, topic

    data = event_entry.get("Data")
    raw_bytes: Optional[bytes] = None
    if isinstance(data, bytes):
        raw_bytes = data
    elif isinstance(data, bytearray):
        raw_bytes = bytes(data)
    elif isinstance(data, str):
        raw_bytes = data.encode("utf-8", errors="replace")
    payload_size = len(raw_bytes) if raw_bytes is not None else 0
    topic = "unknown"
    if raw_bytes is not None:
        try:
            loaded = json.loads(raw_bytes.decode("utf-8"))
            if isinstance(loaded, dict):
                ce_type = loaded.get("type")
                if isinstance(ce_type, str) and ce_type:
                    topic = ce_type
        except Exception:
            topic = "unknown"
    return payload_size, topic


def handle_eventbridge_produce(
    ctx: Any,
    span: Any,
    endpoint_service: str,
    trace_data: dict[str, Any],
    request_params: dict[str, Any],
    event_entry: Optional[dict[str, Any]] = None,
) -> None:
    # EventBridge DSM injection is normally dispatched once per PutEvents entry, so
    # `event_entry` is the specific event being mutated while `request_params` is the
    # full PutEvents payload. Fall back to `request_params` for any caller that only
    # passes a single message-like object.
    if _datastreams.data_streams_processor() is None:
        return
    if not event_entry:
        event_entry = request_params
    payload_size = calculate_eventbridge_payload_size(event_entry, trace_data)
    set_produce_checkpoint(trace_data, eventbridge_edge_tags(event_entry), payload_size)


def handle_eventbridgev2_produce(
    ctx: Any,
    operation: str,
    request_params: dict[str, Any],
    event_entry: dict[str, Any],
    trace_data: dict[str, Any],
    payload_size: Optional[int] = None,
    topic: Optional[str] = None,
) -> None:
    if _datastreams.data_streams_processor() is None:
        return
    if payload_size is None or topic is None:
        fallback_size, fallback_topic = _eventbridgev2_fallback_payload_size_and_topic(operation, event_entry)
        if payload_size is None:
            payload_size = fallback_size
        if topic is None:
            topic = fallback_topic
    event_bus_arn = request_params.get("EventBusArn") if isinstance(request_params, dict) else None
    set_produce_checkpoint(
        trace_data,
        eventbridgev2_edge_tags(event_bus_arn, topic),
        payload_size,
    )


def handle_sqs_sns_produce(
    ctx: Any,
    span: Any,
    endpoint_service: str,
    trace_data: dict[str, Any],
    params: dict[str, Any],
    message: Optional[dict[str, Any]] = None,
) -> None:
    # if a message wasn't included, that means that the message is in the params object
    if _datastreams.data_streams_processor() is None:
        return
    if not message:
        message = params
    dsm_identifier = None
    if endpoint_service == "sqs":
        dsm_identifier = get_queue_name(params)
    elif endpoint_service == "sns":
        dsm_identifier = get_topic_arn(params)
    inject_context(trace_data, endpoint_service, dsm_identifier, message)


def handle_sqs_prepare(params: dict[str, Any]) -> None:
    if _datastreams.data_streams_processor() is None:
        return
    if "MessageAttributeNames" not in params:
        params.update({"MessageAttributeNames": ["_datadog"]})
    elif "_datadog" not in params["MessageAttributeNames"]:
        params.update({"MessageAttributeNames": list(params["MessageAttributeNames"]) + ["_datadog"]})


def get_datastreams_context(message: dict[str, Any]) -> Optional[dict[str, Any]]:
    """
    Formats we're aware of:
        - message.MessageAttributes._datadog.StringValue (SQS)
        - message.Body.MessageAttributes._datadog.Value.decode() (SNS -> SQS)
        - message.MessageAttributes._datadog.BinaryValue.decode() (SNS -> SQS, raw)
        - message.messageAttributes._datadog.stringValue (SQS -> lambda)
    """
    context_json = None
    message_body: Any = message
    message_attributes = message.get("MessageAttributes") or message.get("messageAttributes")

    # Fall back to the body for SNS -> SQS notifications, which carry their attributes there.
    if not (message_attributes and "_datadog" in message_attributes):
        try:
            body = message.get("Body")
            if body:
                message_body = json.loads(body)
        except (ValueError, TypeError):
            log.debug("Unable to parse message body as JSON, treat as non-json")
        if not isinstance(message_body, dict):
            log.debug("DataStreams skipped message with non-object JSON body: %r", message)
            return None
        message_attributes = message_body.get("MessageAttributes") or message_body.get("messageAttributes")

    if not message_attributes or "_datadog" not in message_attributes:
        log.debug("DataStreams skipped message: %r", message)
        return None

    datadog_attr = message_attributes["_datadog"]

    if message_body.get("Type") == "Notification":
        # This is potentially a DSM SNS notification
        if datadog_attr.get("Type") == "Binary":
            context_json = json.loads(base64.b64decode(datadog_attr["Value"]).decode())
    elif "StringValue" in datadog_attr:
        # The message originated from SQS
        context_json = json.loads(datadog_attr["StringValue"])
    elif "stringValue" in datadog_attr:
        # The message originated from Lambda
        context_json = json.loads(datadog_attr["stringValue"])
    elif "BinaryValue" in datadog_attr:
        # Raw message delivery
        context_json = json.loads(datadog_attr["BinaryValue"].decode())
    else:
        log.debug("DataStreams did not handle message: %r", message)

    return context_json


def handle_sqs_receive(_, params: dict[str, Any], result: dict[str, Any], *args: Any) -> None:
    p = _datastreams.data_streams_processor()
    if p is None:
        return

    queue_name = get_queue_name(params)

    for message in result.get("Messages", []):
        try:
            context_json = get_datastreams_context(message)
            payload_size = calculate_sqs_payload_size(message)

            ctx = DsmPathwayCodec.decode(cast(dict[Any, Any], context_json), p)
            ctx.set_checkpoint(["direction:in", "topic:" + queue_name, "type:sqs"], payload_size=payload_size)
        except Exception:
            log.debug("Error receiving SQS message with data streams monitoring enabled", exc_info=True)


class StreamMetadataNotFound(Exception):
    pass


def record_data_streams_path_for_kinesis_stream(
    params: dict[str, Any], time_estimate: float, context_json: Any, record: dict[str, Any]
) -> None:
    p = _datastreams.data_streams_processor()
    if p is None:
        return

    stream = get_stream(params)

    if not stream:
        log.debug("Unable to determine StreamARN and/or StreamName for request with params: %r", params)
        raise StreamMetadataNotFound()

    payload_size = calculate_kinesis_payload_size(record)
    ctx = DsmPathwayCodec.decode(context_json, p)
    # The arrival time is only a fallback start for records that carry no upstream DSM context.
    start_override = None if ctx.hash else time_estimate
    ctx.set_checkpoint(
        ["direction:in", "topic:" + stream, "type:kinesis"],
        edge_start_sec_override=start_override,
        pathway_start_sec_override=start_override,
        payload_size=payload_size,
    )


def handle_kinesis_receive(
    _,
    params: dict[str, Any],
    time_estimate: float,
    context_json: Any,
    record: dict[str, Any],
    *args: Any,
) -> None:
    try:
        record_data_streams_path_for_kinesis_stream(params, time_estimate, context_json, record)
    except Exception:
        log.warning("Failed to report data streams monitoring info for kinesis", exc_info=True)


# Subscribed unconditionally so remote config can enable DSM at runtime; each
# handler is a no-op while data_streams_processor() is None.
core.on("botocore.kinesis.update_record", handle_kinesis_produce)
core.on("botocore.eventbridge.update_messages", handle_eventbridge_produce)
core.on("botocore.eventbridgev2.dsm_produce", handle_eventbridgev2_produce)
core.on("botocore.sqs_sns.update_messages", handle_sqs_sns_produce)
core.on("botocore.sqs.ReceiveMessage.pre", handle_sqs_prepare)
core.on("botocore.sqs.ReceiveMessage.post", handle_sqs_receive)
core.on("botocore.kinesis.GetRecords.post", handle_kinesis_receive)
