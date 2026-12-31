from typing import Any
from typing import Callable
from typing import Optional
from typing import Union

# 3p
from sqlalchemy.engine import Connection
from sqlalchemy.engine import Engine
from sqlalchemy.engine.url import URL
from sqlalchemy.event import listen

# project
from ddtrace import config
from ddtrace._trace.events import DatabaseOperationEvent
from ddtrace.contrib._events.database import database_operation_event
from ddtrace.contrib._events.database import set_service_after_start
from ddtrace.contrib.internal.trace_utils import _normalize_db_tags
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.ext import net as netx
from ddtrace.ext import sql as sqlx
from ddtrace.internal import core
from ddtrace.internal.core.events.database import DatabaseResultEvent
from ddtrace.internal.schema import schematize_database_operation
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.settings.integration import IntegrationConfig
from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning
from ddtrace.internal.utils.deprecations import deprecate
from ddtrace.trace import Tracer


def trace_engine(
    engine: Union[Engine, type[Engine]], tracer: Optional[Tracer] = None, service: Optional[str] = None
) -> None:
    """
    Add tracing instrumentation to the given sqlalchemy engine or instance.

    :param sqlalchemy.Engine engine: a SQLAlchemy engine class or instance
    :param ddtrace.trace.Tracer tracer: a tracer instance. will default to the global
    :param str service: the name of the service to trace.
    """

    if tracer is not None:
        deprecate(
            "The tracer parameter is deprecated",
            message="The global tracer will be used instead.",
            category=DDTraceDeprecationWarning,
            removal_version="5.0.0",
        )
    EngineTracer.attach(service, engine)


def _wrap_create_engine(
    func: Callable[..., Engine], module: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Engine:
    """Trace the SQLAlchemy engine using an event-listening EngineTracer."""
    # A None service selects the engine name by default. trace_engine can
    # update the EngineTracer service later.
    engine = func(*args, **kwargs)
    EngineTracer.attach(None, engine)
    return engine


class EngineTracer:
    __datadog_tracer_attr__ = "_datadog_sqlalchemy_engine_tracer"

    @classmethod
    def attach(cls, service: Optional[str], engine: Union[Engine, type[Engine]]) -> "EngineTracer":
        engine_tracer: Optional[EngineTracer] = getattr(engine, cls.__datadog_tracer_attr__, None)
        if engine_tracer is None:
            engine_tracer = cls(service, engine)
            setattr(engine, cls.__datadog_tracer_attr__, engine_tracer)
            return engine_tracer

        if service is not None:
            engine_tracer.service = schematize_service_name(service)
        return engine_tracer

    def __init__(self, service: Optional[str], engine: Union[Engine, type[Engine]]) -> None:
        self.engine = engine
        self.vendor = sqlx.normalize_vendor(engine.name)
        self.service = schematize_service_name(service or self.vendor)
        self.name = schematize_database_operation("%s.query" % self.vendor, database_provider=self.vendor)
        self.integration_config = IntegrationConfig(config, "sqlalchemy", _default_service=self.vendor)

        listen(engine, "before_cursor_execute", self._before_cur_exec)
        listen(engine, "after_cursor_execute", self._after_cur_exec)

        listen(engine, "handle_error", self._handle_db_error)

    def _before_cur_exec(
        self, conn: Connection, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        if not is_tracing_enabled():
            # don't trace the execution
            return

        event = database_operation_event(
            self.integration_config,
            self.name,
            _normalize_db_tags(_connection_tags(conn.engine.url, self.vendor, cursor)),
            resource=statement,
            service=self.service,
        )
        ctx = core.context_with_event(event, dispatch_end_event=False)
        set_service_after_start(ctx)
        # A later callback ends the statement. If a listener of the application raises first, no callback runs, so this
        # must not be left as the current context.
        with ctx:
            pass
        _statement_owner(conn, context)._datadog_context = ctx

    def _after_cur_exec(
        self, conn: Connection, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        if not is_tracing_enabled():
            # don't trace the execution
            return

        ctx = _pop_statement_context(conn, context)
        if ctx is None:
            return

        try:
            if cursor and cursor.rowcount >= 0:
                ctx.event.result = DatabaseResultEvent(context=ctx, row_count=cursor.rowcount)
        finally:
            ctx.dispatch_ended_event()

    def _handle_db_error(self, exception_context: Any, *args: Any) -> None:
        if not is_tracing_enabled():
            # don't trace the execution
            return

        ctx = _pop_statement_context(exception_context.connection, exception_context.execution_context)
        if ctx is None:
            return

        ctx.set_item("should_set_traceback", True)
        ctx.dispatch_ended_event()


def _statement_owner(conn: Optional[Connection], context: Any) -> Any:
    # SQLAlchemy 1.x runs some of its own statements without an execution context.
    return conn if context is None else context


def _pop_statement_context(
    conn: Optional[Connection], context: Any
) -> Optional[core.ExecutionContext[DatabaseOperationEvent]]:
    owner = _statement_owner(conn, context)
    ctx = getattr(owner, "_datadog_context", None)
    if ctx is not None:
        owner._datadog_context = None
    return ctx


def _connection_tags(url: URL, vendor: str, cursor: Any) -> dict[str, Any]:
    """Return the connection tags from the url, or by introspecting the cursor when the url names no host."""
    tags: dict[str, Any] = {}
    if url.host:
        tags[netx.TARGET_HOST] = url.host
        tags[netx.SERVER_ADDRESS] = url.host
    if url.port:
        tags[netx.TARGET_PORT] = url.port
    if url.database:
        tags[sqlx.DB] = url.database

    if not url.host and "postgres" == vendor:
        dsn = getattr(getattr(cursor, "connection", None), "dsn", None)
        if dsn:
            d = sqlx.parse_pg_dsn(dsn)
            host = d.get("host")
            for tag, value in (
                (sqlx.DB, d.get("dbname")),
                (netx.TARGET_HOST, host),
                (netx.SERVER_ADDRESS, host),
                (netx.TARGET_PORT, d.get("port")),
            ):
                if value is not None:
                    tags[tag] = int(value) if tag == netx.TARGET_PORT else value
    return tags
