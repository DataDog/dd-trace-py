"""
Generic dbapi tracing code.
"""

from collections.abc import Generator
from collections.abc import Mapping
from contextlib import contextmanager
from typing import Any
from typing import Callable
from typing import Optional
from typing import cast

import wrapt

from ddtrace import config
from ddtrace._trace.events import DatabaseOperationEvent
from ddtrace._trace.events import ServiceMode
from ddtrace.internal import core
from ddtrace.internal.core.events.database import DatabaseQueryPrepareEvent
from ddtrace.internal.core.events.database import DatabaseResultEvent
from ddtrace.internal.core.events.database import DbQueryEvent
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings.integration import IntegrationConfig
from ddtrace.internal.utils import ArgumentError
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning
from ddtrace.internal.utils.deprecations import deprecate

from ..ext import db
from ..ext import sql
from .internal.trace_utils import _normalize_db_tags
from .internal.trace_utils import database_operation_event
from .internal.trace_utils import is_tracing_enabled
from .internal.trace_utils import iswrapped


log = get_logger(__name__)


config._add(
    "dbapi2",
    dict(
        _default_service="db",
        _dbapi_span_name_prefix="sql",
        trace_fetch_methods=None,  # Part of the API. Should be implemented at the integration level.
    ),
)


def get_version() -> str:
    return ""


class TracedCursor(wrapt.ObjectProxy):
    """TracedCursor wraps a psql cursor and traces its queries."""

    # How the span resolves its service. Integrations that set it after starting the span use RESOLVE_AFTER_START.
    _service_mode = ServiceMode.RESOLVE

    def __init__(
        self,
        cursor,
        pin: Optional[Any] = None,
        cfg: Optional[Mapping[str, str]] = None,
        db_tags: Optional[Mapping[str, str]] = None,
        _db_system: Optional[str] = None,
    ):
        if pin is not None:
            deprecate(
                "The pin parameter is deprecated",
                message="This parameter has no effect.",
                category=DDTraceDeprecationWarning,
                removal_version="5.0.0",
            )

        super().__init__(cursor)

        # Allow dbapi-based integrations to override default span name prefix
        span_name_prefix = (
            cfg["_dbapi_span_name_prefix"]
            if cfg and "_dbapi_span_name_prefix" in cfg
            else config.dbapi2["_dbapi_span_name_prefix"]
        )
        span_name = (
            cfg["_dbapi_span_operation_name"]
            if cfg and "_dbapi_span_operation_name" in cfg
            else f"{span_name_prefix}.query"
        )
        self._self_datadog_name = span_name
        self._self_last_execute_operation = None
        self._self_config = cast(IntegrationConfig, cfg or config.dbapi2)
        # Retain the legacy cursor extension interface; propagation remains listener-owned.
        self._self_dbm_propagator = getattr(self._self_config, "_dbm_propagator", None)
        self._self_db_tags = _normalize_db_tags(db_tags)
        self._self_db_system = sql._normalize_db_system(
            _db_system if _db_system is not None else self._self_db_tags.get(db.SYSTEM)
        )

    def __iter__(self):
        return self.__wrapped__.__iter__()

    def __next__(self):
        return self.__wrapped__.__next__()

    def _trace_method(
        self,
        method: Callable[..., Any],
        name: str,
        resource: Any,
        extra_tags: dict[str, Any],
        dbm_propagator: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        if not is_tracing_enabled():
            return method(*args, **kwargs)
        with self._trace_method_context(method, name, resource, extra_tags, dbm_propagator, args, kwargs) as (
            args,
            kwargs,
        ):
            return method(*args, **kwargs)

    @contextmanager
    def _trace_method_context(
        self,
        method: Callable[..., Any],
        name: str,
        resource: Any,
        extra_tags: dict[str, Any],
        dbm_propagator: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Generator[tuple[tuple[Any, ...], dict[str, Any]], None, None]:
        """Share query preparation and result publication around sync and async driver calls."""
        with core.context_with_event(
            database_operation_event(
                self._self_config,
                name,
                {**self._self_db_tags, **extra_tags} if extra_tags else self._self_db_tags,
                resource=self._query_resource(resource),
                measured=name == self._self_datadog_name,
                service_mode=self._service_mode,
            )
        ) as ctx:
            # Security and IAST validations run against the original query.
            core.dispatch(
                "db_query_check",
                (
                    args,
                    kwargs,
                    self._self_config.integration_name,
                    method,
                    None if self._self_db_system == sql._DEFAULT_DB_SYSTEM else self._self_db_system,
                ),
            )

            if dbm_propagator and core.has_listeners(DatabaseQueryPrepareEvent.event_name):
                prepare = DatabaseQueryPrepareEvent(
                    context=ctx, args=args, kwargs=kwargs, integration_config=self._self_config
                )
                core.dispatch_event(prepare)
                args, kwargs = prepare.args, prepare.kwargs

            try:
                yield args, kwargs
            finally:
                try:
                    ctx.event.result = self._get_post_execute_result(ctx)
                except Exception:
                    log.debug("Error publishing database result metadata", exc_info=True)

    def _query_resource(self, resource: Any) -> Any:
        """Return the span resource for a query; drivers with non-string query objects override this."""
        return resource

    def _dbapi_query_encoding(self) -> Optional[str]:
        """Return the connection's Python codec, or None when it is unknown."""
        return None

    def _start_query(self, method_name: str, query: Any) -> Callable[..., Any]:
        """Record the query, publish it for security checks, and return the driver method to run."""
        self._self_last_execute_operation = query
        if isinstance(query, (str, bytes, bytearray, memoryview)):
            core.dispatch_event(
                DbQueryEvent(
                    query=query,
                    db_system=self._self_db_system,
                    get_encoding=self._dbapi_query_encoding,
                )
            )
        method: Callable[..., Any] = getattr(self.__wrapped__, method_name)
        return method

    def _fetch_call(
        self, method_name: str, args: tuple[Any, ...] = (), kwargs: Optional[dict[str, Any]] = None
    ) -> tuple[Any, ...]:
        """Return the leading `_trace_method` arguments for a fetch call, shared by the sync and async cursors."""
        span_name = f"{self._self_datadog_name}.{method_name}"
        extra_tags: dict[str, Any] = {}
        if method_name == "fetchmany":
            # We want to trace the information about how many rows were requested. Note that this number may be
            # larger the number of rows actually returned if less then requested are available from the query.
            size_tag_key = "db.fetch.size"
            try:
                extra_tags = {size_tag_key: get_argument_value(args, kwargs or {}, 0, "size")}
            except ArgumentError:
                default_array_size = getattr(self.__wrapped__, "arraysize", None)
                extra_tags = {size_tag_key: default_array_size} if default_array_size else {}
        return (getattr(self.__wrapped__, method_name), span_name, self._self_last_execute_operation, extra_tags, None)

    def executemany(self, query, *args, **kwargs):
        """Wraps the cursor.executemany method"""
        # Always return the result as-is
        # DEV: Some libraries return `None`, others `int`, and others the cursor objects
        #      These differences should be overridden at the integration specific layer (e.g. in `sqlite3/patch.py`)
        # FIXME[matt] properly handle kwargs here. arg names can be different
        # with different libs.
        return self._trace_method(
            self._start_query("executemany", query),
            self._self_datadog_name,
            query,
            {"sql.executemany": "true"},
            self._self_dbm_propagator,
            query,
            *args,
            **kwargs,
        )

    def execute(self, query, *args, **kwargs):
        """Wraps the cursor.execute method"""
        # Always return the result as-is
        # DEV: Some libraries return `None`, others `int`, and others the cursor objects
        #      These differences should be overridden at the integration specific layer (e.g. in `sqlite3/patch.py`)
        return self._trace_method(
            self._start_query("execute", query),
            self._self_datadog_name,
            query,
            {},
            self._self_dbm_propagator,
            query,
            *args,
            **kwargs,
        )

    def callproc(self, proc, *args):
        """Wraps the cursor.callproc method"""
        self._self_last_execute_operation = proc
        return self._trace_method(self.__wrapped__.callproc, self._self_datadog_name, proc, {}, None, proc, *args)

    def _get_post_execute_result(self, context: core.ExecutionContext[DatabaseOperationEvent]) -> DatabaseResultEvent:
        return DatabaseResultEvent(context=context, row_count=getattr(self.__wrapped__, "rowcount", None))

    def __enter__(self):
        # previous versions of the dbapi didn't support context managers. let's
        # reference the func that would be called to ensure that errors
        # messages will be the same.
        self.__wrapped__.__enter__

        # and finally, yield the traced cursor.
        return self


class ConnectionEncodingMixin:
    """For cursors whose connection reports the Python codec as `connection.encoding` (MySQL drivers)."""

    __wrapped__: Any

    def _dbapi_query_encoding(self) -> str:
        encoding: str = self.__wrapped__.connection.encoding
        return encoding


class FetchTracedCursor(TracedCursor):
    """
    Sub-class of :class:`TracedCursor` that also instruments `fetchone`, `fetchall`, and `fetchmany` methods.

    We do not trace these functions by default since they can get very noisy (e.g. `fetchone` with 100k rows).
    """

    def fetchone(self, *args, **kwargs):
        """Wraps the cursor.fetchone method"""
        return self._trace_method(*self._fetch_call("fetchone"), *args, **kwargs)

    def fetchall(self, *args, **kwargs):
        """Wraps the cursor.fetchall method"""
        return self._trace_method(*self._fetch_call("fetchall"), *args, **kwargs)

    def fetchmany(self, *args, **kwargs):
        """Wraps the cursor.fetchmany method"""
        return self._trace_method(*self._fetch_call("fetchmany", args, kwargs), *args, **kwargs)


class TracedConnection(wrapt.ObjectProxy):
    """TracedConnection wraps a Connection with tracing code."""

    def __init__(self, conn, pin=None, cfg=None, cursor_cls=None, db_tags: Optional[Mapping[str, str]] = None):
        if pin is not None:
            deprecate(
                "The pin parameter is deprecated",
                message="This parameter has no effect.",
                category=DDTraceDeprecationWarning,
                removal_version="5.0.0",
            )
        if not cfg:
            cfg = config.dbapi2
        # Set default cursor class if one was not provided
        if not cursor_cls:
            # Do not trace `fetch*` methods by default
            cursor_cls = FetchTracedCursor if cfg.trace_fetch_methods else TracedCursor

        super().__init__(conn)
        name = _get_vendor(conn)
        self._self_datadog_name = f"{name}.connection"
        # wrapt requires prefix of `_self` for attributes that are only in the
        # proxy (since some of our source objects will use `__slots__`)
        self._self_cursor_cls = cursor_cls
        self._self_config = cfg
        self._self_db_tags = _normalize_db_tags(db_tags)

    def __enter__(self):
        """Context management is not defined by the dbapi spec.

        This means unfortunately that the database clients each define their own
        implementations.

        The ones we know about are:

        - mysqlclient<2.0 which returns a cursor instance. >=2.0 returns a
          connection instance.
        - psycopg returns a connection.
        - pyodbc returns a connection.
        - pymysql doesn't implement it.
        - sqlite3 returns the connection.
        """
        return self._entered(self.__wrapped__.__enter__())

    def _entered(self, r: Any) -> Any:
        """Return what `with connection` yields, given what the driver's context manager returned."""
        if hasattr(r, "cursor"):
            # r is Connection-like.
            if r is self.__wrapped__:
                # Return the reference to this proxy object. Returning r would
                # return the untraced reference.
                return self
            # r is a different connection object.
            # This should not happen in practice but play it safe so that
            # the original functionality is maintained.
            log.debug(
                "Unexpected object type returned from __wrapped__.__enter__() or __aenter__(). "
                "Expected a wrapped instance, but received a different object."
            )
            return r
        if hasattr(r, "execute"):
            # r is Cursor-like.
            if iswrapped(r):
                return r
            return self._self_cursor_cls(r, cfg=self._self_config, db_tags=self._self_db_tags)
        # Otherwise r is some other object, so maintain the functionality of the original.
        log.debug(
            "Unexpected object type returned from __wrapped__.__enter__() or __aenter__(). "
            "Expected a wrapped instance, but received a different object."
        )
        return r

    def _trace_method(
        self, method: Callable[..., Any], name: str, extra_tags: dict[str, Any], *args: Any, **kwargs: Any
    ) -> Any:
        if not is_tracing_enabled():
            return method(*args, **kwargs)

        with core.context_with_event(self._trace_event(name, extra_tags)):
            return method(*args, **kwargs)

    def _trace_event(self, name: str, extra_tags: dict[str, Any]) -> DatabaseOperationEvent:
        return database_operation_event(
            self._self_config,
            name,
            {**self._self_db_tags, **extra_tags} if extra_tags else self._self_db_tags,
            measured=False,
        )

    def cursor(self, *args, **kwargs):
        cursor = self.__wrapped__.cursor(*args, **kwargs)
        return self._self_cursor_cls(cursor=cursor, cfg=self._self_config, db_tags=self._self_db_tags)

    def _transaction_call(self, method_name: str) -> tuple[Any, ...]:
        """Return the leading `_trace_method` arguments for commit or rollback, shared with the async connection."""
        return (getattr(self.__wrapped__, method_name), f"{self._self_datadog_name}.{method_name}", {})

    def commit(self, *args, **kwargs):
        return self._trace_method(*self._transaction_call("commit"), *args, **kwargs)

    def rollback(self, *args, **kwargs):
        return self._trace_method(*self._transaction_call("rollback"), *args, **kwargs)


def _get_vendor(conn):
    """Return the vendor (e.g postgres, mysql) of the given
    database.
    """
    try:
        name = _get_module_name(conn)
    except Exception:
        log.debug("couldn't parse module name", exc_info=True)
        name = "sql"
    return sql.normalize_vendor(name)


def _get_module_name(conn):
    return conn.__class__.__module__.split(".")[0]
