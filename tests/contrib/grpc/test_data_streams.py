import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading
import time

import grpc
import pytest

from ddtrace.contrib.internal.grpc.patch import patch
from ddtrace.contrib.internal.grpc.patch import unpatch
from tests.datastreams.utils import record_http_checkpoints
from tests.utils import override_config
from tests.utils import override_global_config


KINDS = ("unary_unary", "unary_stream", "stream_unary", "stream_stream")
FORWARDED = (("dd-pathway-ctx-base64", "forwarded"), ("x-app", "1"))


class Service(grpc.GenericRpcHandler):
    def __init__(self, dsm):
        self.dsm = dsm
        self.pathways = []
        self.cancelled = threading.Event()

    def service(self, handler_call_details):
        kind, _, outcome = handler_call_details.method.rsplit("/", 1)[1].partition(".")
        behavior = getattr(self, outcome or ("many" if kind.endswith("stream") else "one"))
        return getattr(grpc, kind + "_rpc_method_handler")(behavior)

    def handle(self):
        self.pathways.append(self.dsm.processor.active_pathway())
        self.dsm.produce()

    def one(self, request, context):
        self.handle()
        return b"ok"

    def many(self, request, context):
        yield b"first"
        self.handle()
        yield b"second"

    def error(self, request, context):
        self.handle()
        raise ValueError

    def error_in_stream(self, request, context):
        yield b"first"
        self.handle()
        raise ValueError

    def wait_for_cancel(self, request, context):
        self.handle()
        yield b"first"
        self.cancelled.wait(10)
        yield b"second"


class Client:
    def __init__(self, service, pool, channel):
        self.service = service
        self.pool = pool
        self.channel = channel

    def start(self, method):
        kind = method.partition(".")[0]
        request = iter([b"a", b"b"]) if kind.startswith("stream") else b"a"
        return getattr(self.channel, kind)("/pkg.Service/" + method)(request, metadata=FORWARDED, timeout=10)

    def call(self, method):
        answer = self.start(method)
        return answer if isinstance(answer, bytes) else list(answer)

    def wait_for_handler(self):
        self.pool.submit(int).result()

    def ended(self):
        self.wait_for_handler()
        return [pathway.scope.ended for pathway in self.service.pathways]


@pytest.fixture
def dsm():
    with record_http_checkpoints() as recorder:
        yield recorder


@pytest.fixture
def client(dsm):
    patch()
    pool = ThreadPoolExecutor(1)
    server = grpc.server(pool, options=(("grpc.so_reuseport", 0),))
    port = server.add_insecure_port("localhost:0")
    service = Service(dsm)
    server.add_generic_rpc_handlers((service,))
    server.start()
    try:
        with grpc.insecure_channel(f"localhost:{port}") as channel:
            yield Client(service, pool, channel)
    finally:
        server.stop(None).wait()
        pool.shutdown()
        unpatch()


@pytest.mark.parametrize("kind", KINDS)
def test_rpc_is_recorded_once_by_each_side(dsm, client, kind):
    client.call(kind)
    (sent,), (received,), (produced,) = dsm.grpc("out"), dsm.grpc("in"), dsm.queue
    assert sent.parent == 0
    assert received.parent == sent.hash
    assert produced.parent == received.hash
    assert dsm.http("in") == dsm.http("out") == []
    assert client.ended() == [True]


@pytest.mark.parametrize("method", [kind + ".error" for kind in KINDS] + ["unary_stream.error_in_stream"])
def test_failed_rpc_is_recorded_and_ends(dsm, client, method):
    with pytest.raises(grpc.RpcError):
        client.call(method)
    assert [len(dsm.grpc("out")), len(dsm.grpc("in"))] == [1, 1]
    assert client.ended() == [True]


def test_cancelled_rpc_is_recorded_and_ends(dsm, client):
    answer = client.start("unary_stream.wait_for_cancel")
    assert next(answer) == b"first"
    answer.cancel()
    client.service.cancelled.set()
    assert client.ended() == [True]
    assert [len(dsm.grpc("out")), len(dsm.grpc("in"))] == [1, 1]


def test_span_of_a_stream_that_fails_to_start_is_finished(test_spans, client):
    with pytest.raises(grpc.RpcError):
        client.call("unary_stream.error")
    client.wait_for_handler()
    deadline = time.monotonic() + 5
    while len(test_spans.get_spans()) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sorted(span.get_tag("span.kind") for span in test_spans.pop()) == ["client", "server"]


@pytest.mark.parametrize("error", [ValueError, asyncio.CancelledError, SystemExit])
def test_stream_that_fails_before_it_has_an_iterator_ends(dsm, client, test_spans, monkeypatch, error):
    failing = threading.Event()

    def fail(self, request, context):
        self.handle()
        failing.set()
        raise error

    monkeypatch.setattr(Service, "error", fail)
    answer = client.start("unary_stream.error")
    assert failing.wait(5)
    assert client.ended() == [True]
    answer.cancel()
    deadline = time.monotonic() + 5
    while len(test_spans.get_spans()) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sorted(span.get_tag("span.kind") for span in test_spans.pop()) == ["client", "server"]


def test_call_without_header_propagation_is_not_recorded(dsm, client):
    with override_config("grpc", {"distributed_tracing_enabled": False}):
        client.call("unary_unary")
    assert dsm.grpc("out") == []
    assert [c.parent for c in dsm.grpc("in")] == [0]


def test_calls_are_not_recorded_when_no_header_is_injected(dsm, client):
    with override_global_config({"_propagation_style_inject": []}):
        client.call("unary_unary")
    assert dsm.grpc("out") == []
    assert [c.parent for c in dsm.grpc("in")] == [0]
