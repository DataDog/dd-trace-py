import asyncio
import importlib
import json
import threading

from flask.testing import FlaskClient
import httpx
import pytest
from werkzeug.test import EnvironBuilder

from ddtrace.ext import http
from ddtrace.internal import core
from ddtrace.internal.endpoints import endpoint_collection
from ddtrace.internal.packages import get_version_for_package
from tests.appsec import rules
from tests.appsec.contrib_appsec import utils
from tests.utils import TracerTestCase
from tests.utils import override_global_config
from tests.utils import scoped_tracer


FLASK_VERSION = tuple(int(v) for v in get_version_for_package("flask").split("."))

_FLAT_APP = "tests.appsec.contrib_appsec.flask_app.app"
_SUBAPP_APP = "tests.appsec.contrib_appsec.flask_app.app_subapps"


class DDFlaskTestClient(FlaskClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

    def open(self, *args, **kwargs):
        # From pep-333: If an iterable returned by the application has a close() method,
        # the server or gateway must call that method upon completion of the current request.
        # FlaskClient does not align with this specification so we must do this manually.
        # Closing the application iterable will finish the flask.request and flask.response
        # spans.
        res = super().open(*args, **kwargs)
        res.make_sequence()
        if hasattr(res, "close"):
            # Note - werkzeug>=2.0 (used in flask>=2.0) calls response.close() for non streamed responses:
            # https://github.com/pallets/werkzeug/blame/b1911cd0a054f92fa83302cdb520d19449c0b87b/src/werkzeug/test.py#L1114
            res.close()
        return res


class BaseFlaskTestCase(TracerTestCase):
    app_module = _FLAT_APP

    def setUp(self):
        super().setUp()
        # Reload so DM.__init__ re-fires under the currently-patched werkzeug.
        endpoint_collection.reset()
        module = importlib.reload(importlib.import_module(self.app_module))

        self.app = module.app
        self.app.test_client_class = DDFlaskTestClient
        self.client = self.app.test_client()

    def tearDown(self):
        super().tearDown()


class _Test_Flask_Base:
    """Flask-specific interface, response accessors, and argument parsing."""

    @pytest.fixture(params=[_FLAT_APP, _SUBAPP_APP], ids=["flat", "subapp"])
    def interface(self, printer, request):
        bftc = BaseFlaskTestCase()
        bftc.app_module = request.param

        bftc.setUp()
        bftc.app.config["SERVER_NAME"] = f"localhost:{self.SERVER_PORT}"
        interface = utils.Interface("flask", bftc.app, bftc.client)
        interface.version = FLASK_VERSION

        initial_get = bftc.client.get

        def patch_get(*args, **kwargs):
            if "cookies" in kwargs:
                for k, v in kwargs["cookies"].items():
                    if FLASK_VERSION < (2, 3, 0):
                        bftc.client.set_cookie(bftc.app.config["SERVER_NAME"], k, v)
                    else:
                        bftc.client.set_cookie(k, v)
                kwargs.pop("cookies")
            return initial_get(*args, **kwargs)

        bftc.client.get = patch_get

        initial_post = bftc.client.post

        def patch_post(*args, **kwargs):
            if "cookies" in kwargs:
                for k, v in kwargs["cookies"].items():
                    if FLASK_VERSION < (2, 3, 0):
                        bftc.client.set_cookie(bftc.app.config["SERVER_NAME"], k, v)
                    else:
                        bftc.client.set_cookie(k, v)
                kwargs.pop("cookies")
            return initial_post(*args, **kwargs)

        bftc.client.post = patch_post

        with scoped_tracer() as tracer:
            interface.tracer = tracer
            interface.printer = printer
            interface.SERVER_PORT = self.SERVER_PORT
            yield interface

        bftc.tearDown()

    def status(self, response):
        return response.status_code

    def headers(self, response):
        return response.headers

    def body(self, response):
        return response.data.decode("utf-8")

    def location(self, response):
        return response.location


@pytest.fixture
def _isolated_endpoints():
    endpoint_collection.reset()
    yield
    endpoint_collection.reset()


class Test_Flask(_Test_Flask_Base, utils.Contrib_TestClass_For_Threats):
    # Subapp variant drops the bare /asm alias — DM mount only exposes /asm/ (sub-app's "/" rule).
    ENDPOINT_DISCOVERY_EXPECTED_PATHS = {
        "/",
        "/asm/",
        "/asm/<int:param_int>/<string:param_str>",
        "/new_service/<string:service_name>",
        "/login",
        "/login_sdk",
        "/rasp/<string:endpoint>/",
        "/multi-param/<first>.<last>/",
        "/files/<path:file_path>",
    }

    @staticmethod
    def endpoint_path_to_uri(path: str) -> str:
        import re

        path = re.sub(r"<int:[a-z_]+>", "123", path)
        path = re.sub(r"<(str|string):[a-z_]+>", "abczx", path)
        # Bare <name> (no converter) and <path:name> catch-all — substitute a safe test value.
        path = re.sub(r"<path:[a-z_]+>", "test/path", path)
        path = re.sub(r"<[a-z_]+>", "test", path)
        return path

    @pytest.mark.parametrize("interface", [_FLAT_APP], indirect=True, ids=["flat"])
    @pytest.mark.subprocess(
        env={
            "DD_APPSEC_ENABLED": "true",
            "DD_APPSEC_RULES": "tests/appsec/appsec/rules-rasp-blocking.json",
            "DD_REMOTE_CONFIGURATION_ENABLED": "false",
        },
        err=None,
        parametrize={"DD_APPSEC_RASP_ENABLED": ["true", "false"]},
    )
    def test_dbapi_exploit_prevention_listener(self):
        import os

        import ddtrace.auto  # noqa: F401
        from ddtrace.internal import core
        from ddtrace.internal.core.events.database import DbQueryEvent
        from tests.appsec.contrib_appsec.flask_app.app import app

        rasp_enabled = os.environ["DD_APPSEC_RASP_ENABLED"] == "true"
        assert core.has_listeners(DbQueryEvent.event_name) is rasp_enabled

        response = app.test_client().get("/rasp/sql_injection/?user_id_1=1%20OR%201%3D1")
        assert response.status_code == (403 if rasp_enabled else 200)

    def test_blocked_response_is_reported_on_its_own_request(self, interface, test_spans):
        responses = {}

        def send_other_request():
            client = interface.framework.test_client()
            responses["other"] = client.get("/asm/1/a", headers={"user-agent": "other"})

        @interface.framework.route("/overlapped")
        def overlapped():
            thread = threading.Thread(target=send_other_request, daemon=True)
            thread.start()
            thread.join(timeout=30)
            assert not thread.is_alive()
            return "", 404

        with override_global_config({"_asm_enabled": True, "_asm_static_rule_file": rules.RULES_SRB_RESPONSE}):
            self.update_tracer(interface)
            responses["blocked"] = interface.client.get("/overlapped", headers={"user-agent": "blocked"})

        assert {name: self.status(response) for name, response in responses.items()} == {"blocked": 403, "other": 200}
        lengths = {name: self.headers(response)["content-length"] for name, response in responses.items()}
        assert lengths["blocked"] != lengths["other"]
        reported = {
            span.get_tag(http.USER_AGENT): (
                span.get_tag(http.URL).rpartition(":8000")[2],
                span.get_tag(http.STATUS_CODE),
                span.get_tag("http.response.headers.content-length"),
            )
            for span in test_spans.spans
            if span.name == "flask.request"
        }
        assert reported == {
            "blocked": ("/overlapped", "403", lengths["blocked"]),
            "other": ("/asm/1/a", "200", lengths["other"]),
        }

    def test_blocked_request_is_reported_if_the_response_is_not_read(self, interface, test_spans):
        statuses = []
        environ = EnvironBuilder(path="/", headers={"X-Real-Ip": rules._IP.BLOCKED}).get_environ()
        with override_global_config({"_asm_enabled": True, "_asm_static_rule_file": rules.RULES_GOOD_PATH}):
            self.update_tracer(interface)
            response = interface.framework(environ, lambda status, headers, exc_info=None: statuses.append(status[:3]))
            reported = [
                (span.get_tag(http.STATUS_CODE), [trigger["rule"]["id"] for trigger in utils.get_triggers(span)])
                for span in test_spans.spans
                if span.name == "flask.request"
            ]
            assert response._on_complete is None
            body = b"".join(response)
            response.close()

        assert statuses == ["403"]
        assert reported == [("403", ["blk-001-001"])]
        assert b"blocked" in body
        assert len([span for span in test_spans.spans if span.name == "flask.request"]) == 1

    def test_request_does_not_register_a_listener(self, interface, monkeypatch):
        with override_global_config({"_asm_enabled": True}):
            self.update_tracer(interface)
            interface.client.get("/asm/1/a")
            registered = []
            monkeypatch.setattr(core, "on", lambda *args: registered.append(args))
            assert self.status(interface.client.get("/asm/1/a")) == 200
        assert registered == []

    # Helper unit tests live on Test_Flask so the suite's class selector picks them up.

    def test_collect_flask_routes_registers_every_method_served(self, _isolated_endpoints):
        """User methods plus Werkzeug-auto-HEAD and Flask-auto-OPTIONS are all part of the attack surface."""
        from flask import Flask

        from ddtrace.contrib.internal.flask.patch import _collect_flask_routes

        app = Flask("walk_test")

        @app.route("/users", methods=["GET", "POST"])
        def users():
            return "ok"

        @app.route("/items/<int:item_id>", methods=["GET"])
        def items(item_id):
            return "ok"

        _collect_flask_routes(app, "/api/v2")

        registered = {(ep.method, ep.path) for ep in endpoint_collection.endpoints}
        assert ("GET", "/api/v2/users") in registered
        assert ("POST", "/api/v2/users") in registered
        assert ("GET", "/api/v2/items/<int:item_id>") in registered
        assert ("HEAD", "/api/v2/users") in registered
        assert ("OPTIONS", "/api/v2/users") in registered
        assert ("HEAD", "/api/v2/items/<int:item_id>") in registered
        assert ("OPTIONS", "/api/v2/items/<int:item_id>") in registered

    def test_collect_flask_routes_normalizes_trailing_slash_in_script_name(self, _isolated_endpoints):
        from flask import Flask

        from ddtrace.contrib.internal.flask.patch import _collect_flask_routes

        app = Flask("trailing_slash_test")

        @app.route("/users", methods=["GET"])
        def users():
            return "ok"

        _collect_flask_routes(app, "/api/")

        registered = {(ep.method, ep.path) for ep in endpoint_collection.endpoints}
        assert ("GET", "/api/users") in registered
        assert ("GET", "/api//users") not in registered

    def test_collect_flask_routes_options_only_route(self, _isolated_endpoints):
        # Werkzeug only auto-adds HEAD when GET is present, so OPTIONS-only stays OPTIONS-only.
        from flask import Flask

        from ddtrace.contrib.internal.flask.patch import _collect_flask_routes

        app = Flask("options_only_test")

        @app.route("/options-only", methods=["OPTIONS"])
        def options_only():
            return "ok"

        _collect_flask_routes(app, "")

        registered = {(ep.method, ep.path) for ep in endpoint_collection.endpoints}
        assert ("OPTIONS", "/options-only") in registered
        assert ("GET", "/options-only") not in registered
        assert ("HEAD", "/options-only") not in registered

    @pytest.mark.skipif(FLASK_VERSION < (2, 0, 0), reason="Blueprint.register_blueprint added in Flask 2.0")
    def test_collect_flask_routes_registers_nested_blueprints(self, _isolated_endpoints):
        from flask import Blueprint
        from flask import Flask

        from ddtrace.contrib.internal.flask.patch import _collect_flask_routes

        app = Flask("nested_bp")
        parent = Blueprint("parent", __name__, url_prefix="/parent")
        child = Blueprint("child", __name__, url_prefix="/child")

        @child.route("/item/<int:item_id>", methods=["GET"])
        def item(item_id):
            return "ok"

        parent.register_blueprint(child)
        app.register_blueprint(parent)

        _collect_flask_routes(app, "")

        registered = {(ep.method, ep.path) for ep in endpoint_collection.endpoints}
        assert ("GET", "/parent/child/item/<int:item_id>") in registered

    def test_walk_wsgi_mounts_recurses_through_dispatcher_middleware(self, _isolated_endpoints):
        from flask import Flask
        from werkzeug.middleware.dispatcher import DispatcherMiddleware

        from ddtrace.contrib.internal.flask.patch import _walk_wsgi_mounts

        main = Flask("main")
        inner = Flask("inner")
        outer_sub = Flask("outer_sub")

        inner_dm = DispatcherMiddleware(inner, {"/nested": outer_sub})
        outer_dm = DispatcherMiddleware(main, {"/outer": inner_dm})

        found = {(app_.name, prefix) for app_, prefix in _walk_wsgi_mounts(outer_dm, "")}
        assert ("main", "") in found
        assert ("inner", "/outer") in found
        assert ("outer_sub", "/outer/nested") in found

    def test_late_add_url_rule_registers_under_known_script_names(self, _isolated_endpoints):
        # Factory pattern: DM built before sub-app routes exist; re-walk in patched_add_url_rule
        # is the only path that can register them without a future request.
        from flask import Flask
        from werkzeug.middleware.dispatcher import DispatcherMiddleware

        main = Flask("main_factory")

        @main.route("/")
        def index():
            return "ok"

        api = Flask("api_factory")
        DispatcherMiddleware(main, {"/api": api})

        @api.route("/late", methods=["GET"])
        def late():
            return "ok"

        registered = {(ep.method, ep.path) for ep in endpoint_collection.endpoints}
        assert ("GET", "/api/late") in registered

    def test_dispatcher_middleware_init_eagerly_registers_unused_subapps(self, _isolated_endpoints):
        from flask import Flask
        from werkzeug.middleware.dispatcher import DispatcherMiddleware

        main = Flask("main_eager")

        @main.route("/")
        def index():
            return "ok"

        api = Flask("api_eager")

        @api.route("/never-called", methods=["GET"])
        def never_called():
            return "ok"

        DispatcherMiddleware(main, {"/v3": api})

        registered = {(ep.method, ep.path) for ep in endpoint_collection.endpoints}
        assert ("GET", "/") in registered
        assert ("GET", "/v3/never-called") in registered

    @pytest.mark.parametrize(
        ("script_name", "expected_full"),
        [
            ("", None),
            ("/", None),
            ("/api", "GET /api/users"),
            ("/api/", "GET /api/users"),
        ],
        ids=["empty", "root", "mounted", "mounted-trailing-slash"],
    )
    def test_set_flask_request_tags_resource_contract(self, script_name, expected_full):
        # Inputs are raw WSGI SCRIPT_NAME values; we mirror Werkzeug's Request.script_root normalization
        # (rstrip "/") since the production code reads ``request.script_root`` directly.
        from unittest.mock import Mock

        from ddtrace import config
        from ddtrace._trace.trace_handlers import _set_flask_request_tags
        from ddtrace.internal.constants import FLASK_RESOURCE_FULL
        from ddtrace.internal.constants import FLASK_URL_RULE
        from ddtrace.trace import tracer

        request = Mock()
        request.method = "GET"
        request.endpoint = None
        request.url_rule = Mock(rule="/users")
        request.script_root = script_name.rstrip("/")
        request.view_args = None

        with tracer.trace("flask.request") as span:
            _set_flask_request_tags(request, span, config.flask)

        assert span.resource == "GET /users"
        assert span.get_tag(FLASK_URL_RULE) == "/users"
        assert span.get_tag(FLASK_RESOURCE_FULL) == expected_full

    def test_flask_resource_full_tag_e2e(self, interface, root_span, get_tag):
        # Pin the asymmetric tag contract end-to-end: ``find_resource`` matches on either
        # ``span.resource`` or FLASK_RESOURCE_FULL, so a regression that misplaces the tag
        # between flat and subapp modes would pass silently in every other e2e test.
        from werkzeug.middleware.dispatcher import DispatcherMiddleware

        from ddtrace.internal.constants import FLASK_RESOURCE_FULL
        from ddtrace.internal.constants import FLASK_URL_RULE
        from tests.utils import override_global_config

        with override_global_config(dict(_asm_enabled=True)):
            self.update_tracer(interface)
            response = interface.client.get("/asm/123/foo")
            assert self.status(response) == 200

        span = root_span()
        if isinstance(interface.framework.wsgi_app, DispatcherMiddleware):
            assert span.get_tag(FLASK_URL_RULE) == "/<int:param_int>/<string:param_str>"
            assert span.resource == "GET /<int:param_int>/<string:param_str>"
            assert get_tag(FLASK_RESOURCE_FULL) == "GET /asm/<int:param_int>/<string:param_str>"
        else:
            assert span.get_tag(FLASK_URL_RULE) == "/asm/<int:param_int>/<string:param_str>"
            assert span.resource == "GET /asm/<int:param_int>/<string:param_str>"
            assert get_tag(FLASK_RESOURCE_FULL) is None

    @pytest.mark.parametrize("interface", [_FLAT_APP], indirect=True, ids=["flat"])
    @pytest.mark.parametrize(("outer", "service"), [("flask", "outer"), ("asgi", "outer"), ("asgi", "inner")])
    def test_in_process_request_is_analyzed(self, interface, test_spans, service, outer):
        """An application sends a request to a Flask application without using the network."""
        import flask

        from ddtrace.contrib.asgi import TraceMiddleware
        from tests.utils import override_config

        inner_application = flask.Flask("inner")
        inner_application.route("/inner/<item>", methods=["POST"])(lambda item: "ok")
        inner_application.test_client_class = DDFlaskTestClient

        def send_inner_request():
            response = inner_application.test_client().post(
                "/inner/x", json={"attack": "yqrweytqwreasldhkuqwgervflnmlnli"}, headers={"User-Agent": "inner"}
            )
            return str(response.status_code)

        def send_to_flask():
            application = flask.Flask("outer")
            application.test_client_class = DDFlaskTestClient
            application.route("/outer", methods=["POST"])(send_inner_request)
            return application.test_client().post("/outer", json={"key": "value"}, headers={"User-Agent": "outer"}).data

        def send_to_asgi():
            async def application(scope, receive, send):
                body = send_inner_request().encode()
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": body})

            async def run():
                transport = httpx.ASGITransport(app=TraceMiddleware(application))
                async with httpx.AsyncClient(transport=transport, base_url="http://outer") as client:
                    return await client.post("/outer", json={"key": "value"}, headers={"User-Agent": "outer"})

            return asyncio.run(run()).content

        with (
            override_global_config(dict(_asm_enabled=True, _asm_static_rule_file=utils.rules.RULES_SRB)),
            override_config("flask", {"service": service}),
            override_config("asgi", {"service": "outer"}),
        ):
            self.update_tracer(interface)
            assert (send_to_flask() if outer == "flask" else send_to_asgi()) == b"403"
            matches = [(span.service, triggers) for span in test_spans.spans if (triggers := utils.get_triggers(span))]
            assert [(name, [trigger["rule"]["id"] for trigger in triggers]) for name, triggers in matches] == [
                (service, ["tst-037-003"])
            ]
            outer_span = next(span for span in test_spans.spans if span.name in ("flask.request", "asgi.request"))
            assert outer_span.get_tag("http.request.headers.user-agent") == "outer"

    def test_api10_redirect_urllib3(self, interface, api10_server, test_spans, entry_span):
        # Direct urllib3 (PoolManager) redirect analysis. The downstream call follows a 3xx
        # redirect; the intermediate redirect response must still be inspected by the SSRF
        # response WAF. urllib3 bottoms out in http.client.HTTPConnection.getresponse, so the
        # redirect status + headers rules fire from there (not from the urllib3 _make_request
        # wrapper). This guards the removal of the dead urllib3 redirect branch (APPSEC-68563).
        INSPECTED_REDIRECT_RESP_HEADERS = "apiA-100-006"
        INSPECTED_REDIRECT_RESP_STATUS = "apiA-100-007"

        with override_global_config(
            dict(
                _asm_enabled=True,
                _api_security_enabled=True,
                _ep_enabled=True,
                _asm_static_rule_file=utils.rules.RULES_EXPLOIT_PREVENTION,
                _dr_sample_rate=1.0,
            )
        ):
            self.update_tracer(interface)
            result = self.api10_downstream_request(
                interface, test_spans, api10_server, "/redirect_urllib3/redirect-source"
            )
            api_response_payload = json.loads(result["payload"]).get("payload")
            assert api_response_payload == "api10-response-body", result

            self.check_rules_triggered(
                sorted([INSPECTED_REDIRECT_RESP_HEADERS, INSPECTED_REDIRECT_RESP_STATUS]), entry_span
            )


class Test_Flask_RC(_Test_Flask_Base, utils.Contrib_TestClass_For_Threats_RC):
    pass
