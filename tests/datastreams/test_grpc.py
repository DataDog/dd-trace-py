from contextlib import contextmanager
import contextvars
from unittest import mock

import pytest

from ddtrace._trace import grpc_span_events
from ddtrace.internal import core
from ddtrace.internal import datastreams
from ddtrace.internal.core.events.grpc import GrpcClientSpanStarted
from ddtrace.internal.core.events.grpc import GrpcServerSpanEnded
from ddtrace.internal.core.events.grpc import GrpcServerSpanStarted
from ddtrace.internal.core.events.http import HttpClientSpanStarted
from ddtrace.internal.core.events.http import HttpServerSpanStarted
from ddtrace.internal.datastreams import http
from ddtrace.internal.datastreams.processor import PROPAGATION_KEY_BASE_64
from ddtrace.trace import tracer
from tests.datastreams.utils import HEADER
from tests.datastreams.utils import PARENT
from tests.datastreams.utils import encode_header
from tests.datastreams.utils import header_hash


@contextmanager
def request(metadata=None):
    span = tracer.trace("request")
    grpc_span_events.publish_server_span(span, metadata or {})
    try:
        yield span
    finally:
        grpc_span_events.finish_server_span(span)


def call(metadata=None, method="/pkg.Service/Method"):
    metadata = [] if metadata is None else metadata
    with tracer.trace("call") as span:
        grpc_span_events.publish_client_span(span, method, metadata)
    return metadata


def http_call():
    headers = {}
    core.dispatch_event(HttpClientSpanStarted(span=None, headers=headers))
    return headers


@pytest.mark.parametrize(
    "metadata,parent",
    [
        ({PROPAGATION_KEY_BASE_64: HEADER}, PARENT),
        ({PROPAGATION_KEY_BASE_64: HEADER.rstrip("="), "x-app-bin": b"\x00"}, PARENT),
        ({PROPAGATION_KEY_BASE_64: "%%%not-base64%%%"}, 0),
        ({PROPAGATION_KEY_BASE_64: encode_header(extra=b"\x00" * 40)}, 0),
        ({}, 0),
    ],
)
def test_request_parent_is_the_hash_of_a_valid_header(dsm, metadata, parent):
    dsm.consume(encode_header(hash_value=5))
    with request(metadata) as span:
        pass
    (checkpoint,) = dsm.grpc("in")
    assert checkpoint.parent == parent
    assert checkpoint.payload_size == 0
    assert span.get_tag("pathway.hash") == str(checkpoint.hash)
    assert dsm.http("in") == []


def test_calls_and_messages_of_a_request_have_the_request_as_parent(dsm):
    with request({PROPAGATION_KEY_BASE_64: HEADER}):
        over_grpc = dict(call())
        dsm.produce()
        over_http = http_call()
    (received,) = dsm.grpc("in")
    (grpc_out,), (http_out,) = dsm.grpc("out"), dsm.http("out")
    assert [grpc_out.parent, http_out.parent, dsm.queue[0].parent] == [received.hash] * 3
    assert header_hash(over_grpc) == grpc_out.hash
    assert header_hash(over_http) == http_out.hash
    assert grpc_out.hash != http_out.hash


def test_call_from_an_http_request_has_the_request_as_parent(dsm):
    ctx = core.ExecutionContext("web.request")
    core.dispatch_event(HttpServerSpanStarted(context=ctx, span=None, headers=None, is_websocket=False))
    call()
    http._on_server_context_ended(ctx, (None, None, None))
    call()
    during, after = dsm.grpc("out")
    assert during.parent == dsm.http("in")[0].hash
    assert after.parent == 0


def test_call_replaces_every_forwarded_pathway_header(dsm):
    metadata = call(
        [("x-app", "1"), (PROPAGATION_KEY_BASE_64, "a"), ("x-app-bin", b"2"), (PROPAGATION_KEY_BASE_64, "b")]
    )
    assert metadata[:-1] == [("x-app", "1"), ("x-app-bin", b"2")]
    assert header_hash(dict(metadata[-1:])) == dsm.grpc("out")[0].hash


@pytest.mark.parametrize(
    "method",
    [
        "/google.pubsub.v1.Publisher/Publish",
        "/google.pubsub.v1.Subscriber/Acknowledge",
        "/google.pubsub.v1.Subscriber/ModifyAckDeadline",
        "/google.pubsub.v1.Subscriber/Pull",
        "/google.pubsub.v1.Subscriber/StreamingPull",
    ],
)
def test_pubsub_messages_are_not_recorded_twice(dsm, method):
    assert call([("x-app", "1")], method=method) == [("x-app", "1")]
    assert dsm.checkpoints == []


def test_request_restores_the_message_being_handled(dsm):
    dsm.consume()
    with request():
        call()
    call()
    during, after = dsm.grpc("out")
    assert during.parent == dsm.grpc("in")[0].hash
    assert after.parent == dsm.queue[0].hash


def test_request_ends_in_every_copy_of_its_context(dsm):
    with request():
        copied = contextvars.copy_context()
        copied.run(call)
    copied.run(call)
    during, after = dsm.grpc("out")
    assert during.parent == dsm.grpc("in")[0].hash
    assert after.parent == 0


def test_request_state_is_kept_in_the_context_of_the_event(dsm):
    ctx = core.ExecutionContext("grpc.request")
    core.dispatch_event(GrpcServerSpanStarted(context=ctx, span=None, metadata={}))
    call()
    core.dispatch_event(GrpcServerSpanEnded(context=ctx))
    call()
    during, after = dsm.grpc("out")
    assert during.parent == dsm.grpc("in")[0].hash
    assert after.parent == 0


def test_nothing_is_recorded_when_tracing_is_disabled(dsm):
    with mock.patch.object(tracer, "enabled", False), request():
        assert call() == []
    assert dsm.checkpoints == []


def test_disabling_at_runtime_stops_new_checkpoints_and_ends_requests(dsm):
    with request():
        datastreams._unregister_http_listeners()
        assert not core.has_listeners(GrpcServerSpanStarted.event_name)
        assert not core.has_listeners(GrpcClientSpanStarted.event_name)
        assert core.has_listeners(GrpcServerSpanEnded.event_name)
        assert call() == []
    assert dsm.processor.active_pathway() is None


@pytest.mark.subprocess(
    env={"DD_DATA_STREAMS_ENABLED": "true"},
    parametrize={"DD_DATA_STREAMS_HTTP_ENABLED": ["true", "false"]},
    err=None,
)
def test_the_http_setting_covers_grpc():
    import os

    import ddtrace.auto  # noqa: F401
    from ddtrace.internal import core

    enabled = os.environ["DD_DATA_STREAMS_HTTP_ENABLED"] == "true"
    for name in ("grpc.server.span.started", "grpc.server.span.ended", "grpc.client.span.started"):
        assert core.has_listeners(name) is enabled
