from typing import Any
from typing import Callable
from typing import Optional
from typing import Union

# 3p
import sqlalchemy
from sqlalchemy.engine import Connection
from sqlalchemy.engine import Engine
from sqlalchemy.engine.url import URL
from sqlalchemy.event import listen

# project
from ddtrace import config
from ddtrace.constants import _SPAN_MEASURED_KEY
from ddtrace.constants import SPAN_KIND
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import set_service_and_source
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.ext import db
from ddtrace.ext import net as netx
from ddtrace.ext import sql as sqlx
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.schema import schematize_database_operation
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning
from ddtrace.internal.utils.deprecations import deprecate
from ddtrace.trace import Span
from ddtrace.trace import Tracer
from ddtrace.trace import tracer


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

        listen(engine, "before_cursor_execute", self._before_cur_exec)
        listen(engine, "after_cursor_execute", self._after_cur_exec)

        # Determine name of error event to listen for
        # Ref: https://github.com/DataDog/dd-trace-py/issues/841
        if sqlalchemy.__version__[0] != "0":
            error_event = "handle_error"
        else:
            error_event = "dbapi_error"
        listen(engine, error_event, self._handle_db_error)

    def _before_cur_exec(self, conn: Connection, cursor: Any, statement: str, *args: Any) -> None:
        if not is_tracing_enabled():
            # don't trace the execution
            return

        span = tracer.trace(
            self.name,
            span_type=SpanTypes.SQL,
            resource=statement,
        )
        set_service_and_source(
            span,
            self.service,
            {"_default_service": self.vendor, "integration_name": config.sqlalchemy.integration_name},
        )
        span._set_attribute(COMPONENT, config.sqlalchemy.integration_name)

        # set span.kind to the type of operation being performed
        span._set_attribute(SPAN_KIND, SpanKind.CLIENT)

        span._set_attribute(_SPAN_MEASURED_KEY, 1)

        if not _set_tags_from_url(span, conn.engine.url):
            _set_tags_from_cursor(span, self.vendor, cursor)

    def _after_cur_exec(self, conn: Connection, cursor: Any, statement: str, *args: Any) -> None:
        if not is_tracing_enabled():
            # don't trace the execution
            return

        span = tracer.current_span()
        if not span:
            return

        try:
            if cursor and cursor.rowcount >= 0:
                span.set_tag(db.ROWCOUNT, cursor.rowcount)
        finally:
            span.finish()

    def _handle_db_error(self, *args: Any) -> None:
        if not is_tracing_enabled():
            # don't trace the execution
            return

        span = tracer.current_span()
        if not span:
            return

        try:
            span.set_traceback()
        finally:
            span.finish()


def _set_tags_from_url(span: Span, url: URL) -> bool:
    """set connection tags from the url. return true if successful."""
    if url.host:
        span._set_attribute(netx.TARGET_HOST, url.host)
        span._set_attribute(netx.SERVER_ADDRESS, url.host)
    if url.port:
        span.set_tag(netx.TARGET_PORT, url.port)
    if url.database:
        span._set_attribute(sqlx.DB, url.database)

    return bool(span.get_tag(netx.TARGET_HOST))


def _set_tags_from_cursor(span: Span, vendor: str, cursor: Any) -> None:
    """attempt to set db connection tags by introspecting the cursor."""
    if "postgres" == vendor:
        if hasattr(cursor, "connection"):
            dsn = getattr(cursor.connection, "dsn", None)
            if dsn:
                d = sqlx.parse_pg_dsn(dsn)
                dbname = d.get("dbname")
                if dbname is not None:
                    span._set_attribute(sqlx.DB, dbname)
                host = d.get("host")
                if host is not None:
                    span._set_attribute(netx.TARGET_HOST, host)
                    span._set_attribute(netx.SERVER_ADDRESS, host)
                port = d.get("port")
                if port is not None:
                    span._set_attribute(netx.TARGET_PORT, int(port))
