from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.responses import PlainTextResponse
from starlette.routing import Mount
from starlette.routing import Route
from starlette.routing import WebSocketRoute
from starlette.testclient import TestClient

from ddtrace.contrib.internal.starlette.patch import patch
from ddtrace.contrib.internal.starlette.patch import unpatch
from tests.datastreams.utils import record_http_checkpoints


def test_every_request_is_recorded_once():
    pathways = []

    async def ok(request):
        return PlainTextResponse("ok", background=BackgroundTask(in_background))

    async def in_background():
        pathways.append(dsm.processor.active_pathway())

    async def websocket(websocket):
        await websocket.accept()
        await websocket.send_text("ok")
        await websocket.close()

    patch()
    try:
        inner = Starlette(routes=[Route("/ok", ok)])
        app = Starlette(routes=[Route("/ok", ok), WebSocketRoute("/ws", websocket), Mount("/a", Mount("/b", inner))])
        client = TestClient(app)
        with record_http_checkpoints() as dsm:
            for path, status in (("/ok", 200), ("/a/b/ok", 200), ("/missing", 404)):
                assert client.get(path).status_code == status
            requests = dsm.http("in")
            assert len(requests) == 3
            assert [p.hash for p in pathways] == [c.hash for c in requests[:2]]
            with client.websocket_connect("/ws") as ws:
                assert ws.receive_text() == "ok"
            assert dsm.http("in") == requests
    finally:
        unpatch()
