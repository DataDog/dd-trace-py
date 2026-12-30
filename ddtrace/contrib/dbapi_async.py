import inspect
from typing import Any
from typing import Callable
from typing import Generator
from typing import Optional

import wrapt

from ddtrace import config
from ddtrace.internal import core
from ddtrace.internal.logger import get_logger

from .dbapi import TracedConnection
from .dbapi import TracedCursor
from .internal.trace_utils import is_tracing_enabled


log = get_logger(__name__)


def get_version() -> str:
    return ""


class TracedAsyncCursor(TracedCursor):
    async def __aenter__(self):
        # previous versions of the dbapi didn't support context managers. let's
        # reference the func that would be called to ensure that error
        # messages will be the same.
        await self.__wrapped__.__aenter__()

        return self

    def __aiter__(self):
        return self.__wrapped__.__aiter__()

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        # previous versions of the dbapi didn't support context managers. let's
        # reference the func that would be called to ensure that error
        # messages will be the same.
        return await self.__wrapped__.__aexit__(exc_type, exc_val, exc_tb)

    async def _trace_method(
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
            return await method(*args, **kwargs)
        with self._trace_method_context(method, name, resource, extra_tags, dbm_propagator, args, kwargs) as (
            args,
            kwargs,
        ):
            return await method(*args, **kwargs)

    async def executemany(self, query, *args, **kwargs):
        """Wraps the cursor.executemany method"""
        return await self._trace_method(
            self._start_query("executemany", query),
            self._self_datadog_name,
            query,
            {"sql.executemany": "true"},
            self._self_dbm_propagator,
            query,
            *args,
            **kwargs,
        )

    async def execute(self, query, *args, **kwargs):
        """Wraps the cursor.execute method"""
        return await self._trace_method(
            self._start_query("execute", query),
            self._self_datadog_name,
            query,
            {},
            self._self_dbm_propagator,
            query,
            *args,
            **kwargs,
        )


class FetchTracedAsyncCursor(TracedAsyncCursor):
    """FetchTracedAsyncCursor for psycopg"""

    async def fetchone(self, *args, **kwargs):
        """Wraps the cursor.fetchone method"""
        return await self._trace_method(*self._fetch_call("fetchone"), *args, **kwargs)

    async def fetchall(self, *args, **kwargs):
        """Wraps the cursor.fetchall method"""
        return await self._trace_method(*self._fetch_call("fetchall"), *args, **kwargs)

    async def fetchmany(self, *args, **kwargs):
        """Wraps the cursor.fetchmany method"""
        return await self._trace_method(*self._fetch_call("fetchmany", args, kwargs), *args, **kwargs)


class TracedAsyncConnection(TracedConnection):
    def __init__(self, conn, pin=None, cfg=config.dbapi2, cursor_cls=None, db_tags=None):
        if not cursor_cls:
            # Do not trace `fetch*` methods by default
            cursor_cls = FetchTracedAsyncCursor if cfg.trace_fetch_methods else TracedAsyncCursor
        super().__init__(conn, pin=pin, cfg=cfg, cursor_cls=cursor_cls, db_tags=db_tags)

    async def __aenter__(self):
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
        return self._entered(await self.__wrapped__.__aenter__())

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        # previous versions of the dbapi didn't support context managers. let's
        # reference the func that would be called to ensure that errors
        # messages will be the same.
        return await self.__wrapped__.__aexit__(exc_type, exc_val, exc_tb)

    def cursor(self, *args, **kwargs):
        cursor = self.__wrapped__.cursor(*args, **kwargs)
        # mysql.connector.aio returns an awaitable cursor.
        if inspect.isawaitable(cursor):

            async def _wrap_cursor():
                awaited_cursor = await cursor
                return self._self_cursor_cls(awaited_cursor, cfg=self._self_config, db_tags=self._self_db_tags)

            return _wrap_cursor()

        return self._self_cursor_cls(cursor, cfg=self._self_config, db_tags=self._self_db_tags)

    async def _trace_method(
        self, method: Callable[..., Any], name: str, extra_tags: dict[str, Any], *args: Any, **kwargs: Any
    ) -> Any:
        if not is_tracing_enabled():
            return await method(*args, **kwargs)

        with core.context_with_event(self._trace_event(name, extra_tags)):
            return await method(*args, **kwargs)

    async def commit(self, *args, **kwargs):
        return await self._trace_method(*self._transaction_call("commit"), *args, **kwargs)

    async def rollback(self, *args, **kwargs):
        return await self._trace_method(*self._transaction_call("rollback"), *args, **kwargs)


class _TracedAwaitable(wrapt.ObjectProxy):
    """Awaitable that wraps what an async driver's `cursor()` call resolves to."""

    def __init__(self, original: Any, wrap_result: Callable[[Any], Any]) -> None:
        super().__init__(original)

        async def traced_result() -> Any:
            return wrap_result(await original)

        self._self_coro = traced_result()

    def __await__(self) -> Generator[Any, None, Any]:
        return self._self_coro.__await__()

    def __iter__(self) -> Generator[Any, None, Any]:
        # aiopg 0.16 uses yield from rather than await.
        return self.__await__()

    def send(self, value: Any) -> Any:
        return self._self_coro.send(value)

    def throw(self, *args: Any) -> Any:
        try:
            return self._self_coro.throw(*args)
        except BaseException:
            self.close()
            raise

    def close(self) -> Any:
        # Keep active awaiters attached so aiopg can notify them of connection closure.
        if inspect.getcoroutinestate(self._self_coro) == inspect.CORO_CREATED:
            self._self_coro.close()
        # aiomysql wraps a future, which has no close().
        if hasattr(self.__wrapped__, "close"):
            return self.__wrapped__.close()


def wrap_cursor_context(context: Any, wrap_result: Callable[[Any], Any]) -> Any:
    """Make an async driver's context-manager-around-a-coroutine yield `wrap_result(resolved value)`."""
    context._coro = _TracedAwaitable(context._coro, wrap_result)
    return context


class TracedCursorContextConnection(wrapt.ObjectProxy):
    """Connection proxy for drivers whose `cursor()` returns a context manager around a coroutine (aiopg, aiomysql).

    The context manager keeps its own type, so `async with conn.cursor() as cur` and `await conn.cursor()` both
    yield a traced cursor.
    """

    def __init__(self, conn: Any, cursor_cls: Any, db_tags: Optional[dict[str, str]] = None) -> None:
        super().__init__(conn)
        # wrapt requires prefix of `_self` for attributes that are only in the
        # proxy (since some of our source objects will use `__slots__`)
        self._self_cursor_cls = cursor_cls
        self._self_db_tags = dict(db_tags) if db_tags else {}

    async def __aenter__(self) -> Any:
        result = await self.__wrapped__.__aenter__()
        return self if result is self.__wrapped__ else result

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> Any:
        # wrapt 1.x does not proxy it.
        return await self.__wrapped__.__aexit__(exc_type, exc_val, exc_tb)

    def cursor(self, *args: Any, **kwargs: Any) -> Any:
        return wrap_cursor_context(self.__wrapped__.cursor(*args, **kwargs), self._trace_cursor)

    def _trace_cursor(self, cursor: Any) -> Any:
        return self._self_cursor_cls(cursor, db_tags=self._self_db_tags)
