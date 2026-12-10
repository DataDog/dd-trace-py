import contextlib
import functools
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import os
import threading

import pytest
import responses
import snowflake.connector

from ddtrace.contrib.internal.snowflake.patch import get_version
from ddtrace.contrib.internal.snowflake.patch import patch
from ddtrace.contrib.internal.snowflake.patch import unpatch
from ddtrace.internal.utils.version import parse_version
from tests.utils import override_config
from tests.utils import snapshot


class _ProxyMock:
    """Serve mocked Snowflake responses as an HTTP proxy.

    snowflake-connector-python 5.x sends HTTP from its native core, so responses cannot intercept it. The
    connection is pointed at this proxy over plain HTTP, keeping the mock account host and port in span tags.
    """

    def __init__(self):
        self._responses = {}
        self._server = None

    @property
    def port(self):
        if self._server is None:
            mock = self

            class Handler(BaseHTTPRequestHandler):
                def do_POST(self):
                    self.rfile.read(int(self.headers.get("Content-Length", 0)))
                    url = self.path.split("?", 1)[0].replace("http://", "https://", 1)
                    queued = mock._responses.get(url)
                    if queued:
                        body, status, content_type = queued.pop(0) if len(queued) > 1 else queued[0]
                    else:
                        body, status, content_type = json.dumps({"success": True, "data": {}}), 200, "application/json"
                    payload = body.encode()
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

                do_GET = do_POST

                def log_message(self, *args):
                    pass

            self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self._server.server_address[1]

    def add(self, method, url, body, status, content_type):
        self._responses.setdefault(url, []).append((body, status, content_type))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._responses.clear()

    def activate(self, func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            with self:
                return func(*args, **kwargs)

        return wrapper


SNOWFLAKE_VERSION = parse_version(get_version())
if SNOWFLAKE_VERSION >= (5, 0, 0):
    req_mock = _ProxyMock()
elif SNOWFLAKE_VERSION >= (2, 3, 0):
    req_mock = responses.RequestsMock(target="snowflake.connector.vendored.requests.adapters.HTTPAdapter.send")
else:
    req_mock = responses.RequestsMock(target="snowflake.connector.network.HTTPAdapter.send")


SNOWFLAKE_TYPES = {
    "TEXT": {
        "type": "TEXT",
        "name": "current_version",
        "length": None,
        "precision": None,
        "scale": None,
        "nullable": False,
    }
}


def add_snowflake_response(
    url, method=responses.POST, data=None, success=True, status=200, content_type="application/json"
):
    body = {
        # 5.x parses code as a string error code.
        "code": None if SNOWFLAKE_VERSION >= (5, 0, 0) else status,
        "success": success,
    }
    if data is not None:
        body["data"] = data

    return req_mock.add(method, url, body=json.dumps(body), status=status, content_type=content_type)


def add_snowflake_query_response(rowtype, rows, total=None):
    if total is None:
        total = len(rows)
    data = {
        "queryResultFormat": "json",
        "rowtype": [SNOWFLAKE_TYPES[t] for t in rowtype],
        "rowset": rows,
        "total": total,
        "statementTypeId": 4096,  # SELECT: 5.x reports rowcount from total only for known statement types
        "queryId": "mocksfqid-29244a72-90a0-4309-9168-9dcf67721f6d",
    }

    add_snowflake_response(url="https://mock-account.snowflakecomputing.com:443/queries/v1/query-request", data=data)


@contextlib.contextmanager
def _client():
    patch()
    with req_mock:
        add_snowflake_response(
            "https://mock-account.snowflakecomputing.com:443/session/v1/login-request",
            data={
                "token": "mock-token",
                "masterToken": "mock-master-token",
                "id_token": "mock-id-token",
                "sessionId": 1234,
                "sessionInfo": {
                    "databaseName": "mock-db-name",
                    "schemaName": "mock-schema-name",
                    "warehouseName": "mock-warehouse-name",
                    "roleName": "mock-role-name",
                },
            },
        )
        kwargs = {}
        if isinstance(req_mock, _ProxyMock):
            kwargs = dict(
                protocol="http",
                port=443,
                proxy_host="127.0.0.1",
                proxy_port=req_mock.port,
                enable_server_session_keep_alive_auto_detection=False,
            )
        ctx = snowflake.connector.connect(user="mock-user", password="mock-password", account="mock-account", **kwargs)
    try:
        yield ctx
    finally:
        ctx.close()
        unpatch()


@pytest.fixture
def client():
    with _client() as ctx:
        yield ctx


@snapshot()
@req_mock.activate
def test_snowflake_fetchone(client):
    add_snowflake_query_response(
        rowtype=["TEXT"],
        rows=[("4.30.2",)],
    )
    with client.cursor() as cur:
        res = cur.execute("select current_version();")
        assert res == cur
        assert cur.fetchone() == ("4.30.2",)


@req_mock.activate
def test_snowflake_execute_accepts_command_keyword(client, test_spans):
    add_snowflake_query_response(
        rowtype=["TEXT"],
        rows=[("4.30.2",)],
    )
    with client.cursor() as cur:
        res = cur.execute(command="select current_version();")
        assert res == cur
        assert cur.fetchone() == ("4.30.2",)

    assert len(test_spans.spans) == 1
    span = test_spans.spans[0]
    assert span.finished
    assert span.resource == "select current_version();"
    assert span.get_metric("db.row_count") == 1
    assert span.get_tag("sfqid") == "mocksfqid-29244a72-90a0-4309-9168-9dcf67721f6d"


@snapshot()
@req_mock.activate
def test_snowflake_settings_override(client):
    add_snowflake_query_response(
        rowtype=["TEXT"],
        rows=[("4.30.2",)],
    )
    with override_config("snowflake", dict(service="my-snowflake-svc")):
        with client.cursor() as cur:
            res = cur.execute("select current_version();")
            assert res == cur
            assert cur.fetchone() == ("4.30.2",)


@pytest.mark.subprocess(env=dict(DD_SNOWFLAKE_SERVICE="env-svc"), err=None)
@snapshot()
def test_snowflake_service_env():
    from tests.contrib.snowflake.test_snowflake import _client
    from tests.contrib.snowflake.test_snowflake import add_snowflake_query_response
    from tests.contrib.snowflake.test_snowflake import req_mock

    with _client() as c:
        with req_mock:
            add_snowflake_query_response(
                rowtype=["TEXT"],
                rows=[("4.30.2",)],
            )

            with c.cursor() as cur:
                res = cur.execute("select current_version();")
                assert res == cur
                assert cur.fetchone() == ("4.30.2",)


@snapshot()
@req_mock.activate
def test_snowflake_commit(client):
    add_snowflake_query_response(rowtype=[], rows=[])
    client.commit()


@snapshot()
@req_mock.activate
def test_snowflake_rollback(client):
    add_snowflake_query_response(rowtype=[], rows=[])
    client.rollback()


@snapshot()
@req_mock.activate
def test_snowflake_fetchall(client):
    add_snowflake_query_response(
        rowtype=["TEXT"],
        rows=[("4.30.2",)],
    )
    with client.cursor() as cur:
        res = cur.execute("select current_version();")
        assert res == cur
        assert cur.fetchall() == [("4.30.2",)]


@snapshot()
@req_mock.activate
def test_snowflake_fetchall_multiple_rows(client):
    add_snowflake_query_response(
        rowtype=["TEXT", "TEXT"],
        rows=[("1a", "1b"), ("2a", "2b")],
    )
    with client.cursor() as cur:
        res = cur.execute("select a, b from t;")
        assert res == cur
        assert cur.fetchall() == [
            ("1a", "1b"),
            ("2a", "2b"),
        ]


@snapshot()
@req_mock.activate
def test_snowflake_executemany_insert(client):
    add_snowflake_query_response(
        rowtype=[],
        rows=[],
        total=2,
    )
    with client.cursor() as cur:
        res = cur.executemany(
            "insert into t (a, b) values (%s, %s);",
            [
                ("1a", "1b"),
                ("2a", "2b"),
            ],
        )
        assert res == cur
        assert res.rowcount == 2


@req_mock.activate
def test_snowflake_executemany_accepts_command_keyword(client):
    add_snowflake_query_response(
        rowtype=[],
        rows=[],
        total=2,
    )
    with client.cursor() as cur:
        res = cur.executemany(
            command="insert into t (a, b) values (%s, %s);",
            seqparams=[
                ("1a", "1b"),
                ("2a", "2b"),
            ],
        )
        assert res == cur
        assert res.rowcount == 2


@pytest.mark.snapshot()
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

from tests.contrib.snowflake.test_snowflake import _client
from tests.contrib.snowflake.test_snowflake import add_snowflake_query_response
from tests.contrib.snowflake.test_snowflake import req_mock
def test_snowflake_service_env():

    with _client() as c:
        with req_mock:
            add_snowflake_query_response(
                rowtype=["TEXT"],
                rows=[("4.30.2",)],
            )

            with c.cursor() as cur:
                res = cur.execute("select current_version();")
                assert res == cur
                assert cur.fetchone() == ("4.30.2",)

if __name__ == "__main__":
    sys.exit(pytest.main(["-x", __file__]))
    """
    env = os.environ.copy()
    if service:
        env["DD_SERVICE"] = service
    if schema:
        env["DD_TRACE_SPAN_ATTRIBUTE_SCHEMA"] = schema
    env["DD_TRACE_REQUESTS_ENABLED"] = "false"
    env["DD_TRACE_BOTOCORE_ENABLED"] = "false"
    # snowflake-connector-python 5.x on Python 3.14 can crash at interpreter exit when its platform-detection
    # probe logs during shutdown (https://github.com/snowflakedb/drivers/issues/1390). Remove once fixed upstream.
    env["SNOWFLAKE_DISABLE_PLATFORM_DETECTION"] = "1"
    out, err, status, _ = ddtrace_run_python_code_in_subprocess(code, env=env)
    assert status == 0, (err.decode(), out.decode())
    assert err == b"", err.decode()
