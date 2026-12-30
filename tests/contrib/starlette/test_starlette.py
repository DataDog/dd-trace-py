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


class _Forward:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        await self.app(scope["original_scope"], receive, send)


class _RoutingMiddleware:
    """Routes the request with its own Router, then passes the original scope on, like connexion."""

    def __init__(self, app, mount_paths):
        from starlette.routing import Mount
        from starlette.routing import Router

        routes = [Route("/items/{item_id:int}", endpoint=_Forward(app))]
        for path in reversed(mount_paths):
            routes = [Mount(path, routes=routes)]
        self.router = Router(routes=routes)

    async def __call__(self, scope, receive, send):
        scope["original_scope"] = dict(scope)
        await self.router(scope, receive, send)


def _items_app(mount_path, routing_middleware):
    from starlette.middleware import Middleware
    from starlette.routing import Mount

    async def item(request):
        return PlainTextResponse("ok")

    return Starlette(
        routes=[Mount(mount_path, routes=[Route("/items/{item_id:int}", endpoint=item)])],
        middleware=[Middleware(_RoutingMiddleware, mount_paths=[mount_path])] if routing_middleware else [],
    )


@pytest.mark.parametrize("mount_path", ["/api", ""])
def test_resource_with_same_mount_in_each_router(tracer, test_spans, mount_path):
    """A request that is routed again by another Router with the same Mount, as connexion does
    with one Router per middleware, must have the mount path in its resource only once.
    """
    with TestClient(_items_app(mount_path, routing_middleware=True)) as client:
        r = client.get(mount_path + "/items/1")

    assert r.status_code == 200
    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.resource == "GET " + mount_path + "/items/{item_id:int}"
    assert request_span.get_tag("http.route") == mount_path + "/items/{item_id:int}"


def test_resource_with_same_route_in_each_router(tracer, test_spans):
    """Routing again without any Mount doesn't repeat the route path either."""
    from starlette.middleware import Middleware

    async def item(request):
        return PlainTextResponse("ok")

    app = Starlette(
        routes=[Route("/items/{item_id:int}", endpoint=item)],
        middleware=[Middleware(_RoutingMiddleware, mount_paths=[])],
    )
    with TestClient(app) as client:
        r = client.get("/items/1")

    assert r.status_code == 200
    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.resource == "GET /items/{item_id:int}"
    assert request_span.get_tag("http.route") == "/items/{item_id:int}"


@pytest.mark.parametrize("outer_paths", [[""], ["/v1", ""], ["", ""]])
def test_resource_with_router_per_middleware_in_sub_app(tracer, test_spans, outer_paths):
    """Routing again inside a sub-application reached through other mounts gives the same
    resources as routing once.
    """
    from starlette.routing import Mount

    resources = []
    for routing_middleware in (False, True):
        app = _items_app("", routing_middleware)
        for path in reversed(outer_paths):
            app = Starlette(routes=[Mount(path, app)])
        with TestClient(app) as client:
            assert client.get("".join(outer_paths) + "/items/1").status_code == 200
        resources.append([s.resource for s in test_spans.filter_spans(name="starlette.request")])
        test_spans.reset()

    assert resources[0][0] == "GET " + "".join(outer_paths) + "/items/{item_id:int}"
    assert resources[1] == resources[0]


@pytest.mark.parametrize("depth", [2, 3])
def test_resource_with_router_per_middleware_over_empty_mounted_sub_apps(tracer, test_spans, depth):
    """Routing again through several Mount("") levels, each a sub-application of its own,
    gives the same resources as routing once.
    """
    from starlette.middleware import Middleware
    from starlette.routing import Mount

    async def item(request):
        return PlainTextResponse("ok")

    resources = []
    for routing_middleware in (False, True):
        app = Starlette(routes=[Route("/items/{item_id:int}", endpoint=item)])
        for level in range(depth):
            middleware = []
            if routing_middleware and level == depth - 1:
                middleware = [Middleware(_RoutingMiddleware, mount_paths=[""] * depth)]
            app = Starlette(routes=[Mount("", app)], middleware=middleware)
        with TestClient(app) as client:
            assert client.get("/items/1").status_code == 200
        resources.append([s.resource for s in test_spans.filter_spans(name="starlette.request")])
        test_spans.reset()

    assert resources[0] == ["GET /items/{item_id:int}"] * (depth + 1)
    assert resources[1] == resources[0]


def test_resource_with_nested_empty_mounts(tracer, test_spans):
    """Sub-applications nested in Mount("") have the same path and root_path, but each is a
    routing level of its own, so every request span still gets the route template.
    """
    from starlette.routing import Mount

    async def user(request):
        return PlainTextResponse("ok")

    inner = Starlette(routes=[Route("/users/{user_id}", endpoint=user)])
    middle = Starlette(routes=[Mount("", inner)])
    app = Starlette(routes=[Mount("", middle)])

    with TestClient(app) as client:
        r = client.get("/users/123")

    assert r.status_code == 200
    request_spans = list(test_spans.filter_spans(name="starlette.request"))
    assert len(request_spans) == 3
    for span in request_spans:
        assert span.resource == "GET /users/{user_id}"


@pytest.mark.parametrize("copy_scope", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
def test_resource_with_route_endpoint_router_over_empty_mount(tracer, test_spans, wrapped, copy_scope):
    """A Mount("") reached through a route whose endpoint is a Router is nested in that route,
    so the route keeps its path although it is in a Mount("") too, also when both mounts are
    wrapped in another Mount("") or the Router gets a copy of the scope.
    """
    from starlette.routing import Mount
    from starlette.routing import Router

    async def hello(scope, receive, send):
        await PlainTextResponse("hello")(scope, receive, send)

    def wrap(route):
        return Mount("", routes=[route]) if wrapped else route

    class CopyScope:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            await self.app(dict(scope), receive, send)

    endpoint = Router(routes=[wrap(Mount("", app=hello))])
    if copy_scope:
        endpoint = CopyScope(endpoint)
    app = Starlette(routes=[wrap(Mount("", routes=[Route("/hello/{name}", endpoint=endpoint)]))])

    with TestClient(app) as client:
        r = client.get("/hello/x")

    assert r.status_code == 200
    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.resource == "GET /hello/{name}"
    assert request_span.get_tag("http.route") == "/hello/{name}"


def test_resource_with_route_endpoint_router_over_short_circuited_mount(tracer, test_spans):
    """A nested Mount("") with the same routes as the one around the route is still nested in
    it when its middleware responds before reaching those routes.
    """
    import inspect

    from starlette.middleware import Middleware
    from starlette.routing import Mount
    from starlette.routing import Router

    if "middleware" not in inspect.signature(Mount).parameters:
        pytest.skip("this Starlette version doesn't support middleware on a Mount")

    async def hello(request):
        return PlainTextResponse("hello")

    class Respond:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] == "http":
                await PlainTextResponse("responded")(scope, receive, send)
            else:
                await self.app(scope, receive, send)

    endpoint = Router(
        routes=[Mount("", routes=[Route("/hello/{name}", endpoint=hello)], middleware=[Middleware(Respond)])]
    )
    app = Starlette(routes=[Mount("", routes=[Route("/hello/{name}", endpoint=endpoint)])])

    with TestClient(app) as client:
        r = client.get("/hello/x")

    assert r.status_code == 200
    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.resource == "GET /hello/{name}"
    assert request_span.get_tag("http.route") == "/hello/{name}"


@pytest.mark.parametrize("mount_path", ["", "/api"])
def test_resource_with_route_shared_by_two_routers(tracer, test_spans, mount_path):
    """When the request is routed again through another Mount with the same Route object, the
    route records its path again for the new routing pass.
    """
    from starlette.middleware import Middleware
    from starlette.routing import Mount
    from starlette.routing import Router

    async def item(request):
        return PlainTextResponse("ok")

    routes = [Route("/items/{item_id:int}", endpoint=item)]

    class SharedRoutesMiddleware:
        """Handles the request with its own Mount over the shared routes, then passes it on."""

        def __init__(self, app):
            self.app = app
            self.router = Router(routes=[Mount(mount_path, routes=routes)])

        async def __call__(self, scope, receive, send):
            async def discard(message):
                pass

            if scope["type"] == "http":
                await self.router(dict(scope), receive, discard)
            await self.app(scope, receive, send)

    app = Starlette(routes=[Mount(mount_path, routes=routes)], middleware=[Middleware(SharedRoutesMiddleware)])

    with TestClient(app) as client:
        r = client.get(mount_path + "/items/1")

    assert r.status_code == 200
    request_span = next(test_spans.filter_spans(name="starlette.request"))
    assert request_span.resource == "GET " + mount_path + "/items/{item_id:int}"
    assert request_span.get_tag("http.route") == mount_path + "/items/{item_id:int}"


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
