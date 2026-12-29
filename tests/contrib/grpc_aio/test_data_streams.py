from concurrent.futures import ThreadPoolExecutor

import grpc
from grpc import aio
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

    def service(self, handler_call_details):
        kind, style = handler_call_details.method.rsplit("/", 1)[1].split(".")
        behavior = getattr(self, style + ("_many" if kind.endswith("stream") else "_one"))
        return getattr(grpc, kind + "_rpc_method_handler")(behavior)

    def handle(self):
        self.pathways.append(self.dsm.processor.active_pathway())
        self.dsm.produce()

    async def coroutine_one(self, request, context):
        self.handle()
        return b"ok"

    async def coroutine_many(self, request, context):
        await context.write(b"first")
        self.handle()
        await context.write(b"second")

    async def generator_many(self, request, context):
        yield b"first"
        self.handle()
        yield b"second"

    def sync_one(self, request, context):
        self.handle()
        return b"ok"

    def sync_many(self, request, context):
        yield b"first"
        self.handle()
        yield b"second"

    async def error_one(self, request, context):
        self.handle()
        raise ValueError

    async def error_many(self, request, context):
        yield b"first"
        self.handle()
        raise ValueError


@pytest.fixture
def dsm():
    with record_http_checkpoints() as recorder:
        yield recorder


@pytest.fixture
def patched():
    patch()
    yield
    unpatch()


async def call(service, method):
    pool = ThreadPoolExecutor(1)
    server = aio.server(migration_thread_pool=pool, options=(("grpc.so_reuseport", 0),))
    port = server.add_insecure_port("localhost:0")
    server.add_generic_rpc_handlers((service,))
    await server.start()
    kind = method.partition(".")[0]
    request = iter([b"a", b"b"]) if kind.startswith("stream") else b"a"
    try:
        async with aio.insecure_channel(f"localhost:{port}") as channel:
            answer = getattr(channel, kind)("/pkg.Service/" + method)(request, metadata=FORWARDED, timeout=10)
            if kind.endswith("stream"):
                async for _ in answer:
                    pass
            else:
                await answer
    finally:
        await server.stop(None)
        pool.shutdown()


@pytest.mark.parametrize(
    "method",
    [kind + ".sync" for kind in KINDS]
    + [kind + ".coroutine" for kind in KINDS]
    + [kind + ".generator" for kind in KINDS if kind.endswith("stream")],
)
async def test_rpc_is_recorded_once_by_each_side(dsm, patched, method):
    dsm.consume()
    service = Service(dsm)
    await call(service, method)
    (sent,), (received,), (consumed, produced) = dsm.grpc("out"), dsm.grpc("in"), dsm.queue
    assert sent.parent == consumed.hash
    assert received.parent == sent.hash
    assert produced.parent == received.hash
    assert dsm.http("in") == dsm.http("out") == []
    assert [pathway.scope.ended for pathway in service.pathways] == [True]


@pytest.mark.parametrize("kind", KINDS)
async def test_failed_rpc_is_recorded_and_ends(dsm, patched, kind):
    service = Service(dsm)
    with pytest.raises(aio.AioRpcError):
        await call(service, kind + ".error")
    assert [len(dsm.grpc("out")), len(dsm.grpc("in"))] == [1, 1]
    assert [pathway.scope.ended for pathway in service.pathways] == [True]


async def test_call_without_header_propagation_is_not_recorded(dsm, patched):
    with override_config("grpc_aio_client", {"distributed_tracing_enabled": False}):
        await call(Service(dsm), "unary_unary.coroutine")
    assert dsm.grpc("out") == []
    assert [c.parent for c in dsm.grpc("in")] == [0]


async def test_calls_are_not_recorded_when_no_header_is_injected(dsm, patched):
    with override_global_config({"_propagation_style_inject": []}):
        await call(Service(dsm), "unary_unary.coroutine")
    assert dsm.grpc("out") == []
    assert [c.parent for c in dsm.grpc("in")] == [0]
