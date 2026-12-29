import aiohttp
from aiohttp import web
import pytest

from ddtrace.contrib.internal.aiohttp.middlewares import trace_app
from ddtrace.contrib.internal.aiohttp.patch import patch
from ddtrace.contrib.internal.aiohttp.patch import unpatch
from tests.datastreams.utils import record_http_checkpoints


@pytest.fixture
def dsm():
    patch()
    try:
        with record_http_checkpoints() as recorder:
            yield recorder
    finally:
        unpatch()


async def ok(request):
    return web.Response(text="ok")


async def websocket(request):
    response = web.WebSocketResponse()
    await response.prepare(request)
    await response.send_str("dd-pathway-ctx-base64" in request.headers and "header" or "no header")
    await response.close()
    return response


@pytest.fixture
def traced_app():
    app = web.Application()
    app.router.add_get("/ok", ok)
    app.router.add_get("/ws", websocket)
    trace_app(app)
    return app


async def test_call_and_request_are_linked(dsm, traced_app, aiohttp_client):
    client = await aiohttp_client(traced_app)
    async with aiohttp.ClientSession() as session:
        for path, status in (("/ok", 200), ("/missing", 404)):
            async with session.get(client.make_url(path)) as response:
                assert response.status == status
    sent, received = dsm.http("out"), dsm.http("in")
    assert len(sent) == len(received) == 2
    assert [c.parent for c in received] == [c.hash for c in sent]


async def test_websocket_handshake_is_not_recorded(dsm, traced_app, aiohttp_client):
    client = await aiohttp_client(traced_app)
    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(client.make_url("/ws")) as ws:
            assert await ws.receive_str() == "no header"
    assert dsm.checkpoints == []
