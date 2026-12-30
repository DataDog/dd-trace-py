from fastapi import Request
from fastapi import WebSocket
from fastapi.responses import PlainTextResponse
import pytest

from ddtrace.appsec._contrib.fastapi.subscribers import AppSecAsgiRequestBodySubscriber
from ddtrace.internal import core
from ddtrace.internal.core.events.web import WebRequestBodyEvent
import tests.appsec.rules as rules
from tests.utils import override_global_config


def get_response_body(response):
    return response.text


def get_root_span(spans):
    return spans.pop_traces()[0][0]


@pytest.fixture
def setup_core_ok_after_test():
    yield
    AppSecAsgiRequestBodySubscriber.register()


@pytest.mark.usefixtures("setup_core_ok_after_test")
def test_core_callback_request_body(fastapi_application, client, tracer, test_spans):
    @fastapi_application.get("/index.html")
    @fastapi_application.post("/index.html")
    async def test_route(request: Request):
        body = await request._receive()
        return PlainTextResponse(body["body"])

    payload, content_type = '{"attack": "yqrweytqwreasldhkuqwgervflnmlnli"}', "application/json"

    with override_global_config(dict(_asm_enabled=True, _asm_static_rule_file=rules.RULES_SRB)):
        # disable callback
        # test if asgi middleware is ok without any callback registered
        core.reset_listeners(event_id=WebRequestBodyEvent.event_name)
        resp = client.post(
            "/index.html?args=test",
            data=payload,
            headers={"Content-Type": content_type},
        )
        assert resp.status_code == 200
        assert get_response_body(resp) == '{"attack": "yqrweytqwreasldhkuqwgervflnmlnli"}'
    with override_global_config(dict(_asm_enabled=True)):
        resp = client.post(
            "/index.html?args=test",
            data=payload,
            headers={"Content-Type": content_type},
        )
        assert resp.status_code == 200
        assert get_response_body(resp) == '{"attack": "yqrweytqwreasldhkuqwgervflnmlnli"}'


def test_websocket_not_broken_by_appsec(fastapi_application, client, tracer, test_spans):
    """Regression test for https://github.com/DataDog/dd-trace-py/issues/18279.

    AppSec's body-parsing hook must not consume the websocket.connect message.
    """

    @fastapi_application.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        await ws.accept()
        await ws.send_text("hello")
        await ws.close()

    with override_global_config(dict(_asm_enabled=True)):
        with client.websocket_connect("/ws") as ws:
            data = ws.receive_text()
        assert data == "hello"
