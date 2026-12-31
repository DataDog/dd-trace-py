import pytest
from sqlalchemy import event
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from ddtrace.constants import ERROR_MSG
from ddtrace.constants import ERROR_TYPE
from ddtrace.internal import core
from tests.utils import TracerTestCase
from tests.utils import assert_is_measured

from .mixins import SQLAlchemyTestMixin


class SQLiteTestCase(SQLAlchemyTestMixin, TracerTestCase):
    """TestCase for the SQLite engine"""

    VENDOR = "sqlite"
    SQL_DB = ":memory:"
    SERVICE = "sqlite"
    ENGINE_ARGS = {"url": "sqlite:///:memory:"}

    def setUp(self):
        super().setUp()

    def tearDown(self):
        super().tearDown()

    def test_engine_execute_errors(self):
        # ensures that SQL errors are reported
        with pytest.raises(OperationalError):
            with self.connection() as conn:
                conn.execute(text("SELECT * FROM a_wrong_table")).fetchall()

        traces = self.pop_traces()
        # trace composition
        self.assertEqual(len(traces), 1)
        self.assertEqual(len(traces[0]), 1)
        span = traces[0][0]
        # span fields
        assert_is_measured(span)
        self.assertEqual(span.name, f"{self.VENDOR}.query")
        self.assertEqual(span.service, self.SERVICE)
        self.assertEqual(span.resource, "SELECT * FROM a_wrong_table")
        self.assertEqual(span.get_tag("sql.db"), self.SQL_DB)
        self.assertIsNone(span.get_metric("db.row_count"))
        self.assertEqual(span.get_tag("component"), "sqlalchemy")
        self.assertEqual(span.get_tag("span.kind"), "client")
        self.assertEqual(span.span_type, "sql")
        self.assertTrue(span.duration > 0)
        # check the error
        self.assertEqual(span.error, 1)
        self.assertEqual(span.get_tag(ERROR_MSG), "no such table: a_wrong_table")
        self.assertTrue("OperationalError" in span.get_tag("error.type"))
        self.assertTrue("OperationalError: no such table: a_wrong_table" in span.get_tag("error.stack"))

    def test_listener_that_raises_before_the_statement(self) -> None:
        def raise_error(*args: object) -> None:
            raise ValueError("rejected by the application")

        handled: list[object] = []
        record_error = handled.append
        current = core.current
        event.listen(self.engine, "before_cursor_execute", raise_error)
        event.listen(self.engine, "handle_error", record_error)
        with self.tracer.trace("parent") as parent:
            with pytest.raises(ValueError, match="rejected by the application"):
                with self.connection() as conn:
                    conn.execute(text("SELECT 1"))
            active = self.tracer.current_span()
        # tearDown drops the tables with this engine.
        event.remove(self.engine, "before_cursor_execute", raise_error)
        event.remove(self.engine, "handle_error", record_error)

        assert core.current is current
        # Older SQLAlchemy versions call no listener after this error, so nothing can finish the SQL span.
        if handled:
            assert active is parent
            (span,) = [span for span in self.pop_spans() if span.resource == "SELECT 1"]
            assert span.finished
            assert span.error == 1
            assert span.get_tag(ERROR_TYPE) == "builtins.ValueError"
