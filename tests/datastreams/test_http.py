import base64
from contextlib import contextmanager
import contextvars
import struct
from unittest import mock

import pytest

from ddtrace._trace import http_span_events
from ddtrace.internal import core
from ddtrace.internal import datastreams
from ddtrace.internal import process_tags
from ddtrace.internal.core.events.http import HttpClientSpanStarted
from ddtrace.internal.core.events.http import HttpServerSpanStarted
from ddtrace.internal.datastreams import http
from ddtrace.internal.datastreams.encoding import encode_var_int_64
from ddtrace.internal.datastreams.processor import PROPAGATION_KEY_BASE_64
from ddtrace.internal.datastreams.processor import DataStreamsCtx
from ddtrace.trace import tracer
from tests.datastreams.utils import HEADER
from tests.datastreams.utils import PARENT
from tests.datastreams.utils import START_MS
from tests.datastreams.utils import encode_header
from tests.datastreams.utils import header_hash


HANDSHAKE = {"Upgrade": "WebSocket", "Connection": "Upgrade", "Sec-WebSocket-Key": "x"}
NO_EXCEPTION = (None, None, None)


@contextmanager
def request(headers=None, span=None, is_websocket=False):
    ctx = core.ExecutionContext("web.request")
    core.dispatch_event(HttpServerSpanStarted(context=ctx, span=span, headers=headers, is_websocket=is_websocket))
    try:
        yield
    finally:
        http._on_server_context_ended(ctx, NO_EXCEPTION)


def call(headers=None, span=None):
    headers = {} if headers is None else headers
    core.dispatch_event(HttpClientSpanStarted(span=span, headers=headers))
    return headers


@pytest.mark.parametrize("name", ["dd-pathway-ctx-base64", "Dd-Pathway-Ctx-Base64", "DD-PATHWAY-CTX-BASE64"])
def test_pathway_header_name_in_any_letter_case(name):
    assert http._inspect({"accept": "*/*", name: HEADER}).pathway_names == [name]


@pytest.mark.parametrize(
    "value,parent",
    [
        (HEADER, PARENT),
        (HEADER.rstrip("="), PARENT),
        (encode_header(extra=b"\xd7" + b"\x01" * 8), PARENT),
        (encode_header(hash_value=2**64 - 1), 2**64 - 1),
        ("", 0),
        ("%%%not-base64%%%", 0),
        ("H4OE%GOxLc6SA5MeIumj058eIumg=", 0),
        ("\u00e9" * 20, 0),
        (base64.b64encode(b"\x01" * 9).decode(), 0),
        (base64.b64encode(struct.pack("<Q", PARENT) + encode_var_int_64(START_MS)).decode(), 0),
        (encode_header(extra=b"\x00" * 40), 0),
    ],
)
def test_request_parent_is_the_hash_of_a_valid_header(dsm, value, parent):
    dsm.consume(encode_header(hash_value=5))
    with request({"Dd-Pathway-Ctx-Base64": value}):
        pass
    (checkpoint,) = dsm.http("in")
    assert checkpoint.parent == parent
    assert checkpoint.payload_size == 0


def test_request_without_headers_starts_a_pathway(dsm):
    with request(None):
        pass
    assert dsm.http("in")[0].parent == 0


def test_request_latency_comes_from_the_header(dsm, clock):
    with request({"Dd-Pathway-Ctx-Base64": HEADER}):
        pass
    clock.now = START_MS / 1e3 - 60
    with request({"Dd-Pathway-Ctx-Base64": HEADER}):
        pass
    first, clock_behind = dsm.http("in")
    assert (first.edge_latency, first.pathway_latency) == pytest.approx((2, 2.25))
    assert (clock_behind.edge_latency, clock_behind.pathway_latency) == (0, 0)


def test_spans_have_the_pathway_hash(dsm):
    with tracer.trace("request") as server_span, request(span=server_span):
        with tracer.trace("call") as client_span:
            call(span=client_span)
    assert server_span.get_tag("pathway.hash") == str(dsm.http("in")[0].hash)
    assert client_span.get_tag("pathway.hash") == str(dsm.http("out")[0].hash)


def test_calls_and_messages_of_a_request_have_the_request_as_parent(dsm):
    with request({"Dd-Pathway-Ctx-Base64": HEADER}):
        first = call()
        dsm.produce()
        second = call()
        dsm.produce()
    (received,) = dsm.http("in")
    assert [c.parent for c in dsm.http("out") + dsm.queue] == [received.hash] * 4
    assert [header_hash(first), header_hash(second)] == [c.hash for c in dsm.http("out")]
    assert [c.payload_size for c in dsm.http("out")] == [0, 0]


def test_call_after_a_consume_has_the_message_as_parent(dsm):
    dsm.consume()
    call()
    assert dsm.http("out")[0].parent == dsm.queue[0].hash


def test_calls_outside_a_request_start_a_pathway(dsm):
    call()
    call()
    assert [c.parent for c in dsm.http("out")] == [0, 0]
    assert dsm.processor._current_context.get() is None


def test_call_replaces_every_forwarded_pathway_header(dsm):
    headers = call({"Dd-Pathway-Ctx-Base64": "a", "DD-PATHWAY-CTX-BASE64": "b", "x-app": "1"})
    assert sorted(headers) == [PROPAGATION_KEY_BASE_64, "x-app"]
    assert header_hash(headers) == dsm.http("out")[0].hash


@pytest.mark.parametrize("name", ["amz-sdk-invocation-id", "Amz-Sdk-Invocation-Id", "AMZ-SDK-INVOCATION-ID"])
def test_aws_sdk_requests_are_left_alone(dsm, name):
    headers = {name: "id", "Authorization": "signature"}
    assert call(dict(headers)) == headers
    assert dsm.checkpoints == []


def test_websocket_handshakes_are_not_recorded(dsm):
    assert call(dict(HANDSHAKE, **{"Dd-Pathway-Ctx-Base64": HEADER})) == HANDSHAKE
    for headers, is_websocket in ((HANDSHAKE, False), ({}, True)):
        with request(headers, is_websocket=is_websocket):
            assert dsm.processor.active_pathway() is None
    assert dsm.checkpoints == []


def test_request_restores_the_message_being_handled(dsm):
    dsm.consume()
    with request():
        dsm.consume(encode_header(hash_value=5))
    call()
    assert dsm.http("out")[0].parent == dsm.queue[0].hash


def test_nested_requests_restore_the_outer_one(dsm):
    with request():
        with request({"Dd-Pathway-Ctx-Base64": HEADER}):
            pass
        call()
    assert dsm.http("out")[0].parent == dsm.http("in")[0].hash


def test_request_ends_in_every_copy_of_its_context(dsm):
    with request():
        copied = contextvars.copy_context()
        copied.run(call)
    copied.run(call)
    copied.run(dsm.produce)
    during, after = dsm.http("out")
    assert during.parent == dsm.http("in")[0].hash
    assert after.parent == dsm.queue[0].parent == 0


@pytest.mark.subprocess(env={"DD_DATA_STREAMS_ENABLED": "true"}, err=None)
def test_forked_process_does_not_continue_the_requests_of_its_parent():
    import os

    import ddtrace.auto  # noqa: F401
    from ddtrace.internal import core
    from ddtrace.internal.core.events.http import HttpServerSpanStarted
    from ddtrace.internal.datastreams import data_streams_processor

    processor = data_streams_processor()
    message = processor.set_checkpoint(["direction:in", "topic:t", "type:kafka"])
    for _ in range(2):
        core.dispatch_event(
            HttpServerSpanStarted(
                context=core.ExecutionContext("web.request"), span=None, headers=None, is_websocket=False
            )
        )
    request = processor.active_pathway()
    assert request.hash != message.hash

    pid = os.fork()
    if pid == 0:
        os._exit(0 if processor.active_pathway().hash == message.hash else 1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
    assert processor.active_pathway() is request


@pytest.mark.subprocess(env={"DD_DATA_STREAMS_ENABLED": "true"}, parametrize={"CONSUME": ["during", "after"]}, err=None)
def test_forked_process_continues_a_message_consumed_in_the_context_of_a_request():
    import contextvars
    import os

    import ddtrace.auto  # noqa: F401
    from ddtrace.internal import core
    from ddtrace.internal.core.events.http import HttpServerSpanStarted
    from ddtrace.internal.datastreams import data_streams_processor
    from ddtrace.internal.datastreams import http

    processor = data_streams_processor()

    def consume_and_fork():
        message = processor.new_pathway()
        message.set_checkpoint(["direction:in", "topic:t", "type:kafka"])
        pid = os.fork()
        if pid == 0:
            os._exit(0 if processor.active_pathway() is message else 1)
        assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0

    ctx = core.ExecutionContext("web.request")
    core.dispatch_event(HttpServerSpanStarted(context=ctx, span=None, headers=None, is_websocket=False))
    copied = contextvars.copy_context()
    if os.environ["CONSUME"] == "during":
        copied.run(consume_and_fork)
    http._on_server_context_ended(ctx, (None, None, None))
    if os.environ["CONSUME"] == "after":
        copied.run(consume_and_fork)


@pytest.mark.parametrize("parent", [0, PARENT, 2**64 - 1])
@pytest.mark.parametrize("tags", [http._TAGS_IN, http._TAGS_OUT, ["direction:out", "topic:t", "type:kafka"]])
def test_memoized_hash_is_the_shared_hash(dsm, tags, parent):
    for base_hash in (b"", b"12345678"):
        with mock.patch.object(process_tags, "base_hash_bytes", base_hash):
            for _ in range(2):
                pathway = http._HttpPathway(dsm.processor, 0, 1, 1)
                assert pathway._compute_hash(tags, parent) == DataStreamsCtx._compute_hash(pathway, tags, parent)


def test_memoized_hashes_are_bounded(dsm):
    pathway = http._HttpPathway(dsm.processor, 0, 1, 1)
    with mock.patch.object(http, "_MAX_HASHES", 4), mock.patch.dict(http._HttpPathway._hashes, clear=True):
        for parent in range(10):
            pathway._compute_hash(http._TAGS_IN, parent)
        assert len(http._HttpPathway._hashes) <= 4


@pytest.fixture
def published():
    events = []
    core.on(HttpServerSpanStarted.event_name, events.append, name="test.server")
    core.on(HttpClientSpanStarted.event_name, events.append, name="test.client")
    yield events
    core.reset_listeners(HttpServerSpanStarted.event_name, events.append)
    core.reset_listeners(HttpClientSpanStarted.event_name, events.append)


@pytest.mark.parametrize(
    "parents,count",
    [
        ([], 1),
        (["other"], 1),
        (["web.request"], 0),
        (["asgi.request", "other"], 0),
        (["web.request", "http.client.request"], 1),
        (["web.request", "httpx.request", "web.request.wsgi"], 0),
    ],
)
def test_nested_server_spans_are_published_once(published, parents, count):
    ctx = None
    for identifier in parents + ["web.request"]:
        ctx = core.ExecutionContext(identifier, parent=ctx)
    http_span_events.publish_server_span(ctx, None, {})
    assert len(published) == count


def test_server_span_within_an_ended_request_is_published(published):
    ended = core.ExecutionContext("web.request")
    ended._end_event_dispatched = True
    http_span_events.publish_server_span(core.ExecutionContext("web.request", parent=ended), None, {})
    assert len(published) == 1


def test_integration_decides_whether_a_server_span_is_nested(published):
    ctx = core.ExecutionContext("asgi.request", parent=core.ExecutionContext("asgi.request"))
    http_span_events.publish_server_span(ctx, None, {}, is_nested=True)
    assert published == []
    http_span_events.publish_server_span(ctx, None, {}, is_nested=False)
    assert len(published) == 1


def test_nothing_is_published_when_tracing_is_disabled(published):
    with mock.patch.object(tracer, "enabled", False):
        http_span_events.publish_server_span(core.ExecutionContext("web.request"), None, {})
        http_span_events.publish_client_span(None, {})
    assert published == []


def test_every_published_server_context_ends_its_request():
    assert set(http._SERVER_CONTEXTS) == http_span_events._HTTP_SERVER_CONTEXTS


def test_disabling_at_runtime_stops_new_checkpoints(dsm):
    with request():
        datastreams._unregister_http_listeners()
        assert not core.has_listeners(HttpServerSpanStarted.event_name)
        assert not core.has_listeners(HttpClientSpanStarted.event_name)
        assert call() == {}
    assert dsm.processor.active_pathway() is None
    datastreams._register_http_listeners()
    call()
    assert len(dsm.http("out")) == 1


@pytest.mark.subprocess(env={"DD_DATA_STREAMS_ENABLED": "true"}, err=None)
def test_http_is_on_by_default_with_data_streams():
    import ddtrace.auto  # noqa: F401
    from ddtrace.internal import core

    assert core.has_listeners("http.server.span.started")
    assert core.has_listeners("http.client.span.started")


@pytest.mark.subprocess(
    env={"DD_DATA_STREAMS_ENABLED": "true", "DD_DATA_STREAMS_HTTP_ENABLED": "false"},
    err=None,
)
def test_http_can_be_disabled_without_disabling_queues():
    import ddtrace.auto  # noqa: F401
    from ddtrace.internal import core
    from ddtrace.internal.datastreams import data_streams_processor

    assert data_streams_processor() is not None
    assert not core.has_listeners("http.server.span.started")
    assert not core.has_listeners("http.client.span.started")


@pytest.mark.subprocess(env={"DD_DATA_STREAMS_ENABLED": "false"})
def test_http_follows_data_streams_at_runtime():
    import sys

    import ddtrace.auto  # noqa: F401
    from ddtrace.internal import core
    from ddtrace.internal.datastreams import start_data_streams_processor
    from ddtrace.internal.datastreams import stop_data_streams_processor
    from ddtrace.internal.settings._config import config

    assert not core.has_listeners("http.server.span.started")
    assert "ddtrace.internal.datastreams.http" not in sys.modules
    config._config["_data_streams_enabled"].set_value(True, "remote_config")
    start_data_streams_processor()
    assert core.has_listeners("http.server.span.started")
    config._config["_data_streams_enabled"].set_value(False, "remote_config")
    stop_data_streams_processor()
    assert not core.has_listeners("http.server.span.started")
