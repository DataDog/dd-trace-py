import copy
import io
import json
from types import SimpleNamespace
from unittest import mock

import botocore.client
import botocore.exceptions
from botocore.hooks import HierarchicalEmitter
import pytest

from ddtrace import config
from ddtrace._trace.utils_botocore.span_tags import _derive_peer_hostname
from ddtrace.constants import SPAN_KIND
from ddtrace.contrib.internal.botocore.patch import patch
from ddtrace.contrib.internal.botocore.patch import patch_submodules
from ddtrace.contrib.internal.botocore.patch import unpatch
from ddtrace.contrib.internal.botocore.utils import MAX_EVENTBRIDGEV2_METADATA_ENTRIES
from ddtrace.contrib.internal.botocore.utils import MAX_EVENTBRIDGEV2_REQUEST_SIZE
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.ext import aws
from ddtrace.internal import core
from ddtrace.internal import datastreams
from ddtrace.internal.datastreams import data_streams_processor
from ddtrace.internal.datastreams.botocore import eventbridgev2_edge_tags
from ddtrace.internal.datastreams.botocore import handle_eventbridgev2_produce
from ddtrace.internal.datastreams.processor import PROPAGATION_KEY_BASE_64
from ddtrace.internal.datastreams.product import apm_tracing_rc
from ddtrace.internal.peer_service.processor import PeerServiceProcessor
from ddtrace.internal.settings.peer_service import PeerServiceConfig
from tests.datastreams.utils import pathway_stats_merged
from tests.utils import TracerTestCase


_BUS_ARN = "arn:aws:events:us-east-1:123456789012:event-busv2/my-bus/abcdefghijklmnopqrstuvwxy"
_OK_RESPONSE = {
    "FailedEntryCount": 0,
    "Entries": [{"EventId": "evt-1"}],
    "ResponseMetadata": {
        "RequestId": "req-ebv2-123",
        "HTTPStatusCode": 200,
        "RetryAttempts": 0,
    },
}


class _NonSeekableStream:
    """File-like object that refuses seeking and records whether read() was called."""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self.read_called = False

    def seekable(self) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        self.read_called = True
        return self._payload


class _AdvanceThenRaiseStream:
    """Seekable stream whose first read() advances the cursor and then raises OSError."""

    def __init__(self, payload: bytes, advance: int = 3, fail_seek: bool = False) -> None:
        self._inner = io.BytesIO(payload)
        self._advance = advance
        self._fail_seek = fail_seek
        self._failed_once = False

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._inner.tell()

    def seek(self, offset: int, whence: int = 0) -> int:
        if self._fail_seek:
            raise OSError("seek failed after read error")
        return self._inner.seek(offset, whence)

    def read(self, size: int = -1) -> bytes:
        if not self._failed_once:
            self._failed_once = True
            self._inner.read(self._advance)
            raise OSError("transient read error")
        return self._inner.read(size)


class _UnrewindableStream:
    """File-like object whose seekable() returns True but seek() raises after read()."""

    def __init__(self, payload) -> None:
        self._payload = payload
        self._consumed = False

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return len(self._payload) if self._consumed else 0

    def read(self, size: int = -1):
        if self._consumed:
            return b"" if isinstance(self._payload, (bytes, bytearray)) else ""
        self._consumed = True
        return self._payload

    def seek(self, offset: int, whence: int = 0) -> int:
        raise OSError("cannot seek")


def _cloudevent_bytes(event_type: str, **extra) -> bytes:
    payload = {
        "specversion": "1.0",
        "id": "1",
        "source": "com.example.app",
        "type": event_type,
        **extra,
    }
    return json.dumps(payload).encode("utf-8")


class _FakeBotocoreClient(botocore.client.BaseClient):
    """Lightweight BaseClient stand-in for services absent from pinned botocore."""

    def __init__(self, endpoint_prefix: str = "eventsv2", region_name: str = "us-east-1") -> None:
        self._endpoint = SimpleNamespace(_endpoint_prefix=endpoint_prefix)
        self.meta = SimpleNamespace(
            region_name=region_name,
            events=HierarchicalEmitter(),
            service_model=SimpleNamespace(service_id=SimpleNamespace(hyphenize=lambda: endpoint_prefix)),
        )


def _snapshot_params(value):
    """Snapshot api_params at the stub call boundary without consuming streams."""
    if isinstance(value, dict):
        return {k: _snapshot_params(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_snapshot_params(v) for v in value]
    if isinstance(value, bytearray):
        return bytearray(value)
    if isinstance(value, io.BytesIO):
        pos = value.tell()
        snap = io.BytesIO(value.getvalue())
        snap.seek(pos)
        return snap
    if isinstance(value, io.StringIO):
        pos = value.tell()
        snap = io.StringIO(value.getvalue())
        snap.seek(pos)
        return snap
    return value


def _patch_json_loads_recursion_error(target_str: str):
    """Patch utils.json.loads to deterministically raise RecursionError for target_str."""
    real_loads = json.loads
    triggered = []

    def _loads_with_recursion_error(s, *args, **kwargs):
        if s == target_str:
            triggered.append(True)
            raise RecursionError("maximum recursion depth exceeded")
        return real_loads(s, *args, **kwargs)

    return mock.patch(
        "ddtrace.contrib.internal.botocore.utils.json.loads", side_effect=_loads_with_recursion_error
    ), triggered


class _EventBridgeV2TestBase(TracerTestCase):
    def setUp(self):
        super().setUp()
        self.captured_calls = []
        self._next_response = _OK_RESPONSE
        self._next_error = None

        def _stub_make_api_call(client_self, operation_name, api_params):
            self.captured_calls.append((operation_name, _snapshot_params(api_params)))
            if self._next_error is not None:
                raise self._next_error
            return self._next_response

        unpatch()
        self._make_api_call_patcher = mock.patch.object(
            botocore.client.BaseClient, "_make_api_call", _stub_make_api_call
        )
        self._make_api_call_patcher.start()
        patch()
        patch_submodules(True)

    def tearDown(self):
        unpatch()
        self._make_api_call_patcher.stop()
        super().tearDown()

    def _client(self, endpoint_prefix: str = "eventsv2", region_name: str = "us-east-1") -> _FakeBotocoreClient:
        return _FakeBotocoreClient(endpoint_prefix=endpoint_prefix, region_name=region_name)

    def _entry_for_tags(self, pathway_stats, expected_tags, expected_parent_hash=None):
        matching = [
            (hash_value, parent_hash, stats)
            for (tags, hash_value, parent_hash), stats in pathway_stats.items()
            if tags == expected_tags
        ]
        if expected_parent_hash is not None:
            matching = [entry for entry in matching if entry[1] == expected_parent_hash]
        assert len(matching) == 1, f"Expected 1 entry for {expected_tags!r}, got {list(pathway_stats.keys())}"
        return matching[0]

    def _assert_checkpoint_calls(self, spy, expected_calls):
        recorded = [(call.args[0], call.kwargs["payload_size"]) for call in spy.call_args_list]
        assert recorded == expected_calls


@pytest.mark.parametrize(
    "arn,expected",
    [
        (_BUS_ARN, "my-bus"),
        (
            "arn:aws-us-gov:events:us-gov-west-1:123456789012:event-busv2/gov-bus/abcdefghijklmnopqrstuvwxy",
            "gov-bus",
        ),
        (
            "arn:aws-cn:events:cn-north-1:123456789012:event-busv2/cn.bus_1/abcdefghijklmnopqrstuvwxy",
            "cn.bus_1",
        ),
        (None, None),
        ("", None),
        ("not-an-arn", None),
        ("arn:::::event-busv2/my-bus/id", None),
        ("arn::events:us-east-1:123456789012:event-busv2/my-bus/abcdefghijklmnopqrstuvwxy", None),
        ("arn:aws::us-east-1:123456789012:event-busv2/my-bus/abcdefghijklmnopqrstuvwxy", None),
        ("arn:aws:events::123456789012:event-busv2/my-bus/abcdefghijklmnopqrstuvwxy", None),
        ("arn:aws:events:us-east-1::event-busv2/my-bus/abcdefghijklmnopqrstuvwxy", None),
        ("arn:aws:s3:us-east-1:123456789012:event-busv2/my-bus/abcdefghijklmnopqrstuvwxy", None),
        ("arn:aws:events:us-east-1:123456789012:event-bus/my-bus/abcdefghijklmnopqrstuvwxy", None),
        ("arn:aws:events:us-east-1:123456789012:event-busv2/my-bus", None),
        ("arn:aws:events:us-east-1:123456789012:event-busv2//abcdefghijklmnopqrstuvwxy", None),
        ("arn:aws:events:us-east-1:123456789012:event-busv2/my-bus/", None),
        ("arn:aws:events:us-east-1:123456789012:event-busv2/my-bus/abcdefghijklmnopqrstuvwxy/extra", None),
        (12345, None),
    ],
)
def test_parse_eventbridgev2_bus_name(arn, expected):
    assert aws.parse_eventbridgev2_bus_name(arn) == expected


def test_derive_peer_hostname_eventsv2():
    assert _derive_peer_hostname("eventsv2", "us-east-1") == "eventsv2.us-east-1.amazonaws.com"
    assert (
        _derive_peer_hostname("eventsv2", "eu-west-1", {"EventBusArn": _BUS_ARN}) == "eventsv2.eu-west-1.amazonaws.com"
    )
    assert _derive_peer_hostname("eventsv2", "") is None


def test_eventbridgev2_edge_tags():
    assert eventbridgev2_edge_tags(_BUS_ARN, "order.created") == [
        "direction:out",
        "exchange:my-bus",
        "topic:order.created",
        "type:eventbridge",
    ]
    assert eventbridgev2_edge_tags("malformed-arn", "unknown") == [
        "direction:out",
        "topic:unknown",
        "type:eventbridge",
    ]


class EventBridgeV2ClientSpanTest(_EventBridgeV2TestBase):
    def test_v0_put_events_span(self):
        client = self._client(region_name="us-east-1")
        params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [{"Source": "app.orders", "DetailType": "order.created", "Detail": json.dumps({"id": 1})}],
        }
        client._make_api_call("PutEvents", params)

        spans = self.get_spans()
        assert len(spans) == 1
        span = spans[0]
        assert span.name == "eventsv2.command"
        assert span.service == "aws.eventsv2"
        assert span.resource == "eventsv2.putevents"
        assert span.span_type == SpanTypes.HTTP
        assert span.get_tag(SPAN_KIND) == SpanKind.CLIENT
        assert span.get_tag("aws_service") == "eventsv2"
        assert span.get_tag("aws.operation") == "PutEvents"
        assert span.get_tag("aws.region") == "us-east-1"
        assert span.get_tag("region") == "us-east-1"
        assert span.get_tag("aws.partition") == "aws"
        assert span.get_tag("aws.requestid") == "req-ebv2-123"
        assert span.get_tag("http.status_code") == "200"
        assert span.get_tag(aws.EVENT_BUS_ARN) == _BUS_ARN
        assert span.get_tag(aws.EVENT_BUS_NAME) == "my-bus"

    def test_v0_put_raw_events_and_non_publish_spans(self):
        client = self._client(region_name="us-west-2")
        client._make_api_call(
            "PutRawEvents",
            {
                "EventBusArn": _BUS_ARN,
                "Entries": [{"Data": b'{"ok":true}', "SystemMetadata": {"ContentType": "application/json"}}],
            },
        )
        client._make_api_call("DescribeEventBus", {"EventBusArn": _BUS_ARN})

        spans = self.get_spans()
        assert len(spans) == 2
        assert spans[0].name == "eventsv2.command"
        assert spans[0].service == "aws.eventsv2"
        assert spans[0].resource == "eventsv2.putrawevents"
        assert spans[0].get_tag(aws.EVENT_BUS_ARN) == _BUS_ARN
        assert spans[0].get_tag(aws.EVENT_BUS_NAME) == "my-bus"

        assert spans[1].name == "eventsv2.command"
        assert spans[1].service == "aws.eventsv2"
        assert spans[1].resource == "eventsv2.describeeventbus"
        assert spans[1].get_tag(aws.EVENT_BUS_ARN) == _BUS_ARN
        assert spans[1].get_tag(aws.EVENT_BUS_NAME) == "my-bus"

    def test_malformed_and_missing_event_bus_arn(self):
        client = self._client()
        client._make_api_call("DescribeEventBus", {"EventBusArn": "arn:aws:events:us-east-1:123456789012:bad-resource"})
        client._make_api_call("ListEventBuses", {})

        spans = self.get_spans()
        assert len(spans) == 2
        assert spans[0].get_tag(aws.EVENT_BUS_ARN) == "arn:aws:events:us-east-1:123456789012:bad-resource"
        assert spans[0].get_tag(aws.EVENT_BUS_NAME) is None

        assert spans[1].get_tag(aws.EVENT_BUS_ARN) is None
        assert spans[1].get_tag(aws.EVENT_BUS_NAME) is None

    def test_aws_partition_regions(self):
        for region, expected_partition in [
            ("us-east-1", "aws"),
            ("cn-north-1", "aws-cn"),
            ("us-gov-west-1", "aws-us-gov"),
        ]:
            client = self._client(region_name=region)
            client._make_api_call("DescribeEventBus", {"EventBusArn": _BUS_ARN})
            span = self.get_spans()[-1]
            assert span.get_tag("aws.partition") == expected_partition

    def test_client_error_recording(self):
        self._next_error = botocore.exceptions.ClientError(
            error_response={
                "Error": {"Code": "InternalException", "Message": "Internal failure"},
                "ResponseMetadata": {"HTTPStatusCode": 500, "RequestId": "req-err-1"},
            },
            operation_name="PutEvents",
        )
        client = self._client()
        with pytest.raises(botocore.exceptions.ClientError):
            client._make_api_call("PutEvents", {"EventBusArn": _BUS_ARN, "Entries": []})

        spans = self.get_spans()
        assert len(spans) == 1
        span = spans[0]
        assert span.error == 1
        assert span.get_tag("http.status_code") == "500"
        assert span.get_tag("aws.requestid") == "req-err-1"

    def test_peer_service_outside_lambda_via_processor(self):
        client = self._client()
        client._make_api_call(
            "PutEvents",
            {"EventBusArn": _BUS_ARN, "Entries": [{"Source": "s", "DetailType": "t", "Detail": "{}"}]},
        )
        span = self.get_spans()[0]
        assert span.get_tag("peer.service") is None

        processor = PeerServiceProcessor(PeerServiceConfig(set_defaults_enabled=True))
        processor.process_trace([span])
        assert span.get_tag("peer.service") == "my-bus"
        assert span.get_tag("_dd.peer.service.source") == "aws.event_bus.name"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(AWS_LAMBDA_FUNCTION_NAME="my-lambda"))
    def test_peer_service_in_lambda(self):
        client = self._client(region_name="us-east-1")
        client._make_api_call(
            "PutEvents",
            {"EventBusArn": _BUS_ARN, "Entries": [{"Source": "s", "DetailType": "t", "Detail": "{}"}]},
        )
        span = self.get_spans()[0]
        assert span.get_tag("peer.service") == "eventsv2.us-east-1.amazonaws.com"

        # Existing Lambda peer.service should not be overwritten by PeerServiceProcessor.
        processor = PeerServiceProcessor(PeerServiceConfig(set_defaults_enabled=True))
        processor.process_trace([span])
        assert span.get_tag("peer.service") == "eventsv2.us-east-1.amazonaws.com"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="ebv2-svc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_v1_schema_spans_and_peer_service(self):
        client = self._client()
        client._make_api_call(
            "PutEvents",
            {"EventBusArn": _BUS_ARN, "Entries": [{"Source": "s", "DetailType": "t", "Detail": "{}"}]},
        )
        client._make_api_call(
            "PutRawEvents",
            {
                "EventBusArn": _BUS_ARN,
                "Entries": [{"Data": b"{}", "SystemMetadata": {"ContentType": "application/json"}}],
            },
        )
        client._make_api_call("DescribeEventBus", {"EventBusArn": _BUS_ARN})

        spans = self.get_spans()
        assert len(spans) == 3
        assert spans[0].name == "aws.eventsv2.send"
        assert spans[0].service == "ebv2-svc"
        assert spans[1].name == "aws.eventsv2.send"
        assert spans[1].service == "ebv2-svc"
        assert spans[2].name == "aws.eventsv2.request"
        assert spans[2].service == "ebv2-svc"

        # V1 enables PeerServiceConfig defaults automatically.
        processor = PeerServiceProcessor(PeerServiceConfig())
        processor.process_trace(spans)
        for span in spans:
            assert span.get_tag("peer.service") == "my-bus"

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(
            DD_SERVICE="ebv2-svc",
            DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1",
            DD_TRACE_EVENTBRIDGEV2_INJECT_DATADOG_ATTRIBUTE_ENABLED="false",
        )
    )
    def test_v1_schema_span_name_when_injection_disabled(self):
        client = self._client()
        params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [{"Source": "s", "DetailType": "t", "Detail": json.dumps({"a": 1})}],
        }
        client._make_api_call("PutEvents", params)

        span = self.get_spans()[0]
        assert span.name == "aws.eventsv2.request"
        assert span.service == "ebv2-svc"
        assert "datadog" not in json.loads(params["Entries"][0]["Detail"])


class EventBridgeV2InjectionTest(_EventBridgeV2TestBase):
    def test_put_events_single_and_multi_entry_injection(self):
        client = self._client()
        params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [
                {"Source": "app.a", "DetailType": "order.created", "Detail": json.dumps({"order_id": "1"})},
                {"Source": "app.b", "DetailType": "order.updated", "Detail": ""},
                {"Source": "app.c", "DetailType": "order.empty"},
            ],
        }
        with mock.patch("ddtrace.contrib.internal.botocore.utils.time.time", return_value=1700000000.5):
            client._make_api_call("PutEvents", params)

        span = self.get_spans()[0]
        for entry in params["Entries"]:
            detail = json.loads(entry["Detail"])
            assert isinstance(detail["datadog"], str)
            carrier = json.loads(detail["datadog"])
            assert carrier["x-datadog-trace-id"] == str(span.trace_id & ((1 << 64) - 1))
            assert carrier["x-datadog-parent-id"] == str(span.span_id)
            assert carrier["x-datadog-start-time"] == "1700000000500"
            assert carrier["x-datadog-eventbus-arn"] == _BUS_ARN
            assert "x-datadog-resource-name" not in carrier

        assert json.loads(params["Entries"][0]["Detail"])["order_id"] == "1"

    def test_put_events_skips_invalid_json_non_object_and_non_string_datadog(self):
        client = self._client()
        params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [
                {"Source": "s", "DetailType": "t", "Detail": "not-json"},
                {"Source": "s", "DetailType": "t", "Detail": "[1, 2, 3]"},
                {"Source": "s", "DetailType": "t", "Detail": '"just-a-string"'},
                {"Source": "s", "DetailType": "t", "Detail": json.dumps({"datadog": {"customer": True}})},
                {"Source": "s", "DetailType": "t", "Detail": json.dumps({"datadog": 42})},
                {"Source": "s", "DetailType": "t", "Detail": json.dumps({"datadog": [1, 2]})},
                {"Source": "s", "DetailType": "t", "Detail": json.dumps({"datadog": False})},
                {"Source": "s", "DetailType": "t", "Detail": json.dumps({"datadog": None})},
                {"Source": "s", "DetailType": "t", "Detail": json.dumps({"datadog": "old-carrier", "keep": 1})},
            ],
        }
        originals = [entry["Detail"] for entry in params["Entries"][:8]]
        client._make_api_call("PutEvents", params)

        for idx, original in enumerate(originals):
            assert params["Entries"][idx]["Detail"] == original

        overwritten = json.loads(params["Entries"][8]["Detail"])
        assert overwritten["keep"] == 1
        assert overwritten["datadog"] != "old-carrier"
        assert "x-datadog-eventbus-arn" in json.loads(overwritten["datadog"])

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_PROPAGATION_STYLE_INJECT="tracecontext"))
    def test_put_events_honors_propagation_style(self):
        client = self._client()
        params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [{"Source": "s", "DetailType": "t", "Detail": json.dumps({"k": "v"})}],
        }
        client._make_api_call("PutEvents", params)

        carrier = json.loads(json.loads(params["Entries"][0]["Detail"])["datadog"])
        assert "traceparent" in carrier
        assert "x-datadog-trace-id" not in carrier
        assert carrier["x-datadog-eventbus-arn"] == _BUS_ARN
        assert "x-datadog-start-time" in carrier

    def test_put_raw_events_json_preserves_caller_types(self):
        client = self._client()
        payload_dict = {"hello": "world", "datadog": "previous"}
        payload_str = json.dumps(payload_dict)
        payload_bytes = payload_str.encode("utf-8")

        bytes_stream = io.BytesIO(payload_bytes)
        str_stream = io.StringIO(payload_str)

        params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [
                {"Data": payload_bytes, "SystemMetadata": {"ContentType": "application/json"}},
                {"Data": bytearray(payload_bytes), "SystemMetadata": {"ContentType": "application/json"}},
                {"Data": payload_str, "SystemMetadata": {"ContentType": "application/json"}},
                {"Data": bytes_stream, "SystemMetadata": {"ContentType": "application/json"}},
                {"Data": str_stream, "SystemMetadata": {"ContentType": "application/json"}},
            ],
        }
        client._make_api_call("PutRawEvents", params)

        entries = params["Entries"]
        assert isinstance(entries[0]["Data"], bytes)
        assert isinstance(entries[1]["Data"], bytearray)
        assert isinstance(entries[2]["Data"], str)
        assert isinstance(entries[3]["Data"], io.BytesIO)
        assert isinstance(entries[4]["Data"], io.StringIO)

        decoded_payloads = [
            json.loads(entries[0]["Data"].decode("utf-8")),
            json.loads(entries[1]["Data"].decode("utf-8")),
            json.loads(entries[2]["Data"]),
            json.loads(entries[3]["Data"].read().decode("utf-8")),
            json.loads(entries[4]["Data"].read()),
        ]
        for entry, decoded in zip(entries, decoded_payloads):
            assert decoded["hello"] == "world"
            assert isinstance(decoded["datadog"], str)
            assert decoded["datadog"] != "previous"
            carrier = json.loads(decoded["datadog"])
            assert carrier["x-datadog-eventbus-arn"] == _BUS_ARN
            assert "x-datadog-resource-name" not in carrier
            assert "Metadata" not in entry

    def test_put_raw_events_json_fallbacks_to_metadata(self):
        client = self._client()
        # Seekable stream positioned mid-stream to verify rewind when Data is skipped.
        prefixed_stream = io.BytesIO(b"PREFIXnot-valid-json")
        prefixed_stream.seek(6)

        params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [
                {
                    "Data": b"\xff\xfe\x00",
                    "SystemMetadata": {"ContentType": "application/json"},
                    "Metadata": {"keep": "yes"},
                },
                {
                    "Data": b"not json",
                    "SystemMetadata": {"ContentType": "application/json"},
                },
                {
                    "Data": b"[1, 2, 3]",
                    "SystemMetadata": {"ContentType": "application/json"},
                },
                {
                    "Data": json.dumps({"datadog": {"nested": True}}).encode("utf-8"),
                    "SystemMetadata": {"ContentType": "application/json"},
                },
                {
                    "Data": prefixed_stream,
                    "SystemMetadata": {"ContentType": "application/json"},
                },
                {
                    "SystemMetadata": {"ContentType": "application/json"},
                },
            ],
        }
        original_data = [entry.get("Data") for entry in params["Entries"]]
        client._make_api_call("PutRawEvents", params)

        for idx, entry in enumerate(params["Entries"]):
            assert entry.get("Data") == original_data[idx]
            assert "Metadata" in entry
            carrier = json.loads(entry["Metadata"]["datadog"])
            assert carrier["x-datadog-eventbus-arn"] == _BUS_ARN

        assert params["Entries"][0]["Metadata"]["keep"] == "yes"
        assert prefixed_stream.tell() == 6
        assert prefixed_stream.read() == b"not-valid-json"

    def test_put_raw_events_binary_content_types_write_metadata(self):
        client = self._client()
        raw_bytes = b"\x01\x02\x03\x04"
        for content_type in ("application/avro", "application/protobuf", "application/octet-stream"):
            params = {
                "EventBusArn": _BUS_ARN,
                "Entries": [
                    {
                        "Data": raw_bytes,
                        "SystemMetadata": {"ContentType": content_type},
                        "Metadata": {"custom": "value", "datadog": "stale"},
                    }
                ],
            }
            client._make_api_call("PutRawEvents", params)

            entry = params["Entries"][0]
            assert entry["Data"] == raw_bytes
            assert entry["Metadata"]["custom"] == "value"
            assert entry["Metadata"]["datadog"] != "stale"
            carrier = json.loads(entry["Metadata"]["datadog"])
            assert carrier["x-datadog-eventbus-arn"] == _BUS_ARN

    def test_put_raw_events_unrecognized_or_case_mismatched_content_type_untouched(self):
        client = self._client()
        for content_type in (None, "text/plain", "application/JSON", "application/json; charset=utf-8"):
            entry = {"Data": b'{"k": 1}'}
            if content_type is not None:
                entry["SystemMetadata"] = {"ContentType": content_type}
            original = copy.deepcopy(entry)
            client._make_api_call("PutRawEvents", {"EventBusArn": _BUS_ARN, "Entries": [entry]})

            assert entry == original

    def test_put_raw_events_metadata_entry_limit(self):
        client = self._client()
        full_metadata = {f"k{i}": f"v{i}" for i in range(MAX_EVENTBRIDGEV2_METADATA_ENTRIES)}
        full_with_datadog = {
            "datadog": "stale-carrier",
            **{f"k{i}": f"v{i}" for i in range(MAX_EVENTBRIDGEV2_METADATA_ENTRIES - 1)},
        }
        almost_full_metadata = {f"k{i}": f"v{i}" for i in range(MAX_EVENTBRIDGEV2_METADATA_ENTRIES - 1)}

        # 1. Full 100-key map without "datadog" (binary and JSON fallback) -> skipped, unchanged.
        for content_type, data in (
            ("application/octet-stream", b"\x01\x02\x03"),
            ("application/json", b"not-json"),
        ):
            entry = {
                "Data": data,
                "SystemMetadata": {"ContentType": content_type},
                "Metadata": dict(full_metadata),
            }
            original = copy.deepcopy(entry)
            client._make_api_call("PutRawEvents", {"EventBusArn": _BUS_ARN, "Entries": [entry]})
            assert entry == original
            assert "datadog" not in entry["Metadata"]
            assert len(entry["Metadata"]) == MAX_EVENTBRIDGEV2_METADATA_ENTRIES

        # 2. Full 100-key map with existing "datadog" -> overwritten without adding a key.
        overwrite_entry = {
            "Data": b"\x04\x05",
            "SystemMetadata": {"ContentType": "application/octet-stream"},
            "Metadata": dict(full_with_datadog),
        }
        client._make_api_call("PutRawEvents", {"EventBusArn": _BUS_ARN, "Entries": [overwrite_entry]})
        assert overwrite_entry["Data"] == b"\x04\x05"
        assert len(overwrite_entry["Metadata"]) == MAX_EVENTBRIDGEV2_METADATA_ENTRIES
        carrier = json.loads(overwrite_entry["Metadata"]["datadog"])
        assert "x-datadog-trace-id" in carrier
        assert carrier["x-datadog-eventbus-arn"] == _BUS_ARN
        for i in range(MAX_EVENTBRIDGEV2_METADATA_ENTRIES - 1):
            assert overwrite_entry["Metadata"][f"k{i}"] == f"v{i}"

        # 3. 99-key map without "datadog" -> injected (reaches 100 keys).
        almost_entry = {
            "Data": b"\x06\x07",
            "SystemMetadata": {"ContentType": "application/octet-stream"},
            "Metadata": dict(almost_full_metadata),
        }
        client._make_api_call("PutRawEvents", {"EventBusArn": _BUS_ARN, "Entries": [almost_entry]})
        assert almost_entry["Data"] == b"\x06\x07"
        assert len(almost_entry["Metadata"]) == MAX_EVENTBRIDGEV2_METADATA_ENTRIES
        assert "x-datadog-trace-id" in json.loads(almost_entry["Metadata"]["datadog"])

        # 4. Mixed batch -> only the full entry without "datadog" is skipped.
        mixed_full = {
            "Data": b"\x08",
            "SystemMetadata": {"ContentType": "application/octet-stream"},
            "Metadata": dict(full_metadata),
        }
        mixed_full_original = copy.deepcopy(mixed_full)
        mixed_almost = {
            "Data": b"\x09",
            "SystemMetadata": {"ContentType": "application/octet-stream"},
            "Metadata": dict(almost_full_metadata),
        }
        mixed_overwrite = {
            "Data": b"not-json",
            "SystemMetadata": {"ContentType": "application/json"},
            "Metadata": dict(full_with_datadog),
        }
        mixed_json = {
            "Data": b'{"ok": true}',
            "SystemMetadata": {"ContentType": "application/json"},
        }
        client._make_api_call(
            "PutRawEvents",
            {"EventBusArn": _BUS_ARN, "Entries": [mixed_full, mixed_almost, mixed_overwrite, mixed_json]},
        )
        assert mixed_full == mixed_full_original
        assert "x-datadog-trace-id" in json.loads(mixed_almost["Metadata"]["datadog"])
        assert len(mixed_almost["Metadata"]) == MAX_EVENTBRIDGEV2_METADATA_ENTRIES
        assert "x-datadog-trace-id" in json.loads(mixed_overwrite["Metadata"]["datadog"])
        assert len(mixed_overwrite["Metadata"]) == MAX_EVENTBRIDGEV2_METADATA_ENTRIES
        assert "x-datadog-trace-id" in json.loads(json.loads(mixed_json["Data"].decode("utf-8"))["datadog"])

    def test_put_events_1mib_guard_aborts_atomically(self):
        client = self._client()
        # Two entries whose combined size with Source/DetailType/Resources + injected Detail >= 1 MiB.
        filler = "x" * (MAX_EVENTBRIDGEV2_REQUEST_SIZE - 150)
        params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [
                {
                    "Source": "com.example.source",
                    "DetailType": "order.created",
                    "Detail": json.dumps({"ok": True}),
                    "Resources": ["arn:aws:s3:::bucket-1"],
                },
                {
                    "Source": "s",
                    "DetailType": "t",
                    "Detail": json.dumps({"blob": filler}),
                },
            ],
        }
        original = copy.deepcopy(params)
        client._make_api_call("PutEvents", params)

        assert params == original

    def test_put_events_just_under_1mib_injects_normally(self):
        client = self._client()
        # Leave comfortable headroom for carrier JSON (~300 bytes) while staying close to 1 MiB.
        filler = "a" * (MAX_EVENTBRIDGEV2_REQUEST_SIZE - 2000)
        params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [
                {"Source": "s", "DetailType": "t", "Detail": json.dumps({"blob": filler})},
            ],
        }
        client._make_api_call("PutEvents", params)
        detail = json.loads(params["Entries"][0]["Detail"])
        assert "datadog" in detail

    def test_put_raw_events_1mib_guard_aborts_atomically_and_rewinds_stream(self):
        client = self._client()
        stream = io.BytesIO(b'{"small": true}')
        big_bytes = b"y" * (MAX_EVENTBRIDGEV2_REQUEST_SIZE - 50)
        params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [
                {"Data": stream, "SystemMetadata": {"ContentType": "application/json"}},
                {
                    "Data": big_bytes,
                    "SystemMetadata": {"ContentType": "application/octet-stream"},
                    "Metadata": {"k": "v"},
                },
            ],
        }
        client._make_api_call("PutRawEvents", params)

        assert params["Entries"][0]["Data"] is stream
        assert stream.tell() == 0
        assert stream.read() == b'{"small": true}'
        assert "Metadata" not in params["Entries"][0]
        assert params["Entries"][1]["Metadata"] == {"k": "v"}

    def test_put_raw_events_1mib_guard_counts_metadata_keys_and_values(self):
        client = self._client()
        # Small Data, huge Metadata that pushes total >= 1 MiB once Metadata["datadog"] is added.
        huge_meta_val = "m" * (MAX_EVENTBRIDGEV2_REQUEST_SIZE - 100)
        params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [
                {
                    "Data": b"1234",
                    "SystemMetadata": {"ContentType": "application/octet-stream"},
                    "Metadata": {"big": huge_meta_val},
                }
            ],
        }
        original = copy.deepcopy(params)
        client._make_api_call("PutRawEvents", params)

        assert params == original

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_PROPAGATION_STYLE_INJECT="tracecontext"))
    def test_put_events_exact_1mib_boundary_multibyte_utf8(self):
        with mock.patch("time.time", return_value=1700000000):
            client = self._client()
            # Measure deterministic carrier size under fixed tracecontext + timestamp + bus ARN.
            probe_params = {
                "EventBusArn": _BUS_ARN,
                "Entries": [{"Source": "s", "DetailType": "t", "Detail": json.dumps({"pad": ""})}],
            }
            client._make_api_call("PutEvents", probe_params)
            probe_detail = probe_params["Entries"][0]["Detail"]
            injected_base_detail_size = len(probe_detail.encode("utf-8"))

            def _make_batch(pad_len: int) -> dict:
                return {
                    "EventBusArn": _BUS_ARN,
                    "Entries": [
                        {
                            "Source": "src-é",
                            "DetailType": "evt-🔥",
                            "Detail": json.dumps({"pad": "a" * pad_len}),
                            "Resources": ["arn:aws:s3:::bucket-é"],
                        },
                        {
                            # Skipped entry (invalid JSON) with multibyte UTF-8 still counts toward total.
                            "Source": "skip-é",
                            "DetailType": "skip-🔥",
                            "Detail": "not-json-🔥é",
                            "Resources": ["arn:aws:s3:::res-🔥"],
                        },
                    ],
                }

            def _batch_utf8_size(entries: list[dict]) -> int:
                total = 0
                for entry in entries:
                    total += len(entry["Source"].encode("utf-8"))
                    total += len(entry["DetailType"].encode("utf-8"))
                    total += len(entry["Detail"].encode("utf-8"))
                    for res in entry.get("Resources", []):
                        total += len(res.encode("utf-8"))
                return total

            sample = _make_batch(0)
            fixed_overhead = (
                len(sample["Entries"][0]["Source"].encode("utf-8"))
                + len(sample["Entries"][0]["DetailType"].encode("utf-8"))
                + sum(len(r.encode("utf-8")) for r in sample["Entries"][0]["Resources"])
                + _batch_utf8_size([sample["Entries"][1]])
            )
            pad_for_max_minus_1 = (MAX_EVENTBRIDGEV2_REQUEST_SIZE - 1) - (fixed_overhead + injected_base_detail_size)

            # Exactly 1,048,575 bytes -> injects into Entry 0, leaves skipped Entry 1 intact.
            at_limit_minus_1 = _make_batch(pad_for_max_minus_1)
            client._make_api_call("PutEvents", at_limit_minus_1)
            sent_op, sent_params = self.captured_calls[-1]
            assert sent_op == "PutEvents"
            assert _batch_utf8_size(sent_params["Entries"]) == MAX_EVENTBRIDGEV2_REQUEST_SIZE - 1
            assert "datadog" in json.loads(sent_params["Entries"][0]["Detail"])
            assert sent_params["Entries"][1]["Detail"] == "not-json-🔥é"

            # Exactly 1,048,576 bytes -> skips injection atomically for the entire batch.
            at_limit = _make_batch(pad_for_max_minus_1 + 1)
            original_at_limit = copy.deepcopy(at_limit)
            client._make_api_call("PutEvents", at_limit)
            sent_op_over, sent_params_over = self.captured_calls[-1]
            assert sent_op_over == "PutEvents"
            assert sent_params_over == original_at_limit
            assert "datadog" not in json.loads(sent_params_over["Entries"][0]["Detail"])

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_PROPAGATION_STYLE_INJECT="tracecontext"))
    def test_put_raw_events_exact_1mib_boundary_multibyte_utf8(self):
        with mock.patch("time.time", return_value=1700000000):
            client = self._client()
            # Probe deterministic JSON Data size and Metadata["datadog"] size.
            probe_json = {
                "EventBusArn": _BUS_ARN,
                "Entries": [
                    {
                        "Data": json.dumps({"pad": ""}).encode("utf-8"),
                        "SystemMetadata": {"ContentType": "application/json"},
                    },
                    {
                        "Data": b"x",
                        "SystemMetadata": {"ContentType": "application/octet-stream"},
                    },
                ],
            }
            client._make_api_call("PutRawEvents", probe_json)
            injected_base_data_size = len(probe_json["Entries"][0]["Data"])
            carrier_size = len(probe_json["Entries"][1]["Metadata"]["datadog"].encode("utf-8"))

            def _make_batch(pad_len: int) -> dict:
                return {
                    "EventBusArn": _BUS_ARN,
                    "Entries": [
                        {
                            "Data": json.dumps({"pad": "a" * pad_len}).encode("utf-8"),
                            "SystemMetadata": {"ContentType": "application/json"},
                            "Metadata": {"meta-é": "val-🔥"},
                        },
                        {
                            "Data": b"\x01\x02\x03",
                            "SystemMetadata": {"ContentType": "application/octet-stream"},
                            "Metadata": {"clé-é": "bin-🔥"},
                        },
                        {
                            # Skipped entry (unrecognized ContentType) still counts toward total.
                            "Data": "raw-🔥é".encode(),
                            "SystemMetadata": {"ContentType": "text/plain"},
                            "Metadata": {"skip-é": "v-🔥"},
                        },
                    ],
                }

            def _raw_batch_utf8_size(entries: list[dict]) -> int:
                total = 0
                for entry in entries:
                    total += len(entry["Data"])
                    for k, v in entry.get("Metadata", {}).items():
                        total += len(k.encode("utf-8")) + len(v.encode("utf-8"))
                return total

            sample = _make_batch(0)
            entry0_meta_size = sum(
                len(k.encode("utf-8")) + len(v.encode("utf-8")) for k, v in sample["Entries"][0]["Metadata"].items()
            )
            entry1_injected_size = _raw_batch_utf8_size([sample["Entries"][1]]) + len(b"datadog") + carrier_size
            entry2_size = _raw_batch_utf8_size([sample["Entries"][2]])
            pad_for_max_minus_1 = (MAX_EVENTBRIDGEV2_REQUEST_SIZE - 1) - (
                injected_base_data_size + entry0_meta_size + entry1_injected_size + entry2_size
            )

            # Exactly 1,048,575 bytes -> Entry 0 gets Data.datadog, Entry 1 gets Metadata.datadog, Entry 2 untouched.
            at_limit_minus_1 = _make_batch(pad_for_max_minus_1)
            client._make_api_call("PutRawEvents", at_limit_minus_1)
            sent_op, sent_params = self.captured_calls[-1]
            assert sent_op == "PutRawEvents"
            assert _raw_batch_utf8_size(sent_params["Entries"]) == MAX_EVENTBRIDGEV2_REQUEST_SIZE - 1
            assert "datadog" in json.loads(sent_params["Entries"][0]["Data"].decode("utf-8"))
            assert "datadog" not in sent_params["Entries"][0]["Metadata"]
            assert "datadog" in sent_params["Entries"][1]["Metadata"]
            assert sent_params["Entries"][1]["Metadata"]["clé-é"] == "bin-🔥"
            assert sent_params["Entries"][2]["Data"] == "raw-🔥é".encode()
            assert "datadog" not in sent_params["Entries"][2]["Metadata"]

            # Exactly 1,048,576 bytes -> skips injection atomically for the entire batch.
            at_limit = _make_batch(pad_for_max_minus_1 + 1)
            original_at_limit = copy.deepcopy(at_limit)
            client._make_api_call("PutRawEvents", at_limit)
            sent_op_over, sent_params_over = self.captured_calls[-1]
            assert sent_op_over == "PutRawEvents"
            assert sent_params_over == original_at_limit
            assert "datadog" not in json.loads(sent_params_over["Entries"][0]["Data"].decode("utf-8"))
            assert "datadog" not in sent_params_over["Entries"][1]["Metadata"]

    def test_put_raw_events_deeply_nested_payload_preserves_size_and_sibling_injection(self):
        client = self._client()
        deep_payload = b"[" * 2000 + b"0" + b"]" * 2000
        sibling_payload = json.dumps({"ok": True}).encode("utf-8")
        params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [
                {"Data": deep_payload, "SystemMetadata": {"ContentType": "application/json"}},
                {"Data": sibling_payload, "SystemMetadata": {"ContentType": "application/json"}},
            ],
        }
        patcher, triggered = _patch_json_loads_recursion_error(deep_payload.decode("utf-8"))
        with patcher:
            client._make_api_call("PutRawEvents", params)

        assert triggered == [True]
        _, sent_params = self.captured_calls[-1]
        # Deeply nested entry raises RecursionError during JSON parse -> Data untouched, falls back to Metadata,
        # without marking batch size as unknown so normal sibling still gets Data.datadog injected.
        assert sent_params["Entries"][0]["Data"] == deep_payload
        assert "datadog" in sent_params["Entries"][0]["Metadata"]
        sibling_obj = json.loads(sent_params["Entries"][1]["Data"].decode("utf-8"))
        assert sibling_obj["ok"] is True
        assert "datadog" in sibling_obj

    def test_put_events_preserves_high_precision_json_numbers(self):
        client = self._client()
        exact_decimal = "0.12345678901234567890123456789"
        detail_without_dd = f'{{"amount": {exact_decimal}}}'
        detail_with_dd = (
            f'{{"nested": {{"datadog": "keep-inner", "n": {exact_decimal}}}, '
            f'"amount": {exact_decimal}, "datadog": "old-carrier"}}'
        )
        params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [
                {"Source": "app.billing", "DetailType": "charge.created", "Detail": detail_without_dd},
                {"Source": "app.billing", "DetailType": "charge.updated", "Detail": detail_with_dd},
            ],
        }
        client._make_api_call("PutEvents", params)

        _, sent_params = self.captured_calls[-1]
        sent_0 = sent_params["Entries"][0]["Detail"]
        sent_1 = sent_params["Entries"][1]["Detail"]

        assert f'"amount": {exact_decimal}' in sent_0
        parsed_0 = json.loads(sent_0)
        assert "x-datadog-eventbus-arn" in json.loads(parsed_0["datadog"])

        assert f'"amount": {exact_decimal}' in sent_1
        assert f'"n": {exact_decimal}' in sent_1
        parsed_1 = json.loads(sent_1)
        assert parsed_1["nested"]["datadog"] == "keep-inner"
        assert parsed_1["datadog"] != "old-carrier"
        assert "x-datadog-eventbus-arn" in json.loads(parsed_1["datadog"])

    def test_put_raw_events_json_preserves_high_precision_json_numbers(self):
        client = self._client()
        exact_decimal = "0.12345678901234567890123456789"
        raw_without_dd = f'{{"amount": {exact_decimal}}}'.encode()
        raw_with_dd = (
            f'{{"nested": {{"datadog": "keep-inner", "n": {exact_decimal}}}, '
            f'"amount": {exact_decimal}, "datadog": "old-carrier"}}'
        ).encode()
        params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [
                {"Data": raw_without_dd, "SystemMetadata": {"ContentType": "application/json"}},
                {"Data": raw_with_dd, "SystemMetadata": {"ContentType": "application/json"}},
            ],
        }
        client._make_api_call("PutRawEvents", params)

        _, sent_params = self.captured_calls[-1]
        sent_0 = sent_params["Entries"][0]["Data"].decode("utf-8")
        sent_1 = sent_params["Entries"][1]["Data"].decode("utf-8")

        assert f'"amount": {exact_decimal}' in sent_0
        assert "Metadata" not in sent_params["Entries"][0]
        parsed_0 = json.loads(sent_0)
        assert "x-datadog-eventbus-arn" in json.loads(parsed_0["datadog"])

        assert f'"amount": {exact_decimal}' in sent_1
        assert f'"n": {exact_decimal}' in sent_1
        assert "Metadata" not in sent_params["Entries"][1]
        parsed_1 = json.loads(sent_1)
        assert parsed_1["nested"]["datadog"] == "keep-inner"
        assert parsed_1["datadog"] != "old-carrier"
        assert "x-datadog-eventbus-arn" in json.loads(parsed_1["datadog"])

    def test_config_flags_disable_injection(self):
        client = self._client()
        with mock.patch.dict(config.botocore, {"eventbridgev2_inject_datadog_attribute_enabled": False}):
            params = {
                "EventBusArn": _BUS_ARN,
                "Entries": [{"Source": "s", "DetailType": "t", "Detail": json.dumps({"a": 1})}],
            }
            client._make_api_call("PutEvents", params)
            assert "datadog" not in json.loads(params["Entries"][0]["Detail"])
            assert len(self.get_spans()) == 1

        with mock.patch.dict(config.botocore, {"distributed_tracing": False}):
            params2 = {
                "EventBusArn": _BUS_ARN,
                "Entries": [{"Data": b'{"a":1}', "SystemMetadata": {"ContentType": "application/json"}}],
            }
            client._make_api_call("PutRawEvents", params2)
            assert "datadog" not in json.loads(params2["Entries"][0]["Data"].decode("utf-8"))
            assert len(self.get_spans()) == 2

    def test_extract_cloudevent_type(self):
        valid = {
            "specversion": "1.0",
            "id": "evt-1",
            "source": "com.example.app",
            "type": "com.example.order.created",
        }
        assert aws.extract_cloudevent_type(valid) == "com.example.order.created"

        for required_key in ("specversion", "id", "source", "type"):
            missing = dict(valid)
            missing.pop(required_key)
            assert aws.extract_cloudevent_type(missing) is None

            empty = dict(valid)
            empty[required_key] = ""
            assert aws.extract_cloudevent_type(empty) is None

            wrong_type = dict(valid)
            wrong_type[required_key] = 123
            assert aws.extract_cloudevent_type(wrong_type) is None

        assert aws.extract_cloudevent_type({"type": "internal-value"}) is None
        assert aws.extract_cloudevent_type(None) is None
        assert aws.extract_cloudevent_type(["not", "a", "dict"]) is None

    def test_put_raw_events_stream_rewind_failure_preserves_payload(self):
        client = self._client()

        # 1. Binary stream whose seek() raises after read() -> replaced with read bytes.
        bin_payload = b"\x01\x02\x03binary"
        bin_stream = _UnrewindableStream(bin_payload)
        bin_params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [{"Data": bin_stream, "SystemMetadata": {"ContentType": "application/octet-stream"}}],
        }
        client._make_api_call("PutRawEvents", bin_params)
        _, sent_bin = self.captured_calls[-1]
        assert sent_bin["Entries"][0]["Data"] == bin_payload
        assert isinstance(sent_bin["Entries"][0]["Data"], bytes)
        assert "x-datadog-trace-id" in json.loads(sent_bin["Entries"][0]["Metadata"]["datadog"])

        # 2. Text stream with non-JSON payload -> replaced with read str (preserves str kind).
        str_stream = _UnrewindableStream("not-json-text")
        str_params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [{"Data": str_stream, "SystemMetadata": {"ContentType": "application/json"}}],
        }
        client._make_api_call("PutRawEvents", str_params)
        _, sent_str = self.captured_calls[-1]
        assert sent_str["Entries"][0]["Data"] == "not-json-text"
        assert isinstance(sent_str["Entries"][0]["Data"], str)
        assert "x-datadog-trace-id" in json.loads(sent_str["Entries"][0]["Metadata"]["datadog"])

        # 3. Valid JSON bytes stream whose seek() raises -> injects into bytes (not consumed stream).
        json_stream = _UnrewindableStream(b'{"k": 1}')
        json_params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [{"Data": json_stream, "SystemMetadata": {"ContentType": "application/json"}}],
        }
        client._make_api_call("PutRawEvents", json_params)
        _, sent_json = self.captured_calls[-1]
        assert isinstance(sent_json["Entries"][0]["Data"], bytes)
        parsed = json.loads(sent_json["Entries"][0]["Data"].decode("utf-8"))
        assert parsed["k"] == 1
        assert "x-datadog-trace-id" in json.loads(parsed["datadog"])

        # 4. Over 1 MiB JSON bytes stream whose seek() raises -> injection aborted, original bytes preserved.
        big_payload = json.dumps({"blob": "x" * (MAX_EVENTBRIDGEV2_REQUEST_SIZE - 50)}).encode("utf-8")
        big_stream = _UnrewindableStream(big_payload)
        big_params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [{"Data": big_stream, "SystemMetadata": {"ContentType": "application/json"}}],
        }
        client._make_api_call("PutRawEvents", big_params)
        _, sent_big = self.captured_calls[-1]
        assert sent_big["Entries"][0]["Data"] == big_payload
        assert isinstance(sent_big["Entries"][0]["Data"], bytes)
        assert "Metadata" not in sent_big["Entries"][0]

        # 5. Stream whose tell() or read() fails before consuming -> never raises, stream untouched.
        class _FailBeforeReadStream:
            def __init__(self, fail_in: str) -> None:
                self._fail_in = fail_in

            def seekable(self) -> bool:
                return True

            def tell(self) -> int:
                if self._fail_in == "tell":
                    raise OSError("tell failed")
                return 0

            def read(self, size: int = -1) -> bytes:
                raise OSError("read failed")

            def seek(self, offset: int, whence: int = 0) -> int:
                return 0

        for fail_in in ("tell", "read"):
            broken = _FailBeforeReadStream(fail_in)
            params = {
                "EventBusArn": _BUS_ARN,
                "Entries": [{"Data": broken, "SystemMetadata": {"ContentType": "application/octet-stream"}}],
            }
            client._make_api_call("PutRawEvents", params)
            assert params["Entries"][0]["Data"] is broken

        # 6. Seekable stream whose read() advances and then raises -> rewound to saved position.
        advancing = _AdvanceThenRaiseStream(b"abcdef", advance=3)
        adv_params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [{"Data": advancing, "SystemMetadata": {"ContentType": "application/octet-stream"}}],
        }
        client._make_api_call("PutRawEvents", adv_params)
        _, sent_adv = self.captured_calls[-1]
        assert sent_adv["Entries"][0]["Data"] is advancing
        assert advancing.tell() == 0
        assert sent_adv["Entries"][0]["Data"].read() == b"abcdef"

        # Non-zero starting offset is also restored when read() advances and raises.
        offset_stream = _AdvanceThenRaiseStream(b"abcdef", advance=2)
        offset_stream.seek(1)
        offset_params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [{"Data": offset_stream, "SystemMetadata": {"ContentType": "application/json"}}],
        }
        client._make_api_call("PutRawEvents", offset_params)
        _, sent_offset = self.captured_calls[-1]
        assert sent_offset["Entries"][0]["Data"] is offset_stream
        assert offset_stream.tell() == 1
        assert sent_offset["Entries"][0]["Data"].read() == b"bcdef"

        # Secondary seek() failure after a read() error still never raises.
        double_fail = _AdvanceThenRaiseStream(b"abcdef", advance=3, fail_seek=True)
        df_params = {
            "EventBusArn": _BUS_ARN,
            "Entries": [{"Data": double_fail, "SystemMetadata": {"ContentType": "application/octet-stream"}}],
        }
        client._make_api_call("PutRawEvents", df_params)
        assert df_params["Entries"][0]["Data"] is double_fail

    def test_never_raises_on_malformed_inputs_and_non_seekable_stream(self):
        client = self._client()
        non_seekable = _NonSeekableStream(b'{"a": 1}')

        malformed_calls = [
            ("PutEvents", {"EventBusArn": _BUS_ARN, "Entries": "not-a-list"}),
            ("PutEvents", {"EventBusArn": _BUS_ARN, "Entries": [123, None, {"Detail": 99}]}),
            (
                "PutRawEvents",
                {
                    "EventBusArn": _BUS_ARN,
                    "Entries": [
                        {"Data": non_seekable, "SystemMetadata": {"ContentType": "application/json"}},
                    ],
                },
            ),
            (
                "PutRawEvents",
                {
                    "EventBusArn": _BUS_ARN,
                    "Entries": [
                        {
                            "Data": b"abc",
                            "SystemMetadata": {"ContentType": "application/octet-stream"},
                            "Metadata": "not-a-dict",
                        },
                        {
                            "Data": b"abc",
                            "SystemMetadata": "not-a-dict",
                        },
                    ],
                },
            ),
        ]
        for op, params in malformed_calls:
            client._make_api_call(op, params)

        assert non_seekable.read_called is False
        assert len(self.get_spans()) == len(malformed_calls)

    def test_eventbridge_v1_regression_unchanged(self):
        client = self._client(endpoint_prefix="events", region_name="us-east-1")
        params = {
            "Entries": [
                {
                    "Source": "v1.source",
                    "DetailType": "v1.detail",
                    "Detail": json.dumps({"v": 1}),
                    "EventBusName": "default",
                }
            ]
        }
        client._make_api_call("PutEvents", params)

        detail = json.loads(params["Entries"][0]["Detail"])
        assert isinstance(detail["_datadog"], dict)
        assert "datadog" not in detail


class EventBridgeV2DSMTest(_EventBridgeV2TestBase):
    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_DATA_STREAMS_ENABLED="True"))
    def test_dsm_put_events_and_put_raw_events(self):
        processor = data_streams_processor()
        assert processor is not None
        with (
            mock.patch("time.time", return_value=1700000000),
            mock.patch.object(processor, "set_checkpoint", wraps=processor.set_checkpoint) as spy,
        ):
            client = self._client()
            put_events_detail = json.dumps({"order": "123"})
            put_events_params = {
                "EventBusArn": _BUS_ARN,
                "Entries": [
                    {"Source": "app", "DetailType": "order.created", "Detail": put_events_detail},
                ],
            }
            client._make_api_call("PutEvents", put_events_params)

            ce_bytes = _cloudevent_bytes("com.example.order")
            plain_json_bytes = json.dumps({"id": "2"}).encode("utf-8")
            non_ce_type_json_bytes = b'{"type":"internal-value"}'
            binary_bytes = b"\x00\x01\x02\x03\x04"
            put_raw_params = {
                "EventBusArn": _BUS_ARN,
                "Entries": [
                    {"Data": ce_bytes, "SystemMetadata": {"ContentType": "application/json"}},
                    {"Data": plain_json_bytes, "SystemMetadata": {"ContentType": "application/json"}},
                    {"Data": non_ce_type_json_bytes, "SystemMetadata": {"ContentType": "application/json"}},
                    {"Data": non_ce_type_json_bytes, "SystemMetadata": {"ContentType": "application/octet-stream"}},
                    {"Data": binary_bytes, "SystemMetadata": {"ContentType": "application/octet-stream"}},
                ],
            }
            client._make_api_call("PutRawEvents", put_raw_params)

            # Verify dd-pathway-ctx-base64 encoded in all carriers.
            pe_carrier = json.loads(json.loads(put_events_params["Entries"][0]["Detail"])["datadog"])
            assert PROPAGATION_KEY_BASE_64 in pe_carrier

            ce_carrier = json.loads(json.loads(put_raw_params["Entries"][0]["Data"].decode("utf-8"))["datadog"])
            assert PROPAGATION_KEY_BASE_64 in ce_carrier

            plain_carrier = json.loads(json.loads(put_raw_params["Entries"][1]["Data"].decode("utf-8"))["datadog"])
            assert PROPAGATION_KEY_BASE_64 in plain_carrier

            non_ce_json_carrier = json.loads(
                json.loads(put_raw_params["Entries"][2]["Data"].decode("utf-8"))["datadog"]
            )
            assert PROPAGATION_KEY_BASE_64 in non_ce_json_carrier

            non_ce_octet_carrier = json.loads(put_raw_params["Entries"][3]["Metadata"]["datadog"])
            assert PROPAGATION_KEY_BASE_64 in non_ce_octet_carrier

            bin_carrier = json.loads(put_raw_params["Entries"][4]["Metadata"]["datadog"])
            assert PROPAGATION_KEY_BASE_64 in bin_carrier

            self._assert_checkpoint_calls(
                spy,
                [
                    (
                        ["direction:out", "exchange:my-bus", "topic:order.created", "type:eventbridge"],
                        len(put_events_detail.encode("utf-8")),
                    ),
                    (
                        ["direction:out", "exchange:my-bus", "topic:com.example.order", "type:eventbridge"],
                        len(ce_bytes),
                    ),
                    (
                        ["direction:out", "exchange:my-bus", "topic:unknown", "type:eventbridge"],
                        len(plain_json_bytes),
                    ),
                    (
                        ["direction:out", "exchange:my-bus", "topic:unknown", "type:eventbridge"],
                        len(non_ce_type_json_bytes),
                    ),
                    (
                        ["direction:out", "exchange:my-bus", "topic:unknown", "type:eventbridge"],
                        len(non_ce_type_json_bytes),
                    ),
                    (
                        ["direction:out", "exchange:my-bus", "topic:unknown", "type:eventbridge"],
                        len(binary_bytes),
                    ),
                ],
            )

            stats = pathway_stats_merged(processor)
            for tags in stats:
                assert "manual_checkpoint" not in tags[0]

            _, _, pe_stats = self._entry_for_tags(
                stats, "direction:out,exchange:my-bus,topic:order.created,type:eventbridge"
            )
            assert pe_stats.payload_size.count == 1

            _, _, ce_stats = self._entry_for_tags(
                stats, "direction:out,exchange:my-bus,topic:com.example.order,type:eventbridge"
            )
            assert ce_stats.payload_size.count == 1

            _, _, unk_stats = self._entry_for_tags(
                stats, "direction:out,exchange:my-bus,topic:unknown,type:eventbridge"
            )
            assert unk_stats.payload_size.count == 4

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(
            DD_DATA_STREAMS_ENABLED="True",
            DD_TRACE_EVENTBRIDGEV2_INJECT_DATADOG_ATTRIBUTE_ENABLED="false",
        )
    )
    def test_dsm_fires_when_inject_flag_disabled(self):
        processor = data_streams_processor()
        assert processor is not None
        with (
            mock.patch("time.time", return_value=1700000000),
            mock.patch.object(processor, "set_checkpoint", wraps=processor.set_checkpoint) as spy,
        ):
            client = self._client()
            detail = json.dumps({"k": "v"})
            params = {
                "EventBusArn": _BUS_ARN,
                "Entries": [{"Source": "app", "DetailType": "flag.off", "Detail": detail}],
            }
            client._make_api_call("PutEvents", params)

            ce_bytes = _cloudevent_bytes("raw.flag.off")
            raw_params = {
                "EventBusArn": _BUS_ARN,
                "Entries": [{"Data": ce_bytes, "SystemMetadata": {"ContentType": "application/json"}}],
            }
            client._make_api_call("PutRawEvents", raw_params)

            assert params["Entries"][0]["Detail"] == detail
            assert raw_params["Entries"][0]["Data"] == ce_bytes

            self._assert_checkpoint_calls(
                spy,
                [
                    (
                        ["direction:out", "exchange:my-bus", "topic:flag.off", "type:eventbridge"],
                        len(detail.encode("utf-8")),
                    ),
                    (
                        ["direction:out", "exchange:my-bus", "topic:raw.flag.off", "type:eventbridge"],
                        len(ce_bytes),
                    ),
                ],
            )
            stats = pathway_stats_merged(processor)
            _, _, pe_stats = self._entry_for_tags(
                stats, "direction:out,exchange:my-bus,topic:flag.off,type:eventbridge"
            )
            assert pe_stats.payload_size.count == 1
            _, _, raw_stats = self._entry_for_tags(
                stats, "direction:out,exchange:my-bus,topic:raw.flag.off,type:eventbridge"
            )
            assert raw_stats.payload_size.count == 1

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(
            DD_DATA_STREAMS_ENABLED="True",
            DD_BOTOCORE_DISTRIBUTED_TRACING="false",
        )
    )
    def test_dsm_fires_when_distributed_tracing_disabled(self):
        processor = data_streams_processor()
        assert processor is not None
        with (
            mock.patch("time.time", return_value=1700000000),
            mock.patch.object(processor, "set_checkpoint", wraps=processor.set_checkpoint) as spy,
        ):
            client = self._client()
            detail = json.dumps({"k": "v"})
            params = {
                "EventBusArn": _BUS_ARN,
                "Entries": [{"Source": "app", "DetailType": "dt.off", "Detail": detail}],
            }
            client._make_api_call("PutEvents", params)

            assert params["Entries"][0]["Detail"] == detail

            self._assert_checkpoint_calls(
                spy,
                [
                    (
                        ["direction:out", "exchange:my-bus", "topic:dt.off", "type:eventbridge"],
                        len(detail.encode("utf-8")),
                    ),
                ],
            )
            stats = pathway_stats_merged(processor)
            _, _, pe_stats = self._entry_for_tags(stats, "direction:out,exchange:my-bus,topic:dt.off,type:eventbridge")
            assert pe_stats.payload_size.count == 1

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_DATA_STREAMS_ENABLED="True"))
    def test_dsm_fires_when_entry_skipped_or_over_1mib(self):
        processor = data_streams_processor()
        assert processor is not None
        with (
            mock.patch("time.time", return_value=1700000000),
            mock.patch.object(processor, "set_checkpoint", wraps=processor.set_checkpoint) as spy,
        ):
            client = self._client()
            # 1. Invalid JSON and non-string datadog collision
            bad_json = "not-json"
            collision = json.dumps({"datadog": {"keep": True}})
            client._make_api_call(
                "PutEvents",
                {
                    "EventBusArn": _BUS_ARN,
                    "Entries": [
                        {"Source": "s", "DetailType": "bad.json", "Detail": bad_json},
                        {"Source": "s", "DetailType": "dd.collision", "Detail": collision},
                    ],
                },
            )

            # 2. Over 1 MiB guard
            big_detail = json.dumps({"blob": "z" * (MAX_EVENTBRIDGEV2_REQUEST_SIZE - 50)})
            big_params = {
                "EventBusArn": _BUS_ARN,
                "Entries": [{"Source": "s", "DetailType": "over.limit", "Detail": big_detail}],
            }
            client._make_api_call("PutEvents", big_params)
            assert big_params["Entries"][0]["Detail"] == big_detail

            # 3. Full 100-key PutRawEvents Metadata map without "datadog"
            full_meta = {f"k{i}": f"v{i}" for i in range(MAX_EVENTBRIDGEV2_METADATA_ENTRIES)}
            raw_bin = b"\x01\x02\x03\x04"
            raw_full_params = {
                "EventBusArn": _BUS_ARN,
                "Entries": [
                    {
                        "Data": raw_bin,
                        "SystemMetadata": {"ContentType": "application/octet-stream"},
                        "Metadata": dict(full_meta),
                    }
                ],
            }
            client._make_api_call("PutRawEvents", raw_full_params)
            assert raw_full_params["Entries"][0]["Data"] == raw_bin
            assert raw_full_params["Entries"][0]["Metadata"] == full_meta

            self._assert_checkpoint_calls(
                spy,
                [
                    (
                        ["direction:out", "exchange:my-bus", "topic:bad.json", "type:eventbridge"],
                        len(bad_json.encode("utf-8")),
                    ),
                    (
                        ["direction:out", "exchange:my-bus", "topic:dd.collision", "type:eventbridge"],
                        len(collision.encode("utf-8")),
                    ),
                    (
                        ["direction:out", "exchange:my-bus", "topic:over.limit", "type:eventbridge"],
                        len(big_detail.encode("utf-8")),
                    ),
                    (
                        ["direction:out", "exchange:my-bus", "topic:unknown", "type:eventbridge"],
                        len(raw_bin),
                    ),
                ],
            )

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_DATA_STREAMS_ENABLED="True"))
    def test_handle_eventbridgev2_produce_direct_fallback(self):
        processor = data_streams_processor()
        assert processor is not None
        with (
            mock.patch("time.time", return_value=1700000000),
            mock.patch.object(processor, "set_checkpoint", wraps=processor.set_checkpoint) as spy,
        ):
            ce_bytes = _cloudevent_bytes("direct.ce")
            non_ce_bytes = b'{"type":"internal-value"}'
            carrier = {}
            handle_eventbridgev2_produce(
                None,
                "PutRawEvents",
                {"EventBusArn": _BUS_ARN},
                {"Data": ce_bytes},
                carrier,
            )
            assert PROPAGATION_KEY_BASE_64 in carrier

            non_ce_carrier = {}
            handle_eventbridgev2_produce(
                None,
                "PutRawEvents",
                {"EventBusArn": _BUS_ARN},
                {"Data": non_ce_bytes},
                non_ce_carrier,
            )
            assert PROPAGATION_KEY_BASE_64 in non_ce_carrier
            self._assert_checkpoint_calls(
                spy,
                [
                    (
                        ["direction:out", "exchange:my-bus", "topic:direct.ce", "type:eventbridge"],
                        len(ce_bytes),
                    ),
                    (
                        ["direction:out", "exchange:my-bus", "topic:unknown", "type:eventbridge"],
                        len(non_ce_bytes),
                    ),
                ],
            )

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_DATA_STREAMS_ENABLED="True"))
    def test_dsm_deeply_nested_put_raw_events_with_injection_enabled(self):
        processor = data_streams_processor()
        assert processor is not None
        with (
            mock.patch("time.time", return_value=1700000000),
            mock.patch.object(processor, "set_checkpoint", wraps=processor.set_checkpoint) as spy,
        ):
            client = self._client()
            deep_payload = b"[" * 2000 + b"0" + b"]" * 2000
            sibling_payload = _cloudevent_bytes("sibling.event")
            params = {
                "EventBusArn": _BUS_ARN,
                "Entries": [
                    {"Data": deep_payload, "SystemMetadata": {"ContentType": "application/json"}},
                    {"Data": sibling_payload, "SystemMetadata": {"ContentType": "application/json"}},
                ],
            }
            patcher, triggered = _patch_json_loads_recursion_error(deep_payload.decode("utf-8"))
            with patcher:
                client._make_api_call("PutRawEvents", params)

            assert triggered == [True]
            _, sent_params = self.captured_calls[-1]
            assert sent_params["Entries"][0]["Data"] == deep_payload
            assert PROPAGATION_KEY_BASE_64 in json.loads(sent_params["Entries"][0]["Metadata"]["datadog"])
            sibling_obj = json.loads(sent_params["Entries"][1]["Data"].decode("utf-8"))
            assert PROPAGATION_KEY_BASE_64 in json.loads(sibling_obj["datadog"])

            self._assert_checkpoint_calls(
                spy,
                [
                    (
                        ["direction:out", "exchange:my-bus", "topic:unknown", "type:eventbridge"],
                        len(deep_payload),
                    ),
                    (
                        ["direction:out", "exchange:my-bus", "topic:sibling.event", "type:eventbridge"],
                        len(sibling_payload),
                    ),
                ],
            )

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(
            DD_DATA_STREAMS_ENABLED="True",
            DD_TRACE_EVENTBRIDGEV2_INJECT_DATADOG_ATTRIBUTE_ENABLED="false",
        )
    )
    def test_dsm_deeply_nested_put_raw_events_with_injection_disabled(self):
        processor = data_streams_processor()
        assert processor is not None
        with (
            mock.patch("time.time", return_value=1700000000),
            mock.patch.object(processor, "set_checkpoint", wraps=processor.set_checkpoint) as spy,
        ):
            client = self._client()
            deep_payload = b"[" * 2000 + b"0" + b"]" * 2000
            sibling_payload = _cloudevent_bytes("sibling.disabled", id="2")
            params = {
                "EventBusArn": _BUS_ARN,
                "Entries": [
                    {"Data": deep_payload, "SystemMetadata": {"ContentType": "application/json"}},
                    {"Data": sibling_payload, "SystemMetadata": {"ContentType": "application/json"}},
                ],
            }
            patcher, triggered = _patch_json_loads_recursion_error(deep_payload.decode("utf-8"))
            with patcher:
                client._make_api_call("PutRawEvents", params)

            assert triggered == [True]
            _, sent_params = self.captured_calls[-1]
            assert sent_params["Entries"][0]["Data"] == deep_payload
            assert "Metadata" not in sent_params["Entries"][0]
            assert sent_params["Entries"][1]["Data"] == sibling_payload

            self._assert_checkpoint_calls(
                spy,
                [
                    (
                        ["direction:out", "exchange:my-bus", "topic:unknown", "type:eventbridge"],
                        len(deep_payload),
                    ),
                    (
                        ["direction:out", "exchange:my-bus", "topic:sibling.disabled", "type:eventbridge"],
                        len(sibling_payload),
                    ),
                ],
            )

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_DATA_STREAMS_ENABLED="false"))
    def test_dsm_remote_config_toggle_lifecycle(self):
        client = self._client()

        def _call_both(pe_topic: str, pe_body: dict, raw_topic: str, raw_bin: bytes):
            detail = json.dumps(pe_body)
            pe_params = {
                "EventBusArn": _BUS_ARN,
                "Entries": [{"Source": "app", "DetailType": pe_topic, "Detail": detail}],
            }
            client._make_api_call("PutEvents", pe_params)

            ce_bytes = _cloudevent_bytes(raw_topic)
            raw_params = {
                "EventBusArn": _BUS_ARN,
                "Entries": [
                    {"Data": ce_bytes, "SystemMetadata": {"ContentType": "application/json"}},
                    {"Data": raw_bin, "SystemMetadata": {"ContentType": "application/octet-stream"}},
                ],
            }
            client._make_api_call("PutRawEvents", raw_params)

            pe_carrier = json.loads(json.loads(pe_params["Entries"][0]["Detail"])["datadog"])
            ce_carrier = json.loads(json.loads(raw_params["Entries"][0]["Data"].decode("utf-8"))["datadog"])
            bin_carrier = json.loads(raw_params["Entries"][1]["Metadata"]["datadog"])
            return (
                (pe_carrier, ce_carrier, bin_carrier),
                (len(detail.encode("utf-8")), len(ce_bytes), len(raw_bin)),
            )

        def _assert_trace_injected(carriers, expect_dsm: bool) -> None:
            for carrier in carriers:
                assert "x-datadog-trace-id" in carrier
                assert carrier["x-datadog-eventbus-arn"] == _BUS_ARN
                assert (PROPAGATION_KEY_BASE_64 in carrier) is expect_dsm

        processor = None
        try:
            with mock.patch("time.time", return_value=1700000000):
                # 1. Initially disabled via DD_DATA_STREAMS_ENABLED=false.
                assert data_streams_processor() is None
                carriers, _ = _call_both("rc.init.off", {"phase": 0}, "rc.raw.init.off", b"\x00\x01")
                _assert_trace_injected(carriers, expect_dsm=False)

                bare_carrier = {}
                core.dispatch(
                    "botocore.eventbridgev2.dsm_produce",
                    (
                        None,
                        "PutEvents",
                        {"EventBusArn": _BUS_ARN},
                        {"DetailType": "bare.init.off", "Detail": "{}"},
                        bare_carrier,
                        2,
                        "bare.init.off",
                    ),
                )
                assert bare_carrier == {}
                assert data_streams_processor() is None

                # 2. Enable DSM via apm_tracing remote config.
                apm_tracing_rc({"data_streams_enabled": True}, config)
                processor = data_streams_processor()
                assert processor is not None

                with mock.patch.object(processor, "set_checkpoint", wraps=processor.set_checkpoint) as spy:
                    carriers, sizes = _call_both("rc.on.1", {"phase": 1}, "rc.raw.on.1", b"\x01\x02\x03")
                    _assert_trace_injected(carriers, expect_dsm=True)
                    self._assert_checkpoint_calls(
                        spy,
                        [
                            (["direction:out", "exchange:my-bus", "topic:rc.on.1", "type:eventbridge"], sizes[0]),
                            (["direction:out", "exchange:my-bus", "topic:rc.raw.on.1", "type:eventbridge"], sizes[1]),
                            (["direction:out", "exchange:my-bus", "topic:unknown", "type:eventbridge"], sizes[2]),
                        ],
                    )

                # 3. Disable DSM via apm_tracing remote config.
                with processor._lock:
                    processor._buckets.clear()
                apm_tracing_rc({"data_streams_enabled": False}, config)
                assert data_streams_processor() is None
                assert datastreams._processor is processor

                with mock.patch.object(processor, "set_checkpoint", wraps=processor.set_checkpoint) as spy:
                    carriers, _ = _call_both("rc.off", {"phase": 2}, "rc.raw.off", b"\x04\x05")
                    _assert_trace_injected(carriers, expect_dsm=False)
                    assert spy.call_count == 0

                    bare_carrier_after = {}
                    core.dispatch(
                        "botocore.eventbridgev2.dsm_produce",
                        (
                            None,
                            "PutEvents",
                            {"EventBusArn": _BUS_ARN},
                            {"DetailType": "bare.off", "Detail": "{}"},
                            bare_carrier_after,
                            2,
                            "bare.off",
                        ),
                    )
                    assert bare_carrier_after == {}
                    assert spy.call_count == 0

                # 4. Re-enable DSM via apm_tracing remote config (no duplicate checkpoints).
                apm_tracing_rc({"data_streams_enabled": True}, config)
                assert data_streams_processor() is processor

                with mock.patch.object(processor, "set_checkpoint", wraps=processor.set_checkpoint) as spy:
                    carriers, sizes = _call_both("rc.on.2", {"phase": 3}, "rc.raw.on.2", b"\x06\x07\x08\x09")
                    _assert_trace_injected(carriers, expect_dsm=True)
                    self._assert_checkpoint_calls(
                        spy,
                        [
                            (["direction:out", "exchange:my-bus", "topic:rc.on.2", "type:eventbridge"], sizes[0]),
                            (["direction:out", "exchange:my-bus", "topic:rc.raw.on.2", "type:eventbridge"], sizes[1]),
                            (["direction:out", "exchange:my-bus", "topic:unknown", "type:eventbridge"], sizes[2]),
                        ],
                    )
        finally:
            if processor is not None:
                with processor._lock:
                    processor._buckets.clear()
            apm_tracing_rc({"data_streams_enabled": False}, config)

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(
            DD_DATA_STREAMS_ENABLED="True",
            DD_TRACE_EVENTBRIDGEV2_INJECT_DATADOG_ATTRIBUTE_ENABLED="false",
        )
    )
    def test_dsm_only_stream_rewind_failure_preserves_payload(self):
        processor = data_streams_processor()
        assert processor is not None
        with (
            mock.patch("time.time", return_value=1700000000),
            mock.patch.object(processor, "set_checkpoint", wraps=processor.set_checkpoint) as spy,
        ):
            client = self._client()
            ce_bytes = _cloudevent_bytes("com.example.stream")
            non_ce_bytes = b'{"type":"internal-value"}'
            plain_str = "plain-stream-text"
            advancing = _AdvanceThenRaiseStream(b"abcdef", advance=3)
            params = {
                "EventBusArn": _BUS_ARN,
                "Entries": [
                    {
                        "Data": _UnrewindableStream(ce_bytes),
                        "SystemMetadata": {"ContentType": "application/json"},
                    },
                    {
                        "Data": _UnrewindableStream(non_ce_bytes),
                        "SystemMetadata": {"ContentType": "application/octet-stream"},
                    },
                    {
                        "Data": _UnrewindableStream(plain_str),
                        "SystemMetadata": {"ContentType": "application/json"},
                    },
                    {
                        "Data": advancing,
                        "SystemMetadata": {"ContentType": "application/octet-stream"},
                    },
                ],
            }
            client._make_api_call("PutRawEvents", params)

            _, sent_params = self.captured_calls[-1]
            assert sent_params["Entries"][0]["Data"] == ce_bytes
            assert isinstance(sent_params["Entries"][0]["Data"], bytes)
            assert sent_params["Entries"][1]["Data"] == non_ce_bytes
            assert isinstance(sent_params["Entries"][1]["Data"], bytes)
            assert sent_params["Entries"][2]["Data"] == plain_str
            assert isinstance(sent_params["Entries"][2]["Data"], str)
            assert sent_params["Entries"][3]["Data"] is advancing
            assert advancing.tell() == 0
            assert sent_params["Entries"][3]["Data"].read() == b"abcdef"
            for entry in sent_params["Entries"]:
                assert "Metadata" not in entry

            self._assert_checkpoint_calls(
                spy,
                [
                    (
                        ["direction:out", "exchange:my-bus", "topic:com.example.stream", "type:eventbridge"],
                        len(ce_bytes),
                    ),
                    (
                        ["direction:out", "exchange:my-bus", "topic:unknown", "type:eventbridge"],
                        len(non_ce_bytes),
                    ),
                    (
                        ["direction:out", "exchange:my-bus", "topic:unknown", "type:eventbridge"],
                        len(plain_str.encode("utf-8")),
                    ),
                ],
            )
