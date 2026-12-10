"""
Trace queries monitoring to aws api done via botocore client
"""

import base64
import io
import json
import time
from typing import Any
from typing import Optional

from ddtrace import config
from ddtrace.ext import aws
from ddtrace.internal import core
from ddtrace.internal.core import ExecutionContext
from ddtrace.internal.logger import get_logger


log = get_logger(__name__)

TWOFIFTYSIX_KB = 1 << 18
MAX_EVENTBRIDGE_DETAIL_SIZE = TWOFIFTYSIX_KB
MAX_EVENTBRIDGEV2_REQUEST_SIZE = 1 << 20
MAX_EVENTBRIDGEV2_METADATA_ENTRIES = 100
_PUT_RAW_EVENTS_METADATA_CONTENT_TYPES = (
    "application/avro",
    "application/protobuf",
    "application/octet-stream",
)
LINE_BREAK = "\n"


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


def update_eventbridge_detail(ctx: ExecutionContext) -> None:
    params = ctx["params"]
    if "Entries" not in params:
        log.warning("Unable to inject context. The Event Bridge event had no Entries.")
        return

    for entry in params["Entries"]:
        detail = {}
        if "Detail" in entry:
            try:
                detail = json.loads(entry["Detail"])
            except ValueError:
                log.warning("Detail is not a valid JSON string")
                continue

        detail["_datadog"] = {}
        if config._data_streams_enabled:
            dispatch_arg = (ctx, None, None, detail["_datadog"], params, entry)
        else:
            dispatch_arg = (ctx, None, None, detail["_datadog"], None)
        core.dispatch("botocore.eventbridge.update_messages", dispatch_arg)
        detail_json = json.dumps(detail)

        # check if detail size will exceed max size with headers
        detail_size = len(detail_json)
        if detail_size >= MAX_EVENTBRIDGE_DETAIL_SIZE:
            log.warning("Detail with trace injection (%s) exceeds limit (%s)", detail_size, MAX_EVENTBRIDGE_DETAIL_SIZE)
            continue

        entry["Detail"] = detail_json


def _utf8_str_size(value: Any) -> Optional[int]:
    if value is None:
        return 0
    if isinstance(value, str):
        try:
            return len(value.encode("utf-8"))
        except Exception:
            return None
    return None


def _read_raw_event_data(data: Any) -> tuple[str, int, bool, Optional[bytes], Optional[Any]]:
    """Read a PutRawEvents Data value and measure its raw byte length without losing streams.

    Returns (kind, pre_injection_size, size_known, raw_bytes, rewind_fallback_data).
    When a seekable stream is read and seeking back to its original position fails,
    rewind_fallback_data holds the read bytes or str so the caller can replace the
    consumed stream in entry["Data"].
    """
    raw_bytes: Optional[bytes] = None
    kind = "unknown"
    pre_size = 0
    size_known = False
    rewind_fallback_data: Optional[Any] = None

    if data is None:
        kind = "missing"
        size_known = True
    elif isinstance(data, bytes):
        kind = "bytes"
        raw_bytes = data
        pre_size = len(data)
        size_known = True
    elif isinstance(data, bytearray):
        kind = "bytearray"
        raw_bytes = bytes(data)
        pre_size = len(raw_bytes)
        size_known = True
    elif isinstance(data, str):
        kind = "str"
        try:
            raw_bytes = data.encode("utf-8")
            pre_size = len(raw_bytes)
            size_known = True
        except UnicodeEncodeError:
            pre_size = len(data.encode("utf-8", errors="replace"))
            size_known = False
    elif hasattr(data, "read"):
        seekable_fn = getattr(data, "seekable", None)
        is_seekable = (
            callable(seekable_fn) and callable(getattr(data, "tell", None)) and callable(getattr(data, "seek", None))
        )
        if is_seekable:
            try:
                is_seekable = bool(seekable_fn())
            except Exception:
                is_seekable = False
        if is_seekable:
            pos = data.tell()
            try:
                content = data.read()
            except Exception:
                try:
                    data.seek(pos)
                except Exception:
                    log.debug(
                        "Unable to rewind EventBridgeV2 PutRawEvents Data stream after read error",
                        exc_info=True,
                    )
                raise
            rewind_failed = False
            try:
                data.seek(pos)
            except Exception:
                rewind_failed = True
                log.debug(
                    "Unable to rewind EventBridgeV2 PutRawEvents Data stream; replacing with read data",
                    exc_info=True,
                )
            if isinstance(content, bytes):
                kind = "bytes" if rewind_failed else "bytes_stream"
                raw_bytes = content
                pre_size = len(content)
                size_known = True
                if rewind_failed:
                    rewind_fallback_data = content
            elif isinstance(content, bytearray):
                raw_bytes = bytes(content)
                kind = "bytes" if rewind_failed else "bytes_stream"
                pre_size = len(raw_bytes)
                size_known = True
                if rewind_failed:
                    rewind_fallback_data = raw_bytes
            elif isinstance(content, str):
                kind = "str" if rewind_failed else "str_stream"
                if rewind_failed:
                    rewind_fallback_data = content
                try:
                    raw_bytes = content.encode("utf-8")
                    pre_size = len(raw_bytes)
                    size_known = True
                except UnicodeEncodeError:
                    pre_size = len(content.encode("utf-8", errors="replace"))
                    size_known = False
        else:
            kind = "non_seekable_stream"
            pre_size = 0
            size_known = False

    return kind, pre_size, size_known, raw_bytes, rewind_fallback_data


_JSON_DECODER = json.JSONDecoder()
_JSON_WHITESPACE = " \t\r\n"


def _splice_datadog_into_json_object(raw_json: str, parsed_obj: dict[str, Any], carrier_json: str) -> Optional[str]:
    """Insert or overwrite top-level "datadog" in a validated JSON object without reserializing customer values."""
    # Injecting the top-level datadog attribute into PutEvents Detail or JSON PutRawEvents Data
    # mutates the event payload with per-event trace context and timestamps. On AWS EventBridgeV2
    # buses configured with DeduplicationType=CONTENT_BASED, this changes the content hash and can
    # prevent content-based deduplication, and it can also affect strict downstream payload schema
    # validation. Users hitting unexpected duplicate EventBridgeV2 deliveries or schema rejections
    # can disable payload injection by setting
    # DD_TRACE_EVENTBRIDGEV2_INJECT_DATADOG_ATTRIBUTE_ENABLED=false, which turns off V2
    # trace-context injection while keeping EventBridgeV2 client spans, DSM checkpoints, and
    # distributed tracing on other AWS services enabled.
    encoded_carrier = json.dumps(carrier_json)
    stripped = raw_json.rstrip(_JSON_WHITESPACE)
    if not stripped.endswith("}"):
        return None

    if "datadog" not in parsed_obj:
        if not parsed_obj:
            return '{"datadog":' + encoded_carrier + "}"
        return stripped[:-1] + ',"datadog":' + encoded_carrier + "}"

    # Overwrite existing top-level string "datadog" value(s) in-place using raw_decode
    # so nested "datadog" keys and all customer numeric literals stay byte-for-byte intact.
    idx = 0
    length = len(stripped)
    while idx < length and stripped[idx] in _JSON_WHITESPACE:
        idx += 1
    if idx >= length or stripped[idx] != "{":
        return None
    idx += 1

    replacements: list[tuple[int, int]] = []
    while idx < length:
        while idx < length and stripped[idx] in _JSON_WHITESPACE:
            idx += 1
        if idx < length and stripped[idx] == "}":
            break
        key, idx = _JSON_DECODER.raw_decode(stripped, idx)
        while idx < length and stripped[idx] in _JSON_WHITESPACE:
            idx += 1
        if idx >= length or stripped[idx] != ":":
            return None
        idx += 1
        while idx < length and stripped[idx] in _JSON_WHITESPACE:
            idx += 1
        val_start = idx
        val, idx = _JSON_DECODER.raw_decode(stripped, idx)
        val_end = idx
        if key == "datadog":
            if not isinstance(val, str):
                return None
            replacements.append((val_start, val_end))
        while idx < length and stripped[idx] in _JSON_WHITESPACE:
            idx += 1
        if idx < length and stripped[idx] == ",":
            idx += 1
        elif idx < length and stripped[idx] == "}":
            break
        else:
            return None

    if not replacements:
        return None

    parts: list[str] = []
    cursor = 0
    for start, end in replacements:
        parts.append(stripped[cursor:start])
        parts.append(encoded_carrier)
        cursor = end
    parts.append(stripped[cursor:])
    return "".join(parts)


def _parse_raw_event_json_and_topic(
    raw_bytes: Optional[bytes],
) -> tuple[Optional[str], Optional[dict[str, Any]], str]:
    """Best-effort UTF-8 JSON object and structured CloudEvent type extraction from raw bytes."""
    raw_text: Optional[str] = None
    parsed_obj: Optional[dict[str, Any]] = None
    if raw_bytes is not None:
        try:
            decoded = raw_bytes.decode("utf-8")
            loaded = json.loads(decoded)
            if isinstance(loaded, dict):
                raw_text = decoded
                parsed_obj = loaded
        except Exception:
            raw_text = None
            parsed_obj = None

    ce_type = aws.extract_cloudevent_type(parsed_obj)
    raw_topic = ce_type if ce_type is not None else "unknown"
    return raw_text, parsed_obj, raw_topic


def _inspect_raw_event_data(
    entry: dict[str, Any], *, parse_json: bool = True
) -> tuple[str, int, bool, Optional[str], Optional[dict[str, Any]], str]:
    """Inspect a PutRawEvents entry's Data value without losing stream payloads.

    Byte measurement runs independently of JSON/topic parsing so parser failures
    (such as RecursionError on deeply nested payloads) preserve the exact byte count.
    If a seekable stream cannot be rewound after reading, entry["Data"] is replaced
    immediately with the read bytes or str so the original payload is preserved.
    Returns (kind, pre_injection_size, size_known, raw_text, parsed_json_obj, raw_topic).
    """
    kind, pre_size, size_known, raw_bytes, rewind_fallback_data = _read_raw_event_data(entry.get("Data"))
    if rewind_fallback_data is not None:
        entry["Data"] = rewind_fallback_data
    if not parse_json:
        return kind, pre_size, size_known, None, None, "unknown"
    raw_text, parsed_obj, raw_topic = _parse_raw_event_json_and_topic(raw_bytes)
    return kind, pre_size, size_known, raw_text, parsed_obj, raw_topic


def _build_eventbridge_carrier(
    ctx: ExecutionContext,
    params: dict[str, Any],
    entry: dict[str, Any],
    operation: str,
    pre_injection_size: int,
    topic: str,
) -> str:
    carrier: dict[str, str] = {}
    core.dispatch("botocore.eventbridgev2.update_messages", (ctx, None, None, carrier, None))
    if config._data_streams_enabled:
        core.dispatch(
            "botocore.eventbridgev2.dsm_produce",
            (ctx, operation, params, entry, carrier, pre_injection_size, topic),
        )
    carrier["x-datadog-start-time"] = str(int(time.time() * 1000))
    event_bus_arn = params.get("EventBusArn")
    if isinstance(event_bus_arn, str) and event_bus_arn:
        carrier["x-datadog-eventbus-arn"] = event_bus_arn
    return json.dumps(carrier, separators=(",", ":"))


def _prepare_eventbridgev2_metadata_with_datadog(entry: dict[str, Any], carrier_json: str) -> Optional[dict[str, Any]]:
    # EventBridgeV2 subscribers deliver Metadata to targets only when configured with
    # Transformer Type WITH_METADATA. Enabling WITH_METADATA changes the payload shape
    # the target receives to {"Data", "Metadata", "SystemMetadata"} for each event.
    # Without WITH_METADATA, these events carry no trace context.
    existing_metadata = entry.get("Metadata")
    if existing_metadata is None:
        return {"datadog": carrier_json}
    if isinstance(existing_metadata, dict):
        if "datadog" not in existing_metadata and len(existing_metadata) >= MAX_EVENTBRIDGEV2_METADATA_ENTRIES:
            log.debug(
                "EventBridgeV2 PutRawEvents Metadata already has %d entries (limit %d); "
                "skipping trace context injection for entry",
                len(existing_metadata),
                MAX_EVENTBRIDGEV2_METADATA_ENTRIES,
            )
            return None
        updated_metadata = dict(existing_metadata)
        updated_metadata["datadog"] = carrier_json
        return updated_metadata
    return None


def _put_events_entry_size(entry: Any, candidate_detail: Any) -> Optional[int]:
    if not isinstance(entry, dict):
        return None
    total = 0
    for value in (entry.get("Source"), entry.get("DetailType"), candidate_detail):
        size = _utf8_str_size(value)
        if size is None:
            return None
        total += size
    resources = entry.get("Resources")
    if resources is not None:
        if not isinstance(resources, (list, tuple)):
            return None
        for resource in resources:
            size = _utf8_str_size(resource)
            if size is None:
                return None
            total += size
    return total


def _put_raw_events_entry_size(
    entry: Any, candidate_data_size: Optional[int], candidate_metadata: Any
) -> Optional[int]:
    if not isinstance(entry, dict) or candidate_data_size is None:
        return None
    total = candidate_data_size
    if candidate_metadata is not None:
        if not isinstance(candidate_metadata, dict):
            return None
        for key, value in candidate_metadata.items():
            key_size = _utf8_str_size(key)
            value_size = _utf8_str_size(value)
            if key_size is None or value_size is None:
                return None
            total += key_size + value_size
    return total


def _encode_raw_event_data(kind: str, serialized_str: str, serialized_bytes: bytes) -> Any:
    if kind == "bytes":
        return serialized_bytes
    if kind == "bytearray":
        return bytearray(serialized_bytes)
    if kind == "str":
        return serialized_str
    if kind == "bytes_stream":
        return io.BytesIO(serialized_bytes)
    if kind == "str_stream":
        return io.StringIO(serialized_str)
    return None


def _update_eventbridgev2_put_events(ctx: ExecutionContext, params: dict[str, Any], entries: Any) -> None:
    candidate_mutations: list[tuple[dict[str, Any], str]] = []
    total_size = 0
    size_unknown = False

    for entry in entries:
        if not isinstance(entry, dict):
            size_unknown = True
            continue

        raw_detail = entry.get("Detail")
        pre_size = len(raw_detail.encode("utf-8", errors="replace")) if isinstance(raw_detail, str) else 0
        detail_type = entry.get("DetailType")
        topic = detail_type if isinstance(detail_type, str) else ""

        carrier_json = _build_eventbridge_carrier(ctx, params, entry, "PutEvents", pre_size, topic)

        candidate_detail: Any = raw_detail
        try:
            raw_detail_json: Optional[str] = None
            detail: Optional[dict[str, Any]] = None
            if "Detail" not in entry or raw_detail == "":
                raw_detail_json = "{}"
                detail = {}
            elif isinstance(raw_detail, str):
                loaded = json.loads(raw_detail)
                if isinstance(loaded, dict):
                    raw_detail_json = raw_detail
                    detail = loaded

            if (
                raw_detail_json is not None
                and detail is not None
                and ("datadog" not in detail or isinstance(detail["datadog"], str))
            ):
                spliced_detail = _splice_datadog_into_json_object(raw_detail_json, detail, carrier_json)
                if spliced_detail is not None:
                    candidate_detail = spliced_detail
                    candidate_mutations.append((entry, candidate_detail))
        except Exception:
            log.debug("Unable to inject EventBridgeV2 PutEvents trace context into entry", exc_info=True)

        if not size_unknown:
            entry_size = _put_events_entry_size(entry, candidate_detail)
            if entry_size is None:
                size_unknown = True
            else:
                total_size += entry_size

    if not candidate_mutations:
        return

    if size_unknown or total_size >= MAX_EVENTBRIDGEV2_REQUEST_SIZE:
        log.debug(
            "EventBridgeV2 PutEvents request size (%s) exceeds limit (%s); skipping trace context injection",
            "unknown" if size_unknown else total_size,
            MAX_EVENTBRIDGEV2_REQUEST_SIZE,
        )
        return

    for entry, detail_json in candidate_mutations:
        entry["Detail"] = detail_json


def _update_eventbridgev2_put_raw_events(ctx: ExecutionContext, params: dict[str, Any], entries: Any) -> None:
    candidate_mutations: list[tuple[dict[str, Any], str, Any]] = []
    total_size = 0
    size_unknown = False

    for entry in entries:
        if not isinstance(entry, dict):
            size_unknown = True
            continue

        system_metadata = entry.get("SystemMetadata")
        content_type = system_metadata.get("ContentType") if isinstance(system_metadata, dict) else None
        need_json = content_type == "application/json" or config._data_streams_enabled

        try:
            kind, pre_size, data_size_known, raw_text, parsed_obj, raw_topic = _inspect_raw_event_data(
                entry, parse_json=need_json
            )
        except Exception:
            log.debug("Unable to inspect EventBridgeV2 PutRawEvents Data", exc_info=True)
            kind, pre_size, data_size_known, raw_text, parsed_obj, raw_topic = (
                "unknown",
                0,
                False,
                None,
                None,
                "unknown",
            )

        carrier_json = _build_eventbridge_carrier(ctx, params, entry, "PutRawEvents", pre_size, raw_topic)

        candidate_data_size: Optional[int] = pre_size if data_size_known else None
        candidate_metadata: Any = entry.get("Metadata")

        try:
            if content_type == "application/json":
                injected_into_data = False
                if (
                    raw_text is not None
                    and parsed_obj is not None
                    and ("datadog" not in parsed_obj or isinstance(parsed_obj["datadog"], str))
                ):
                    serialized_str = _splice_datadog_into_json_object(raw_text, parsed_obj, carrier_json)
                    if serialized_str is not None:
                        serialized_bytes = serialized_str.encode("utf-8")
                        encoded_data = _encode_raw_event_data(kind, serialized_str, serialized_bytes)
                        if encoded_data is not None:
                            candidate_data_size = len(serialized_bytes)
                            candidate_mutations.append((entry, "Data", encoded_data))
                            injected_into_data = True
                if not injected_into_data:
                    updated_metadata = _prepare_eventbridgev2_metadata_with_datadog(entry, carrier_json)
                    if updated_metadata is not None:
                        candidate_metadata = updated_metadata
                        candidate_mutations.append((entry, "Metadata", updated_metadata))
            elif content_type in _PUT_RAW_EVENTS_METADATA_CONTENT_TYPES:
                updated_metadata = _prepare_eventbridgev2_metadata_with_datadog(entry, carrier_json)
                if updated_metadata is not None:
                    candidate_metadata = updated_metadata
                    candidate_mutations.append((entry, "Metadata", updated_metadata))
        except Exception:
            log.debug("Unable to inject EventBridgeV2 PutRawEvents trace context into entry", exc_info=True)

        if not size_unknown:
            entry_size = _put_raw_events_entry_size(entry, candidate_data_size, candidate_metadata)
            if entry_size is None:
                size_unknown = True
            else:
                total_size += entry_size

    if not candidate_mutations:
        return

    if size_unknown or total_size >= MAX_EVENTBRIDGEV2_REQUEST_SIZE:
        log.debug(
            "EventBridgeV2 PutRawEvents request size (%s) exceeds limit (%s); skipping trace context injection",
            "unknown" if size_unknown else total_size,
            MAX_EVENTBRIDGEV2_REQUEST_SIZE,
        )
        return

    for entry, field_name, value in candidate_mutations:
        entry[field_name] = value


def update_eventbridgev2_entries(ctx: ExecutionContext) -> None:
    try:
        params = ctx["params"]
        operation = ctx["operation"]
        if not isinstance(params, dict):
            return
        entries = params.get("Entries")
        if not isinstance(entries, (list, tuple)):
            return
        if operation == "PutEvents":
            _update_eventbridgev2_put_events(ctx, params, entries)
        elif operation == "PutRawEvents":
            _update_eventbridgev2_put_raw_events(ctx, params, entries)
    except Exception:
        log.debug("Unable to inject EventBridgeV2 trace context", exc_info=True)


def record_eventbridgev2_dsm_checkpoints(ctx: ExecutionContext) -> None:
    """Record DSM produce checkpoints for EventBridgeV2 entries without injecting trace context."""
    try:
        params = ctx["params"]
        operation = ctx["operation"]
        if not isinstance(params, dict):
            return
        entries = params.get("Entries")
        if not isinstance(entries, (list, tuple)):
            return
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            try:
                if operation == "PutEvents":
                    raw_detail = entry.get("Detail")
                    pre_size = len(raw_detail.encode("utf-8", errors="replace")) if isinstance(raw_detail, str) else 0
                    detail_type = entry.get("DetailType")
                    topic = detail_type if isinstance(detail_type, str) else ""
                elif operation == "PutRawEvents":
                    _, pre_size, _, _, _, topic = _inspect_raw_event_data(entry)
                else:
                    continue
                core.dispatch(
                    "botocore.eventbridgev2.dsm_produce",
                    (ctx, operation, params, entry, {}, pre_size, topic),
                )
            except Exception:
                log.debug("Unable to record EventBridgeV2 DSM produce checkpoint for entry", exc_info=True)
    except Exception:
        log.debug("Unable to record EventBridgeV2 DSM produce checkpoints", exc_info=True)


def update_client_context(ctx: ExecutionContext) -> None:
    trace_headers = {}
    core.dispatch("botocore.client_context.update_messages", (ctx, None, None, trace_headers, None))
    client_context_object = {}
    params = ctx["params"]
    if "ClientContext" in params:
        try:
            client_context_json = base64.b64decode(params["ClientContext"]).decode("utf-8")
            client_context_object = json.loads(client_context_json)
        except Exception:
            log.warning("malformed client_context=%s", params["ClientContext"], exc_info=True)
            return
    modify_client_context(client_context_object, trace_headers)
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
