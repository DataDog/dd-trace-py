import importlib
import os
from pathlib import Path
import shutil

import django
from django.conf import settings
from django.test.client import Client
from django.urls import clear_url_caches
import pytest

from ddtrace.internal.endpoints import endpoint_collection
from ddtrace.propagation._utils import get_wsgi_header
from tests.appsec.contrib_appsec import utils
from tests.appsec.contrib_appsec.asgi_client import STALL
from tests.appsec.contrib_appsec.asgi_client import AsgiClient
from tests.appsec.contrib_appsec.asgi_client import chunk
import tests.appsec.rules as rules
from tests.utils import override_global_config
from tests.utils import scoped_tracer


_FLAT_URLCONF = "tests.appsec.contrib_appsec.django_app.urls"
_SUBAPP_URLCONF = "tests.appsec.contrib_appsec.django_app.urls_subapps"
_DATABASE_TEMPLATE = Path(__file__).with_name("db.sqlite3")


@pytest.fixture(scope="module", autouse=True)
def isolated_database(tmp_path_factory):
    """Use a worker-local copy of the Django database template."""
    database_path = tmp_path_factory.mktemp("appsec-django") / "db.sqlite3"
    shutil.copyfile(_DATABASE_TEMPLATE, database_path)

    os.environ["DJANGO_SETTINGS_MODULE"] = "tests.appsec.contrib_appsec.django_app.settings"
    original_database_name = settings.DATABASES["default"]["NAME"]
    settings.DATABASES["default"]["NAME"] = str(database_path)
    try:
        yield
    finally:
        from django.db import connections

        connections.close_all()
        importlib.import_module(_FLAT_URLCONF).DB.close()
        settings.DATABASES["default"]["NAME"] = original_database_name


class _Test_Django_Base:
    """Django-specific interface, response accessors, and argument parsing."""

    @pytest.fixture
    def interface_tracer(self):
        # Capture Django setup spans without flushing them to a real agent.
        with scoped_tracer() as tracer:
            yield tracer

    @pytest.fixture(params=[_FLAT_URLCONF, _SUBAPP_URLCONF], ids=["flat", "subapp"])
    def interface(self, printer, request, interface_tracer):
        os.environ["DJANGO_SETTINGS_MODULE"] = "tests.appsec.contrib_appsec.django_app.settings"
        settings.DEBUG = False
        django.setup()

        # Pre-import both urlconfs so their module-level side effects (urls.py
        # opens an in-memory sqlite connection, urls_subapps.py imports views
        # from urls.py) run once, independent of which variant the fixture
        # selects first. Endpoint registration is now lazy (first-request walk),
        # so these imports no longer publish anything into endpoint_collection.
        importlib.import_module(_FLAT_URLCONF)
        importlib.import_module(_SUBAPP_URLCONF)

        # Switch ROOT_URLCONF for this variant, clear Django's URL resolver cache,
        # and reset the singleton endpoint collection. The reload rebuilds the
        # module's urlpatterns with the current traced_urls_path wrapping so
        # lifecycle/CBV instrumentation is re-applied; the actual endpoint
        # registration happens lazily on the first request, when _collect_routes_once
        # walks the fresh resolver returned by get_resolver() post-clear.
        settings.ROOT_URLCONF = request.param
        clear_url_caches()
        endpoint_collection.reset()
        urlconf = importlib.import_module(request.param)
        if request.param == _FLAT_URLCONF:
            urlconf.DB.close()
        importlib.reload(urlconf)

        client = Client(
            f"http://localhost:{self.SERVER_PORT}",
            SERVER_NAME=f"localhost:{self.SERVER_PORT}",
        )
        initial_get = client.get

        def patch_get(*args, **kwargs):
            headers = {}
            if "cookies" in kwargs:
                client.cookies.load(kwargs["cookies"])
                kwargs.pop("cookies")
            if "headers" in kwargs:
                headers = kwargs["headers"]
                kwargs.pop("headers")
            # https://docs.djangoproject.com/en/5.0/ref/request-response/#:~:text=With%20the%20exception%20of%20CONTENT_LENGTH,HTTP_%20prefix%20to%20the%20name
            # test client does not add HTTP_ prefix to headers like a real Django server would
            meta_headers = {}
            for k, v in headers.items():
                meta_headers[get_wsgi_header(k)] = v
            return initial_get(*args, **kwargs, **meta_headers)

        client.get = patch_get

        initial_post = client.post

        def patch_post(*args, **kwargs):
            headers = {}
            if "cookies" in kwargs:
                client.cookies.load(kwargs["cookies"])
                kwargs.pop("cookies")
            if "headers" in kwargs:
                headers = kwargs["headers"]
                kwargs.pop("headers")
            # https://docs.djangoproject.com/en/5.0/ref/request-response/#:~:text=With%20the%20exception%20of%20CONTENT_LENGTH,HTTP_%20prefix%20to%20the%20name
            # test client does not add HTTP_ prefix to headers like a real Django server would
            meta_headers = {}
            for k, v in headers.items():
                meta_headers[get_wsgi_header(k)] = v
            return initial_post(*args, **kwargs, **meta_headers)

        client.post = patch_post

        interface = utils.Interface("django", django, client)
        interface.SERVER_PORT = self.SERVER_PORT
        interface.version = django.VERSION
        interface.tracer = interface_tracer
        interface.printer = printer
        yield interface

    def status(self, response):
        return response.status_code

    def headers(self, response):
        if django.VERSION >= (3, 0, 0):
            return response.headers
        # Django 2.x
        return {k: v[1] for k, v in response._headers.items()}

    def body(self, response):
        return response.content.decode("utf-8")

    def location(self, response):
        return response["location"]


class Test_Django(_Test_Django_Base, utils.Contrib_TestClass_For_Threats):
    # Paths registered in BOTH the flat urlconf and the sub-application urlconf
    # (once Django sub-app route discovery is wired up correctly). Entries whose
    # raw pattern string differs across variants cannot appear in a shared set —
    # flat registers regex "^asm/?$" and bare "login"/"login_sdk", while subapp
    # registers plain "asm"/"login"/"login_sdk" plus the include()-joined forms
    # "asm/<...>", "login/", "login_sdk/". Each variant's variant-specific paths
    # are still request-checked in test_api_endpoint_discovery, which iterates
    # every collected endpoint and hits its URI regardless of this set.
    ENDPOINT_DISCOVERY_EXPECTED_PATHS = {
        "^$",
        "asm/<int:param_int>/<str:param_str>",
        "new_service/<str:service_name>",
        "rasp/<str:endpoint>",
    }

    @staticmethod
    def endpoint_path_to_uri(path: str) -> str:
        import re

        # Django regex-style routes: ^asm/?$ → /asm
        if re.match(r"^\^.*\$$", path):
            path = path[1:-1]
        if path.endswith("/?"):
            path = path[:-2]
        path = re.sub(r"<int:[a-z_]+>", "123", path)
        path = re.sub(r"<str:[a-z_]+>", "abczx", path)
        # `<path:name>` matches one or more URL segments; substitute a non-empty multi-segment value so it resolves.
        path = re.sub(r"<path:[a-z_]+>", "a/b/c", path)
        return path if path.startswith("/") else ("/" + path)

    @pytest.mark.parametrize("otel_semantics", [False, True])
    def test_path_params_block_before_view(self, interface, otel_semantics):
        from django.http import HttpResponse
        from django.urls import path

        from tests.utils import override_global_config

        view_calls = []
        view_middleware_calls = []
        middleware_chain_calls = []

        def blocked_view(_request, value):
            view_calls.append(value)
            return HttpResponse("view ran")

        def process_view(_request, _view_func, _view_args, _view_kwargs):
            view_middleware_calls.append(True)

        if django.VERSION >= (3, 1):
            interface.client.handler.load_middleware(is_async=False)
        else:
            interface.client.handler.load_middleware()
        interface.client.handler._view_middleware.append(process_view)
        middleware_chain = interface.client.handler._middleware_chain

        def recording_middleware_chain(request):
            middleware_chain_calls.append(True)
            return middleware_chain(request)

        interface.client.handler._middleware_chain = recording_middleware_chain

        urlconf = importlib.import_module(settings.ROOT_URLCONF)
        pattern = path("block-before-view/<str:value>/", blocked_view)
        urlconf.urlpatterns.insert(0, pattern)
        clear_url_caches()
        try:
            with override_global_config(
                dict(
                    _asm_enabled=True,
                    _asm_static_rule_file=utils.rules.RULES_SRB,
                    _otel_trace_semantics_enabled=otel_semantics,
                )
            ):
                self.update_tracer(interface)
                response = interface.client.get("/block-before-view/AiKfOeRcvG45/")

            assert self.status(response) == 403
            assert middleware_chain_calls == []
            assert view_middleware_calls == []
            assert view_calls == []
        finally:
            urlconf.urlpatterns.remove(pattern)
            clear_url_caches()

    @pytest.mark.skipif(django.VERSION < (3, 1, 0), reason="Django ASGI requires Django 3.1+")
    def test_normalized_route_asgi(self, interface: utils.Interface, get_entry_span_tag):
        """Regression: ASGI request path must forward ``route=`` to ``set_http_meta``.

        The sync path dispatches both ``django.finalize_response.pre`` (which forwards ``route`` explicitly)
        and ``django.after_request_headers.post``; the async path (``traced_get_response_async``) only fires
        the latter. Without forwarding ``route`` from ``_on_django_after_request_headers_post``, ASGI
        deployments would silently miss ``_dd.appsec.normalized_route``. Driving the dd-trace-wrapped
        ``get_asgi_application()`` directly exercises the same TraceMiddleware → ASGIHandler →
        traced_get_response_async → _after_request_tags pipeline as a production daphne/uvicorn deployment.
        """
        import asyncio

        from django.core.asgi import get_asgi_application

        from ddtrace.appsec import _constants as asm_constants
        from tests.utils import override_global_config

        with override_global_config(dict(_asm_enabled=True)):
            self.update_tracer(interface)
            app = get_asgi_application()
            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/asm/137/abc/",
                "raw_path": b"/asm/137/abc/",
                "query_string": b"",
                "headers": [(b"host", b"localhost")],
                "server": ("127.0.0.1", 8000),
                "client": ("127.0.0.1", 12345),
            }
            sent_messages: list[dict] = []

            async def drive():
                body_sent = False

                async def receive():
                    nonlocal body_sent
                    if not body_sent:
                        body_sent = True
                        return {"type": "http.request", "body": b"", "more_body": False}
                    # Django's ``handle()`` races ``listen_for_disconnect(receive)`` against ``process_request``
                    # via ``asyncio.wait(..., return_when=FIRST_COMPLETED)``. Returning ``http.disconnect``
                    # here would let the disconnect listener win and cancel ``process_request`` before it
                    # can send the response. Hang instead so ``process_request`` wins; Django cancels this
                    # awaiter once the response is sent.
                    await asyncio.Future()
                    return {"type": "http.disconnect"}

                async def send(msg):
                    sent_messages.append(msg)

                await app(scope, receive, send)

            asyncio.run(drive())

            starts = [m for m in sent_messages if m["type"] == "http.response.start"]
            assert starts and starts[0]["status"] == 200, sent_messages
            tag = get_entry_span_tag(asm_constants.API_SECURITY.NORMALIZED_ROUTE)
            assert tag == "/asm/{param_int}/{param_str}/", (
                f"normalized_route missing on ASGI-served parameterized request: {tag!r}"
            )

    @pytest.mark.skipif(django.VERSION < (3, 1, 0), reason="get_asgi_application is instrumented from Django 3.1")
    @pytest.mark.parametrize("stall", [False, True])
    def test_request_body_asgi(self, interface, entry_span, get_entry_span_tag, stall):
        from django.core.asgi import get_asgi_application

        body = b'{"padding": "xxxxxxxxxxxxxxxx", "attack": "yqrweytqwreasldhkuqwgervflnmlnli"}'
        with override_global_config(
            dict(_asm_enabled=True, _asm_static_rule_file=rules.RULES_SRB, _fast_api_async_body_timeout=0.01)
        ):
            self.update_tracer(interface)
            steps = [chunk(body[:20], True), *([STALL] if stall else []), chunk(body[20:])]
            response = AsgiClient(get_asgi_application()).post("/asm/", steps)
            self.assert_blocked(response, entry_span, get_entry_span_tag, "tst-037-003")


class Test_Django_RC(_Test_Django_Base, utils.Contrib_TestClass_For_Threats_RC):
    pass


@pytest.fixture(scope="module")
def _django_ready():
    os.environ["DJANGO_SETTINGS_MODULE"] = "tests.appsec.contrib_appsec.django_app.settings"
    django.setup()


@pytest.fixture
def _isolated_endpoints(_django_ready):
    """Hermetic endpoint_collection for module-level unit tests.

    The _collect_django_routes tests call into the singleton endpoint_collection
    directly rather than going through the `interface` fixture (which handles
    reset itself for the full HTTP test classes). Reset on both sides of the
    yield so these tests can't bleed state into each other or into whichever
    test runs next in this module.
    """
    endpoint_collection.reset()
    yield
    endpoint_collection.reset()


def test_collect_django_routes_joins_regex_children_like_join_route(_isolated_endpoints):
    """re_path children under any include() must be joined without the child's leading ^.

    This mirrors django.urls.resolvers.URLResolver._join_route, which is what
    Django itself uses to build request.resolver_match.route. A naive concat
    would register `^api/^users/$` rather than `^api/users/$`.
    """
    from django.urls import include
    from django.urls import re_path

    from ddtrace.contrib.internal.django.routing import _collect_django_routes

    def users_view(request):
        return None

    def status_view(request):
        return None

    patterns = [
        re_path(
            r"^api/",
            include(
                [
                    re_path(r"^users/$", users_view, name="users"),
                    re_path(r"^status$", status_view, name="status"),
                ]
            ),
        ),
    ]
    _collect_django_routes(patterns)

    registered = {ep.path for ep in endpoint_collection.endpoints}
    assert "^api/users/$" in registered
    assert "^api/status$" in registered
    assert "^api/^users/$" not in registered
    assert "^api/^status$" not in registered


def test_collect_django_routes_handles_mixed_path_and_re_path(_isolated_endpoints):
    """path() prefix + re_path() child (and vice versa) must still produce a joined route."""
    from django.urls import include
    from django.urls import path
    from django.urls import re_path

    from ddtrace.contrib.internal.django.routing import _collect_django_routes

    def a(request):
        return None

    def b(request):
        return None

    patterns = [
        path("v1/", include([re_path(r"^ping$", a, name="ping")])),
        re_path(r"^v2/", include([path("pong", b, name="pong")])),
    ]
    _collect_django_routes(patterns)

    registered = {ep.path for ep in endpoint_collection.endpoints}
    assert "v1/ping$" in registered
    assert "^v2/pong" in registered


def test_collect_pattern_methods_respects_require_http_methods(_django_ready):
    """@require_http_methods must survive @csrf_exempt wrapping and produce the method list."""
    from django.views.decorators.csrf import csrf_exempt
    from django.views.decorators.http import require_http_methods

    from ddtrace.contrib.internal.django.routing import _collect_pattern_methods

    @csrf_exempt
    @require_http_methods(["GET", "POST", "OPTIONS"])
    def view(request):
        return None

    methods = _collect_pattern_methods(view)
    assert set(methods) == {"GET", "POST", "OPTIONS"}


def test_collect_pattern_methods_undecorated_view_falls_back_to_wildcard(_django_ready):
    """A plain view with no method restriction and no http_method_names is tagged as '*'."""
    from ddtrace.contrib.internal.django.routing import _collect_pattern_methods

    def view(request):
        return None

    assert _collect_pattern_methods(view) == ["*"]
