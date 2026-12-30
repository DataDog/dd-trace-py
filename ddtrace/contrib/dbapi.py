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

from ddtrace import config
from ddtrace._trace.events import DatabaseOperationEvent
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
from .internal.trace_utils import ext_service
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


class _TracedObject:
    """Forwarding base for traced cursors and connections.

    Attribute semantics match ``wrapt.ObjectProxy``: names starting with
    ``_self_`` and ``__wrapped__`` stay on the wrapper, and every other name
    forwards to the wrapped object. Subclasses must declare their ``_self_``
    attributes in ``__slots__``.
    """

    __slots__ = ("__wrapped__", "__weakref__")

    def __init__(self, wrapped):
        self.__wrapped__ = wrapped

    def __getattr__(self, name):
        # object.__getattribute__ keeps this recursion-free when the
        # __wrapped__ slot is not set yet (e.g. a partially built copy).
        return getattr(object.__getattribute__(self, "__wrapped__"), name)

    def __setattr__(self, name, value):
        # Class-defined names (slots, properties, methods) also stay on the
        # wrapper: forwarding them would let an assignment like
        # ``traced.execute = ...`` monkeypatch the wrapped connection.
        if name.startswith("_self_") or name == "__wrapped__" or hasattr(type(self), name):
            object.__setattr__(self, name, value)
        else:
            setattr(self.__wrapped__, name, value)

    def __delattr__(self, name):
        if name.startswith("_self_") or name == "__wrapped__" or hasattr(type(self), name):
            object.__delattr__(self, name)
        else:
            delattr(self.__wrapped__, name)

    @property  # type: ignore[misc]
    def __class__(self):
        return self.__wrapped__.__class__

    def __dir__(self):
        return dir(self.__wrapped__)

    def __str__(self):
        return str(self.__wrapped__)

    def __repr__(self):
        wrapped = self.__wrapped__
        return f"<{type(self).__name__} at 0x{id(self):x} for {type(wrapped).__name__} at 0x{id(wrapped):x}>"

    def __eq__(self, other):
        return self.__wrapped__ == other

    def __ne__(self, other):
        return self.__wrapped__ != other

    def __hash__(self):
        return hash(self.__wrapped__)

    def __bool__(self):
        return bool(self.__wrapped__)

    def __iter__(self):
        return iter(self.__wrapped__)

    def __len__(self):
        return len(self.__wrapped__)

    def __contains__(self, item):
        return item in self.__wrapped__

    def __enter__(self):
        return self.__wrapped__.__enter__()

    def __exit__(self, exc_type, exc_val, exc_tb):
        return self.__wrapped__.__exit__(exc_type, exc_val, exc_tb)


class TracedCursor(_TracedObject):
    """TracedCursor wraps a psql cursor and traces its queries."""

    __slots__ = (
        "_self_datadog_name",
        "_self_dbapi_span_name_prefix",
        "_self_last_execute_operation",
        "_self_config",
        "_self_dbm_propagator",
        "_self_db_tags",
    )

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
            DatabaseOperationEvent(
                component=self._self_config.integration_name,
                integration_config=self._self_config,
                operation_name=name,
                service=ext_service(None, self._self_config),
                resource=resource,
                measured=name == self._self_datadog_name,
                tags={**self._self_db_tags, **extra_tags} if extra_tags else self._self_db_tags,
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

    def _dbapi_query_encoding(self) -> Optional[str]:
        """Return the connection's Python codec, or None when it is unknown."""
        return None

    def executemany(self, query, *args, **kwargs):
        """Wraps the cursor.executemany method"""
        self._self_last_execute_operation = query
        if isinstance(query, (str, bytes, bytearray, memoryview)):
            core.dispatch_event(
                DbQueryEvent(
                    query=query,
                    db_system=self._self_db_system,
                    get_encoding=self._dbapi_query_encoding,
                )
            )
        # Always return the result as-is
        # DEV: Some libraries return `None`, others `int`, and others the cursor objects
        #      These differences should be overridden at the integration specific layer (e.g. in `sqlite3/patch.py`)
        # FIXME[matt] properly handle kwargs here. arg names can be different
        # with different libs.
        return self._trace_method(
            self.__wrapped__.executemany,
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
        self._self_last_execute_operation = query
        if isinstance(query, (str, bytes, bytearray, memoryview)):
            core.dispatch_event(
                DbQueryEvent(
                    query=query,
                    db_system=self._self_db_system,
                    get_encoding=self._dbapi_query_encoding,
                )
            )

        # Always return the result as-is
        # DEV: Some libraries return `None`, others `int`, and others the cursor objects
        #      These differences should be overridden at the integration specific layer (e.g. in `sqlite3/patch.py`)
        return self._trace_method(
            self.__wrapped__.execute,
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


class FetchTracedCursor(TracedCursor):
    """
    Sub-class of :class:`TracedCursor` that also instruments `fetchone`, `fetchall`, and `fetchmany` methods.

    We do not trace these functions by default since they can get very noisy (e.g. `fetchone` with 100k rows).
    """

    __slots__ = ()

    def fetchone(self, *args, **kwargs):
        """Wraps the cursor.fetchone method"""
        span_name = "{}.{}".format(self._self_datadog_name, "fetchone")
        return self._trace_method(
            self.__wrapped__.fetchone, span_name, self._self_last_execute_operation, {}, None, *args, **kwargs
        )

    def fetchall(self, *args, **kwargs):
        """Wraps the cursor.fetchall method"""
        span_name = "{}.{}".format(self._self_datadog_name, "fetchall")
        return self._trace_method(
            self.__wrapped__.fetchall, span_name, self._self_last_execute_operation, {}, None, *args, **kwargs
        )

    def fetchmany(self, *args, **kwargs):
        """Wraps the cursor.fetchmany method"""
        span_name = "{}.{}".format(self._self_datadog_name, "fetchmany")
        # We want to trace the information about how many rows were requested. Note that this number may be larger
        # the number of rows actually returned if less then requested are available from the query.
        size_tag_key = "db.fetch.size"

        try:
            extra_tags = {size_tag_key: get_argument_value(args, kwargs, 0, "size")}
        except ArgumentError:
            default_array_size = getattr(self.__wrapped__, "arraysize", None)
            extra_tags = {size_tag_key: default_array_size} if default_array_size else {}

        return self._trace_method(
            self.__wrapped__.fetchmany, span_name, self._self_last_execute_operation, extra_tags, None, *args, **kwargs
        )


class TracedConnection(_TracedObject):
    """TracedConnection wraps a Connection with tracing code."""

    __slots__ = ("_self_datadog_name", "_self_cursor_cls", "_self_config", "_self_db_tags")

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
        # Subclasses keep the `_self_` prefix for attributes that are only in
        # the wrapper, since some of our source objects will use `__slots__`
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
        r = self.__wrapped__.__enter__()

        if hasattr(r, "cursor"):
            # r is Connection-like.
            if r is self.__wrapped__:
                # Return the reference to this proxy object. Returning r would
                # return the untraced reference.
                return self
            else:
                # r is a different connection object.
                # This should not happen in practice but play it safe so that
                # the original functionality is maintained.
                return r
        elif hasattr(r, "execute"):
            # r is Cursor-like.
            if iswrapped(r) or isinstance(r, TracedCursor):
                return r
            return self._self_cursor_cls(r, cfg=self._self_config, db_tags=self._self_db_tags)
        else:
            # Otherwise r is some other object, so maintain the functionality
            # of the original.
            return r

    def _trace_method(
        self, method: Callable[..., Any], name: str, extra_tags: dict[str, Any], *args: Any, **kwargs: Any
    ) -> Any:
        if not is_tracing_enabled():
            return method(*args, **kwargs)

        with core.context_with_event(self._trace_event(name, extra_tags)):
            return method(*args, **kwargs)

    def _trace_event(self, name: str, extra_tags: dict[str, Any]) -> DatabaseOperationEvent:
        return DatabaseOperationEvent(
            component=self._self_config.integration_name,
            integration_config=self._self_config,
            operation_name=name,
            service=ext_service(None, self._self_config),
            measured=False,
            tags={**self._self_db_tags, **extra_tags} if extra_tags else self._self_db_tags,
        )

    def cursor(self, *args, **kwargs):
        cursor = self.__wrapped__.cursor(*args, **kwargs)
        return self._self_cursor_cls(cursor=cursor, cfg=self._self_config, db_tags=self._self_db_tags)

    def commit(self, *args, **kwargs):
        span_name = "{}.{}".format(self._self_datadog_name, "commit")
        return self._trace_method(self.__wrapped__.commit, span_name, {}, *args, **kwargs)

    def rollback(self, *args, **kwargs):
        span_name = "{}.{}".format(self._self_datadog_name, "rollback")
        return self._trace_method(self.__wrapped__.rollback, span_name, {}, *args, **kwargs)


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
