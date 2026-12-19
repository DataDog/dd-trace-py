import asyncio
from collections.abc import AsyncGenerator
from collections.abc import Generator
from contextlib import contextmanager
import os
from unittest import mock

import asyncpg
import pytest

from ddtrace import config
from ddtrace.contrib.internal.asyncpg.patch import _PROTOCOL_METHODS
from ddtrace.contrib.internal.asyncpg.patch import patch
from ddtrace.contrib.internal.asyncpg.patch import unpatch
from ddtrace.contrib.internal.trace_utils import iswrapped
from ddtrace.ext import db
from ddtrace.internal import core
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.core.events.database import DbQueryEvent
from ddtrace.internal.utils.version import parse_version
from ddtrace.internal.wrapping import get_wrapped as _dd_get_wrapped
from ddtrace.trace import tracer
from tests.contrib.asyncio.utils import AsyncioTestCase
from tests.contrib.config import POSTGRES_CONFIG
from tests.utils import assert_is_not_measured
from tests.utils import override_dbm_config


@pytest.fixture(autouse=True)
def patch_asyncpg() -> Generator[None, None, None]:
    patch()
    yield
    unpatch()


@pytest.fixture
async def patched_conn() -> AsyncGenerator[asyncpg.Connection, None]:
    conn = await asyncpg.connect(
        host=POSTGRES_CONFIG["host"],
        port=POSTGRES_CONFIG["port"],
        user=POSTGRES_CONFIG["user"],
        database=POSTGRES_CONFIG["dbname"],
        password=POSTGRES_CONFIG["password"],
    )
    yield conn
    await conn.close()


@pytest.mark.asyncio
async def test_connect(snapshot_context):
    with snapshot_context():
        conn = await asyncpg.connect(
            host=POSTGRES_CONFIG["host"],
            port=POSTGRES_CONFIG["port"],
            user=POSTGRES_CONFIG["user"],
            database=POSTGRES_CONFIG["dbname"],
            password=POSTGRES_CONFIG["password"],
        )
        await conn.close()

    # Using dsn should result in the same trace
    with snapshot_context():
        conn = await asyncpg.connect(
            dsn="postgresql://%s:%s@%s:%s/%s"
            % (
                POSTGRES_CONFIG["user"],
                POSTGRES_CONFIG["password"],
                POSTGRES_CONFIG["host"],
                POSTGRES_CONFIG["port"],
                POSTGRES_CONFIG["dbname"],
            )
        )
        await conn.close()


@pytest.mark.asyncio
@pytest.mark.snapshot(
    ignores=["meta.error.stack", "meta.error.message", "meta.error.type"]
)  # stack is noisy between releases
async def test_bad_connect():
    with pytest.raises(OSError):
        await asyncpg.connect(
            host="localhost",
            port=POSTGRES_CONFIG["port"] + 1,
        )


@pytest.mark.asyncio
@pytest.mark.snapshot
async def test_connection_methods(patched_conn):
    status = await patched_conn.execute(
        """
        CREATE TEMP TABLE test (id serial PRIMARY KEY, name varchar(12) NOT NULL UNIQUE);
    """
    )
    assert status == "CREATE TABLE"

    status = await patched_conn.executemany(
        """
        INSERT INTO test (name) VALUES ($1), ($2), ($3);
    """,
        [["val1", "val2", "val3"]],
    )
    assert status is None

    records = await patched_conn.fetch("SELECT * FROM test;")
    assert len(records) == 3

    val = await patched_conn.fetchval("SELECT * FROM test LIMIT 1;", column=1)
    assert val == "val1"

    row = await patched_conn.fetchrow("SELECT * FROM test LIMIT 1;")
    assert len(row) == 2
    assert row["name"] == "val1"


@pytest.mark.asyncio
@pytest.mark.snapshot
async def test_select(patched_conn):
    ret = await patched_conn.fetchval("SELECT 1")
    assert ret == 1


@pytest.mark.asyncio
@pytest.mark.snapshot(ignores=["meta.error.stack"])  # stack is noisy between releases
async def test_bad_query(patched_conn):
    with pytest.raises(asyncpg.exceptions.PostgresSyntaxError):
        await patched_conn.execute("malformed; query;dfaskjfd")


@pytest.mark.asyncio
@pytest.mark.snapshot
async def test_cursor(patched_conn):
    await patched_conn.execute(
        """
        CREATE TEMP TABLE test (id serial PRIMARY KEY, name varchar(12) NOT NULL UNIQUE);
    """
    )
    await patched_conn.execute(
        """
        INSERT INTO test (name) VALUES ($1), ($2);
        """,
        "value1",
        "value2",
    )

    records = []
    async with patched_conn.transaction():
        async for r in patched_conn.cursor("SELECT * FROM test;"):
            records.append(r["name"])

    assert records == ["value1", "value2"]


@pytest.mark.asyncio
@pytest.mark.snapshot(ignores=["resource"])
async def test_cursor_manual(patched_conn):
    async with patched_conn.transaction():
        cur = await patched_conn.cursor("SELECT generate_series(0, 100)")
        await cur.forward(10)
        await cur.fetchrow()
        await cur.fetch(5)


@pytest.mark.asyncio
@pytest.mark.snapshot
async def test_parenting(patched_conn):
    with tracer.trace("parent"):
        await patched_conn.execute("SELECT 1")

    with tracer.trace("parent2"):
        c = patched_conn.execute("SELECT 1")
    await c


@pytest.mark.snapshot()
def test_configure_service_name_env_v0(ddtrace_run_python_code_in_subprocess):
    code = """
import asyncio
import sys
import asyncpg
from tests.contrib.config import POSTGRES_CONFIG

async def test():
    conn = await asyncpg.connect(
        host=POSTGRES_CONFIG["host"],
        port=POSTGRES_CONFIG["port"],
        user=POSTGRES_CONFIG["user"],
        database=POSTGRES_CONFIG["dbname"],
        password=POSTGRES_CONFIG["password"],
    )
    await conn.execute("SELECT 1")
    await conn.close()

asyncio.run(test())
    """
    env = os.environ.copy()
    env["DD_ASYNCPG_SERVICE"] = "global-service-name"
    env["DD_TRACE_SPAN_ATTRIBUTE_SCHEMA"] = "v0"
    out, err, status, pid = ddtrace_run_python_code_in_subprocess(code, env=env)
    assert status == 0, err
    assert err == b""


@pytest.mark.snapshot()
def test_configure_service_name_env_v1(ddtrace_run_python_code_in_subprocess):
    code = """
import asyncio
import sys
import asyncpg
from tests.contrib.config import POSTGRES_CONFIG

async def test():
    conn = await asyncpg.connect(
        host=POSTGRES_CONFIG["host"],
        port=POSTGRES_CONFIG["port"],
        user=POSTGRES_CONFIG["user"],
        database=POSTGRES_CONFIG["dbname"],
        password=POSTGRES_CONFIG["password"],
    )
    await conn.execute("SELECT 1")
    await conn.close()

asyncio.run(test())
    """
    env = os.environ.copy()
    env["DD_ASYNCPG_SERVICE"] = "global-service-name"
    env["DD_TRACE_SPAN_ATTRIBUTE_SCHEMA"] = "v1"
    out, err, status, pid = ddtrace_run_python_code_in_subprocess(code, env=env)
    assert status == 0, err
    assert err == b""


@pytest.mark.snapshot()
def test_unspecified_service_name_env_v0(ddtrace_run_python_code_in_subprocess):
    code = """
import asyncio
import sys
import asyncpg
from tests.contrib.config import POSTGRES_CONFIG

async def test():
    conn = await asyncpg.connect(
        host=POSTGRES_CONFIG["host"],
        port=POSTGRES_CONFIG["port"],
        user=POSTGRES_CONFIG["user"],
        database=POSTGRES_CONFIG["dbname"],
        password=POSTGRES_CONFIG["password"],
    )
    await conn.execute("SELECT 1")
    await conn.close()

asyncio.run(test())
    """
    env = os.environ.copy()
    env["DD_TRACE_SPAN_ATTRIBUTE_SCHEMA"] = "v0"
    out, err, status, pid = ddtrace_run_python_code_in_subprocess(code, env=env)
    assert status == 0, err
    assert err == b""


@pytest.mark.snapshot()
def test_unspecified_service_name_env_v1(ddtrace_run_python_code_in_subprocess):
    code = """
import asyncio
import sys
import asyncpg
from tests.contrib.config import POSTGRES_CONFIG

async def test():
    conn = await asyncpg.connect(
        host=POSTGRES_CONFIG["host"],
        port=POSTGRES_CONFIG["port"],
        user=POSTGRES_CONFIG["user"],
        database=POSTGRES_CONFIG["dbname"],
        password=POSTGRES_CONFIG["password"],
    )
    await conn.execute("SELECT 1")
    await conn.close()

asyncio.run(test())
    """
    env = os.environ.copy()
    env["DD_TRACE_SPAN_ATTRIBUTE_SCHEMA"] = "v1"
    out, err, status, pid = ddtrace_run_python_code_in_subprocess(code, env=env)
    assert status == 0, err
    assert err == b""


@pytest.mark.snapshot()
@pytest.mark.parametrize("version", ("v0", "v1"))
def test_span_name_by_schema(ddtrace_run_python_code_in_subprocess, version):
    code = """
import asyncio
import sys
import asyncpg
from tests.contrib.config import POSTGRES_CONFIG

async def test():
    conn = await asyncpg.connect(
        host=POSTGRES_CONFIG["host"],
        port=POSTGRES_CONFIG["port"],
        user=POSTGRES_CONFIG["user"],
        database=POSTGRES_CONFIG["dbname"],
        password=POSTGRES_CONFIG["password"],
    )
    await conn.execute("SELECT 1")
    await conn.close()

asyncio.run(test())
    """
    env = os.environ.copy()
    env["DD_TRACE_SPAN_ATTRIBUTE_SCHEMA"] = version
    out, err, status, pid = ddtrace_run_python_code_in_subprocess(code, env=env)
    assert status == 0, err
    assert err == b""


@pytest.mark.skipif(
    parse_version(getattr(asyncpg, "__version__", "0.0.0")) < (0, 30, 0),
    reason="the custom connect parameter for create_pool requires asyncpg >= 0.30.0",
)
@pytest.mark.snapshot()
@pytest.mark.asyncio
async def test_pool_custom_connect():
    """
    Test that if someone uses a custom connect parameter when creating a pool,
    the tracer doesn't cause a _TracedConnection error or throw any other errors
    The connect option was introduced in 0.30.0
    """
    database_url = (
        f"postgresql://{POSTGRES_CONFIG['user']}:{POSTGRES_CONFIG['password']}"
        f"@{POSTGRES_CONFIG['host']}:{POSTGRES_CONFIG['port']}/{POSTGRES_CONFIG['dbname']}"
    )

    try:
        # The default is 10 connection pools so the integration will create 10 spans in the snapshot
        pool = await asyncpg.create_pool(database_url, connect=asyncpg.connect)

        async with pool.acquire() as conn:
            result = await conn.fetchval("SELECT 1")
            assert result == 1

        await pool.close()
    except Exception as err:
        raise err

    assert True


@pytest.mark.snapshot()
@pytest.mark.asyncio
async def test_pool_without_custom_connect():
    """
    Test that create_pool without the connect option still works
    """
    database_url = (
        f"postgresql://{POSTGRES_CONFIG['user']}:{POSTGRES_CONFIG['password']}"
        f"@{POSTGRES_CONFIG['host']}:{POSTGRES_CONFIG['port']}/{POSTGRES_CONFIG['dbname']}"
    )

    try:
        # The default is 10 connection pools so the integration will create 10 spans in the snapshot
        pool = await asyncpg.create_pool(database_url)

        async with pool.acquire() as conn:
            result = await conn.fetchval("SELECT 1")
            assert result == 1

        await pool.close()
    except Exception as err:
        raise err

    assert True


def test_patch_unpatch_asyncpg():
    assert iswrapped(asyncpg.connect)
    assert iswrapped(asyncpg.protocol.Protocol.execute)
    assert iswrapped(asyncpg.protocol.Protocol.bind_execute)
    assert iswrapped(asyncpg.protocol.Protocol.query)
    assert iswrapped(asyncpg.protocol.Protocol.bind_execute_many)
    assert iswrapped(asyncpg.protocol.Protocol.bind)
    assert iswrapped(asyncpg.connection.Connection.reset)
    unpatch()
    assert not iswrapped(asyncpg.connect)
    assert not iswrapped(asyncpg.protocol.Protocol.execute)
    assert not iswrapped(asyncpg.protocol.Protocol.bind_execute)
    assert not iswrapped(asyncpg.protocol.Protocol.query)
    assert not iswrapped(asyncpg.protocol.Protocol.bind_execute_many)
    assert not iswrapped(asyncpg.protocol.Protocol.bind)
    assert not iswrapped(asyncpg.connection.Connection.reset)


def test_unpatch_removes_method_shadow():
    # Regression: unpatch must not leave Cython descriptor shadows in Protocol.__dict__.
    # unwrap() used setattr which placed the BaseProtocol descriptor directly into
    # Protocol.__dict__, causing a subsequent patch() call to re-wrap the shadow instead
    # of resolving the method naturally via MRO.
    for method in _PROTOCOL_METHODS:
        assert method in asyncpg.protocol.Protocol.__dict__

    unpatch()

    for method in _PROTOCOL_METHODS:
        assert method not in asyncpg.protocol.Protocol.__dict__, (
            f"Protocol.__dict__ has residual shadow for '{method}' after unpatch; "
            "re-patching will wrap the shadow instead of the natural MRO method"
        )


def test_patch_unpatch_patch_cycle():
    # Regression: patch/unpatch/patch must produce correctly wrapped Protocol methods
    # without double-wrapping.
    unpatch()
    patch()

    for method in _PROTOCOL_METHODS:
        assert iswrapped(asyncpg.protocol.Protocol, method), (
            f"Protocol.{method} not wrapped after patch/unpatch/patch cycle"
        )
        wrapper = asyncpg.protocol.Protocol.__dict__[method]
        wrapped = getattr(wrapper, "__wrapped__", None) or _dd_get_wrapped(wrapper)
        assert wrapped is not None
        assert not iswrapped(wrapped), f"Protocol.{method} is double-wrapped after patch/unpatch/patch cycle"


@pytest.mark.asyncio
async def test_execute_after_patch_unpatch_patch():
    # Regression: executing a query must succeed after patch/unpatch/patch.
    unpatch()
    patch()

    conn = await asyncpg.connect(
        host=POSTGRES_CONFIG["host"],
        port=POSTGRES_CONFIG["port"],
        user=POSTGRES_CONFIG["user"],
        database=POSTGRES_CONFIG["dbname"],
        password=POSTGRES_CONFIG["password"],
    )
    try:
        await conn.execute("SELECT 1")
    finally:
        await conn.close()


class AsyncPgTestCase(AsyncioTestCase):
    conn = None

    async def _get_conn(self):
        if not self.conn:
            self.conn = await asyncpg.connect(
                host=POSTGRES_CONFIG["host"],
                port=POSTGRES_CONFIG["port"],
                user=POSTGRES_CONFIG["user"],
                database=POSTGRES_CONFIG["dbname"],
                password=POSTGRES_CONFIG["password"],
            )
            assert not self.conn.is_closed()
        return self.conn

    def setUp(self):
        super().setUp()
        self.conn = None
        patch()

    async def asyncTearDown(self):
        await super().asyncTearDown()
        if self.conn and not self.conn.is_closed():
            await self.conn.close()

        unpatch()

    @AsyncioTestCase.run_in_subprocess(env_overrides=dict(DD_DBM_PROPAGATION_MODE="full"))
    async def test_asyncpg_dbm_propagation_enabled(self):
        conn = await self._get_conn()

        await conn.execute("SELECT 1")
        spans = self.get_spans()
        assert len(spans) == 2, f"Expected 2 spans, got {spans}"
        conn_span, query_span = spans
        assert conn_span.name == "postgres.connect"
        assert query_span.name == "postgres.query"

        assert query_span.get_tag("_dd.dbm_trace_injected") == "true"

    @AsyncioTestCase.run_in_subprocess(
        env_overrides=dict(
            DD_DBM_PROPAGATION_MODE="service",
            DD_SERVICE="orders-app",
            DD_ENV="staging",
            DD_VERSION="v7343437-d7ac743",
        )
    )
    async def test_asyncpg_dbm_propagation_comment_with_global_service_name_configured(self):
        """tests if dbm comment is set in postgres"""
        db_name = POSTGRES_CONFIG["dbname"]
        conn = await self._get_conn()

        def mock_func(args, kwargs, sql_pos, sql_kw, sql_with_dbm_tags):
            return args, kwargs

        with mock.patch(
            "ddtrace.propagation._database_monitoring.set_argument_value", side_effect=mock_func
        ) as patched:
            # test string queries
            create_table_query = """
                CREATE TABLE IF NOT EXISTS my_table(
                    my_column text PRIMARY KEY
                )
            """

            await conn.execute(create_table_query)
            dbm_comment = (
                f"/*dddb='{db_name}',dddbs='postgres',dde='staging',ddh='127.0.0.1',ddps='orders-app',"
                "ddpv='v7343437-d7ac743'*/ "
            )
            assert patched.call_args_list[0][0][4] == dbm_comment + create_table_query, (
                f"Expected: {dbm_comment + create_table_query},\nActual: {patched.call_args_list[0][0][4]}"
            )

    @AsyncioTestCase.run_in_subprocess(
        env_overrides=dict(
            DD_DBM_PROPAGATION_MODE="service",
            DD_SERVICE="orders-app",
            DD_ENV="staging",
            DD_VERSION="v7343437-d7ac743",
            DD_ASYNCPG_SERVICE="service-name-override",
        )
    )
    async def test_asyncpg_dbm_propagation_comment_integration_service_name_override(self):
        """tests if dbm comment is set in postgres"""
        db_name = POSTGRES_CONFIG["dbname"]
        conn = await self._get_conn()

        def mock_func(args, kwargs, sql_pos, sql_kw, sql_with_dbm_tags):
            return args, kwargs

        with mock.patch(
            "ddtrace.propagation._database_monitoring.set_argument_value", side_effect=mock_func
        ) as patched:
            # test string queries
            create_table_query = """
                CREATE TABLE IF NOT EXISTS my_table(
                    my_column text PRIMARY KEY
                )
            """

            await conn.execute(create_table_query)
            dbm_comment = (
                f"/*dddb='{db_name}',dddbs='service-name-override',dde='staging',ddh='127.0.0.1',ddps='orders-app',"
                "ddpv='v7343437-d7ac743'*/ "
            )
            assert patched.call_args_list[0][0][4] == dbm_comment + create_table_query, (
                f"Expected: {dbm_comment + create_table_query},\nActual: {patched.call_args_list[0][0][4]}"
            )

    @AsyncioTestCase.run_in_subprocess(
        env_overrides=dict(
            DD_DBM_PROPAGATION_MODE="service",
            DD_SERVICE="orders-app",
            DD_ENV="staging",
            DD_VERSION="v7343437-d7ac743",
            DD_TRACE_PEER_SERVICE_DEFAULTS_ENABLED="True",
        )
    )
    async def test_asyncpg_dbm_propagation_comment_peer_service_enabled(self):
        """tests if dbm comment is set in postgres"""
        db_name = POSTGRES_CONFIG["dbname"]
        conn = await self._get_conn()

        def mock_func(args, kwargs, sql_pos, sql_kw, sql_with_dbm_tags):
            return args, kwargs

        with mock.patch(
            "ddtrace.propagation._database_monitoring.set_argument_value", side_effect=mock_func
        ) as patched:
            # test string queries
            create_table_query = """
                CREATE TABLE IF NOT EXISTS my_table(
                    my_column text PRIMARY KEY
                )
            """

            await conn.execute(create_table_query)
            dbm_comment = (
                f"/*dddb='{db_name}',dddbs='{db_name}',dde='staging',ddh='127.0.0.1',ddps='orders-app',"
                "ddpv='v7343437-d7ac743'*/ "
            )
            assert patched.call_args_list[0][0][4] == dbm_comment + create_table_query, (
                f"Expected: {dbm_comment + create_table_query},\nActual: {patched.call_args_list[0][0][4]}"
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("custom_class", [False, True])
async def test_native_connection_identity(custom_class, test_spans):
    class CustomConnection(asyncpg.Connection):
        pass

    connection_class = CustomConnection if custom_class else asyncpg.Connection
    conn = await asyncpg.connect(
        host=POSTGRES_CONFIG["host"],
        port=POSTGRES_CONFIG["port"],
        user=POSTGRES_CONFIG["user"],
        password=POSTGRES_CONFIG["password"],
        database=POSTGRES_CONFIG["dbname"],
        **({"connection_class": connection_class} if custom_class else {}),
    )
    try:
        assert type(conn) is connection_class
        assert await conn.fetchval("SELECT 1") == 1
    finally:
        await conn.close()
    assert [span.name for span in test_spans.get_spans()] == ["postgres.connect", "postgres.query"]


@pytest.mark.asyncio
async def test_connection_metadata_isolation(test_spans):
    connections = []
    try:
        for database in (POSTGRES_CONFIG["dbname"], "template1"):
            connections.append(
                await asyncpg.connect(
                    host=POSTGRES_CONFIG["host"],
                    port=POSTGRES_CONFIG["port"],
                    user=POSTGRES_CONFIG["user"],
                    password=POSTGRES_CONFIG["password"],
                    database=database,
                )
            )
        test_spans.reset()
        for conn in (connections[0], connections[1], connections[0]):
            await conn.fetchval("SELECT current_database()")
        assert [span.get_tag(db.NAME) for span in test_spans.get_spans()] == [
            POSTGRES_CONFIG["dbname"],
            "template1",
            POSTGRES_CONFIG["dbname"],
        ]
    finally:
        for conn in connections:
            await conn.close()


@pytest.mark.asyncio
async def test_connection_created_with_tracing_disabled(tracer, test_spans):
    with mock.patch.object(tracer, "enabled", False):
        conn = await asyncpg.connect(
            host=POSTGRES_CONFIG["host"],
            port=POSTGRES_CONFIG["port"],
            user=POSTGRES_CONFIG["user"],
            password=POSTGRES_CONFIG["password"],
            database=POSTGRES_CONFIG["dbname"],
        )
        assert type(conn) is asyncpg.Connection
        assert await conn.fetchval("SELECT 1") == 1
    assert test_spans.get_spans() == []
    try:
        assert await conn.fetchval("SELECT 2") == 2
    finally:
        await conn.close()
    spans = test_spans.get_spans()
    assert len(spans) == 1
    assert spans[0].get_tag(db.NAME) == POSTGRES_CONFIG["dbname"]


@pytest.mark.asyncio
async def test_pool_custom_connection_class(test_spans):
    class CustomConnection(asyncpg.Connection):
        pass

    async with asyncpg.create_pool(
        host=POSTGRES_CONFIG["host"],
        port=POSTGRES_CONFIG["port"],
        user=POSTGRES_CONFIG["user"],
        password=POSTGRES_CONFIG["password"],
        database=POSTGRES_CONFIG["dbname"],
        connection_class=CustomConnection,
        min_size=1,
        max_size=1,
    ) as pool:
        async with pool.acquire() as conn:
            assert type(conn._con) is CustomConnection
            assert await conn.fetchval("SELECT 1") == 1
    queries = [span for span in test_spans.get_spans() if span.resource == "SELECT 1"]
    assert len(queries) == 1
    assert queries[0].name == "postgres.query"


@pytest.mark.asyncio
@pytest.mark.parametrize("custom_connection_class", [False, True])
async def test_connect_captures_metadata_before_finishing(tracer, test_spans, custom_connection_class):
    kwargs = {"connection_class": asyncpg.Connection} if custom_connection_class else {}
    with tracer.trace("parent") as parent:
        conn = await asyncpg.connect(
            host=POSTGRES_CONFIG["host"],
            port=POSTGRES_CONFIG["port"],
            user=POSTGRES_CONFIG["user"],
            password=POSTGRES_CONFIG["password"],
            database=POSTGRES_CONFIG["dbname"],
            **kwargs,
        )
        try:
            assert tracer.current_span() is parent
        finally:
            await conn.close()

    assert len(test_spans.spans) == 2
    span = test_spans.spans[1]
    assert span.name == "postgres.connect"
    assert span.finished
    assert span.parent_id == parent.span_id
    assert span.span_type == "sql"
    assert span.get_tag("component") == "asyncpg"
    assert span.get_tag("db.system") == "postgresql"
    assert span.get_tag("db.name") == POSTGRES_CONFIG["dbname"]
    assert span.get_tag("db.user") == POSTGRES_CONFIG["user"]
    assert span.get_tag("out.host") == POSTGRES_CONFIG["host"]
    assert span.get_tag("server.address") == POSTGRES_CONFIG["host"]
    assert span.get_metric("network.destination.port") == POSTGRES_CONFIG["port"]
    assert_is_not_measured(span)


@pytest.mark.asyncio
async def test_dbm_skips_prepared_executemany_and_preserves_query_resource(tracer, test_spans, patched_conn):
    query = "SELECT $1::int"
    statement = await patched_conn.prepare(query)
    test_spans.reset()
    from ddtrace.propagation._database_monitoring import _propagator_for

    propagator = _propagator_for(config.asyncpg._query_adapter)
    with override_dbm_config({"propagation_mode": "full"}):
        with mock.patch.object(propagator, "inject", wraps=propagator.inject) as inject:
            assert await statement.executemany([(1,), (2,)]) is None
            inject.assert_not_called()
            assert await patched_conn.execute("SELECT 1") == "SELECT 1"
            inject.assert_called_once()

    spans = test_spans.spans
    assert len(spans) == 2
    prepared_span, query_span = spans
    assert prepared_span.resource == query
    assert prepared_span.get_tag("_dd.dbm_trace_injected") is None
    assert query_span.resource == "SELECT 1"
    assert query_span.get_tag("_dd.dbm_trace_injected") == "true"
    assert all(span.finished and span.error == 0 for span in spans)


@contextmanager
def _query_event_listener(*, block: bool = False) -> Generator[list[DbQueryEvent], None, None]:
    events: list[DbQueryEvent] = []

    def listener(event: DbQueryEvent) -> None:
        events.append(event)
        if block:
            raise BlockingException

    core.on(DbQueryEvent.event_name, listener)
    try:
        yield events
    finally:
        core.reset_listeners(DbQueryEvent.event_name, listener)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query,invoke",
    [
        ("INSERT INTO rasp_block_test VALUES ('a')", lambda conn, q: conn.execute(q)),
        ("INSERT INTO rasp_block_test VALUES ($1)", lambda conn, q: conn.fetchval(q, "b")),
        ("INSERT INTO rasp_block_test VALUES ($1)", lambda conn, q: conn.executemany(q, [("c",), ("d",)])),
    ],
    ids=["query", "bind_execute", "bind_execute_many"],
)
async def test_query_event_blocks_before_execution(test_spans, patched_conn, query, invoke):
    await patched_conn.execute("CREATE TEMP TABLE rasp_block_test (val text)")
    test_spans.reset()

    with _query_event_listener(block=True) as events:
        with pytest.raises(BlockingException):
            await invoke(patched_conn, query)

    assert events == [DbQueryEvent(query=query, db_system="postgresql")]
    assert [s for s in test_spans.get_spans() if s.resource == query] == []
    # Blocking before protocol execution must not have inserted any rows or corrupted the connection.
    assert await patched_conn.fetchval("SELECT COUNT(*) FROM rasp_block_test") == 0


@pytest.mark.asyncio
async def test_cursor_query_event_blocks_before_execution(test_spans, patched_conn):
    cursor_query = "SELECT 1"
    # CursorIterator opens via Protocol.bind_execute.
    async with patched_conn.transaction():
        with _query_event_listener(block=True) as events:
            with pytest.raises(BlockingException):
                async for _ in patched_conn.cursor(cursor_query):
                    pass
    assert events == [DbQueryEvent(query=cursor_query, db_system="postgresql")]

    # Manual Cursor opens via Protocol.bind (blocked before portal creation).
    async with patched_conn.transaction():
        with _query_event_listener(block=True) as events:
            with pytest.raises(BlockingException):
                await patched_conn.cursor(cursor_query)
    assert events == [DbQueryEvent(query=cursor_query, db_system="postgresql")]
    assert [s for s in test_spans.get_spans() if s.resource == cursor_query] == []


@pytest.mark.asyncio
async def test_cursor_emits_single_query_event_across_batches(patched_conn):
    cursor_query = "SELECT generate_series(1, 3)"

    async with patched_conn.transaction():
        with _query_event_listener() as events:
            rows = [row[0] async for row in patched_conn.cursor(cursor_query, prefetch=1)]
    assert rows == [1, 2, 3]
    assert events == [DbQueryEvent(query=cursor_query, db_system="postgresql")]

    async with patched_conn.transaction():
        with _query_event_listener() as events:
            cur = await patched_conn.cursor(cursor_query)
            first = await cur.fetchrow()
            rest = await cur.fetch(2)
    assert first is not None and first[0] == 1
    assert [row[0] for row in rest] == [2, 3]
    assert events == [DbQueryEvent(query=cursor_query, db_system="postgresql")]


@pytest.mark.asyncio
async def test_query_event_emitted_when_tracing_disabled(tracer, test_spans, patched_conn):
    test_spans.reset()
    with _query_event_listener() as events:
        with mock.patch.object(tracer, "enabled", False):
            assert await patched_conn.fetchval("SELECT 1") == 1

    assert events == [DbQueryEvent(query="SELECT 1", db_system="postgresql")]
    assert test_spans.get_spans() == []


@pytest.mark.asyncio
async def test_pool_connection_released_after_query_block():
    pool = await asyncpg.create_pool(
        host=POSTGRES_CONFIG["host"],
        port=POSTGRES_CONFIG["port"],
        user=POSTGRES_CONFIG["user"],
        password=POSTGRES_CONFIG["password"],
        database=POSTGRES_CONFIG["dbname"],
        min_size=1,
        max_size=1,
    )
    try:
        # The listener stays active across the release: the pool reset query must not be dispatched.
        with _query_event_listener(block=True) as events:
            with pytest.raises(BlockingException):
                async with pool.acquire() as conn:
                    await conn.fetchval("SELECT 1")
        assert events == [DbQueryEvent(query="SELECT 1", db_system="postgresql")]

        # A leaked pool slot would make this acquire time out.
        conn = await asyncio.wait_for(pool.acquire(), timeout=5)
        assert await conn.fetchval("SELECT 42") == 42
        await pool.release(conn)
    finally:
        pool.terminate()
