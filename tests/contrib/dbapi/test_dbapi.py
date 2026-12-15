import dataclasses
import inspect
from typing import Optional

import mock
import pytest

from ddtrace._trace.events import DatabaseOperationEvent
from ddtrace._trace.events import TracingEvent
from ddtrace._trace.subscribers.database import DatabaseTracingSubscriber
from ddtrace.contrib.dbapi import FetchTracedCursor
from ddtrace.contrib.dbapi import TracedConnection
from ddtrace.contrib.dbapi import TracedCursor
from ddtrace.ext import SpanTypes
from ddtrace.ext import db
from ddtrace.ext.sql import _DEFAULT_DB_SYSTEM
from ddtrace.internal import core
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.core.events import event_field
from ddtrace.internal.core.events.database import DatabaseQueryAdapter
from ddtrace.internal.core.events.database import DatabaseQueryPrepareEvent
from ddtrace.internal.core.events.database import DatabaseResultEvent
from ddtrace.internal.core.events.database import DbQueryEvent
from ddtrace.internal.settings._config import Config
from ddtrace.internal.settings.integration import IntegrationConfig
from ddtrace.internal.span_bus import find_span_on_context
from ddtrace.propagation import _database_monitoring as dbm
from ddtrace.propagation._database_monitoring import _DBM_Propagator
from ddtrace.propagation._database_monitoring import handle_query_prepare_event
from ddtrace.trace import Span
from tests.utils import TracerTestCase
from tests.utils import assert_is_measured
from tests.utils import assert_is_not_measured


class TestTracedCursor(TracerTestCase):
    def setUp(self):
        super(TestTracedCursor, self).setUp()
        self.cursor = mock.Mock()

    def test_execute_wrapped_is_called_and_returned(self):
        cursor = self.cursor
        cursor.rowcount = 0
        cursor.execute.return_value = "__result__"

        traced_cursor = TracedCursor(cursor, {})
        # DEV: We always pass through the result
        assert "__result__" == traced_cursor.execute("__query__", "arg_1", kwarg1="kwarg1")
        cursor.execute.assert_called_once_with("__query__", "arg_1", kwarg1="kwarg1")

    def test_query_is_blocked_before_execution(self):
        for method in ("execute", "executemany"):
            with mock.patch.object(core, "dispatch_event", side_effect=BlockingException):
                with pytest.raises(BlockingException):
                    getattr(TracedCursor(self.cursor, cfg={}), method)("SELECT 1")

            getattr(self.cursor, method).assert_not_called()

    def test_query_event_normalizes_db_system(self):
        cases = [
            ({"_dbapi_span_name_prefix": "pyodbc"}, {db.SYSTEM: "PostgreSQL"}, None, "postgresql"),
            ({"_dbapi_span_name_prefix": "pyodbc"}, {db.SYSTEM: "SQLite3"}, None, "sqlite"),
            ({"_dbapi_span_name_prefix": "mariadb"}, {db.SYSTEM: "MariaDB"}, None, "mariadb"),
            ({"_dbapi_span_name_prefix": "postgres"}, {}, "postgresql", "postgresql"),
            ({"_dbapi_span_name_prefix": "db"}, {}, "db", _DEFAULT_DB_SYSTEM),
            ({"_dbapi_span_name_prefix": "pyodbc"}, {db.SYSTEM: ""}, None, _DEFAULT_DB_SYSTEM),
            ({"_dbapi_span_name_prefix": "postgres"}, None, None, _DEFAULT_DB_SYSTEM),
        ]
        for cfg, db_tags, db_system, expected_db_system in cases:
            for method in ("execute", "executemany"):
                cursor = TracedCursor(self.cursor, cfg=cfg, db_tags=db_tags, _db_system=db_system)
                with mock.patch.object(core, "dispatch_event", side_effect=BlockingException) as dispatch_event:
                    with pytest.raises(BlockingException):
                        getattr(cursor, method)("SELECT 1")

                dispatch_event.assert_called_once_with(
                    DbQueryEvent(
                        query="SELECT 1",
                        db_system=expected_db_system,
                        get_encoding=cursor._dbapi_query_encoding,
                    )
                )

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_DBM_PROPAGATION_MODE="full"))
    def test_dbm_propagation_not_supported(self):
        cursor = self.cursor
        cfg = IntegrationConfig(Config(), "dbapi", service="dbapi_service")
        # By default _dbm_propagator attribute should not be set or have a value of None.
        # DBM context propagation should be opt in.
        assert getattr(cfg, "_dbm_propagator", None) is None
        traced_cursor = TracedCursor(cursor, cfg=cfg)
        # Ensure dbm comment is not appended to sql statement
        traced_cursor.execute("SELECT * FROM db;")
        cursor.execute.assert_called_once_with("SELECT * FROM db;")

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(
            DD_DBM_PROPAGATION_MODE="service",
            DD_SERVICE="orders-app",
            DD_ENV="staging",
            DD_VERSION="v7343437-d7ac743",
        )
    )
    def test_cursor_execute_with_dbm_injection(self):
        cursor = self.cursor
        cfg = IntegrationConfig(Config(), "dbapi", service="orders-db", _dbm_propagator=_DBM_Propagator(0, "query"))
        traced_cursor = TracedCursor(cursor, cfg=cfg)

        # The following operations should generate DBM comments
        traced_cursor.execute("SELECT * FROM db;")
        traced_cursor.executemany("SELECT * FROM db;", ())
        traced_cursor.callproc("procedure_named_moon")

        spans = self.pop_spans()
        assert len(spans) == 3
        assert [span.resource for span in spans] == ["SELECT * FROM db;", "SELECT * FROM db;", "procedure_named_moon"]
        dbm_comment = "/*dddbs='orders-db',dde='staging',ddps='orders-app',ddpv='v7343437-d7ac743'*/ "
        cursor.execute.assert_called_once_with(dbm_comment + "SELECT * FROM db;")
        cursor.executemany.assert_called_once_with(dbm_comment + "SELECT * FROM db;", ())
        # DBM comment should not be added procedure names
        cursor.callproc.assert_called_once_with("procedure_named_moon")

    def test_executemany_wrapped_is_called_and_returned(self):
        cursor = self.cursor
        cursor.rowcount = 0
        cursor.executemany.return_value = "__result__"

        traced_cursor = TracedCursor(cursor, {})
        # DEV: We always pass through the result
        assert "__result__" == traced_cursor.executemany("__query__", "arg_1", kwarg1="kwarg1")
        cursor.executemany.assert_called_once_with("__query__", "arg_1", kwarg1="kwarg1")

    def test_fetchone_wrapped_is_called_and_returned(self):
        cursor = self.cursor
        cursor.rowcount = 0
        cursor.fetchone.return_value = "__result__"
        traced_cursor = TracedCursor(cursor, {})
        assert "__result__" == traced_cursor.fetchone("arg_1", kwarg1="kwarg1")
        cursor.fetchone.assert_called_once_with("arg_1", kwarg1="kwarg1")

    def test_fetchall_wrapped_is_called_and_returned(self):
        cursor = self.cursor
        cursor.rowcount = 0
        cursor.fetchall.return_value = "__result__"
        traced_cursor = TracedCursor(cursor, {})
        assert "__result__" == traced_cursor.fetchall("arg_1", kwarg1="kwarg1")
        cursor.fetchall.assert_called_once_with("arg_1", kwarg1="kwarg1")

    def test_fetchmany_wrapped_is_called_and_returned(self):
        cursor = self.cursor
        cursor.rowcount = 0
        cursor.fetchmany.return_value = "__result__"
        traced_cursor = TracedCursor(cursor, {})
        assert "__result__" == traced_cursor.fetchmany("arg_1", kwarg1="kwarg1")
        cursor.fetchmany.assert_called_once_with("arg_1", kwarg1="kwarg1")

    def test_correct_span_names(self):
        cursor = self.cursor
        cursor.rowcount = 0
        traced_cursor = TracedCursor(cursor, {})

        traced_cursor.execute("arg_1", kwarg1="kwarg1")
        self.assert_structure(dict(name="sql.query"))
        assert_is_measured(self.get_root_span())
        self.reset()

        traced_cursor.executemany("arg_1", kwarg1="kwarg1")
        self.assert_structure(dict(name="sql.query"))
        assert_is_measured(self.get_root_span())
        self.reset()

        traced_cursor.callproc("arg_1", "arg2")
        self.assert_structure(dict(name="sql.query"))
        assert_is_measured(self.get_root_span())
        self.reset()

        traced_cursor.fetchone("arg_1", kwarg1="kwarg1")
        self.assert_has_no_spans()

        traced_cursor.fetchmany("arg_1", kwarg1="kwarg1")
        self.assert_has_no_spans()

        traced_cursor.fetchall("arg_1", kwarg1="kwarg1")
        self.assert_has_no_spans()

    def test_span_info(self):
        cursor = self.cursor
        cursor.rowcount = 123
        cfg = IntegrationConfig(Config(), "db-test", service="my_service")
        traced_cursor = TracedCursor(cursor, cfg=cfg)

        def method():
            pass

        traced_cursor._trace_method(method, "my_name", "my_resource", {"extra1": "value_extra1"}, False)
        span: Span = self.pop_spans()[0]
        # Only measure if the name passed matches the default name (e.g. `sql.query` and not `sql.query.fetchall`)
        assert_is_not_measured(span)
        assert span.get_tag("extra1") == "value_extra1", "Extra tags are preserved"
        assert span.name == "my_name", "Span name is respected"
        assert span.service == "my_service", "Span service is respected"
        assert span.resource == "my_resource", "Resource is respected"
        assert span.span_type == "sql", "Span has the correct span type"
        # Row count
        assert span.get_metric("db.row_count") == 123, "Row count is set as a metric"
        assert span.get_tag("component") == traced_cursor._self_config.integration_name
        assert span.get_tag("span.kind") == "client"

    def test_cfg_service(self):
        cursor = self.cursor
        cursor.rowcount = 123
        cfg = IntegrationConfig(Config(), "db-test", service="cfg-service")
        traced_cursor = TracedCursor(cursor, cfg=cfg)

        def method():
            pass

        traced_cursor._trace_method(method, "my_name", "my_resource", {"extra1": "value_extra1"}, False)
        span: Span = self.pop_spans()[0]
        assert span.service == "cfg-service"

    def test_default_service(self):
        cursor = self.cursor
        cursor.rowcount = 123
        traced_cursor = TracedCursor(cursor, cfg={})

        def method():
            pass

        traced_cursor._trace_method(method, "my_name", "my_resource", {"extra1": "value_extra1"}, False)
        span: Span = self.pop_spans()[0]
        assert span.service == "db"

    def test_default_service_cfg(self):
        cursor = self.cursor
        cursor.rowcount = 123
        cfg = IntegrationConfig(Config(), "db-test", _default_service="default-svc")
        traced_cursor = TracedCursor(cursor, cfg=cfg)

        def method():
            pass

        traced_cursor._trace_method(method, "my_name", "my_resource", {"extra1": "value_extra1"}, False)
        span: Span = self.pop_spans()[0]
        assert span.service == "default-svc"

    def test_django_traced_cursor_backward_compatibility(self):
        cursor = self.cursor
        # Django integration used to have its own TracedCursor implementation. When we replaced such custom
        # implementation with the generic dbapi traced cursor, we had to make sure to add the tag 'sql.rows' that was
        # set by the legacy replaced implementation.
        cursor.rowcount = 123
        cfg = IntegrationConfig(Config(), "db-test")
        traced_cursor = TracedCursor(cursor, cfg=cfg)

        def method():
            pass

        traced_cursor._trace_method(method, "my_name", "my_resource", {"extra1": "value_extra1"}, False)
        span: Span = self.pop_spans()[0]
        # Row count
        assert span.get_metric("db.row_count") == 123, "Row count is set as a metric"


class TestFetchTracedCursor(TracerTestCase):
    def setUp(self):
        super(TestFetchTracedCursor, self).setUp()
        self.cursor = mock.Mock()
        self.config = IntegrationConfig(Config(), "db-test", _default_service="default-svc")

    def test_execute_wrapped_is_called_and_returned(self):
        cursor = self.cursor
        cursor.rowcount = 0
        cursor.execute.return_value = "__result__"

        traced_cursor = FetchTracedCursor(cursor, cfg={})
        assert "__result__" == traced_cursor.execute("__query__", "arg_1", kwarg1="kwarg1")
        cursor.execute.assert_called_once_with("__query__", "arg_1", kwarg1="kwarg1")

    def test_executemany_wrapped_is_called_and_returned(self):
        cursor = self.cursor
        cursor.rowcount = 0
        cursor.executemany.return_value = "__result__"

        traced_cursor = FetchTracedCursor(cursor, cfg={})
        assert "__result__" == traced_cursor.executemany("__query__", "arg_1", kwarg1="kwarg1")
        cursor.executemany.assert_called_once_with("__query__", "arg_1", kwarg1="kwarg1")

    def test_fetchone_wrapped_is_called_and_returned(self):
        cursor = self.cursor
        cursor.rowcount = 0
        cursor.fetchone.return_value = "__result__"
        traced_cursor = FetchTracedCursor(cursor, cfg={})
        assert "__result__" == traced_cursor.fetchone("arg_1", kwarg1="kwarg1")
        cursor.fetchone.assert_called_once_with("arg_1", kwarg1="kwarg1")

    def test_fetchall_wrapped_is_called_and_returned(self):
        cursor = self.cursor
        cursor.rowcount = 0
        cursor.fetchall.return_value = "__result__"
        traced_cursor = FetchTracedCursor(cursor, {})
        assert "__result__" == traced_cursor.fetchall("arg_1", kwarg1="kwarg1")
        cursor.fetchall.assert_called_once_with("arg_1", kwarg1="kwarg1")

    def test_fetchmany_wrapped_is_called_and_returned(self):
        cursor = self.cursor
        cursor.rowcount = 0
        cursor.fetchmany.return_value = "__result__"
        traced_cursor = FetchTracedCursor(cursor, cfg={})
        assert "__result__" == traced_cursor.fetchmany("arg_1", kwarg1="kwarg1")
        cursor.fetchmany.assert_called_once_with("arg_1", kwarg1="kwarg1")

    def test_correct_span_names(self):
        cursor = self.cursor
        cursor.rowcount = 0
        traced_cursor = FetchTracedCursor(cursor, cfg={})

        traced_cursor.execute("arg_1", kwarg1="kwarg1")
        self.assert_structure(dict(name="sql.query"))
        self.reset()

        traced_cursor.executemany("arg_1", kwarg1="kwarg1")
        self.assert_structure(dict(name="sql.query"))
        self.reset()

        traced_cursor.callproc("arg_1", "arg2")
        self.assert_structure(dict(name="sql.query"))
        self.reset()

        traced_cursor.fetchone("arg_1", kwarg1="kwarg1")
        self.assert_structure(dict(name="sql.query.fetchone"))
        self.reset()

        traced_cursor.fetchmany("arg_1", kwarg1="kwarg1")
        self.assert_structure(dict(name="sql.query.fetchmany"))
        self.reset()

        traced_cursor.fetchall("arg_1", kwarg1="kwarg1")
        self.assert_structure(dict(name="sql.query.fetchall"))
        self.reset()

    def test_span_info(self):
        cursor = self.cursor
        cursor.rowcount = 123
        cfg = IntegrationConfig(Config(), "db-test", service="my_service")
        traced_cursor = FetchTracedCursor(cursor, cfg=cfg, db_tags={"tag": "value_tag"})

        def method():
            pass

        traced_cursor._trace_method(method, "my_name", "my_resource", {"extra1": "value_extra1"}, False)
        span: Span = self.pop_spans()[0]
        assert span.get_tag("extra1") == "value_extra1", "Extra tags are preserved"
        assert span.name == "my_name", "Span name is respected"
        assert span.service == "my_service", "Span service is respected"
        assert span.resource == "my_resource", "Resource is respected"
        assert span.span_type == "sql", "Span has the correct span type"
        # Row count
        assert span.get_metric("db.row_count") == 123, "Row count is set as a metric"
        assert span.get_tag("component") == traced_cursor._self_config.integration_name
        assert span.get_tag("span.kind") == "client"
        assert span.get_tag("tag") == "value_tag"

    def test_django_traced_cursor_backward_compatibility(self):
        cursor = self.cursor
        # Django integration used to have its own FetchTracedCursor implementation. When we replaced such custom
        # implementation with the generic dbapi traced cursor, we had to make sure to add the tag 'sql.rows' that was
        # set by the legacy replaced implementation.
        cursor.rowcount = 123
        traced_cursor = FetchTracedCursor(cursor, cfg={})

        def method():
            pass

        traced_cursor._trace_method(method, "my_name", "my_resource", {"extra1": "value_extra1"}, False)
        span: Span = self.pop_spans()[0]
        # Row count
        assert span.get_metric("db.row_count") == 123, "Row count is set as a metric"

    def test_unknown_rowcount(self):
        class Unknown(object):
            pass

        cursor = self.cursor
        cursor.rowcount = Unknown()
        traced_cursor = FetchTracedCursor(cursor, cfg={})

        def method():
            pass

        traced_cursor._trace_method(method, "my_name", "my_resource", {"extra1": "value_extra1"}, False)
        span: Span = self.pop_spans()[0]
        assert span.get_metric("db.row_count") is None

    def test_callproc_can_handle_arbitrary_args(self):
        cursor = self.cursor
        cursor.callproc.return_value = "gme --> moon"
        traced_cursor = TracedCursor(cursor, cfg={})

        traced_cursor.callproc("proc_name", "arg_1")
        spans = self.pop_spans()
        assert len(spans) == 1
        self.reset()

        traced_cursor.callproc("proc_name", "arg_1", "arg_2")
        spans = self.pop_spans()
        assert len(spans) == 1
        self.reset()

        traced_cursor.callproc("proc_name", "arg_1", "arg_2", {"arg_key": "arg_value"})
        spans = self.pop_spans()
        assert len(spans) == 1
        self.reset()

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(
            DD_DBM_PROPAGATION_MODE="full",
            DD_SERVICE="orders-app",
            DD_ENV="staging",
            DD_VERSION="v7343437-d7ac743",
        )
    )
    def test_cursor_execute_fetch_with_dbm_injection(self):
        cursor = self.cursor
        dbm_propagator = _DBM_Propagator(0, "query")
        cfg = IntegrationConfig(Config(), "dbapi", service="dbapi_service", _dbm_propagator=dbm_propagator)
        traced_cursor = FetchTracedCursor(cursor, cfg=cfg)

        # The following operations should not generate DBM comments
        traced_cursor.fetchone()
        traced_cursor.fetchall()
        traced_cursor.fetchmany(1)
        traced_cursor.callproc("proc")
        cursor.fetchone.assert_called_once_with()
        cursor.fetchall.assert_called_once_with()
        cursor.fetchmany.assert_called_once_with(1)
        cursor.callproc.assert_called_once_with("proc")

        spans = self.pop_spans()
        assert len(spans) == 4
        assert all(span.get_tag("_dd.dbm_trace_injected") is None for span in spans)

        # The following operations should generate DBM comments
        traced_cursor.execute("SELECT * FROM db;")
        traced_cursor.executemany("SELECT * FROM db;", ())

        spans = self.pop_spans()
        assert len(spans) == 2
        assert [span.resource for span in spans] == ["SELECT * FROM db;", "SELECT * FROM db;"]
        assert all(span.get_tag("_dd.dbm_trace_injected") == "true" for span in spans)
        dbm_comment_exc = dbm_propagator._get_dbm_comment(spans[0])
        cursor.execute.assert_called_once_with(dbm_comment_exc + "SELECT * FROM db;")
        dbm_comment_excmany = dbm_propagator._get_dbm_comment(spans[1])
        cursor.executemany.assert_called_once_with(dbm_comment_excmany + "SELECT * FROM db;", ())


class TestTracedConnection(TracerTestCase):
    def setUp(self):
        super(TestTracedConnection, self).setUp()
        self.connection = mock.Mock()

    def test_cursor_class(self):
        # Default
        traced_connection = TracedConnection(self.connection)
        self.assertTrue(traced_connection._self_cursor_cls is TracedCursor)

        # Trace fetched methods
        with self.override_config("dbapi2", dict(trace_fetch_methods=True)):
            traced_connection = TracedConnection(self.connection)
            self.assertTrue(traced_connection._self_cursor_cls is FetchTracedCursor)

        # Manually provided cursor class
        with self.override_config("dbapi2", dict(trace_fetch_methods=True)):
            traced_connection = TracedConnection(self.connection, cursor_cls=TracedCursor)
            self.assertTrue(traced_connection._self_cursor_cls is TracedCursor)

    def test_commit_is_traced(self):
        connection = self.connection
        connection.commit.return_value = None
        traced_connection = TracedConnection(connection)
        traced_connection.commit()
        assert self.pop_spans()[0].name == "mock.connection.commit"
        connection.commit.assert_called_with()

    def test_rollback_is_traced(self):
        connection = self.connection
        connection.rollback.return_value = None
        traced_connection = TracedConnection(connection)
        traced_connection.rollback()
        assert self.pop_spans()[0].name == "mock.connection.rollback"
        connection.rollback.assert_called_with()

    def test_connection_context_manager(self):
        class Cursor(object):
            rowcount = 0

            def execute(self, *args, **kwargs):
                pass

            def fetchall(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def commit(self, *args, **kwargs):
                pass

        # When a connection is returned from a context manager the object proxy
        # should be returned so that tracing works.

        class ConnectionConnection(object):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def cursor(self):
                return Cursor()

            def commit(self):
                pass

        conn = TracedConnection(ConnectionConnection())
        with conn as conn2:
            conn2.commit()
        spans = self.pop_spans()
        assert len(spans) == 1

        with conn as conn2:
            with conn2.cursor() as cursor:
                cursor.execute("query")
                cursor.fetchall()

        spans = self.pop_spans()
        assert len(spans) == 1

        # If a cursor is returned from the context manager
        # then it should be instrumented.

        class ConnectionCursor(object):
            def __enter__(self):
                return Cursor()

            def __exit__(self, *exc):
                return False

            def commit(self):
                pass

        with TracedConnection(ConnectionCursor()) as cursor:
            cursor.execute("query")
            cursor.fetchall()
        spans = self.pop_spans()
        assert len(spans) == 1

        # If a traced cursor is returned then it should not
        # be double instrumented.

        class ConnectionTracedCursor(object):
            def __enter__(self):
                return self.cursor()

            def __exit__(self, *exc):
                return False

            def cursor(self):
                return TracedCursor(Cursor(), {})

            def commit(self):
                pass

        with TracedConnection(ConnectionTracedCursor()) as cursor:
            cursor.execute("query")
            cursor.fetchall()
        spans = self.pop_spans()
        assert len(spans) == 1

        # Check when a different connection object is returned
        # from a connection context manager.
        # No traces should be produced.

        other_conn = ConnectionConnection()

        class ConnectionDifferentConnection(object):
            def __enter__(self):
                return other_conn

            def __exit__(self, *exc):
                return False

            def cursor(self):
                return Cursor()

            def commit(self):
                pass

        conn = TracedConnection(ConnectionDifferentConnection())
        with conn as conn2:
            conn2.commit()
        spans = self.pop_spans()
        assert len(spans) == 0

        with conn as conn2:
            with conn2.cursor() as cursor:
                cursor.execute("query")
                cursor.fetchall()

        spans = self.pop_spans()
        assert len(spans) == 0

        # When some unexpected value is returned from the context manager
        # it should be handled gracefully.

        class ConnectionUnknown(object):
            def __enter__(self):
                return 123456

            def __exit__(self, *exc):
                return False

            def cursor(self):
                return Cursor()

            def commit(self):
                pass

        conn = TracedConnection(ConnectionDifferentConnection())
        with conn as conn2:
            conn2.commit()
        spans = self.pop_spans()
        assert len(spans) == 0

        with conn as conn2:
            with conn2.cursor() as cursor:
                cursor.execute("query")
                cursor.fetchall()

        spans = self.pop_spans()
        assert len(spans) == 0

        # Errors should be the same when no context management is defined.

        class ConnectionNoCtx(object):
            def cursor(self):
                return Cursor()

            def commit(self):
                pass

        conn = TracedConnection(ConnectionNoCtx())
        with pytest.raises(AttributeError):
            with conn:
                pass

        with pytest.raises(AttributeError):
            with conn as conn2:
                pass

        spans = self.pop_spans()
        assert len(spans) == 0


@pytest.mark.parametrize("failure_type", [None, ValueError])
@pytest.mark.parametrize("metadata_fails", [False, True])
def test_result_metadata_and_parent_restored(tracer, test_spans, failure_type, metadata_fails):
    failure = failure_type("driver failed") if failure_type else None
    cursor = mock.Mock(rowcount=7)
    cursor.execute.return_value = mock.sentinel.result
    cursor.execute.side_effect = failure
    if metadata_fails:
        type(cursor).rowcount = mock.PropertyMock(side_effect=RuntimeError("cursor closed"))
    traced = TracedCursor(cursor)
    execution_context = core.current

    try:
        raise LookupError("already handled by the application")
    except LookupError:
        with tracer.trace("parent") as parent:
            if failure is not None:
                with pytest.raises(failure_type) as caught:
                    traced.execute("SELECT 1")
                assert caught.value is failure
            else:
                assert traced.execute("SELECT 1") is mock.sentinel.result
            assert tracer.current_span() is parent
            assert core.current is execution_context

    cursor.execute.assert_called_once_with("SELECT 1")
    parent, span = test_spans.spans
    assert span.finished
    assert span.parent_id == parent.span_id
    assert span.resource == "SELECT 1"
    assert span.get_metric("db.row_count") == (None if metadata_fails else 7)
    assert span.error == int(failure is not None)
    assert span.get_tag("error.message") == ("driver failed" if failure is not None else None)


@pytest.mark.parametrize("method_name", ["commit", "rollback"])
def test_transaction_failure_restores_parent(tracer, test_spans, method_name):
    failure = ValueError("transaction failed")
    connection = mock.Mock()
    getattr(connection, method_name).side_effect = failure
    traced = TracedConnection(connection)
    execution_context = core.current

    with tracer.trace("parent") as parent:
        with pytest.raises(ValueError) as caught:
            getattr(traced, method_name)()
        assert caught.value is failure
        assert tracer.current_span() is parent
        assert core.current is execution_context

    assert len(test_spans.spans) == 2
    span = test_spans.spans[1]
    assert span.name.endswith("." + method_name)
    assert span.parent_id == parent.span_id
    assert span.finished
    assert span.error == 1
    assert span.span_type == SpanTypes.SQL
    assert_is_not_measured(span)


def test_disabled_tracing_calls_driver_without_database_context(tracer, test_spans):
    result = object()
    cursor = mock.Mock(rowcount=1)
    cursor.execute.return_value = result
    with mock.patch.object(tracer, "enabled", False):
        with mock.patch.object(core, "context_with_event", wraps=core.context_with_event) as context:
            assert TracedCursor(cursor).execute("SELECT 1") is result
    cursor.execute.assert_called_once_with("SELECT 1")
    context.assert_not_called()
    assert test_spans.spans == []


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("method_name", ["execute", "executemany", "callproc", "fetchone"])
def test_query_preparation_is_product_neutral(tracer, test_spans, method_name, configured):
    prepared = []
    parameters = object()
    cursor = mock.Mock(rowcount=1)
    cfg = IntegrationConfig(Config(), "db-test", service="orders-db", _dbm_propagator=object() if configured else None)
    traced = FetchTracedCursor(cursor, cfg=cfg)

    def prepare(event):
        span = find_span_on_context(event.context)
        assert span is tracer.current_span()
        assert span.service == "orders-db"
        assert span.resource == "SELECT 1"
        prepared.append(event.context)
        event.args = ("/* prepared */ " + event.args[0], *event.args[1:])

    core.on(DatabaseQueryPrepareEvent.event_name, prepare)
    try:
        args = ("SELECT 1", parameters) if method_name != "fetchone" else ()
        getattr(traced, method_name)(*args)
    finally:
        core.reset_listeners(DatabaseQueryPrepareEvent.event_name, prepare)

    if configured and method_name in ("execute", "executemany"):
        assert len(prepared) == 1
        getattr(cursor, method_name).assert_called_once_with("/* prepared */ SELECT 1", parameters)
    else:
        assert prepared == []
        getattr(cursor, method_name).assert_called_once_with(*args)
    assert len(test_spans.spans) == 1
    if method_name != "fetchone":
        assert test_spans.spans[0].resource == "SELECT 1"


def _field_spec(cls):
    return [
        (f.name, f.init, getattr(f, "kw_only", False), f.default, f.default_factory) for f in dataclasses.fields(cls)
    ]


def test_operation_event_constructor_matches_single_base_definition():
    # Keep the constructor identical to the reference single-base definition: same field order, requiredness,
    # keyword-only status, and defaults.
    @dataclasses.dataclass
    class SingleBaseDatabaseOperationEvent(TracingEvent):
        event_name = DatabaseOperationEvent.event_name
        span_kind = DatabaseOperationEvent.span_kind
        span_type = DatabaseOperationEvent.span_type

        operation_name: str = event_field()
        result: Optional[DatabaseResultEvent] = event_field(default=None)

    assert _field_spec(DatabaseOperationEvent) == _field_spec(SingleBaseDatabaseOperationEvent)
    assert [(p.name, p.kind, p.default) for p in inspect.signature(DatabaseOperationEvent).parameters.values()] == [
        (p.name, p.kind, p.default) for p in inspect.signature(SingleBaseDatabaseOperationEvent).parameters.values()
    ]


def test_missing_operation_span_does_not_borrow_parent(tracer, test_spans):
    propagator = mock.Mock()
    cfg = IntegrationConfig(Config(), "db-test", _dbm_propagator=propagator)
    operation = DatabaseOperationEvent(component="db-test", integration_config=cfg, operation_name="sql.query")

    with tracer.trace("parent") as parent:
        with core.context_with_data("unassociated", event=operation) as context:
            args = ("SELECT 1",)
            prepare = DatabaseQueryPrepareEvent(context=context, args=args, kwargs={}, integration_config=cfg)
            handle_query_prepare_event(prepare)
            operation.result = DatabaseResultEvent(context=context, row_count=99, tags={"wrong.target": "yes"})
            DatabaseTracingSubscriber.on_ended(context, (None, None, None))
            assert find_span_on_context(context) is None
            assert prepare.args is args
            assert tracer.current_span() is parent
        assert parent.get_metric("db.row_count") is None
        assert parent.get_tag("wrong.target") is None

    propagator.inject.assert_not_called()
    assert len(test_spans.spans) == 1


@pytest.mark.parametrize("suppression", ["argument", "cursor"])
def test_propagator_suppression(tracer, suppression):
    cursor = mock.Mock(rowcount=1)
    traced = TracedCursor(cursor, cfg=IntegrationConfig(Config(), "db-test", _dbm_propagator=object()))
    prepare = mock.Mock()
    core.on(DatabaseQueryPrepareEvent.event_name, prepare)
    try:
        if suppression == "cursor":
            traced._self_dbm_propagator = None
            traced.execute("SELECT 1")
        else:
            traced._trace_method(cursor.execute, "sql.query", "SELECT 1", {}, None, "SELECT 1")
    finally:
        core.reset_listeners(DatabaseQueryPrepareEvent.event_name, prepare)
    prepare.assert_not_called()
    cursor.execute.assert_called_once_with("SELECT 1")


def test_operation_tags_override_connection_tags(tracer, test_spans):
    cursor = mock.Mock(rowcount=1)
    traced = TracedCursor(cursor, db_tags={"db.name": "initial"})
    traced._trace_method(cursor.execute, "sql.query", "SELECT 1", {"db.name": "override"}, None, "SELECT 1")
    (span,) = test_spans.spans
    assert span.get_tag("db.name") == "override"


@pytest.fixture
def dbm_state(monkeypatch):
    was_activated = dbm._activated
    with monkeypatch.context() as state:
        state.setattr(dbm, "_propagators", {})
        state.setattr(dbm.dbm_config, "propagation_mode", "full")
        dbm.DatabaseMonitoringSubscriber.unregister()
        yield dbm
        dbm.DatabaseMonitoringSubscriber.unregister()
    if was_activated:
        dbm.DatabaseMonitoringSubscriber.register()


def configured_cursor(name="pymysql"):
    cfg = IntegrationConfig(Config(), name, service="orders-db", _query_adapter=DatabaseQueryAdapter(0, "query"))
    raw = mock.Mock(rowcount=1)
    return TracedCursor(raw, cfg=cfg), raw


@pytest.mark.parametrize("mode", ["disabled", "full"])
def test_optional_dbm_attachment_preserves_driver_calls_and_spans(dbm_state, tracer, test_spans, mode):
    dbm_state.dbm_config.propagation_mode = mode
    cursor, raw = configured_cursor()
    parameters = object()
    result = object()
    raw.execute.return_value = result
    # The same cursor/config works before activation and after it, including bytes and parameters.
    assert cursor.execute(b"SELECT 1", parameters) is result
    assert raw.execute.call_args.args == (b"SELECT 1", parameters)
    dbm_state.DatabaseMonitoringSubscriber.register()
    with tracer.trace("parent") as parent:
        assert cursor.execute(b"SELECT 1", parameters) is result
    query, actual_parameters = raw.execute.call_args.args
    assert actual_parameters is parameters
    if mode == "disabled":
        assert query == b"SELECT 1"
    else:
        assert query.startswith(b"/*") and query.endswith(b"*/ SELECT 1")
        assert query.count(b"/*") == 1
    spans = [span for span in test_spans.spans if span.name == "sql.query"]
    assert len(spans) == 2
    assert all(span.resource == b"SELECT 1" for span in spans)
    attached = next(span for span in spans if span.parent_id == parent.span_id)
    if mode == "full":
        assert attached.context._traceparent.encode() in query
        assert parent.context._traceparent.encode() not in query
        assert attached.get_tag("_dd.dbm_trace_injected") == "true"
    else:
        assert attached.get_tag("_dd.dbm_trace_injected") is None
    dbm_state.DatabaseMonitoringSubscriber.unregister()
    assert cursor.execute(b"SELECT 1", parameters) is result
    assert raw.execute.call_args.args == (b"SELECT 1", parameters)


def test_activation_is_idempotent(dbm_state, tracer, test_spans):
    # Product startup and global tracer initialization can both activate DBM.
    dbm_state.DatabaseMonitoringSubscriber.register()
    dbm_state.DatabaseMonitoringSubscriber.register()
    # One activation covers every database integration.
    for name in ("pymysql", "mysql"):
        cursor, raw = configured_cursor(name)
        cursor.execute("SELECT 1")
        assert raw.execute.call_args.args[0].startswith("/*")
        assert raw.execute.call_args.args[0].count("/*") == 1


def test_legacy_unlisten_preserves_activated_listeners(dbm_state, tracer, test_spans):
    cursor, raw = configured_cursor("pymysql")
    dbm_state.DatabaseMonitoringSubscriber.register()
    # Legacy listen/unlisten (e.g. tests.utils.override_dbm_config) must not tear down the listeners tracing
    # activated; nothing would re-register them.
    dbm_state.listen()
    dbm_state.unlisten()
    cursor.execute("SELECT 1")
    assert raw.execute.call_args.args[0].endswith("*/ SELECT 1")
    dbm_state.DatabaseMonitoringSubscriber.unregister()
    cursor.execute("SELECT 1")
    assert raw.execute.call_args.args == ("SELECT 1",)


def test_legacy_cursor_propagator_never_exposes_adapter(dbm_state, tracer, test_spans):
    cursor, raw = configured_cursor("pymysql")
    dbm_state.DatabaseMonitoringSubscriber.register()
    cursor.execute("SELECT 1")
    assert raw.execute.call_args.args[0].endswith("*/ SELECT 1")
    # Adapter-built propagators belong to DBM; neither the config nor the legacy attribute exposes them.
    assert "_dbm_propagator" not in cursor._self_config
    assert cursor._self_dbm_propagator is None
    explicit = _DBM_Propagator(0, "query")
    cursor._self_config._dbm_propagator = explicit
    assert cursor._self_dbm_propagator is explicit


def test_explicit_none_config_propagator_disables_adapter(dbm_state, tracer, test_spans):
    cursor, raw = configured_cursor("pymysql")
    cursor._self_config._dbm_propagator = None
    dbm_state.DatabaseMonitoringSubscriber.register()
    cursor.execute("SELECT 1")
    raw.execute.assert_called_once_with("SELECT 1")


@pytest.fixture
def dbm_activation(dbm_state, monkeypatch):
    """Tracing's pending first-operation DBM activation, with DBM's own registration mocked."""
    from ddtrace._trace import _registration

    def clear():
        for event_name in _registration._DBM_ACTIVATION_EVENTS:
            core.reset_listeners(event_name, _registration._activate_dbm_on_first_operation)

    def set_mode(mode, source="env"):
        if source == "env":
            monkeypatch.setenv("DD_DBM_PROPAGATION_MODE", mode)
        else:
            config = _registration.LOCAL_CONFIG if source == "local" else _registration.FLEET_CONFIG
            monkeypatch.setitem(config, "DD_DBM_PROPAGATION_MODE", mode)

    monkeypatch.delenv("DD_DBM_PROPAGATION_MODE", raising=False)
    for config in (_registration.FLEET_CONFIG, _registration.LOCAL_CONFIG):
        monkeypatch.delitem(config, "DD_DBM_PROPAGATION_MODE", raising=False)
    clear()
    with mock.patch.object(dbm_state.DatabaseMonitoringSubscriber, "register") as register:
        _registration.register_subscribers(())
        yield set_mode, register
    clear()


@pytest.mark.parametrize(
    "sources,activated",
    [
        ({}, False),
        ({"env": "disabled"}, False),
        ({"env": "invalid"}, False),
        ({"env": "full"}, True),
        ({"local": "service"}, True),
        ({"fleet": "dynamic_service"}, True),
        # Fleet stable config wins over the environment, which wins over local stable config.
        ({"fleet": "full", "env": "disabled", "local": "disabled"}, True),
        ({"env": "disabled", "local": "full"}, False),
    ],
)
def test_first_database_operation_activates_dbm_when_enabled(dbm_activation, tracer, sources, activated):
    set_mode, register = dbm_activation
    # The mode is read on the first operation, so it can be set after tracing starts (e.g. by sitecustomize).
    for source, mode in sources.items():
        set_mode(mode, source)
    register.assert_not_called()
    cursor, _ = configured_cursor()
    cursor.execute("SELECT 1")
    assert register.called is activated


@pytest.mark.parametrize("source", ["env", "local", "fleet"])
def test_dbm_enabled_at_tracing_start_activates_immediately(dbm_state, monkeypatch, source):
    from ddtrace._trace import _registration

    monkeypatch.delenv("DD_DBM_PROPAGATION_MODE", raising=False)
    for config in (_registration.FLEET_CONFIG, _registration.LOCAL_CONFIG):
        monkeypatch.delitem(config, "DD_DBM_PROPAGATION_MODE", raising=False)
    if source == "env":
        monkeypatch.setenv("DD_DBM_PROPAGATION_MODE", "full")
    else:
        config = _registration.LOCAL_CONFIG if source == "local" else _registration.FLEET_CONFIG
        monkeypatch.setitem(config, "DD_DBM_PROPAGATION_MODE", "full")
    for event_name in _registration._DBM_ACTIVATION_EVENTS:
        core.reset_listeners(event_name, _registration._activate_dbm_on_first_operation)
    with mock.patch.object(dbm_state.DatabaseMonitoringSubscriber, "register") as register:
        _registration.register_subscribers(())
    # Active before any operation, so even a first pymongo command is commented.
    register.assert_called_once_with()


def test_dbm_activation_is_decided_once(dbm_activation, tracer):
    set_mode, register = dbm_activation
    cursor, _ = configured_cursor()
    cursor.execute("SELECT 1")
    set_mode("full")
    cursor.execute("SELECT 1")
    register.assert_not_called()


def test_dbm_activation_on_first_pymongo_command_keeps_command(dbm_activation):
    set_mode, register = dbm_activation
    set_mode("full")
    command = (IntegrationConfig(Config(), "pymongo"), mock.Mock(), ("spec",), {})
    result = core.dispatch_with_results("pymongo.execute", command).result
    # The activation listener never supplies the result pymongo reads, so the command is left unchanged.
    assert not result
    register.assert_called_once_with()


def test_activation_modes_match_dbm_config():
    from ddtrace._trace._registration import _DBM_INJECTION_MODES
    from ddtrace.internal.settings._database_monitoring import DatabaseMonitoringConfig

    # Tracing gates activation without importing DBM; its mode list must not drift from DBM's own.
    assert _DBM_INJECTION_MODES == frozenset(dbm._DBM_INJECTION_MODES)
    with pytest.raises(ValueError, match="value must be one of") as exc:
        DatabaseMonitoringConfig(source={"DD_DBM_PROPAGATION_MODE": "__invalid__"})
    for mode in _DBM_INJECTION_MODES | {"disabled"}:
        assert repr(mode) in str(exc.value)
