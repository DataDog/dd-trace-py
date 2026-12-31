import json

import fastapi
import httpx
import pytest
import starlette

from tests.appsec.contrib_appsec import utils
from tests.appsec.contrib_appsec.fastapi_app.app import get_app
from tests.appsec.contrib_appsec.fastapi_app.app_subapps import get_app_with_subapps
from tests.utils import scoped_tracer


FASTAPI_VERSION = tuple(int(v) for v in fastapi.__version__.split("."))
STARLETTE_VERSION = tuple(int(v) for v in starlette.__version__.split("."))
redirect_key = "allow_redirects" if STARLETTE_VERSION < (0, 21, 0) else "follow_redirects"
HTTPX_VERSION = tuple(int(v) for v in httpx.__version__.split("."))


def write_rules(directory, rules, blocking=()):
    """Write a rule file, from the (address, phrase) conditions of each rule id and the ids of the blocking rules."""
    path = directory / "rules.json"
    content = {
        "version": "2.2",
        "metadata": {"rules_version": "1.0.0"},
        "rules": [
            {
                "id": rule_id,
                "name": rule_id,
                "tags": {"type": rule_id, "category": "attack_attempt"},
                "conditions": [
                    {"operator": "phrase_match", "parameters": {"inputs": [{"address": address}], "list": [phrase]}}
                    for address, phrase in conditions
                ],
                "on_match": ["block"] if rule_id in blocking else [],
            }
            for rule_id, conditions in rules.items()
        ],
    }
    path.write_text(json.dumps(content))
    return path


class _Test_FastAPI_Base:
    """FastAPI-specific interface, response accessors, and argument parsing."""

    @pytest.fixture(params=[get_app, get_app_with_subapps], ids=["flat", "subapp"])
    def interface(self, printer, request):
        from fastapi.testclient import TestClient

        from ddtrace.internal.endpoints import endpoint_collection

        # Reset the singleton endpoint collection so each app variant starts clean
        endpoint_collection.reset()

        # for fastapi, test tracer needs to be set before the app is created
        # contrary to other frameworks
        with scoped_tracer() as tracer:
            application = request.param()

            client = TestClient(application, base_url="http://localhost:%d" % self.SERVER_PORT)

            # Patch the test client transport to preserve the original URL path
            # as raw_path in the ASGI scope. httpx resolves path traversal sequences
            # (e.g. /waf/../ -> /) before creating the Request object, so both
            # scope["path"] and scope["raw_path"] lose the original URI.
            # This stores the original path on the client and injects it into the
            # ASGI scope, matching what real ASGI servers (uvicorn) do.
            # Only available on newer Starlette/httpx versions that expose _transport.
            client._raw_path = None
            transport = getattr(client, "_transport", None)
            if transport is not None:
                original_handle = transport.handle_request

                def _handle_with_raw_path(request):
                    original_app = transport.app

                    async def app_with_raw_path(scope, receive, send):
                        if client._raw_path is not None and scope["type"] == "http":
                            scope["raw_path"] = client._raw_path.encode()
                        return await original_app(scope, receive, send)

                    transport.app = app_with_raw_path
                    try:
                        return original_handle(request)
                    finally:
                        transport.app = original_app

                transport.handle_request = _handle_with_raw_path

            def parse_arguments(*args, **kwargs):
                # Store the original URL path for raw_path injection
                if args:
                    client._raw_path = args[0] if isinstance(args[0], str) else None
                else:
                    client._raw_path = kwargs.get("url")
                if "content_type" in kwargs:
                    headers = kwargs.get("headers", {})
                    headers["Content-Type"] = kwargs["content_type"]
                    kwargs["headers"] = headers
                    del kwargs["content_type"]
                # httpx does not accept unicode headers and is now used in the TestClient
                if "headers" in kwargs and FASTAPI_VERSION >= (0, 87, 0):
                    kwargs["headers"] = {k.encode(): v.encode() for k, v in kwargs["headers"].items()}
                if HTTPX_VERSION >= (0, 18, 0) and STARLETTE_VERSION >= (0, 21, 0):
                    if "cookies" in kwargs:
                        client.cookies = kwargs["cookies"]
                        del kwargs["cookies"]
                    else:
                        client.cookies = {}
                    if "data" in kwargs and not isinstance(kwargs["data"], dict):
                        kwargs["content"] = kwargs["data"]
                        del kwargs["data"]
                if redirect_key not in kwargs:
                    kwargs[redirect_key] = False
                return args, kwargs

            initial_post = client.post

            def patch_post(*args, **kwargs):
                args, kwargs = parse_arguments(*args, **kwargs)
                return initial_post(*args, **kwargs)

            client.post = patch_post

            initial_get = client.get

            def patch_get(*args, **kwargs):
                args, kwargs = parse_arguments(*args, **kwargs)
                return initial_get(*args, **kwargs)

            client.get = patch_get

            interface = utils.Interface("fastapi", fastapi, client)
            interface.version = FASTAPI_VERSION
            interface.tracer = tracer
            interface.printer = printer
            interface.SERVER_PORT = self.SERVER_PORT
            yield interface

    def status(self, response):
        return response.status_code

    def headers(self, response):
        return response.headers

    def body(self, response):
        return response.text

    def location(self, response):
        return response.headers.get("location", "")


class Test_FastAPI(_Test_FastAPI_Base, utils.Contrib_TestClass_For_Threats):
    ENDPOINT_DISCOVERY_EXPECTED_PATHS = {
        "/",
        "/asm/{param_int:int}/{param_str:str}",
        "/asm/",
        "/files/{file_path:path}",
        "/multi-param/{first}.{last}/",
        "/new_service/{service_name:str}",
        "/login/",
        "/login_sdk/",
        "/rasp/{endpoint:str}/",
    }

    @staticmethod
    def endpoint_path_to_uri(path: str) -> str:
        import re

        path = re.sub(r"\{[a-z_]+:int\}", "123", path)
        path = re.sub(r"\{[a-z_]+:str\}", "abczx", path)
        return path

    @pytest.mark.parametrize("interface", [get_app], indirect=True, ids=["flat"])
    @pytest.mark.parametrize("action", ["block", "monitor"])
    @pytest.mark.parametrize("service", ["parent", "mounted"])
    @pytest.mark.parametrize(
        ("address", "value"),
        [
            ("server.request.path_params", "attackparam"),
            ("server.request.cookies", "attackcookie"),
            ("server.request.query", "attackquery"),
        ],
        ids=["path_params", "cookies", "query"],
    )
    def test_mounted_application_request_is_analyzed_as_a_whole(
        self, interface, test_spans, tmp_path, address, value, service, action
    ):
        """The rule needs the body, received by the parent application, and another part of the request."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from starlette.applications import Starlette
        from starlette.responses import PlainTextResponse
        from starlette.routing import Route

        from tests.utils import override_config
        from tests.utils import override_global_config

        async def endpoint(request):
            return PlainTextResponse("ok")

        rules_file = write_rules(
            tmp_path,
            {"tst-mounted": [("server.request.body", "attackbody"), (address, value)]},
            blocking=["tst-mounted"] if action == "block" else [],
        )
        with (
            override_global_config(dict(_asm_enabled=True, _asm_static_rule_file=str(rules_file))),
            override_config("fastapi", {"service": "parent"}),
            override_config("starlette", {"service": service}),
        ):
            self.update_tracer(interface)
            application = FastAPI()
            application.mount("/sub", Starlette(routes=[Route("/items/{item}", endpoint, methods=["POST"])]))
            response = TestClient(application).post(
                "/sub/items/attackparam?q=attackquery",
                json={"key": "attackbody"},
                headers={"Cookie": "name=attackcookie"},
            )
            assert response.status_code == (403 if action == "block" else 200)
            matches = [(span, triggers) for span in test_spans.spans if (triggers := utils.get_triggers(span))]
            assert [(span.service, span.name) for span, _ in matches] == [("parent", "fastapi.request")]
            assert [trigger["rule"]["id"] for trigger in matches[0][1]] == ["tst-mounted"]

    @pytest.mark.parametrize("interface", [get_app], indirect=True, ids=["flat"])
    @pytest.mark.parametrize("action", ["block", "monitor"])
    @pytest.mark.parametrize("service", ["parent", "mounted"])
    def test_mounted_application_changed_request_is_analyzed(self, interface, test_spans, tmp_path, service, action):
        """A middleware of the parent application changes a header before the mounted application receives it."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from starlette.applications import Starlette
        from starlette.responses import PlainTextResponse
        from starlette.routing import Route

        from tests.utils import override_config
        from tests.utils import override_global_config

        async def endpoint(request):
            return PlainTextResponse("ok")

        class ChangeRequestMiddleware:
            def __init__(self, app):
                self.app = app

            async def __call__(self, scope, receive, send):
                if scope["type"] == "http":
                    headers = [(name, value) for name, value in scope["headers"] if name != b"x-test"]
                    scope = {**scope, "headers": [*headers, (b"x-test", b"changedheader")]}
                await self.app(scope, receive, send)

        address = "server.request.headers.no_cookies"
        rules_file = write_rules(
            tmp_path,
            {"tst-original": [(address, "originalheader")], "tst-changed": [(address, "changedheader")]},
            blocking=["tst-changed"] if action == "block" else [],
        )
        with (
            override_global_config(dict(_asm_enabled=True, _asm_static_rule_file=str(rules_file))),
            override_config("fastapi", {"service": "parent"}),
            override_config("starlette", {"service": service}),
        ):
            self.update_tracer(interface)
            application = FastAPI()
            application.mount("/sub", Starlette(routes=[Route("/", endpoint)]))
            application.add_middleware(ChangeRequestMiddleware)
            response = TestClient(application).get("/sub/", headers={"X-Test": "originalheader"})
            assert response.status_code == (403 if action == "block" else 200)
            matches = [(span, triggers) for span in test_spans.spans if (triggers := utils.get_triggers(span))]
            assert [(span.service, span.name) for span, _ in matches] == [("parent", "fastapi.request")]
            assert [trigger["rule"]["id"] for trigger in matches[0][1]] == ["tst-original", "tst-changed"]

    @pytest.mark.parametrize("interface", [get_app], indirect=True, ids=["flat"])
    @pytest.mark.parametrize("action", ["block", "monitor"])
    @pytest.mark.parametrize("service", ["parent", "mounted"])
    @pytest.mark.parametrize("middleware", ["asgi", "task_group", "base_http"])
    @pytest.mark.parametrize("use_gzip", [False, True], ids=["identity", "gzip"])
    def test_mounted_application_final_response_is_analyzed(
        self, interface, test_spans, tmp_path, use_gzip, middleware, service, action
    ):
        """A middleware of the parent application changes the response of the mounted application."""
        import anyio
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from starlette.applications import Starlette
        from starlette.middleware.base import BaseHTTPMiddleware
        from starlette.middleware.gzip import GZipMiddleware
        from starlette.responses import PlainTextResponse
        from starlette.routing import Route

        from tests.utils import override_config
        from tests.utils import override_global_config

        async def endpoint(request):
            return PlainTextResponse("ok", status_code=202)

        async def change_response(request, call_next):
            response = await call_next(request)
            response.status_code = 418
            response.headers["x-test"] = "changedheader"
            return response

        class ChangeResponseMiddleware:
            def __init__(self, app):
                self.app = app

            async def __call__(self, scope, receive, send):
                async def changed_send(message):
                    if message["type"] == "http.response.start":
                        headers = [*message["headers"], (b"x-test", b"changedheader")]
                        message = {**message, "status": 418, "headers": headers}
                    if middleware == "asgi":
                        await send(message)
                        return
                    async with anyio.create_task_group() as task_group:
                        task_group.start_soon(send, message)

                await self.app(scope, receive, changed_send)

        rules_file = write_rules(
            tmp_path,
            {
                "tst-mounted": [("server.response.status", "202")],
                "tst-final": [
                    ("server.response.status", "418"),
                    ("server.response.headers.no_cookies", "changedheader"),
                ],
            },
            blocking=["tst-final"] if action == "block" else [],
        )
        with (
            override_global_config(dict(_asm_enabled=True, _asm_static_rule_file=str(rules_file))),
            override_config("fastapi", {"service": "parent"}),
            override_config("starlette", {"service": service}),
        ):
            self.update_tracer(interface)
            application = FastAPI()
            application.mount("/sub", Starlette(routes=[Route("/", endpoint)]))
            if middleware == "base_http":
                application.add_middleware(BaseHTTPMiddleware, dispatch=change_response)
            else:
                application.add_middleware(ChangeResponseMiddleware)
            if use_gzip:
                application.add_middleware(GZipMiddleware, minimum_size=1)
            response = TestClient(application).get("/sub/", headers={"Accept-Encoding": "gzip"})
            assert response.status_code == (403 if action == "block" else 418)
            matches = [(span, triggers) for span in test_spans.spans if (triggers := utils.get_triggers(span))]
            assert [(span.service, span.name) for span, _ in matches] == [("parent", "fastapi.request")]
            assert [trigger["rule"]["id"] for trigger in matches[0][1]] == ["tst-mounted", "tst-final"]

    @pytest.mark.parametrize("interface", [get_app], indirect=True, ids=["flat"])
    @pytest.mark.parametrize("service", ["parent", "mounted"])
    @pytest.mark.parametrize("middleware", ["gzip", "fallback"])
    def test_mounted_application_response_is_blocked(self, interface, test_spans, tmp_path, middleware, service):
        """A middleware between the applications delays the response, or runs a second application on the same scope."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from starlette.applications import Starlette
        from starlette.middleware.gzip import GZipMiddleware
        from starlette.responses import PlainTextResponse
        from starlette.routing import Route

        from tests.utils import override_config
        from tests.utils import override_global_config

        async def endpoint(request):
            return PlainTextResponse("ok" * 500, status_code=202)

        class FallbackMiddleware:
            def __init__(self, app):
                self.app = app

            async def __call__(self, scope, receive, send):
                async def ignore(message):
                    pass

                await Starlette()(scope, receive, ignore)
                await self.app(scope, receive, send)

        rules_file = write_rules(
            tmp_path, {"tst-mounted": [("server.response.status", "202")]}, blocking=["tst-mounted"]
        )
        with (
            override_global_config(dict(_asm_enabled=True, _asm_static_rule_file=str(rules_file))),
            override_config("fastapi", {"service": "parent"}),
            override_config("starlette", {"service": service}),
        ):
            self.update_tracer(interface)
            mounted = Starlette(routes=[Route("/", endpoint)])
            application = FastAPI()
            application.mount(
                "/sub",
                FallbackMiddleware(mounted) if middleware == "fallback" else GZipMiddleware(mounted, minimum_size=500),
            )
            response = TestClient(application).get("/sub/", headers={"Accept-Encoding": "gzip"})
            assert response.status_code == 403
            assert "okok" not in response.text
            matches = [(span, triggers) for span in test_spans.spans if (triggers := utils.get_triggers(span))]
            assert [(span.service, span.name) for span, _ in matches] == [("parent", "fastapi.request")]
            assert [trigger["rule"]["id"] for trigger in matches[0][1]] == ["tst-mounted"]

    @pytest.mark.parametrize("interface", [get_app], indirect=True, ids=["flat"])
    @pytest.mark.parametrize("action", ["block", "monitor"])
    @pytest.mark.parametrize("service", ["outer", "inner"])
    @pytest.mark.parametrize(
        ("address", "attack"),
        [
            ("server.request.uri.raw", {"path": "innerattack"}),
            ("server.request.query", {"query": "innerattack"}),
            ("server.request.body", {"body": "innerattack"}),
        ],
        ids=["uri", "query", "body"],
    )
    def test_in_process_request_is_analyzed(self, interface, test_spans, tmp_path, address, attack, service, action):
        """An endpoint sends a request to another application without using the network."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route

        from tests.utils import override_config
        from tests.utils import override_global_config

        async def inner_endpoint(request):
            return JSONResponse(await request.json())

        async def endpoint(request):
            await request.body()
            url = f"http://inner/items/{attack.get('path', 'x')}?q={attack.get('query', 'x')}"
            application = Starlette(routes=[Route("/items/{item}", inner_endpoint, methods=["POST"])])
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application)) as client:
                response = await client.post(url, json={"key": attack.get("body", "x")})
            return JSONResponse({"inner_status": response.status_code})

        rules_file = write_rules(
            tmp_path,
            {"tst-outer": [("server.request.body", "outerattack")], "tst-inner": [(address, "innerattack")]},
            blocking=["tst-inner"] if action == "block" else [],
        )
        with (
            override_global_config(dict(_asm_enabled=True, _asm_static_rule_file=str(rules_file))),
            override_config("fastapi", {"service": "outer"}),
            override_config("starlette", {"service": service}),
        ):
            self.update_tracer(interface)
            application = FastAPI(routes=[Route("/", endpoint, methods=["POST"])])
            response = TestClient(application).post("/", json={"key": "outerattack"})
            assert response.status_code == 200
            assert response.json() == {"inner_status": 403 if action == "block" else 200}
            matches = sorted(
                (span.name, span.service, sorted(trigger["rule"]["id"] for trigger in triggers))
                for span in test_spans.spans
                if (triggers := utils.get_triggers(span))
            )
            if service == "outer":
                assert matches == [("fastapi.request", "outer", ["tst-inner", "tst-outer"])]
            else:
                assert matches == [
                    ("fastapi.request", "outer", ["tst-outer"]),
                    ("starlette.request", "inner", ["tst-inner"]),
                ]

    @pytest.mark.parametrize("interface", [get_app], indirect=True, ids=["flat"])
    def test_in_process_request_does_not_change_the_tags_of_the_outer_request(self, interface, test_spans):
        import base64
        import gzip

        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route

        from tests.utils import override_config
        from tests.utils import override_global_config

        async def inner_endpoint(request):
            return JSONResponse({"inner": 1}, headers={"content-language": "fr"})

        async def endpoint(request):
            if call_inner:
                application = Starlette(routes=[Route("/", inner_endpoint, methods=["POST"])])
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application)) as client:
                    headers = {"accept": "text/inner", "authorization": f"Bearer {unsigned_token}"}
                    await client.post("http://inner/", json={"inner": 1}, headers=headers)
            return JSONResponse({"outer": await request.json()}, headers={"content-language": "en"})

        unsigned_token = "eyJhbGciOiJub25lIn0.eyJzdWIiOiIxIn0."
        prefixes = (
            "http.request.headers.",
            "http.response.headers.",
            "_dd.appsec.fp.",
            "_dd.appsec.s.",
            "_dd.appsec.api.jwt.",
            "api.security.jwt.",
        )
        tags = []
        with (
            override_global_config(
                dict(
                    _asm_enabled=True,
                    _api_security_enabled=True,
                    _api_security_sample_delay=0.0,
                    _api_security_parse_response_body=True,
                )
            ),
            override_config("fastapi", {"service": "outer"}),
            override_config("starlette", {"service": "outer"}),
        ):
            self.update_tracer(interface)
            application = FastAPI(routes=[Route("/", endpoint, methods=["POST"])])
            for call_inner in (False, True):
                test_spans.reset()
                TestClient(application).post("/", json={"key": "value"}, headers={"accept": "text/outer"})
                outer_span = next(span for span in test_spans.spans if span.name == "fastapi.request")
                span_tags = {**outer_span.get_tags(), **outer_span.get_metrics()}
                tags.append(
                    {
                        key: gzip.decompress(base64.b64decode(value)) if key.startswith("_dd.appsec.s.") else value
                        for key, value in span_tags.items()
                        if key.startswith(prefixes)
                    }
                )
        assert tags[1] == tags[0]
        assert {"http.request.headers.accept", "_dd.appsec.s.req.body", "_dd.appsec.s.res.body"} <= set(tags[0])

    @pytest.mark.parametrize("interface", [get_app], indirect=True, ids=["flat"])
    @pytest.mark.parametrize("mounted_in", ["fastapi", "starlette"])
    @pytest.mark.parametrize("host_header", [b"host", b"Host"])
    def test_mounted_wsgi_application_request_is_reported_once(
        self, interface, test_spans, tmp_path, mounted_in, host_header
    ):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from starlette.applications import Starlette
        from starlette.middleware.wsgi import WSGIMiddleware

        from ddtrace.contrib.wsgi import DDWSGIMiddleware
        from tests.utils import override_config
        from tests.utils import override_global_config

        def wsgi_application(environ, start_response):
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"ok"]

        rules_file = write_rules(tmp_path, {"tst-header": [("server.request.headers.no_cookies", "attack")]})
        with (
            override_global_config(dict(_asm_enabled=True, _asm_static_rule_file=str(rules_file))),
            override_config("fastapi", {"service": "parent"}),
            override_config("starlette", {"service": "mounted"}),
            override_config("wsgi", {"service": "parent" if mounted_in == "fastapi" else "mounted"}),
        ):
            self.update_tracer(interface)
            wsgi = WSGIMiddleware(DDWSGIMiddleware(wsgi_application))
            application = FastAPI()
            if mounted_in == "starlette":
                mounted = Starlette()
                mounted.mount("/wsgi", wsgi)
                application.mount("/sub", mounted)
            else:
                application.mount("/sub/wsgi", wsgi)

            async def server(scope, receive, send):
                headers = [(host_header if name == b"host" else name, value) for name, value in scope["headers"]]
                await application({**scope, "headers": headers}, receive, send)

            response = TestClient(server).get("/sub/wsgi/%C3%A9t%C3%A9?q=1", headers={"x-test": "attack"})
            assert response.status_code == 200
            assert response.text == "ok"
            assert "wsgi.request" in [span.name for span in test_spans.spans]
            matches = [(span, triggers) for span in test_spans.spans if (triggers := utils.get_triggers(span))]
            assert [(span.service, span.name) for span, _ in matches] == [("parent", "fastapi.request")]
            assert [trigger["rule"]["id"] for trigger in matches[0][1]] == ["tst-header"]

    @pytest.mark.parametrize("use_gzip", [False, True], ids=["identity", "gzip"])
    @pytest.mark.parametrize("path", ["/asm/?priority=keep", "/stream_json/?priority=keep"], ids=["json", "stream"])
    def test_api_security_response_body_multipart(self, interface, request, get_entry_span_tag, path, use_gzip):
        """The response body schema is collected from bodies sent in several ASGI messages."""
        import base64
        import gzip

        from fastapi.responses import StreamingResponse
        from fastapi.testclient import TestClient
        from starlette.middleware.gzip import GZipMiddleware

        from ddtrace.appsec._api_security.api_manager import APIManager
        import ddtrace.constants
        from tests.utils import override_global_config

        with override_global_config(
            dict(_asm_enabled=True, _api_security_enabled=True, _api_security_sample_delay=0.0)
        ):
            assert APIManager._instance, "APIManager instance should be initialized"
            APIManager._instance._hashtable.clear()
            self.update_tracer(interface)
            application = request.node.callspec.params["interface"]()

            @application.get("/stream_json/")
            async def stream_json():
                interface.tracer.current_span().set_tag(ddtrace.constants.MANUAL_KEEP_KEY)

                async def chunks():
                    yield b'{"method": "GET", '
                    yield b'"email": "john@example.com"}'

                return StreamingResponse(chunks(), media_type="application/json")

            if use_gzip:
                application.add_middleware(GZipMiddleware, minimum_size=1)
            response = TestClient(application, base_url="http://localhost:%d" % self.SERVER_PORT).get(
                path, headers={"Accept-Encoding": "gzip" if use_gzip else "identity"}
            )
            assert response.status_code == 200
            assert response.headers.get("content-encoding") == ("gzip" if use_gzip else None)
            value = get_entry_span_tag("_dd.appsec.s.res.body")
            assert value, "response body schema missing"
            schema = json.loads(gzip.decompress(base64.b64decode(value)).decode())
            assert "method" in schema[0], f"unexpected response body schema {schema}"


class Test_FastAPI_RC(_Test_FastAPI_Base, utils.Contrib_TestClass_For_Threats_RC):
    pass
