from typing import Any
from typing import Optional

from ddtrace import config
from ddtrace._trace.events import ServiceMode
from ddtrace.contrib import dbapi_async
from ddtrace.contrib.internal.psycopg.cursor import psycopg2_python_encoding


class AIOTracedCursor(dbapi_async.TracedAsyncCursor):
    """Trace an aiopg cursor through the shared async DB-API cursor."""

    _service_mode = ServiceMode.RESOLVE_AFTER_START

    def __init__(self, cursor: Any, db_tags: Optional[dict[str, str]] = None) -> None:
        super().__init__(cursor, cfg=config.aiopg, db_tags=db_tags, _db_system="postgresql")

    async def __aenter__(self) -> Any:
        result = await self.__wrapped__.__aenter__()
        return self if result is self.__wrapped__ else result

    async def callproc(self, proc: str, *params: Any, args: Any = None) -> Any:
        # Callers may also pass the parameters by the keyword args.
        if args is not None:
            params += (args,)
        return await super().callproc(proc, *params)

    def _dbapi_query_encoding(self) -> str:
        return psycopg2_python_encoding(self.__wrapped__.connection)


class AIOTracedConnection(dbapi_async.TracedCursorContextConnection):
    """TracedConnection wraps a Connection with tracing code."""

    def __init__(
        self,
        conn: Any,
        cursor_cls: type[AIOTracedCursor] = AIOTracedCursor,
        db_tags: Optional[dict[str, str]] = None,
    ) -> None:
        super().__init__(conn, cursor_cls, db_tags)
