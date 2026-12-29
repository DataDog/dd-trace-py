from concurrent.futures import ThreadPoolExecutor
import threading

import grpc
import pytest

from ddtrace.contrib.internal.grpc.patch import patch
from ddtrace.contrib.internal.grpc.patch import unpatch
from ddtrace.trace import tracer
from tests.datastreams.utils import record_http_checkpoints
from tests.utils import override_config


KINDS = ("unary_unary", "unary_stream", "stream_unary", "stream_stream")
FORWARDED = (("dd-pathway-ctx-base64", "forwarded"), ("x-app", "1"))


class Service(grpc.GenericRpcHandler):
    def __init__(self, dsm):
        self.dsm = dsm
        self.cancelled = threading.Event()

    def service(self, handler_call_details):
        kind, _, outcome = handler_call_details.method.rsplit("/", 1)[1].partition(".")
        behavior = getattr(self, outcome or ("many" if kind.endswith("stream") else "one"))
        return getattr(grpc, kind + "_rpc_method_handler")(behavior)

    def one(self, request, context):
        self.dsm.produce()
        return b"ok"

    def many(self, request, context):
        yield b"first"
        self.dsm.produce()
        yield b"second"

    def error(self, request, context):
        raise ValueError

    def error_in_stream(self, request, context):
        yield b"first"
        raise ValueError

    def wait_for_cancel(self, request, context):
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

    def active_pathway_of_the_server_thread(self):
        return self.pool.submit(self.service.dsm.processor.active_pathway).result()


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
    assert client.active_pathway_of_the_server_thread() is None


@pytest.mark.parametrize("method", [kind + ".error" for kind in KINDS] + ["unary_stream.error_in_stream"])
def test_failed_rpc_is_recorded_and_ends(dsm, client, method):
    with pytest.raises(grpc.RpcError):
        client.call(method)
    assert [len(dsm.grpc("out")), len(dsm.grpc("in"))] == [1, 1]
    assert client.active_pathway_of_the_server_thread() is None


def test_cancelled_rpc_is_recorded_and_ends(dsm, client):
    answer = client.start("unary_stream.wait_for_cancel")
    assert next(answer) == b"first"
    answer.cancel()
    client.service.cancelled.set()
    assert client.active_pathway_of_the_server_thread() is None
    assert [len(dsm.grpc("out")), len(dsm.grpc("in"))] == [1, 1]


def test_span_of_a_stream_that_fails_to_start_is_finished(client):
    with pytest.raises(grpc.RpcError):
        client.call("unary_stream.error")
    assert client.pool.submit(tracer.current_span).result() is None


def test_call_without_header_propagation_is_not_recorded(dsm, client):
    with override_config("grpc", {"distributed_tracing_enabled": False}):
        client.call("unary_unary")
    assert dsm.grpc("out") == []
    assert [c.parent for c in dsm.grpc("in")] == [0]
