import asyncio
import gzip
import json
import sys
from unittest import mock

from fastapi import FastAPI
import httpx
import pytest
from starlette.applications import Starlette
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import ClientDisconnect
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.responses import StreamingResponse
from starlette.routing import Mount
from starlette.routing import Route

from ddtrace import config
from ddtrace.appsec._constants import APPSEC
from ddtrace.appsec._contrib.fastapi import _RequestBodyReader
from ddtrace.contrib.asgi import TraceMiddleware
from tests.appsec.contrib_appsec import utils
from tests.appsec.contrib_appsec.asgi_client import STALL
from tests.appsec.contrib_appsec.asgi_client import AsgiClient
from tests.appsec.contrib_appsec.asgi_client import chunk
from tests.appsec.contrib_appsec.test_fastapi import _Test_FastAPI_Base
import tests.appsec.rules as rules
from tests.utils import override_config
from tests.utils import override_global_config


ATTACK = "yqrweytqwreasldhkuqwgervflnmlnli"
BODY_RULE = "tst-037-003"
BOUNDARY = "52d1fb4eb9c021e53ac2846190e4ac72"
DISCONNECT = {"type": "http.disconnect"}

JSON_ATTACK = json.dumps({"padding": "x" * 64, "attack": ATTACK}).encode()
FORM_ATTACK = f"padding={'x' * 64}&attack={ATTACK}".encode()
MULTIPART_ATTACK = (
    f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="attack"\r\n\r\n{ATTACK}\r\n--{BOUNDARY}--\r\n'
).encode()
XML_ATTACK = f"<attack>{ATTACK}</attack>".encode()


async def respond(send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b""})


def body_reader(received, responds_first):
    async def application(scope, receive, send):
        if responds_first:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        while not received or received[-1]["more_body"]:
            received.append(await receive())
        if not responds_first:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    return application


def body_size(operator, value):
    return operator, {"inputs": [{"address": "server.request.body.byte_length"}], "value": value, "type": "unsigned"}


def phrase(address, value):
    return "phrase_match", {"inputs": [{"address": address}], "list": [value]}


def configure(**overrides):
    values = dict(_asm_enabled=True, _asm_static_rule_file=rules.RULES_SRB, _fast_api_async_body_timeout=0.01)
    return override_global_config({**values, **overrides})


class Test_FastAPI_Request_Body(_Test_FastAPI_Base, utils._Contrib_TestClass_Base):
    @pytest.fixture
    def client(self, interface):
        return AsgiClient(interface.client.app)

    @pytest.fixture
    def blocking_rule(self, tmp_path):
        """Return a function that writes a rule file with a single blocking rule, made of (operator, parameters)."""

        def write(*conditions):
            rule = {
                "id": "tst-custom",
                "name": "Custom blocking rule",
                "tags": {"type": "custom", "category": "attack_attempt"},
                "conditions": [{"operator": operator, "parameters": parameters} for operator, parameters in conditions],
                "transformers": [],
                "on_match": ["block"],
            }
            path = tmp_path / "rules.json"
            path.write_text(json.dumps({"version": "2.2", "metadata": {"rules_version": "1.0.0"}, "rules": [rule]}))
            return str(path)

        return write

    @pytest.mark.parametrize(
        ("content_type", "body"),
        [
            ("application/json", JSON_ATTACK),
            ("application/x-www-form-urlencoded", FORM_ATTACK),
            (f"multipart/form-data; boundary={BOUNDARY}", MULTIPART_ATTACK),
            (f"multipart/mixed; boundary={BOUNDARY}", MULTIPART_ATTACK),
            ("text/xml", XML_ATTACK),
        ],
        ids=["json", "form", "multipart", "multipart_mixed", "xml"],
    )
    @pytest.mark.parametrize(
        "steps",
        [
            lambda body: [chunk(body)],
            lambda body: [chunk(body[:20], True), chunk(body[20:])],
            lambda body: [STALL, chunk(body)],
            lambda body: [chunk(body[:20], True), STALL, chunk(body[20:])],
            lambda body: [chunk(body[:20], True), STALL, chunk(body[20:], True), chunk(b"")],
        ],
        ids=["whole", "chunks", "stall_first", "stall_middle", "stall_then_empty_last"],
    )
    def test_attack_is_blocked(self, interface, client, entry_span, get_entry_span_tag, content_type, body, steps):
        with configure():
            self.update_tracer(interface)
            response = client.post("/asm/", steps(body), content_type)
            self.assert_blocked(response, entry_span, get_entry_span_tag, BODY_RULE)
            assert response.completed

    @pytest.mark.parametrize(
        ("steps", "expected"),
        [
            ([STALL, chunk(JSON_ATTACK)], []),
            ([chunk(JSON_ATTACK[:20], True), STALL, chunk(JSON_ATTACK[20:])], [chunk(JSON_ATTACK[:20], True)]),
        ],
        ids=["stall_first", "stall_middle"],
    )
    def test_late_attack_is_blocked_before_application_receives_it(self, interface, steps, expected):
        received = []

        async def application(scope, receive, send):
            more_body = True
            while more_body:
                received.append(await receive())
                more_body = received[-1]["more_body"]
            await respond(send)

        client = AsgiClient(TraceMiddleware(application))
        with configure():
            self.update_tracer(interface)
            assert client.post("/", steps).status_code == 403
            assert received == expected

    @pytest.mark.parametrize("asm_enabled", [True, False])
    def test_safe_body_reaches_application(self, interface, client, entry_span, asm_enabled):
        body = b'{"key": "value"}'
        steps = [chunk(body[:5], True), *([STALL] if asm_enabled else []), chunk(body[5:])]
        with configure(_asm_enabled=asm_enabled):
            self.update_tracer(interface)
            response = client.post("/asm/", steps)
            assert response.status_code == 200
            assert json.loads(response.text)["body"] == body.decode()
            assert utils.get_triggers(entry_span()) is None

    @pytest.mark.parametrize(
        "headers",
        [
            [(b"content-encoding", b"gzip")],
            [(b"transfer-encoding", b"chunked"), (b"content-length", b"99999999")],
            [(b"content-length", b"invalid")],
        ],
        ids=["content_encoding", "content_length", "invalid_content_length"],
    )
    def test_misleading_headers_do_not_skip_analysis(self, interface, client, entry_span, get_entry_span_tag, headers):
        with configure():
            self.update_tracer(interface)
            response = client.post("/asm/", [chunk(JSON_ATTACK)], headers=headers)
            self.assert_blocked(response, entry_span, get_entry_span_tag, BODY_RULE)

    @pytest.mark.parametrize("stall", [False, True])
    @pytest.mark.parametrize("over_limit", [False, True])
    def test_size_limit(
        self, interface, client, entry_span, get_entry_span_tag, get_entry_span_metric, stall, over_limit
    ):
        limit = len(JSON_ATTACK) - over_limit
        steps = [chunk(JSON_ATTACK[:20], True), *([STALL] if stall else []), chunk(JSON_ATTACK[20:])]
        with configure(_body_parsing_size_limit=limit):
            self.update_tracer(interface)
            response = client.post("/asm/", steps)
            if over_limit:
                assert response.status_code == 200
                assert json.loads(response.text)["body"] == JSON_ATTACK.decode()
                assert utils.get_triggers(entry_span()) is None
            else:
                self.assert_blocked(response, entry_span, get_entry_span_tag, BODY_RULE)
            assert get_entry_span_metric(APPSEC.TRUNCATED_REQUEST_BODY) == (len(JSON_ATTACK) if over_limit else None)
            assert get_entry_span_metric(APPSEC.TRUNCATED_LIMIT) == (limit if over_limit else None)

    @pytest.mark.parametrize("reads", [1, 5, 10])
    @pytest.mark.parametrize(
        ("headers", "reported_size"),
        [
            ([], 30),
            ([(b"content-length", b"100")], 100),
            ([(b"content-length", b"1")], 30),
            ([(b"content-length", b"invalid")], 30),
            ([(b"content-length", b"18446744073709551616")], 30),
            ([(b"content-length", b"1000"), (b"transfer-encoding", b"chunked")], 30),
        ],
        ids=["no_length", "exact_length", "small_length", "invalid_length", "huge_length", "chunked"],
    )
    def test_reading_stops_over_the_limit(self, interface, get_entry_span_metric, headers, reported_size, reads):
        steps = [chunk(b"x" * 10, True) for _ in range(9)] + [chunk(b"x" * 10)]
        received_before_application = []

        async def application(scope, receive, send):
            received_before_application.append(client.received)
            assert [await receive() for _ in range(reads)] == steps[:reads]
            await respond(send)

        client = AsgiClient(TraceMiddleware(application))
        with configure(_body_parsing_size_limit=25):
            self.update_tracer(interface)
            response = client.post("/", steps, headers=headers)
            assert response.status_code == 200
            assert received_before_application == [3]
            assert get_entry_span_metric(APPSEC.TRUNCATED_REQUEST_BODY) == max(reported_size, 10 * reads)
            assert get_entry_span_metric(APPSEC.TRUNCATED_LIMIT) == 25

    @pytest.mark.parametrize(
        ("content_type", "limit"),
        [
            ("application/octet-stream", 1 << 20),
            ("text/plain", 1 << 20),
            ("application/json", 0),
            ("application/json", -1),
        ],
    )
    def test_body_is_not_read_when_it_is_not_analyzed(self, interface, content_type, limit):
        received_before_application = []

        async def application(scope, receive, send):
            received_before_application.append(client.received)
            assert await receive() == chunk(JSON_ATTACK)
            await respond(send)

        client = AsgiClient(TraceMiddleware(application))
        with configure(_body_parsing_size_limit=limit):
            self.update_tracer(interface)
            assert client.post("/", [chunk(JSON_ATTACK)], content_type).status_code == 200
            assert received_before_application == [0]

    def test_compressed_body_reaches_application(self, interface):
        body = gzip.compress(JSON_ATTACK)

        async def application(scope, receive, send):
            assert await receive() == chunk(body)
            await respond(send)

        client = AsgiClient(TraceMiddleware(application))
        with configure():
            self.update_tracer(interface)
            assert client.post("/", [chunk(body)], headers=[(b"content-encoding", b"gzip")]).status_code == 200

    @pytest.mark.parametrize(("asm_enabled", "stall"), [(False, False), (True, False), (True, True)])
    def test_client_disconnect_reaches_application(self, interface, asm_enabled, stall):
        async def application(scope, receive, send):
            with pytest.raises(ClientDisconnect):
                await Request(scope, receive).body()
            await respond(send)

        client = AsgiClient(TraceMiddleware(application))
        steps = [chunk(JSON_ATTACK[:20], True), *([STALL] if stall else []), DISCONNECT]
        with configure(_asm_enabled=asm_enabled):
            self.update_tracer(interface)
            assert client.post("/", steps).status_code == 200

    def test_small_chunks_are_analyzed_without_being_all_buffered(self, interface):
        body = json.dumps({"padding": "x" * 5000, "attack": ATTACK}).encode()
        steps = [chunk(body[i : i + 1], i + 1 < len(body)) for i in range(len(body))]
        received_before_application = []
        received = []

        async def application(scope, receive, send):
            received_before_application.append(client.received)
            while True:
                received.append(await receive())

        client = AsgiClient(TraceMiddleware(application))
        with configure():
            self.update_tracer(interface)
            assert client.post("/", steps).status_code == 403
            assert received_before_application == [1024]
            assert received == steps[:-1]

    @pytest.mark.parametrize("stall", [False, True])
    @pytest.mark.parametrize("error", [ValueError, asyncio.TimeoutError, TimeoutError])
    def test_receive_error_reaches_application(self, interface, error, stall):
        first = chunk(JSON_ATTACK[:20], True)

        async def application(scope, receive, send):
            assert await receive() == first
            with pytest.raises(error, match="too large"):
                await receive()
            assert await receive() == chunk(b"")
            await respond(send)

        client = AsgiClient(TraceMiddleware(application))
        with configure():
            self.update_tracer(interface)
            steps = [first, *([STALL] if stall else []), error("too large"), chunk(b"")]
            assert client.post("/", steps).status_code == 200

    @pytest.mark.parametrize("stall", [False, True])
    def test_analysis_error_does_not_affect_application(self, interface, stall):
        steps = [chunk(JSON_ATTACK[:20], True), chunk(JSON_ATTACK[20:])]

        async def application(scope, receive, send):
            assert [await receive(), await receive()] == steps
            await respond(send)

        client = AsgiClient(TraceMiddleware(application))
        with configure(), mock.patch("ddtrace.appsec._contrib.fastapi.set_waf_address", side_effect=ValueError):
            self.update_tracer(interface)
            assert client.post("/", [steps[0], *([STALL] if stall else []), steps[1]]).status_code == 200

    def test_late_waf_error_does_not_affect_application(self, interface):
        steps = [chunk(b'{"key": ', True), chunk(b'"value"}')]

        async def application(scope, receive, send):
            assert [await receive(), await receive()] == steps
            waf.assert_called_once_with()
            await respond(send)

        client = AsgiClient(TraceMiddleware(application))
        with (
            configure(),
            mock.patch("ddtrace.appsec._contrib.fastapi.call_waf_callback", side_effect=ValueError) as waf,
        ):
            self.update_tracer(interface)
            assert client.post("/", [steps[0], STALL, steps[1]]).status_code == 200

    @pytest.mark.parametrize("name", [b"Content-Type", b"CONTENT-TYPE", b"content-Type"])
    @pytest.mark.parametrize(
        ("content_type", "body"),
        [("application/json", JSON_ATTACK), (f"multipart/form-data; boundary={BOUNDARY}", MULTIPART_ATTACK)],
        ids=["json", "multipart"],
    )
    def test_header_names_are_case_insensitive(
        self, interface, client, entry_span, get_entry_span_tag, name, content_type, body
    ):
        with configure():
            self.update_tracer(interface)
            response = client.post("/asm/", [chunk(body)], None, [(name, content_type.encode())])
            self.assert_blocked(response, entry_span, get_entry_span_tag, BODY_RULE)

    def test_single_message_is_not_copied(self, interface):
        async def application(scope, receive, send):
            await respond(send)

        client = AsgiClient(TraceMiddleware(application))
        with configure(), mock.patch.object(_RequestBodyReader, "_parse", return_value=None) as parse:
            self.update_tracer(interface)
            assert client.post("/", [chunk(JSON_ATTACK)]).status_code == 200
            assert parse.call_args[0][0] is JSON_ATTACK

    @pytest.mark.parametrize(("body", "status"), [(JSON_ATTACK, 403), (b"{}", 200)], ids=["attack", "safe"])
    def test_late_analysis_without_asyncio_event_loop(self, interface, body, status):
        steps = [chunk(body[:1], True), chunk(body[1:])]

        async def application(scope, receive, send):
            assert client.received == 0
            assert [await receive(), await receive()] == steps
            await respond(send)

        client = AsgiClient(TraceMiddleware(application))
        with configure():
            self.update_tracer(interface)
            response = client.post("/", steps, event_loop=False)
            assert response.status_code == status
            assert response.completed

    @pytest.mark.parametrize("stall", [False, True])
    @pytest.mark.parametrize("size", [99, 100])
    def test_byte_length_rule(self, interface, client, entry_span, get_entry_span_tag, blocking_rule, size, stall):
        body = json.dumps("x" * (size - 2)).encode()
        steps = [chunk(body[:20], True), *([STALL] if stall else []), chunk(body[20:])]
        rules_file = blocking_rule(body_size("greater_than", 99))
        with configure(_asm_static_rule_file=rules_file, _body_parsing_size_limit=50):
            self.update_tracer(interface)
            response = client.post("/asm/", steps)
            if size > 99:
                self.assert_blocked(response, entry_span, get_entry_span_tag, "tst-custom")
            else:
                assert response.status_code == 200
                assert utils.get_triggers(entry_span()) is None

    @pytest.mark.parametrize("stall", [False, True])
    @pytest.mark.parametrize(
        ("conditions", "blocked"),
        [
            ([("greater_than", 99)], True),
            ([("equals", 100)], True),
            ([("greater_than", 100)], False),
            ([("equals", 40)], False),
            ([("greater_than", 30), ("lower_than", 70)], False),
        ],
        ids=["over_minimum", "exact_size", "not_over_minimum", "exact_partial_size", "partial_size_in_range"],
    )
    @pytest.mark.parametrize(
        "headers",
        [[], [(b"transfer-encoding", b"chunked"), (b"content-length", b"1000")]],
        ids=["no_length", "chunked"],
    )
    def test_byte_length_rule_with_unknown_length(self, interface, blocking_rule, headers, conditions, blocked, stall):
        steps = [chunk(b"x" * 20, True) for _ in range(4)] + [chunk(b"x" * 20)]
        received = []

        async def application(scope, receive, send):
            while not received or received[-1]["more_body"]:
                received.append(await receive())
            await respond(send)

        client = AsgiClient(TraceMiddleware(application))
        rules_file = blocking_rule(*(body_size(*condition) for condition in conditions))
        with configure(_asm_static_rule_file=rules_file, _body_parsing_size_limit=30):
            self.update_tracer(interface)
            response = client.post("/", [*([STALL] if stall else []), *steps], headers=headers)
            assert response.status_code == (403 if blocked else 200)
            assert received == (steps[:-1] if blocked else steps)

    def test_byte_length_rule_ignores_the_size_of_an_incomplete_body(self, interface, blocking_rule):
        async def application(scope, receive, send):
            await receive()
            await respond(send)

        client = AsgiClient(TraceMiddleware(application))
        rules_file = blocking_rule(body_size("greater_than", 30))
        with configure(_asm_static_rule_file=rules_file, _body_parsing_size_limit=30):
            self.update_tracer(interface)
            assert client.post("/", [chunk(b"x" * 40, True), chunk(b"x" * 40)]).status_code == 200

    def test_byte_length_rule_uses_the_known_length(self, interface, blocking_rule):
        steps = [chunk(b"x" * 20, True) for _ in range(4)] + [chunk(b"x" * 20)]
        received = []

        async def application(scope, receive, send):
            while not received or received[-1]["more_body"]:
                received.append(await receive())
            await respond(send)

        client = AsgiClient(TraceMiddleware(application))
        rules_file = blocking_rule(body_size("greater_than", 99))
        with configure(_asm_static_rule_file=rules_file, _body_parsing_size_limit=30):
            self.update_tracer(interface)
            response = client.post("/", [STALL, *steps], headers=[(b"content-length", b"100")])
            assert response.status_code == 403
            assert received == steps[:1]

    @pytest.mark.parametrize("service", ["parent", "mounted"])
    @pytest.mark.parametrize(
        ("address", "value"),
        [
            ("server.request.path_params", "attackparam"),
            ("server.request.cookies", "attackcookie"),
            ("server.request.uri.raw", "/sub/items"),
        ],
        ids=["path_params", "cookies", "uri"],
    )
    def test_late_body_is_analyzed_with_the_request_of_a_mounted_application(
        self, interface, blocking_rule, address, value, service
    ):
        received = []

        async def endpoint(request):
            received.append(await request.body())
            return PlainTextResponse("ok")

        rules_file = blocking_rule(phrase("server.request.body", ATTACK), phrase(address, value))
        with (
            configure(_asm_static_rule_file=rules_file),
            override_config("fastapi", {"service": "parent"}),
            override_config("starlette", {"service": service}),
        ):
            self.update_tracer(interface)
            application = FastAPI()
            application.mount("/sub", Starlette(routes=[Route("/items/{item}", endpoint, methods=["POST"])]))
            steps = [chunk(JSON_ATTACK[:20], True), STALL, chunk(JSON_ATTACK[20:])]
            response = AsgiClient(application).post(
                "/sub/items/attackparam", steps, headers=[(b"cookie", b"name=attackcookie")]
            )
            assert response.status_code == 403
            assert received == []

    @pytest.mark.parametrize("service", ["parent", "mounted"])
    def test_late_body_blocks_the_streaming_response_of_a_mounted_application(self, interface, service):
        async def endpoint(request):
            async def content():
                yield b"content"

            return StreamingResponse(content())

        with (
            configure(),
            override_config("fastapi", {"service": "parent"}),
            override_config("starlette", {"service": service}),
        ):
            self.update_tracer(interface)
            application = FastAPI()
            application.mount("/sub", Starlette(routes=[Route("/items", endpoint, methods=["POST"])]))
            steps = [chunk(JSON_ATTACK[:20], True), STALL, chunk(JSON_ATTACK[20:])]
            assert AsgiClient(application).post("/sub/items", steps).status_code == 403

    @pytest.mark.parametrize("service", ["parent", "mounted"])
    def test_late_body_is_analyzed_while_a_middleware_holds_back_the_response_of_a_mounted_application(
        self, interface, entry_span, get_entry_span_tag, service
    ):
        received = []

        mounted = body_reader(received, responds_first=True)
        with (
            configure(),
            override_config("fastapi", {"service": "parent"}),
            override_config("starlette", {"service": service}),
        ):
            self.update_tracer(interface)
            application = FastAPI()
            application.add_middleware(GZipMiddleware)
            application.mount("/sub", TraceMiddleware(mounted, integration_config=config.starlette))
            steps = [chunk(JSON_ATTACK[:20], True), STALL, chunk(JSON_ATTACK[20:])]
            response = AsgiClient(application).post("/sub/items", steps, headers=[(b"accept-encoding", b"gzip")])
            self.assert_blocked(response, entry_span, get_entry_span_tag, BODY_RULE)
            assert received == steps[:1]

    @pytest.mark.parametrize("service", ["outer", "inner"])
    @pytest.mark.parametrize("outer", ["fastapi", "asgi"])
    @pytest.mark.parametrize(
        "inner",
        [
            "direct",
            "mounted",
            pytest.param(
                "task_group",
                marks=pytest.mark.skipif(sys.version_info < (3, 11), reason="TaskGroup requires Python 3.11+"),
            ),
        ],
    )
    @pytest.mark.parametrize("responds_first", [False, True], ids=["responds_after", "responds_first"])
    def test_late_body_streamed_to_another_application_is_analyzed_with_its_request(
        self, interface, entry_span, get_entry_span_tag, blocking_rule, responds_first, inner, outer, service
    ):
        reader = body_reader([], responds_first)

        async def reader_in_task_group(scope, receive, send):
            async with asyncio.TaskGroup() as task_group:
                task_group.create_task(reader(scope, receive, send))

        inner_application = TraceMiddleware(
            reader_in_task_group if inner == "task_group" else reader, integration_config=config.starlette
        )
        if inner == "mounted":
            inner_application = Starlette(routes=[Mount("/", inner_application)])

        async def endpoint(request):
            transport = httpx.ASGITransport(app=inner_application)
            async with httpx.AsyncClient(transport=transport, base_url="http://inner") as client:
                response = await client.post("/inner", content=request.stream())
            return PlainTextResponse(f"inner status: {response.status_code}")

        async def plain_application(scope, receive, send):
            response = await endpoint(Request(scope, receive))
            await response(scope, receive, send)

        rules_file = blocking_rule(phrase("server.request.body", ATTACK), phrase("server.request.uri.raw", "/target"))
        with (
            configure(_asm_static_rule_file=rules_file),
            override_config("fastapi", {"service": "outer"}),
            override_config("starlette", {"service": service}),
        ):
            self.update_tracer(interface)
            if outer == "fastapi":
                application = FastAPI(routes=[Route("/target", endpoint, methods=["POST"])])
            else:
                application = TraceMiddleware(plain_application, integration_config=config.fastapi)
            steps = [chunk(JSON_ATTACK[:20], True), STALL, chunk(JSON_ATTACK[20:])]
            response = AsgiClient(application).post("/target", steps)
            self.assert_blocked(response, entry_span, get_entry_span_tag, "tst-custom")
            assert entry_span().error == 0

    @pytest.mark.parametrize("service", ["outer", "inner"])
    @pytest.mark.parametrize("responds_first", [False, True], ids=["responds_after", "responds_first"])
    def test_late_body_with_another_application_that_sends_the_response(
        self, interface, entry_span, get_entry_span_tag, responds_first, service
    ):
        received = []
        inner_application = TraceMiddleware(body_reader(received, responds_first), integration_config=config.starlette)

        async def application(scope, receive, send):
            inner_scope = {key: value for key, value in scope.items() if key != "datadog"}
            await inner_application({**inner_scope, "headers": []}, receive, send)

        with (
            configure(),
            override_config("fastapi", {"service": "outer"}),
            override_config("starlette", {"service": service}),
        ):
            self.update_tracer(interface)
            client = AsgiClient(TraceMiddleware(application, integration_config=config.fastapi))
            messages = [chunk(JSON_ATTACK[:20], True), chunk(JSON_ATTACK[20:])]
            response = client.post("/", [messages[0], STALL, messages[1]])
            if responds_first:
                assert response.status_code == 200
                assert response.completed
                assert received == messages
                assert utils.get_triggers(entry_span()) is None
            else:
                self.assert_blocked(response, entry_span, get_entry_span_tag, BODY_RULE)
                assert received == messages[:1]
            assert entry_span().error == 0

    @pytest.mark.parametrize("service", ["outer", "inner"])
    def test_late_body_is_analyzed_after_another_application_received_its_own(
        self, interface, entry_span, get_entry_span_tag, service
    ):
        inner_application = TraceMiddleware(body_reader([], False), integration_config=config.starlette)

        async def endpoint(request):
            transport = httpx.ASGITransport(app=inner_application)
            async with httpx.AsyncClient(transport=transport, base_url="http://inner") as client:
                response = await client.post("/", json={"key": "value"})
            assert response.status_code == 200
            await request.body()
            return PlainTextResponse("ok")

        with (
            configure(),
            override_config("fastapi", {"service": "outer"}),
            override_config("starlette", {"service": service}),
        ):
            self.update_tracer(interface)
            application = FastAPI(routes=[Route("/", endpoint, methods=["POST"])])
            response = AsgiClient(application).post("/", [STALL, chunk(JSON_ATTACK)])
            self.assert_blocked(response, entry_span, get_entry_span_tag, BODY_RULE)

    @pytest.mark.parametrize("service", ["outer", "inner"])
    @pytest.mark.parametrize("stall", [False, True])
    def test_body_is_not_analyzed_with_the_response_of_another_application(
        self, interface, entry_span, blocking_rule, stall, service
    ):
        async def inner_endpoint(request):
            return PlainTextResponse("ok", status_code=202)

        async def endpoint(request):
            transport = httpx.ASGITransport(app=Starlette(routes=[Route("/", inner_endpoint)]))
            async with httpx.AsyncClient(transport=transport, base_url="http://inner") as client:
                assert (await client.get("/")).status_code == 202
            await request.body()
            return PlainTextResponse("ok")

        rules_file = blocking_rule(phrase("server.request.body", ATTACK), phrase("server.response.status", "202"))
        with (
            configure(_asm_static_rule_file=rules_file),
            override_config("fastapi", {"service": "outer"}),
            override_config("starlette", {"service": service}),
        ):
            self.update_tracer(interface)
            application = FastAPI(routes=[Route("/", endpoint, methods=["POST"])])
            response = AsgiClient(application).post("/", [*([STALL] if stall else []), chunk(JSON_ATTACK)])
            assert response.status_code == 200
            assert utils.get_triggers(entry_span()) is None

    def test_late_body_does_not_interrupt_started_response(self, interface, entry_span):
        async def application(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"first ", "more_body": True})
            assert await receive() == chunk(JSON_ATTACK)
            await send({"type": "http.response.body", "body": b"last"})

        client = AsgiClient(TraceMiddleware(application))
        with configure():
            self.update_tracer(interface)
            response = client.post("/", [STALL, chunk(JSON_ATTACK)])
            assert response.status_code == 200
            assert response.completed
            assert response.text == "first last"
            assert utils.get_triggers(entry_span()) is None
