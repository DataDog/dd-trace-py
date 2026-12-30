from __future__ import annotations

import base64
from datetime import datetime
import json
from typing import Any
from typing import Optional
from typing import cast
from urllib import parse

from ddtrace.internal import core
from ddtrace.internal import datastreams as _datastreams
from ddtrace.internal.core.events.aws import AwsApiCallBaseEvent
from ddtrace.internal.core.events.aws import AwsMessageSendEvent
from ddtrace.internal.core.events.aws import AwsMessagesReceivedEvent
from ddtrace.internal.core.events.aws import request_message_header_attribute
from ddtrace.internal.core.span_lifecycle import SpanLifecycleListener
from ddtrace.internal.core.subscriber import Subscriber
from ddtrace.internal.datastreams.processor import DsmPathwayCodec
from ddtrace.internal.datastreams.utils import _calculate_byte_size
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings._config import config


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


def handle_kinesis_produce(stream: str, dd_ctx_json: dict[str, Any], record: dict[str, Any]) -> None:
    if _datastreams.data_streams_processor() is None:
        return
    if "_datadog" not in dd_ctx_json:
        dd_ctx_json["_datadog"] = {}
    if stream:  # If stream ARN / stream name isn't specified, we give up (it is not a required param)
        inject_context(dd_ctx_json["_datadog"], "kinesis", stream, record)


def handle_eventbridge_produce(trace_data: dict[str, Any], event_entry: dict[str, Any]) -> None:
    if _datastreams.data_streams_processor() is None:
        return
    payload_size = calculate_eventbridge_payload_size(event_entry, trace_data)
    set_produce_checkpoint(trace_data, eventbridge_edge_tags(event_entry), payload_size)


def handle_sqs_sns_produce(
    endpoint_service: str, trace_data: dict[str, Any], params: dict[str, Any], message: dict[str, Any]
) -> None:
    if _datastreams.data_streams_processor() is None:
        return
    dsm_identifier = None
    if endpoint_service == "sqs":
        dsm_identifier = get_queue_name(params)
    elif endpoint_service == "sns":
        dsm_identifier = get_topic_arn(params)
    inject_context(trace_data, endpoint_service, dsm_identifier, message)


def handle_sqs_prepare(params: dict[str, Any]) -> None:
    if _datastreams.data_streams_processor() is None:
        return
    request_message_header_attribute(params)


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


def handle_sqs_receive(params: dict[str, Any], result: dict[str, Any]) -> None:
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
    params: dict[str, Any], time_estimate: float, context_json: Any, record: dict[str, Any]
) -> None:
    try:
        record_data_streams_path_for_kinesis_stream(params, time_estimate, context_json, record)
    except Exception:
        log.warning("Failed to report data streams monitoring info for kinesis", exc_info=True)


class AwsMessageSendSubscriber(Subscriber):
    event_names = (AwsMessageSendEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: AwsMessageSendEvent) -> None:
        call = event_instance.call
        carrier, message = event_instance.carrier, event_instance.message
        if call.endpoint_name == "kinesis":
            handle_kinesis_produce(get_stream(call.params), carrier, message)
        elif call.endpoint_name == "events":
            handle_eventbridge_produce(carrier, message)
        else:
            handle_sqs_sns_produce(call.endpoint_name, carrier, call.params, message)


class AwsMessagesReceivedSubscriber(Subscriber):
    event_names = (AwsMessagesReceivedEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: AwsMessagesReceivedEvent) -> None:
        call = event_instance.call
        if event_instance.headers is None:
            handle_sqs_receive(call.params, call.response)
            return
        for record, headers in zip(call.response["Records"], event_instance.headers):
            time_estimate = record.get("ApproximateArrivalTimestamp", datetime.now()).timestamp()
            handle_kinesis_receive(call.params, time_estimate, headers, record)


class AwsApiCallSubscriber(SpanLifecycleListener):
    """Asks for headers in the messages of integrations that do not write them for tracing alone."""

    event_names = ("aws.api_call", "aws.messaging")

    @classmethod
    def on_starting(cls, ctx: core.ExecutionContext[Any]) -> None:
        if not config._data_streams_enabled:
            return
        call: AwsApiCallBaseEvent = ctx.event
        call.write_message_headers = True
        if call.params and call.endpoint_name == "sqs" and call.operation == "ReceiveMessage":
            handle_sqs_prepare(call.params)
