import asyncio
import os

import pytest
import sqlalchemy
import starlette
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from ddtrace.constants import ERROR_MSG
from ddtrace.contrib.internal.sqlalchemy.patch import patch as sql_patch
from ddtrace.contrib.internal.sqlalchemy.patch import unpatch as sql_unpatch
from ddtrace.contrib.internal.starlette.patch import patch as starlette_patch
from ddtrace.contrib.internal.starlette.patch import unpatch as starlette_unpatch
from ddtrace.propagation import http as http_propagation
from tests.contrib.otel_http_server import OTEL_SERVER_ENV
from tests.contrib.starlette.app import get_app
from tests.contrib.utils import assert_web_and_inferred_aws_api_gateway_span_data
from tests.utils import TracerSpanContainer
from tests.utils import override_global_config
from tests.utils import override_http_config
from tests.utils import scoped_tracer
from tests.utils import snapshot


try:
    import httpx2 as httpx
except ModuleNotFoundError:
    import httpx


starlette_version_str = getattr(starlette, "__version__", "0.0.0")
starlette_version = tuple([int(i) for i in starlette_version_str.split(".")[:3]])
httpx_version_str = getattr(httpx, "__version__", "0.0.0")
httpx_version = tuple([int(i) for i in httpx_version_str.split(".")[:3]])


@pytest.fixture
def engine():
    sql_patch()
    engine = sqlalchemy.create_engine("sqlite:///test.db")
    yield engine
    sql_unpatch()


@pytest.fixture
def tracer(engine):
    with scoped_tracer() as tracer:
        starlette_patch()
        yield tracer
        starlette_unpatch()


@pytest.fixture
def test_spans(tracer):
    container = TracerSpanContainer(tracer)
    yield container
    container.reset()


@pytest.fixture
def app(tracer, engine):
    app = get_app(engine)
    yield app


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def snapshot_app(engine):
    starlette_patch()
    app = get_app(engine)
    yield app
    starlette_unpatch()


@pytest.fixture
def snapshot_client(snapshot_app):
    with TestClient(snapshot_app) as test_client:
        yield test_client


@pytest.fixture
def snapshot_app_with_tracer(tracer, engine):
    starlette_patch()
    app = get_app(engine)
    yield app
    starlette_unpatch()


@pytest.fixture
def snapshot_client_with_tracer(snapshot_app_with_tracer):
    with TestClient(snapshot_app_with_tracer) as test_client:
        yield test_client


@pytest.mark.parametrize("middleware", [None, ()])
def test_explicit_middleware_values(middleware, tracer, test_spans):
    async def endpoint(request):
        return PlainTextResponse("Success")

    app = Starlette(routes=[Route("/", endpoint=endpoint)], middleware=middleware)

    with TestClient(app) as client:
        r = client.get("/")

    assert r.status_code == 200
    assert r.text == "Success"

    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.resource == "GET /"


def test_200(client, tracer, test_spans):
    r = client.get("/200")

    assert r.status_code == 200
    assert r.text == "Success"

    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.service == "starlette"
    assert request_span.name == "starlette.request"
    assert request_span.resource == "GET /200"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/200"
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("http.query.string") is None
    assert request_span.get_tag("component") == "starlette"
    assert request_span.get_tag("span.kind") == "server"


def test_200_query_string(client, tracer, test_spans):
    with override_http_config("starlette", dict(trace_query_string=True)):
        r = client.get("?foo=bar")

    assert r.status_code == 200
    assert r.text == "Success"

    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.service == "starlette"
    assert request_span.name == "starlette.request"
    assert request_span.resource == "GET /"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/?foo=bar"
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("http.query.string") == "foo=bar"
    assert request_span.get_tag("component") == "starlette"
    assert request_span.get_tag("span.kind") == "server"


def test_200_multi_query_string(client, tracer, test_spans):
    with override_http_config("starlette", dict(trace_query_string=True)):
        r = client.get("?foo=bar&x=y")

    assert r.status_code == 200
    assert r.text == "Success"

    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.service == "starlette"
    assert request_span.name == "starlette.request"
    assert request_span.resource == "GET /"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/?foo=bar&x=y"
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("http.query.string") == "foo=bar&x=y"
    assert request_span.get_tag("component") == "starlette"
    assert request_span.get_tag("span.kind") == "server"


def test_201(client, tracer, test_spans):
    r = client.post("/201")

    assert r.status_code == 201
    assert r.text == "Created"

    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.service == "starlette"
    assert request_span.name == "starlette.request"
    assert request_span.resource == "POST /201"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "POST"
    assert request_span.get_tag("http.url") == "http://testserver/201"
    assert request_span.get_tag("http.status_code") == "201"
    assert request_span.get_tag("http.query.string") is None
    assert request_span.get_tag("component") == "starlette"
    assert request_span.get_tag("span.kind") == "server"


def test_404(client, tracer, test_spans):
    r = client.get("/404")

    assert r.status_code == 404
    assert r.text == "Not Found"

    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.service == "starlette"
    assert request_span.name == "starlette.request"
    assert request_span.resource == "GET /404"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/404"
    assert request_span.get_tag("http.status_code") == "404"
    assert request_span.get_tag("component") == "starlette"
    assert request_span.get_tag("span.kind") == "server"


def test_500error(client, tracer, test_spans):
    with pytest.raises(RuntimeError):
        client.get("/500")

    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.service == "starlette"
    assert request_span.name == "starlette.request"
    assert request_span.resource == "GET /500"
    assert request_span.error == 1
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/500"
    assert request_span.get_tag("http.status_code") == "500"
    assert request_span.get_tag(ERROR_MSG) == "Server error"
    assert request_span.get_tag("error.type") == "builtins.RuntimeError"
    assert request_span.get_tag("component") == "starlette"
    assert request_span.get_tag("span.kind") == "server"
    assert 'raise RuntimeError("Server error")' in request_span.get_tag("error.stack")


def test_distributed_tracing(client, tracer, test_spans):
    headers = [
        (http_propagation.HTTP_HEADER_PARENT_ID, "1234"),
        (http_propagation.HTTP_HEADER_TRACE_ID, "5678"),
    ]
    r = client.get("http://testserver/", headers=dict(headers))

    assert r.status_code == 200
    assert r.text == "Success"

    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.service == "starlette"
    assert request_span.name == "starlette.request"
    assert request_span.resource == "GET /"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/"
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.parent_id == 1234
    assert request_span.trace_id == 5678
    assert request_span.get_tag("component") == "starlette"
    assert request_span.get_tag("span.kind") == "server"


@pytest.mark.asyncio
async def test_multiple_requests(app, tracer, test_spans):
    asyncclient_kwargs = {"app": app}
    if httpx_version >= (0, 28):
        asyncclient_kwargs = {"transport": httpx._transports.ASGITransport(app=app)}
    with override_http_config("starlette", dict(trace_query_string=True)):
        async with httpx.AsyncClient(**asyncclient_kwargs) as client:
            responses = await asyncio.gather(
                client.get("http://testserver/", params={"sleep": True}),
                client.get("http://testserver/", params={"sleep": True}),
            )

    assert len(responses) == 2
    assert [r.status_code for r in responses] == [200] * 2
    assert [r.text for r in responses] == ["Success"] * 2

    r1_span, r2_span = list(test_spans.filter_spans(name="starlette.request"))
    assert r1_span.service == "starlette"
    assert r1_span.name == "starlette.request"
    assert r1_span.resource == "GET /"
    assert r1_span.get_tag("http.method") == "GET"
    assert r1_span.get_tag("http.url") == "http://testserver/?sleep=true"
    assert r1_span.get_tag("http.query.string") == "sleep=true"

    assert r2_span.service == "starlette"
    assert r2_span.name == "starlette.request"
    assert r2_span.resource == "GET /"
    assert r2_span.get_tag("http.method") == "GET"
    assert r2_span.get_tag("http.url") == "http://testserver/?sleep=true"
    assert r2_span.get_tag("http.query.string") == "sleep=true"


def test_streaming_response(client, tracer, test_spans):
    r = client.get("/stream")

    assert r.status_code == 200

    assert r.text.endswith("streaming")

    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.service == "starlette"
    assert request_span.name == "starlette.request"
    assert request_span.resource == "GET /stream"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/stream"
    assert request_span.get_tag("http.query.string") is None
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("component") == "starlette"
    assert request_span.get_tag("span.kind") == "server"


def test_file_response(client, tracer, test_spans):
    r = client.get("/file")

    assert r.status_code == 200
    assert r.text == "Datadog says hello!"

    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.service == "starlette"
    assert request_span.name == "starlette.request"
    assert request_span.resource == "GET /file"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/file"
    assert request_span.get_tag("http.query.string") is None
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("component") == "starlette"
    assert request_span.get_tag("span.kind") == "server"


def test_invalid_path_param(client, tracer, test_spans):
    r = client.get("/users/test")

    assert r.status_code == 404
    assert r.text == "Not Found"

    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.service == "starlette"
    assert request_span.name == "starlette.request"
    assert request_span.resource == "GET /users/test"
    assert request_span.get_tag("http.route") is None
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/users/test"
    assert request_span.get_tag("http.status_code") == "404"
    assert request_span.get_tag("component") == "starlette"
    assert request_span.get_tag("span.kind") == "server"


def test_path_param_aggregate(client, tracer, test_spans):
    r = client.get("/users/1")

    assert r.status_code == 200
    assert r.text == "Success"

    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.service == "starlette"
    assert request_span.name == "starlette.request"
    assert request_span.resource == "GET /users/{userid:int}"
    assert request_span.get_tag("http.route") == "/users/{userid:int}"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/users/1"
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("component") == "starlette"
    assert request_span.get_tag("span.kind") == "server"


def test_mid_path_param_aggregate(client, tracer, test_spans):
    r = client.get("/users/1/info")

    assert r.status_code == 200
    assert r.text == "Success"

    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.service == "starlette"
    assert request_span.name == "starlette.request"
    assert request_span.resource == "GET /users/{userid:int}/info"
    assert request_span.get_tag("http.route") == "/users/{userid:int}/info"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/users/1/info"
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("component") == "starlette"
    assert request_span.get_tag("span.kind") == "server"


def test_multi_path_param_aggregate(client, tracer, test_spans):
    r = client.get("/users/1/name")

    assert r.status_code == 200
    assert r.text == "Success"

    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.service == "starlette"
    assert request_span.name == "starlette.request"
    assert request_span.resource == "GET /users/{userid:int}/{attribute:str}"
    assert request_span.get_tag("http.route") == "/users/{userid:int}/{attribute:str}"
    assert request_span.error == 0
    assert request_span.get_tag("http.method") == "GET"
    assert request_span.get_tag("http.url") == "http://testserver/users/1/name"
    assert request_span.get_tag("http.status_code") == "200"
    assert request_span.get_tag("component") == "starlette"
    assert request_span.get_tag("span.kind") == "server"


def test_table_query(client, tracer, test_spans):
    r = client.post("/notes", json={"id": 1, "text": "test", "completed": 1})
    assert r.status_code == 200
    assert r.text == "Success"

    starlette_span = next(test_spans.filter_spans(name="starlette.request"))
    assert starlette_span.service == "starlette"
    assert starlette_span.name == "starlette.request"
    assert starlette_span.resource == "POST /notes"
    assert starlette_span.error == 0
    assert starlette_span.get_tag("http.method") == "POST"
    assert starlette_span.get_tag("http.url") == "http://testserver/notes"
    assert starlette_span.get_tag("http.status_code") == "200"
    assert starlette_span.get_tag("component") == "starlette"
    assert starlette_span.get_tag("span.kind") == "server"

    sql_span = next(test_spans.filter_spans(name="sqlite.query", trace_id=starlette_span.trace_id))
    assert sql_span.service == "sqlite"
    assert sql_span.name == "sqlite.query"
    assert sql_span.resource == "INSERT INTO notes (id, text, completed) VALUES (?, ?, ?)"
    assert sql_span.error == 0
    assert sql_span.get_tag("sql.db") == "test.db"
    assert sql_span.get_tag("component") == "sqlalchemy"
    assert sql_span.get_tag("span.kind") == "client"

    test_spans.reset()

    r = client.get("/notes")

    assert r.status_code == 200
    assert r.text == "[{'id': 1, 'text': 'test', 'completed': 1}]"

    starlette_span = next(test_spans.filter_spans(name="starlette.request"))
    assert starlette_span.service == "starlette"
    assert starlette_span.name == "starlette.request"
    assert starlette_span.resource == "GET /notes"
    assert starlette_span.error == 0
    assert starlette_span.get_tag("http.method") == "GET"
    assert starlette_span.get_tag("http.url") == "http://testserver/notes"
    assert starlette_span.get_tag("http.status_code") == "200"
    assert starlette_span.get_tag("component") == "starlette"
    assert starlette_span.get_tag("span.kind") == "server"

    sql_span = next(test_spans.filter_spans(name="sqlite.query", trace_id=starlette_span.trace_id))
    assert sql_span.service == "sqlite"
    assert sql_span.name == "sqlite.query"
    assert sql_span.resource == "SELECT * FROM NOTES"
    assert sql_span.error == 0
    assert sql_span.get_tag("sql.db") == "test.db"
    assert sql_span.get_tag("component") == "sqlalchemy"
    assert sql_span.get_tag("span.kind") == "client"


@pytest.mark.parametrize("host", ["hostserver", "hostserver:5454"])
def test_host_header(client, tracer, test_spans, host):
    r = client.get("/200", headers={"host": host})

    assert r.status_code == 200
    assert r.text == "Success"

    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.get_tag("http.url") == "http://%s/200" % (host,)


@snapshot()
def test_subapp_snapshot(snapshot_client):
    response = snapshot_client.get("/sub-app/hello/name")
    assert response.status_code == 200
    assert response.text == "Success"


@snapshot()
def test_subapp_two_snapshot(snapshot_client):
    response = snapshot_client.get("/sub-app-two/hello/name")
    assert response.status_code == 200
    assert response.text == "Success"


@snapshot()
def test_subapp_nested_snapshot(snapshot_client):
    response = snapshot_client.get("/sub-app-nested/nested-app/hello/name")
    assert response.status_code == 200
    assert response.text == "Success"


@snapshot()
def test_subapp_nested_call_snapshot(snapshot_client):
    response = snapshot_client.get("/sub-app-nested/hello")
    assert response.status_code == 200
    assert response.text == "Success"


@snapshot()
def test_table_query_snapshot(snapshot_client):
    r_post = snapshot_client.post("/notes", json={"id": 1, "text": "test", "completed": 1})

    assert r_post.status_code == 200
    assert r_post.text == "Success"

    r_get = snapshot_client.get("/notes")
    assert r_get.status_code == 200
    assert r_get.text == "[{'id': 1, 'text': 'test', 'completed': 1}]"


@pytest.mark.skipif(
    starlette_version >= (0, 21, 0), reason="Starlette>=0.21.0 replaced requests with httpx in TestClient"
)
@snapshot()
def test_incorrect_patching(run_python_code_in_subprocess):
    """
    When Starlette is patched after the app is created
        We create no traces
        We do not crash the application
        We log a warning
    """
    code = """
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient
import sqlalchemy

from ddtrace._monkey import _patch_all


from tests.contrib.starlette.app import get_app

engine = sqlalchemy.create_engine("sqlite:///test.db")
app = get_app(engine)

# Calling _patch_all late
# DEV: The test client uses `requests` so we want to ignore them for this scenario
_patch_all(requests=False, http=False)
with TestClient(app) as test_client:
    r = test_client.get("/200")

    assert r.status_code == 200
    assert r.text == "Success"
    """

    out, err, status, _ = run_python_code_in_subprocess(code)
    assert status == 0, err
    assert out == b"", err
    assert b"datadog context not present in ASGI request scope, trace middleware may be missing\n" in err, err


@snapshot(ignores=["meta._dd.span_links"])
def test_background_task(snapshot_client_with_tracer, tracer, test_spans):
    """Tests if background tasks have been excluded from span duration"""
    r = snapshot_client_with_tracer.get("/backgroundtask")
    assert r.status_code == 200
    assert r.text == '{"result":"Background task added"}'

    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.name == "starlette.request"
    assert request_span.resource == "GET /backgroundtask"
    # typical duration without background task should be in less than 10ms
    # duration with background task will take approximately 1.1s
    assert request_span.duration < 1

    # Background task shound not be a child of the request span
    background_span = next(test_spans.filter_spans(name="starlette.background_task"))
    # background task should link to the request span
    assert background_span
    assert background_span.parent_id is None
    [link, *others] = [link for link in background_span._get_links() if link.span_id == request_span.span_id]
    assert not others
    assert link.trace_id == request_span.trace_id
    assert link.span_id == request_span.span_id
    assert background_span.name == "starlette.background_task"
    assert background_span.resource == "custom_task"


@pytest.mark.parametrize(
    "service_schema",
    [
        (None, None),
        (None, "v0"),
        (None, "v1"),
        ("mysvc", None),
        ("mysvc", "v0"),
        ("mysvc", "v1"),
    ],
)
def test_schematization(ddtrace_run_python_code_in_subprocess, service_schema):
    service, schema = service_schema
    code = """
import pytest
import sys
from ddtrace import config
import sqlalchemy

from tests.contrib.starlette.test_starlette import snapshot_app
from tests.contrib.starlette.test_starlette import snapshot_client

@pytest.fixture
def engine():
    engine = sqlalchemy.create_engine("sqlite:///test.db")
    yield engine

def test(snapshot_client):
    response = snapshot_client.get("/sub-app/hello/name")

if __name__ == "__main__":
    sys.exit(pytest.main(["-x", __file__]))
    """
    env = os.environ.copy()
    if service:
        env["DD_SERVICE"] = service
    if schema:
        env["DD_TRACE_SPAN_ATTRIBUTE_SCHEMA"] = schema
    # We only care about the starlette traces
    env["DD_TRACE_SQLALCHEMY_ENABLED"] = "false"
    env["DD_TRACE_SQLITE3_ENABLED"] = "false"
    env["DD_TRACE_HTTPX_ENABLED"] = "false"
    env["DD_TRACE_REQUESTS_ENABLED"] = "false"
    out, err, status, _ = ddtrace_run_python_code_in_subprocess(code, env=env)
    assert status == 0, (err.decode(), out.decode())
    assert err == b"", err.decode()


def test_inferred_spans_api_gateway(client, test_spans):
    with override_global_config(dict(_inferred_proxy_services_enabled=True)):
        headers = {
            "x-dd-proxy": "aws-apigateway",
            "x-dd-proxy-request-time-ms": "1736973768000",
            "x-dd-proxy-path": "/",
            "x-dd-proxy-httpmethod": "GET",
            "x-dd-proxy-domain-name": "local",
            "x-dd-proxy-stage": "stage",
        }

        client.get("/200", headers=headers)
        web_span = test_spans.find_span(name="starlette.request")
        aws_gateway_span = test_spans.find_span(name="aws.apigateway")

        assert_web_and_inferred_aws_api_gateway_span_data(
            aws_gateway_span,
            web_span,
            web_span_name="starlette.request",
            web_span_component="starlette",
            web_span_service_name="starlette",
            web_span_resource="GET /200",
            api_gateway_service_name="local",
            api_gateway_resource="GET /",
            method="GET",
            status_code="200",
            url="https://local/",
            start=1736973768,
        )


def test_otel_semantics_replaces_starlette_route_resource(tracer, test_spans):
    async def endpoint(request):
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/items/{item_id}", endpoint=endpoint, methods=["PROPFIND"])])

    with override_global_config(dict(_otel_trace_semantics_enabled=True)):
        with TestClient(app) as client:
            response = client.request("PROPFIND", "/items/42")

    assert response.status_code == 200
    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.resource == "HTTP /items/{item_id}"


def test_otel_semantics_copies_complete_url_for_old_starlette_nested_span():
    from ddtrace._trace.http_tags import copy_server_url_tags
    from ddtrace.trace import tracer

    outer = tracer.start_span("starlette.request", activate=False)
    inner = tracer.start_span("starlette.request", activate=False)
    outer._set_attribute("url.scheme", "https")
    outer._set_attribute("url.path", "/items/42")
    outer._set_attribute("url.query", "view=full")
    outer._set_attribute("server.address", "example.com")
    outer._set_attribute("server.port", 8443)

    with override_global_config(dict(_otel_trace_semantics_enabled=True)):
        copy_server_url_tags(outer, inner)

    assert inner.get_tag("url.scheme") == "https"
    assert inner.get_tag("url.path") == "/items/42"
    assert inner.get_tag("url.query") == "view=full"
    assert inner.get_tag("server.address") == "example.com"
    assert inner.get_metric("server.port") == 8443


def test_cors_preflight_span_resource_uses_route_pattern(tracer, test_spans):
    """CORSMiddleware short-circuits OPTIONS preflight before the router runs.

    The span resource MUST use the route pattern (e.g. OPTIONS /users/{user_id})
    not the raw request path (e.g. OPTIONS /users/123).  Without a fix, this
    test fails because resource_paths is never populated by traced_handler and the
    span resource stays as the raw path.
    """
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.middleware.cors import CORSMiddleware
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient

    async def get_user(request):
        return PlainTextResponse("user")

    app = Starlette(
        routes=[Route("/users/{user_id}", endpoint=get_user)],
        middleware=[
            Middleware(
                CORSMiddleware,
                allow_origins=["http://testclient.local"],
                allow_methods=["GET", "POST"],
                allow_headers=["*"],
            )
        ],
    )

    with TestClient(app) as client:
        r = client.options(
            "/users/123",
            headers={
                "Origin": "http://testclient.local",
                "Access-Control-Request-Method": "GET",
            },
        )

    assert r.status_code == 200

    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.resource == "OPTIONS /users/{user_id}", (
        f"Expected route pattern 'OPTIONS /users/{{user_id}}' but got {request_span.resource!r}. "
        "CORSMiddleware short-circuits OPTIONS preflight before traced_handler runs, "
        "so resource_paths is never populated and the span resource stays as the raw path."
    )
    assert request_span.get_tag("http.route") == "/users/{user_id}", (
        f"Expected http.route tag to be '/users/{{user_id}}' but got {request_span.get_tag('http.route')!r}"
    )


def test_cors_preflight_sub_app_resource_not_raw_path(tracer, test_spans):
    """CORS preflight on a sub-app route must use the mounted route template."""
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.middleware.cors import CORSMiddleware
    from starlette.responses import PlainTextResponse
    from starlette.routing import Mount
    from starlette.routing import Route
    from starlette.testclient import TestClient

    async def handler(request):
        return PlainTextResponse("ok")

    sub_app = Starlette(routes=[Route("/hello/{name}", endpoint=handler)])
    app = Starlette(
        routes=[Mount("/api", sub_app)],
        middleware=[
            Middleware(
                CORSMiddleware,
                allow_origins=["http://testclient.local"],
                allow_methods=["*"],
                allow_headers=["*"],
            )
        ],
    )

    with TestClient(app) as client:
        r = client.options(
            "/api/hello/world",
            headers={
                "Origin": "http://testclient.local",
                "Access-Control-Request-Method": "GET",
            },
        )

    assert r.status_code == 200
    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert "world" not in request_span.resource, f"Resource must not be the raw path, got: {request_span.resource!r}"
    assert request_span.resource == "OPTIONS /api/hello/{name}", (
        "Expected mounted route pattern 'OPTIONS /api/hello/{name}' "
        f"for sub-app CORS preflight, got: {request_span.resource!r}"
    )
    assert request_span.get_tag("http.route") == "/api/hello/{name}", (
        f"Expected http.route tag '/api/hello/{{name}}', got: {request_span.get_tag('http.route')!r}"
    )


def test_cors_preflight_resolve_route_idempotent(tracer, test_spans):
    """Starlette route resolution is safe before span finish and request teardown.

    The two calls must be safe: the second call must not corrupt the span resource
    or raise an exception. The final resource on the span must be the route pattern.
    """
    from unittest import mock

    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.middleware.cors import CORSMiddleware
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient

    import ddtrace.contrib.internal.starlette.patch as starlette_patch_module

    call_count = []
    original_fn = starlette_patch_module._resolve_route_resource

    def counting_fn(scope, span):
        call_count.append(1)
        return original_fn(scope, span)

    async def handler(request):
        return PlainTextResponse("ok")

    app = Starlette(
        routes=[Route("/resource/{item_id}", endpoint=handler)],
        middleware=[
            Middleware(
                CORSMiddleware,
                allow_origins=["http://testclient.local"],
                allow_methods=["*"],
                allow_headers=["*"],
            )
        ],
    )

    with mock.patch.object(starlette_patch_module, "_resolve_route_resource", counting_fn):
        with TestClient(app) as client:
            r = client.options(
                "/resource/42",
                headers={
                    "Origin": "http://testclient.local",
                    "Access-Control-Request-Method": "GET",
                },
            )

    assert r.status_code == 200
    assert len(call_count) >= 2, "_resolve_route_resource was not called before finish and teardown"
    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.resource == "OPTIONS /resource/{item_id}", (
        f"Expected route pattern after idempotent calls, got: {request_span.resource!r}"
    )
    assert request_span.get_tag("http.route") == "/resource/{item_id}", (
        f"Expected http.route tag '/resource/{{item_id}}', got: {request_span.get_tag('http.route')!r}"
    )


def _cors_app(routes):
    from starlette.middleware import Middleware
    from starlette.middleware.cors import CORSMiddleware

    return Starlette(
        routes=routes,
        middleware=[
            Middleware(
                CORSMiddleware,
                allow_origins=["http://testclient.local"],
                allow_methods=["*"],
                allow_headers=["*"],
            )
        ],
    )


def _preflight(client, path, **headers):
    headers.update({"Origin": "http://testclient.local", "Access-Control-Request-Method": "GET"})
    return client.options(path, headers=headers)


@pytest.fixture
def count_route_walks():
    """Count full fallback route walks, not the nested calls made for Mount and Host routes."""
    from unittest import mock

    import ddtrace.contrib.internal.starlette.patch as starlette_patch_module

    walks = []
    depth = [0]
    original_fn = starlette_patch_module._find_matching_route_path_and_stop

    def counting_fn(routes, scope, prefix=""):
        if depth[0] == 0:
            walks.append(scope["path"])
        depth[0] += 1
        try:
            return original_fn(routes, scope, prefix)
        finally:
            depth[0] -= 1

    with mock.patch.object(starlette_patch_module, "_find_matching_route_path_and_stop", counting_fn):
        yield walks


def test_cors_preflight_route_match_is_cached(tracer, test_spans, count_route_walks):
    """Repeated preflights for the same path walk the route tree once, and resources stay correct."""
    from starlette.routing import Mount

    async def handler(request):
        return PlainTextResponse("ok")

    sub_app = Starlette(routes=[Route("/hello/{name}", endpoint=handler)])
    app = _cors_app([Route("/users/{user_id}", endpoint=handler), Mount("/api", sub_app)])

    with TestClient(app) as client:
        for path in ("/users/1", "/users/1", "/users/2", "/api/hello/world", "/api/hello/world", "/missing"):
            assert _preflight(client, path).status_code in (200, 400)

    # One walk per distinct path, not one per request and per resolver call.
    assert count_route_walks == ["/users/1", "/users/2", "/api/hello/world", "/missing"]
    resources = [span.resource for span in test_spans.filter_spans(name="starlette.request")]
    assert resources == [
        "OPTIONS /users/{user_id}",
        "OPTIONS /users/{user_id}",
        "OPTIONS /users/{user_id}",
        "OPTIONS /api/hello/{name}",
        "OPTIONS /api/hello/{name}",
        "OPTIONS /missing",
    ]
    routes = [span.get_tag("http.route") for span in test_spans.filter_spans(name="starlette.request")]
    assert routes == [
        "/users/{user_id}",
        "/users/{user_id}",
        "/users/{user_id}",
        "/api/hello/{name}",
        "/api/hello/{name}",
        None,
    ]


def test_cors_preflight_route_match_cache_uses_host(tracer, test_spans, count_route_walks):
    """Host routes match on the host header, so the same path on another host is matched again."""
    from starlette.routing import Host

    async def handler(request):
        return PlainTextResponse("ok")

    api = Starlette(routes=[Route("/items/{item_id}", endpoint=handler)])
    admin = Starlette(routes=[Route("/items/{item_id}/admin", endpoint=handler), Route("/{rest:path}", handler)])
    app = _cors_app([Host("api.example.com", api), Host("admin.example.com", admin)])

    with TestClient(app) as client:
        _preflight(client, "/items/1", host="api.example.com")
        _preflight(client, "/items/1", host="admin.example.com")
        _preflight(client, "/items/1", host="api.example.com")

    assert count_route_walks == ["/items/1", "/items/1"]
    resources = [span.resource for span in test_spans.filter_spans(name="starlette.request")]
    assert resources == ["OPTIONS /items/{item_id}", "OPTIONS /{rest:path}", "OPTIONS /items/{item_id}"]


def test_cors_preflight_route_match_not_cached_for_custom_matches(tracer, test_spans, count_route_walks):
    """A route with its own matches() may read any part of the scope, so its results are never cached."""
    from starlette.routing import Match

    class HeaderRoute(Route):
        def matches(self, scope):
            match, child_scope = super().matches(scope)
            if (b"x-version", b"2") not in scope.get("headers", []):
                return Match.NONE, {}
            return match, child_scope

    async def handler(request):
        return PlainTextResponse("ok")

    app = _cors_app([HeaderRoute("/v2/{item_id}", endpoint=handler), Route("/{item_id}/{rest:path}", handler)])

    with TestClient(app) as client:
        _preflight(client, "/v2/1", **{"x-version": "2"})
        _preflight(client, "/v2/1")

    assert count_route_walks == ["/v2/1", "/v2/1", "/v2/1", "/v2/1"]
    resources = [span.resource for span in test_spans.filter_spans(name="starlette.request")]
    assert resources == ["OPTIONS /v2/{item_id}", "OPTIONS /{item_id}/{rest:path}"]


def test_cors_preflight_route_match_cache_sees_new_routes(tracer, test_spans):
    """Routes added after the first request are used by later requests."""

    async def handler(request):
        return PlainTextResponse("ok")

    app = _cors_app([Route("/users/{user_id}", endpoint=handler)])

    with TestClient(app) as client:
        _preflight(client, "/items/1")
        app.router.routes.append(Route("/items/{item_id}", endpoint=handler))
        _preflight(client, "/items/1")

    resources = [span.resource for span in test_spans.filter_spans(name="starlette.request")]
    assert resources == ["OPTIONS /items/1", "OPTIONS /items/{item_id}"]


def test_cors_preflight_route_match_not_stored_when_routes_change_during_the_walk(tracer, test_spans):
    """A route added by another thread while the routes are walked must not leave the old result cached."""
    from unittest import mock

    import ddtrace.contrib.internal.starlette.patch as starlette_patch_module

    async def handler(request):
        return PlainTextResponse("ok")

    app = _cors_app([Route("/{rest:path}", endpoint=handler)])
    original_fn = starlette_patch_module._find_matching_route_path_and_stop
    new_routes = [Route("/items/{item_id}", endpoint=handler)]

    def walk_then_add_route(routes, scope, prefix=""):
        result = original_fn(routes, scope, prefix)
        # What another thread can do between the walk and the code that stores its result.
        if new_routes:
            app.router.routes.insert(0, new_routes.pop())
        return result

    with mock.patch.object(starlette_patch_module, "_find_matching_route_path_and_stop", walk_then_add_route):
        with TestClient(app) as client:
            _preflight(client, "/items/1")
            _preflight(client, "/items/1")

    assert not new_routes
    resources = [span.resource for span in test_spans.filter_spans(name="starlette.request")]
    assert resources[-1] == "OPTIONS /items/{item_id}"


def test_cors_preflight_route_match_not_cached_for_instance_matches(tracer, test_spans, count_route_walks):
    """A matches() set on a route instance may read any part of the scope, so its results are never cached."""
    from starlette.routing import Match

    async def handler(request):
        return PlainTextResponse("ok")

    header_route = Route("/v2/{item_id}", endpoint=handler)
    stock_matches = header_route.matches

    def header_matches(scope):
        match, child_scope = stock_matches(scope)
        if (b"x-version", b"2") not in scope.get("headers", []):
            return Match.NONE, {}
        return match, child_scope

    header_route.matches = header_matches
    app = _cors_app([header_route, Route("/{item_id}/{rest:path}", handler)])

    with TestClient(app) as client:
        _preflight(client, "/v2/1", **{"x-version": "2"})
        _preflight(client, "/v2/1")

    assert count_route_walks == ["/v2/1", "/v2/1", "/v2/1", "/v2/1"]
    resources = [span.resource for span in test_spans.filter_spans(name="starlette.request")]
    assert resources == ["OPTIONS /v2/{item_id}", "OPTIONS /{item_id}/{rest:path}"]


def test_cors_preflight_route_match_cache_sees_reordered_routes(tracer, test_spans):
    """Reordering or replacing routes in place, without changing their number, invalidates the cache."""

    async def handler(request):
        return PlainTextResponse("ok")

    app = _cors_app([Route("/{rest:path}", endpoint=handler), Route("/items/{item_id}", endpoint=handler)])

    with TestClient(app) as client:
        _preflight(client, "/items/1")
        app.router.routes.reverse()
        _preflight(client, "/items/1")
        app.router.routes[0] = Route("/items/{other_id}", endpoint=handler)
        _preflight(client, "/items/1")

    resources = [span.resource for span in test_spans.filter_spans(name="starlette.request")]
    assert resources == ["OPTIONS /{rest:path}", "OPTIONS /items/{item_id}", "OPTIONS /items/{other_id}"]


def test_cors_preflight_route_match_cache_does_not_keep_app_alive(tracer, test_spans):
    """The cache must not keep an app alive through routes whose endpoints refer back to the app."""
    import gc
    import weakref

    import ddtrace.contrib.internal.starlette.patch as starlette_patch_module

    def make_app():
        async def describe_app(request):
            # Refers to the app, like FastAPI's documentation endpoints do.
            return PlainTextResponse(type(app).__name__)

        app = _cors_app([Route("/about", endpoint=describe_app)])
        return app

    app = make_app()
    with TestClient(app) as client:
        _preflight(client, "/missing")
    assert app in starlette_patch_module._route_match_caches

    app_ref = weakref.ref(app)
    del app, client
    gc.collect()
    assert app_ref() is None


def test_cors_preflight_route_match_cache_does_not_keep_app_alive_through_custom_matches(tracer, test_spans):
    """A matches() that refers back to the app must not keep it alive, even though caching is off for the app."""
    import gc
    import weakref

    import ddtrace.contrib.internal.starlette.patch as starlette_patch_module

    def make_app():
        async def describe_app(request):
            return PlainTextResponse(type(app).__name__)

        route = Route("/about", endpoint=describe_app)
        # Holds the bound matcher, so also the route, its endpoint and the app.
        stock_matches = route.matches
        route.matches = lambda scope: stock_matches(scope)
        app = _cors_app([route])
        return app

    app = make_app()
    with TestClient(app) as client:
        _preflight(client, "/about")
    assert app in starlette_patch_module._route_match_caches

    app_ref = weakref.ref(app)
    del app, client
    gc.collect()
    assert app_ref() is None


def test_cors_preflight_route_match_not_validated_when_caching_is_off(tracer, test_spans, count_route_walks):
    """An app whose results are never cached only pays for the route walk, not for cache validation."""
    from unittest import mock

    import ddtrace.contrib.internal.starlette.patch as starlette_patch_module

    class CustomRoute(Route):
        def matches(self, scope):
            return super().matches(scope)

    async def handler(request):
        return PlainTextResponse("ok")

    app = _cors_app([CustomRoute("/items/{item_id}", endpoint=handler)])

    with mock.patch.object(
        starlette_patch_module._RouteMatchCache, "is_valid_for", side_effect=AssertionError("validated")
    ) as is_valid_for:
        with TestClient(app) as client:
            _preflight(client, "/items/1")

    assert is_valid_for.call_count == 0
    assert count_route_walks == ["/items/1", "/items/1"]
    resources = [span.resource for span in test_spans.filter_spans(name="starlette.request")]
    assert resources == ["OPTIONS /items/{item_id}"]


def test_cors_preflight_route_match_cache_is_bounded(tracer, test_spans):
    """The cache keeps at most _ROUTE_MATCH_CACHE_MAXSIZE entries per app."""
    from unittest import mock

    import ddtrace.contrib.internal.starlette.patch as starlette_patch_module

    async def handler(request):
        return PlainTextResponse("ok")

    app = _cors_app([Route("/users/{user_id}", endpoint=handler)])

    with mock.patch.object(starlette_patch_module, "_ROUTE_MATCH_CACHE_MAXSIZE", 3):
        with TestClient(app) as client:
            for user_id in range(10):
                _preflight(client, f"/users/{user_id}")

    cached_paths = [key[2] for key in starlette_patch_module._route_match_caches[app].results]
    assert cached_paths == ["/users/7", "/users/8", "/users/9"]
    resources = {span.resource for span in test_spans.filter_spans(name="starlette.request")}
    assert resources == {"OPTIONS /users/{user_id}"}


def test_cors_preflight_route_match_cache_hit_skips_later_routes(tracer, test_spans, count_route_walks):
    """A cached full match only checks the routes up to the one that matched, not every route."""

    class CountingRoutes(list):
        iterations = 0

        def __iter__(self):
            CountingRoutes.iterations += 1
            return super().__iter__()

    async def handler(request):
        return PlainTextResponse("ok")

    # The first route accepts OPTIONS, so the preflight fully matches it and the walk stops there.
    routes = [Route("/users/{user_id}", endpoint=handler, methods=["GET", "OPTIONS"])]
    routes += [Route(f"/other{i}/{{item_id}}", endpoint=handler) for i in range(1000)]
    app = _cors_app(routes)

    with TestClient(app) as client:
        _preflight(client, "/users/1")
        app.router.routes = CountingRoutes(app.router.routes)
        _preflight(client, "/users/1")
        _preflight(client, "/users/1")

    assert count_route_walks == ["/users/1"]
    assert CountingRoutes.iterations == 0
    resources = [span.resource for span in test_spans.filter_spans(name="starlette.request")]
    assert resources == ["OPTIONS /users/{user_id}"] * 3


def test_cors_preflight_route_match_cache_sees_matches_installed_after_warm_hit(tracer, test_spans, count_route_walks):
    """A header-dependent matches() installed on a route after a result was cached must not serve the old result."""
    from starlette.routing import Match

    async def handler(request):
        return PlainTextResponse("ok")

    item_route = Route("/items/{item_id}", endpoint=handler)
    app = _cors_app([item_route, Route("/{rest:path}", handler)])

    with TestClient(app) as client:
        _preflight(client, "/items/1")
        _preflight(client, "/items/1")
        assert count_route_walks == ["/items/1"]

        stock_matches = item_route.matches

        def header_matches(scope):
            match, child_scope = stock_matches(scope)
            if (b"x-version", b"2") not in scope.get("headers", []):
                return Match.NONE, {}
            return match, child_scope

        item_route.matches = header_matches
        _preflight(client, "/items/1")

    resources = [span.resource for span in test_spans.filter_spans(name="starlette.request")]
    assert resources == ["OPTIONS /items/{item_id}"] * 2 + ["OPTIONS /{rest:path}"]


@pytest.mark.parametrize("warm_first", [False, True])
def test_cors_preflight_route_match_not_cached_for_wrapt_wrapped_matches(tracer, test_spans, warm_first):
    """A wrapt wrapper around the stock matches() is a custom matcher, before or after a result was cached."""
    from starlette.routing import Match
    import wrapt

    def header_matches(wrapped, instance, args, kwargs):
        if (b"x-version", b"2") not in args[0].get("headers", []):
            return Match.NONE, {}
        return wrapped(*args, **kwargs)

    async def handler(request):
        return PlainTextResponse("ok")

    item_route = Route("/items/{item_id}", endpoint=handler)
    app = _cors_app([item_route, Route("/{rest:path}", handler)])

    with TestClient(app) as client:
        if warm_first:
            _preflight(client, "/items/1")
        item_route.matches = wrapt.FunctionWrapper(item_route.matches, header_matches)
        _preflight(client, "/items/1", **{"x-version": "2"})
        _preflight(client, "/items/1")

    resources = [span.resource for span in test_spans.filter_spans(name="starlette.request")]
    assert resources[-2:] == ["OPTIONS /items/{item_id}", "OPTIONS /{rest:path}"]


def test_cors_preflight_route_match_cache_sees_routes_after_early_match(tracer, test_spans):
    """Routes added after the matched route keep the cached match, and still reach paths they match."""

    async def handler(request):
        return PlainTextResponse("ok")

    app = _cors_app([Route("/users/{user_id}", endpoint=handler, methods=["GET", "OPTIONS"])])

    with TestClient(app) as client:
        _preflight(client, "/users/1")
        _preflight(client, "/items/1")
        app.router.routes.append(Route("/{rest:path}", endpoint=handler, methods=["GET", "OPTIONS"]))
        _preflight(client, "/users/1")
        _preflight(client, "/items/1")

    resources = [span.resource for span in test_spans.filter_spans(name="starlette.request")]
    assert resources == [
        "OPTIONS /users/{user_id}",
        "OPTIONS /items/1",
        "OPTIONS /users/{user_id}",
        "OPTIONS /{rest:path}",
    ]


def test_cors_preflight_route_match_cache_partial_match_sees_later_full_match(tracer, test_spans):
    """A partial match is not final: a full match added after it wins, as it does in Starlette's router."""

    async def handler(request):
        return PlainTextResponse("ok")

    app = _cors_app([Route("/users/{user_id}", endpoint=handler)])

    with TestClient(app) as client:
        _preflight(client, "/users/1")
        app.router.routes.append(Route("/{rest:path}", endpoint=handler, methods=["GET", "OPTIONS"]))
        _preflight(client, "/users/1")

    resources = [span.resource for span in test_spans.filter_spans(name="starlette.request")]
    assert resources == ["OPTIONS /users/{user_id}", "OPTIONS /{rest:path}"]


def test_cors_preflight_route_match_not_cached_for_class_matches_replaced_after_patch(
    tracer, test_spans, count_route_walks
):
    """Replacing Route.matches on the class after ddtrace is imported turns caching off."""
    from unittest import mock

    from starlette.routing import Match

    stock_matches = Route.matches

    def header_matches(self, scope):
        match, child_scope = stock_matches(self, scope)
        if self.path == "/items/{item_id}" and (b"x-version", b"2") not in scope.get("headers", []):
            return Match.NONE, {}
        return match, child_scope

    async def handler(request):
        return PlainTextResponse("ok")

    app = _cors_app([Route("/items/{item_id}", endpoint=handler), Route("/{rest:path}", endpoint=handler)])

    with mock.patch.object(Route, "matches", header_matches):
        with TestClient(app) as client:
            _preflight(client, "/items/1", **{"x-version": "2"})
            _preflight(client, "/items/1")

    resources = [span.resource for span in test_spans.filter_spans(name="starlette.request")]
    assert resources == ["OPTIONS /items/{item_id}", "OPTIONS /{rest:path}"]
    assert count_route_walks == ["/items/1", "/items/1", "/items/1", "/items/1"]


def test_route_match_cache_rejects_wrapped_stock_matches():
    """A wrapper that copies the stock function's name and module is not treated as the stock matcher."""
    import functools

    import ddtrace.contrib.internal.starlette.patch as starlette_patch_module

    stock_matches = Route.matches

    @functools.wraps(stock_matches)
    def wrapped_matches(self, scope):
        return stock_matches(self, scope)

    assert starlette_patch_module._is_stock_matches(stock_matches, "starlette.routing")
    assert not starlette_patch_module._is_stock_matches(wrapped_matches, "starlette.routing")
    assert not starlette_patch_module._is_stock_matches(lambda self, scope: None, "starlette.routing")


@pytest.mark.subprocess(env=OTEL_SERVER_ENV, ddtrace_run=True)
def test_otel_semantics_server_span_attributes():
    from starlette.applications import Starlette
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from tests.contrib.otel_http_server import TEST_HEADERS
    from tests.contrib.otel_http_server import assert_otel_server_span
    from tests.contrib.otel_http_server import with_peer_address
    from tests.utils import TracerSpanContainer
    from tests.utils import scoped_tracer

    async def ok(request):
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/users/{user_id:int}", endpoint=ok)])

    with scoped_tracer() as tracer:
        spans = TracerSpanContainer(tracer)
        with TestClient(with_peer_address(app)) as client:
            response = client.get("/users/42?q=1", headers=TEST_HEADERS)
            assert response.status_code == 200
            span = next(span for span in spans.get_spans() if span.name == "starlette.request")
            assert_otel_server_span(
                span,
                method="GET",
                status=200,
                path="/users/42",
                query="q=1",
                route="/users/{user_id:int}",
                resource="GET /users/{user_id:int}",
            )
