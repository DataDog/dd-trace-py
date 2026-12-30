import json
from time import time_ns
from typing import Any

from ddtrace import config
from ddtrace._trace.aws import AwsApiCallEvent
from ddtrace._trace.aws import AwsMessagingEvent
from ddtrace.internal import core
from ddtrace.internal.core.events.aws import AwsMessageSendEvent
from ddtrace.internal.core.events.aws import AwsMessagesReceivedEvent
from ddtrace.internal.logger import get_logger
from ddtrace.internal.schema import schematize_cloud_messaging_operation
from ddtrace.internal.schema.span_attribute_schema import SpanDirection

from ..utils import create_api_call_event
from ..utils import get_kinesis_data_object
from ..utils import make_api_call
from ..utils import receive_messages


log = get_logger(__name__)


ONE_MB = 1 << 20
MAX_KINESIS_DATA_SIZE = ONE_MB


class TraceInjectionSizeExceed(Exception):
    pass


def _update_record(event: AwsApiCallEvent, record: dict[str, Any]) -> None:
    line_break, data_obj = get_kinesis_data_object(record["Data"])
    if data_obj is not None:
        if event.distributed_headers is not None and isinstance(data_obj, dict):
            carrier = data_obj.setdefault("_datadog", {})
            if isinstance(carrier, dict):
                carrier.update(event.distributed_headers)
        core.dispatch_event(AwsMessageSendEvent(call=event, message=record, carrier=data_obj))

        try:
            data_json = json.dumps(data_obj)
        except Exception:
            log.warning("Unable to update kinesis record", exc_info=True)

        if line_break is not None:
            data_json += line_break

        # Kinesis limits a record's data blob plus its partition key to 1 MiB, measured in bytes.
        data_size = len(data_json.encode("utf-8")) + len(str(record.get("PartitionKey") or "").encode("utf-8"))
        if data_size > MAX_KINESIS_DATA_SIZE:
            log.warning("Data including trace injection (%d) exceeds (%d)", data_size, MAX_KINESIS_DATA_SIZE)
            return

        record["Data"] = data_json


def _select_records_for_injection(params: dict[str, Any]) -> list[dict[str, Any]]:
    if "Records" in params and params["Records"]:
        # Kinesis PutRecords originally injected trace context into only the
        # first record in the batch (see PR #3178 for the original discussion). We now
        # inject every record because downstream consumers can receive records
        # individually rather than as the original producer batch.
        return [record for record in params["Records"] if "Data" in record]
    if "Data" in params:
        return [params]
    return []


def update_records(event: AwsApiCallEvent) -> None:
    for record in _select_records_for_injection(event.params):
        _update_record(event, record)


def read_received_records(event: AwsMessagingEvent) -> bool:
    records = event.response["Records"]
    headers = []
    for record in records:
        _, data_obj = get_kinesis_data_object(record["Data"])
        headers.append(data_obj.get("_datadog") if isinstance(data_obj, dict) else None)
    if headers and config.botocore.propagation_enabled:
        event.message_headers = headers[0]
    core.dispatch_event(AwsMessagesReceivedEvent(call=event, headers=headers))
    return bool(records)


def patched_kinesis_api_call(original_func, instance, args, kwargs, function_vars):
    operation = function_vars["operation"]
    is_put = operation in {"PutRecord", "PutRecords"}

    call_name = function_vars["trace_operation"]
    if is_put:
        call_name = schematize_cloud_messaging_operation(
            call_name,
            cloud_provider="aws",
            cloud_service="kinesis",
            direction=SpanDirection.OUTBOUND,
        )
    event = create_api_call_event(
        AwsMessagingEvent,
        instance,
        args,
        function_vars,
        operation_name=call_name,
    )
    if operation == "GetRecords":
        # The span of a receive starts after the call, but covers it.
        event.start_ns = time_ns()
        return receive_messages(event, original_func, args, kwargs, read_received_records)

    if is_put and config.botocore["distributed_tracing"]:
        event.distributed_headers = {}
    with core.context_with_event(event):
        if is_put:
            update_records(event)
        return make_api_call(event, original_func, args, kwargs)
