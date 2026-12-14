import sys
from types import ModuleType
from unittest import mock

import pytest

from ddtrace import config
from ddtrace.constants import ERROR_MSG
from ddtrace.constants import ERROR_STACK
from ddtrace.constants import ERROR_TYPE
from ddtrace.contrib.internal.vertica.patch import _dispatch_query_event
from ddtrace.contrib.internal.vertica.patch import _find_routine_config
from ddtrace.contrib.internal.vertica.patch import _install
from ddtrace.contrib.internal.vertica.patch import cursor_span_end
from ddtrace.contrib.internal.vertica.patch import patch
from ddtrace.contrib.internal.vertica.patch import unpatch
from ddtrace.internal import core
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.compat import is_wrapted
from ddtrace.internal.core.events.database import DbQueryEvent
from ddtrace.internal.schema.default import DEFAULT_SPAN_SERVICE_NAME
from ddtrace.internal.settings._config import _deepmerge
from ddtrace.internal.settings.integration import IntegrationConfig
from tests.contrib.config import VERTICA_CONFIG
from tests.utils import TracerSpanContainer
from tests.utils import TracerTestCase
from tests.utils import assert_is_measured


TEST_TABLE = "test_table"


def _open_connection(test_tracer):
    patch()

    import vertica_python  # must happen AFTER installing with patch()

    conn = vertica_python.connect(**VERTICA_CONFIG)

    cur = conn.cursor()
    cur.execute(f"DROP TABLE IF EXISTS {TEST_TABLE}")
    cur.execute(
        f"""CREATE TABLE {TEST_TABLE} (
        a INT,
        b VARCHAR(32)
        )
        """
    )
    TracerSpanContainer(test_tracer).pop()

    return conn, cur


class TestVerticaPatching(TracerTestCase):
    def tearDown(self):
        super().tearDown()
        unpatch()

    def test_query_event_can_block(self):
        cases = (
            ("execute", ("SELECT 1",)),
            ("execute", (b"SELECT 1",)),
            ("copy", ("COPY test_table (a, b) FROM STDIN DELIMITER ','", "1,foo")),
        )

        for method, args in cases:
            with mock.patch.object(core, "dispatch_event", side_effect=BlockingException) as dispatch_event:
                with pytest.raises(BlockingException):
                    _dispatch_query_event(method, args, {})

            dispatch_event.assert_called_once_with(DbQueryEvent(query=args[0], db_system="vertica"))

    def test_non_string_query_does_not_dispatch_event(self):
        with mock.patch.object(core, "dispatch_event") as dispatch_event:
            _dispatch_query_event("execute", (None,), {})

        dispatch_event.assert_not_called()

    def test_patch_before_import(self):
        patch()
        import vertica_python

        # use a patched method from each class as indicators
        assert is_wrapted(vertica_python.Connection.cursor)
        assert is_wrapted(vertica_python.vertica.cursor.Cursor.execute)

    def test_patch_after_import(self):
        """Patching _after_ the import will not work because we hook into
        the module import system.

        Vertica uses a local reference to `Cursor` which won't get patched
        if we call `patch` after the module has already been imported.
        """
        from unittest.mock import MagicMock
        from unittest.mock import patch as mock_patch

        import vertica_python

        assert not is_wrapted(vertica_python.vertica.connection.Connection.cursor)
        assert not is_wrapted(vertica_python.vertica.cursor.Cursor.execute)

        patch()

        # Mock vertica_python.connect to avoid real DB connection
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor

        with mock_patch("vertica_python.connect", return_value=mock_conn):
            conn = vertica_python.connect()
            cursor = conn.cursor()
            assert not is_wrapted(cursor)

    def test_idempotent_patch(self):
        patch()
        patch()
        import vertica_python

        assert not is_wrapted(vertica_python.Connection.cursor.__wrapped__)
        assert not is_wrapted(vertica_python.vertica.cursor.Cursor.execute.__wrapped__)
        assert is_wrapted(vertica_python.Connection.cursor)
        assert is_wrapted(vertica_python.vertica.cursor.Cursor.execute)

    def test_unpatch_before_import(self):
        patch()
        unpatch()
        import vertica_python

        assert not is_wrapted(vertica_python.Connection.cursor)
        assert not is_wrapted(vertica_python.vertica.cursor.Cursor.execute)

    def test_unpatch_after_import(self):
        patch()
        import vertica_python

        unpatch()
        assert not is_wrapted(vertica_python.Connection.cursor)
        assert not is_wrapted(vertica_python.vertica.cursor.Cursor.execute)


class TestVertica(TracerTestCase):
    def setUp(self):
        super().setUp()
        self.test_conn = _open_connection(self.tracer)
        self.addCleanup(self.test_conn[0].close)

    def tearDown(self):
        super().tearDown()

        unpatch()

    def test_configuration_service_name(self):
        """Ensure that the integration can be configured."""
        with self.override_config("vertica", dict(service_name="test_svc_name")):
            patch()
            import vertica_python

            conn = vertica_python.connect(**VERTICA_CONFIG)
            cur = conn.cursor()
            with conn:
                cur.execute(f"DROP TABLE IF EXISTS {TEST_TABLE}")
        spans = self.pop_spans()
        assert len(spans) == 1
        assert spans[0].service == "test_svc_name"

    def test_configuration_routine(self):
        """Ensure that the integration routines can be configured."""
        routine_config = dict(
            patch={
                "vertica_python.vertica.connection.Connection": dict(
                    routines=dict(
                        cursor=dict(
                            operation_name="get_cursor",
                            trace_enabled=True,
                        ),
                    ),
                ),
            },
        )

        # Make a copy of the vertica config first before we merge our settings over
        # DEV: First argument gets merged into the second
        copy = _deepmerge(config.vertica, dict())
        overrides = _deepmerge(routine_config, copy)
        with self.override_config("vertica", overrides):
            patch()
            import vertica_python

            conn = vertica_python.connect(**VERTICA_CONFIG)
            conn.cursor()  # should be traced now
            conn.close()
        spans = self.pop_spans()
        assert len(spans) == 1
        assert spans[0].name == "get_cursor"

    def test_execute_metadata(self):
        """Metadata related to an `execute` call should be captured."""
        conn, cur = self.test_conn

        with conn:
            cur.execute(f"INSERT INTO {TEST_TABLE} (a, b) VALUES (1, 'aa');")
            cur.execute(f"SELECT * FROM {TEST_TABLE};")

        spans = self.pop_spans()
        assert len(spans) == 2

        # check all the metadata
        assert_is_measured(spans[0])
        assert spans[0].service == "vertica"
        assert spans[0].span_type == "sql"
        assert spans[0].name == "vertica.query"
        assert spans[0].get_metric("db.row_count") == -1
        query = "INSERT INTO test_table (a, b) VALUES (1, 'aa');"
        assert spans[0].resource == query
        assert spans[0].get_tag("out.host") == "127.0.0.1"
        assert spans[0].get_metric("network.destination.port") == 5433
        assert spans[0].get_tag("db.name") == "docker"
        assert spans[0].get_tag("db.user") == "dbadmin"
        assert spans[0].get_tag("db.system") == "vertica"
        assert spans[0].get_tag("component") == "vertica"
        assert spans[0].get_tag("span.kind") == "client"

        assert spans[1].resource == "SELECT * FROM test_table;"

    def test_cursor_override(self):
        """Test overriding the tracer with our own."""
        conn, cur = self.test_conn

        with conn:
            cur.execute(f"INSERT INTO {TEST_TABLE} (a, b) VALUES (1, 'aa');")
            cur.execute(f"SELECT * FROM {TEST_TABLE};")

        spans = self.pop_spans()
        assert len(spans) == 2

        # check all the metadata
        assert_is_measured(spans[0])
        assert spans[0].service == "vertica"
        assert spans[0].span_type == "sql"
        assert spans[0].name == "vertica.query"
        assert spans[0].get_metric("db.row_count") == -1
        query = "INSERT INTO test_table (a, b) VALUES (1, 'aa');"
        assert spans[0].resource == query
        assert spans[0].get_tag("out.host") == "127.0.0.1"
        assert spans[0].get_metric("network.destination.port") == 5433
        assert spans[0].get_tag("db.system") == "vertica"
        assert spans[0].get_tag("component") == "vertica"
        assert spans[0].get_tag("span.kind") == "client"

        assert spans[1].resource == "SELECT * FROM test_table;"

    def test_execute_exception(self):
        """Exceptions should result in appropriate span tagging."""
        from vertica_python.errors import VerticaSyntaxError

        conn, cur = self.test_conn

        with conn, pytest.raises(VerticaSyntaxError):
            cur.execute("INVALID QUERY")

        spans = self.pop_spans()
        assert len(spans) == 2

        # check all the metadata
        assert spans[0].service == "vertica"
        assert spans[0].error == 1
        assert "INVALID QUERY" in spans[0].get_tag(ERROR_MSG)
        error_type = "vertica_python.errors.VerticaSyntaxError"
        assert spans[0].get_tag(ERROR_TYPE) == error_type
        assert spans[0].get_tag(ERROR_STACK)
        assert spans[0].get_tag("db.system") == "vertica"
        assert spans[0].get_tag("component") == "vertica"
        assert spans[0].get_tag("span.kind") == "client"

        assert spans[1].resource == "COMMIT;"

    def test_rowcount_oddity(self):
        """Vertica treats rowcount specially. Ensure we handle it.

        See https://github.com/vertica/vertica-python/tree/029a65a862da893e7bd641a68f772019fd9ecc99#rowcount-oddities
        """
        conn, cur = self.test_conn

        with conn:
            cur.execute(
                f"""
                INSERT INTO {TEST_TABLE} (a, b)
                SELECT 1, 'a'
                UNION ALL
                SELECT 2, 'b'
                UNION ALL
                SELECT 3, 'c'
                UNION ALL
                SELECT 4, 'd'
                UNION ALL
                SELECT 5, 'e'
                """
            )
            assert cur.rowcount == -1

            cur.execute(f"SELECT * FROM {TEST_TABLE};")
            cur.fetchone()
            assert cur.rowcount == 1
            cur.fetchone()
            assert cur.rowcount == 2
            # fetchall just calls fetchone for each remaining row
            cur.fetchall()
            assert cur.rowcount == 5

        spans = self.pop_spans()
        assert len(spans) == 9

        # check all the rowcounts
        assert spans[0].name == "vertica.query"
        assert spans[0].get_tag("span.kind") == "client"
        assert spans[0].get_tag("db.system") == "vertica"
        assert spans[0].get_tag("component") == "vertica"
        assert spans[1].get_metric("db.row_count") == -1
        assert spans[1].name == "vertica.query"
        assert spans[1].get_tag("span.kind") == "client"
        assert spans[1].get_metric("db.row_count") == -1
        assert spans[1].get_tag("db.system") == "vertica"
        assert spans[1].get_tag("component") == "vertica"
        assert spans[2].name == "vertica.fetchone"
        assert spans[2].get_tag("out.host") == "127.0.0.1"
        assert spans[2].get_metric("db.row_count") == 1
        assert spans[2].get_metric("network.destination.port") == 5433
        assert spans[2].get_metric("db.row_count") == 1
        assert spans[2].get_tag("db.system") == "vertica"
        assert spans[2].get_tag("component") == "vertica"
        assert spans[3].name == "vertica.fetchone"
        assert spans[3].get_metric("db.row_count") == 2
        assert spans[3].get_tag("db.system") == "vertica"
        assert spans[3].get_tag("component") == "vertica"
        assert spans[4].name == "vertica.fetchall"
        assert spans[4].get_metric("db.row_count") == 5
        assert spans[4].get_tag("db.system") == "vertica"
        assert spans[4].get_tag("component") == "vertica"

    def test_nextset(self):
        """cursor.nextset() should be traced."""
        conn, cur = self.test_conn

        with conn:
            cur.execute(f"SELECT * FROM {TEST_TABLE}; SELECT * FROM {TEST_TABLE}")
            cur.nextset()

        spans = self.pop_spans()
        assert len(spans) == 3

        # check all the rowcounts
        assert spans[0].name == "vertica.query"
        assert spans[1].get_metric("db.row_count") == -1
        assert spans[1].name == "vertica.nextset"
        assert spans[1].get_metric("db.row_count") == -1
        assert spans[2].name == "vertica.query"
        assert spans[2].resource == "COMMIT;"

    def test_copy(self):
        """cursor.copy() should be traced."""
        conn, cur = self.test_conn

        with conn:
            cur.copy(
                f"COPY {TEST_TABLE} (a, b) FROM STDIN DELIMITER ','",
                "1,foo\n2,bar",
            )

        spans = self.pop_spans()
        assert len(spans) == 2

        # check all the rowcounts
        assert spans[0].name == "vertica.copy"
        query = "COPY test_table (a, b) FROM STDIN DELIMITER ','"
        assert spans[0].resource == query
        assert spans[1].name == "vertica.query"
        assert spans[1].resource == "COMMIT;"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc"))
    def test_user_specified_service_default(self):
        """
        v0 (default): When a user specifies a service for the app
            The vertica integration should not use it.
        """
        # Ensure that the service name was configured
        from ddtrace import config

        assert config.service == "mysvc"
        conn, cur = self.test_conn
        with conn:
            cur.execute(f"INSERT INTO {TEST_TABLE} (a, b) VALUES (1, 'aa');")
            cur.execute(f"SELECT * FROM {TEST_TABLE};")

        spans = self.pop_spans()
        assert len(spans) == 2
        span = spans[0]
        assert span.service != "mysvc"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_user_specified_service_v0(self):
        """
        v0: When a user specifies a service for the app
            The vertica integration should not use it.
        """
        # Ensure that the service name was configured
        from ddtrace import config

        assert config.service == "mysvc"
        conn, cur = self.test_conn
        with conn:
            cur.execute(f"INSERT INTO {TEST_TABLE} (a, b) VALUES (1, 'aa');")
            cur.execute(f"SELECT * FROM {TEST_TABLE};")

        spans = self.pop_spans()
        assert len(spans) == 2
        span = spans[0]
        assert span.service == "vertica"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_user_specified_service_v1(self):
        """
        v1: When a user specifies a service for the app
            The vertica integration should use it.
        """
        # Ensure that the service name was configured
        from ddtrace import config

        assert config.service == "mysvc"
        conn, cur = self.test_conn
        with conn:
            cur.execute(f"INSERT INTO {TEST_TABLE} (a, b) VALUES (1, 'aa');")
            cur.execute(f"SELECT * FROM {TEST_TABLE};")

        spans = self.pop_spans()
        assert len(spans) == 2
        span = spans[0]
        assert span.service == "mysvc"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_unspecified_service_v0(self):
        """
        v1: When a service is unspecified, vertica
            should result in the default DD_SERVICE the span service
        """
        conn, cur = self.test_conn
        with conn:
            cur.execute(f"INSERT INTO {TEST_TABLE} (a, b) VALUES (1, 'aa');")
            cur.execute(f"SELECT * FROM {TEST_TABLE};")

        spans = self.pop_spans()
        assert len(spans) == 2
        span = spans[0]
        assert span.service == "vertica"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_unspecified_service_v1(self):
        """
        v1: When a service is unspecified, vertica
            should result in the default DD_SERVICE the span service
        """
        conn, cur = self.test_conn
        with conn:
            cur.execute(f"INSERT INTO {TEST_TABLE} (a, b) VALUES (1, 'aa');")
            cur.execute(f"SELECT * FROM {TEST_TABLE};")

        spans = self.pop_spans()
        assert len(spans) == 2
        span = spans[0]
        assert span.service == DEFAULT_SPAN_SERVICE_NAME

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_operation_name_v0(self):
        """
        v0: Vertica has several different names for operations, including 'fetchall, 'fetchone', and 'query'
        """
        conn, cur = self.test_conn

        with conn:
            cur.execute(
                f"""
                INSERT INTO {TEST_TABLE} (a, b)
                SELECT 1, 'a'
                UNION ALL
                SELECT 2, 'b'
                UNION ALL
                SELECT 3, 'c'
                UNION ALL
                SELECT 4, 'd'
                UNION ALL
                SELECT 5, 'e'
                """
            )
            assert cur.rowcount == -1

            cur.execute(f"SELECT * FROM {TEST_TABLE};")
            cur.fetchone()
            assert cur.rowcount == 1
            cur.fetchone()
            assert cur.rowcount == 2
            # fetchall just calls fetchone for each remaining row
            cur.fetchall()
            assert cur.rowcount == 5

        spans = self.pop_spans()
        assert len(spans) == 9

        # check all the rowcounts
        assert spans[0].name == "vertica.query"
        assert spans[1].name == "vertica.query"
        assert spans[2].name == "vertica.fetchone"
        assert spans[3].name == "vertica.fetchone"
        assert spans[4].name == "vertica.fetchall"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_operation_name_v1(self):
        """
        v1: Vertica should use 'query' for all operation names
        """
        conn, cur = self.test_conn

        with conn:
            cur.execute(
                f"""
                INSERT INTO {TEST_TABLE} (a, b)
                SELECT 1, 'a'
                UNION ALL
                SELECT 2, 'b'
                UNION ALL
                SELECT 3, 'c'
                UNION ALL
                SELECT 4, 'd'
                UNION ALL
                SELECT 5, 'e'
                """
            )
            assert cur.rowcount == -1

            cur.execute(f"SELECT * FROM {TEST_TABLE};")
            cur.fetchone()
            assert cur.rowcount == 1
            cur.fetchone()
            assert cur.rowcount == 2
            # fetchall just calls fetchone for each remaining row
            cur.fetchall()
            assert cur.rowcount == 5

        spans = self.pop_spans()
        assert len(spans) == 9

        # check all the rowcounts
        assert spans[0].name == "vertica.query"
        assert spans[1].name == "vertica.query"
        assert spans[2].name == "vertica.query"  # previously fetchone
        assert spans[3].name == "vertica.query"  # previously fetchone
        assert spans[4].name == "vertica.query"  # previously fetchall


def test_routine_config_prefers_subclass():
    class Connection:
        pass

    class CustomConnection(Connection):
        pass

    conf = {
        "patch": {
            f"{Connection.__module__}.{Connection.__name__}": {"routines": {"cursor": {"trace_enabled": False}}},
            f"{CustomConnection.__module__}.{CustomConnection.__name__}": {
                "routines": {"cursor": {"trace_enabled": True}}
            },
        }
    }
    assert _find_routine_config(conf, CustomConnection(), "cursor") == {"trace_enabled": True}
    assert _find_routine_config(conf, Connection(), "cursor") == {"trace_enabled": False}


def test_cursor_metadata_isolation():
    from types import SimpleNamespace

    cursors = []
    for host in ("primary", "replica"):
        connection = SimpleNamespace(options={"host": host, "port": 5433, "database": host})
        cursor = SimpleNamespace()
        cursor_span_end(connection, cursor, None, {})
        cursors.append(cursor)
    assert cursors[0]._datadog_db_tags["out.host"] == "primary"
    assert cursors[1]._datadog_db_tags["out.host"] == "replica"


@pytest.mark.parametrize("trace_enabled", [False, True])
def test_cursor_creation_preserves_driver_error(monkeypatch, tracer, trace_enabled):
    error = RuntimeError("cursor creation failed")
    module = ModuleType("vertica_cursor_error_test")

    class Connection:
        options = {"host": "localhost", "port": 5433}

        def cursor(self):
            raise error

    Connection.__module__ = module.__name__
    module.Connection = Connection
    monkeypatch.setitem(sys.modules, module.__name__, module)
    cfg = IntegrationConfig(
        config,
        "vertica",
        {
            "_default_service": "vertica",
            "patch": {
                f"{module.__name__}.Connection": {
                    "routines": {
                        "cursor": {
                            "trace_enabled": trace_enabled,
                            "operation_name": "vertica.cursor",
                            "span_end": cursor_span_end,
                        }
                    }
                }
            },
        },
    )
    _install(cfg)

    with pytest.raises(RuntimeError) as caught:
        module.Connection().cursor()

    assert caught.value is error
