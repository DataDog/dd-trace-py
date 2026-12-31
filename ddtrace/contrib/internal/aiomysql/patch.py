import aiomysql
import wrapt

from ddtrace import config
from ddtrace.contrib import dbapi_async
from ddtrace.contrib.dbapi import ConnectionEncodingMixin
from ddtrace.contrib.internal.trace_utils import _convert_to_string
from ddtrace.contrib.internal.trace_utils import _normalize_db_tags
from ddtrace.ext import db
from ddtrace.ext import net
from ddtrace.internal.core.events.database import DatabaseResultEvent
from ddtrace.internal.schema import schematize_database_operation
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.utils.wrappers import unwrap
from ddtrace.propagation._database_monitoring import _DBM_Propagator


config._add(
    "aiomysql",
    dict(
        _default_service=schematize_service_name("mysql"),
        _dbapi_span_operation_name=schematize_database_operation("mysql.query", database_provider="mysql"),
        _dbm_propagator=_DBM_Propagator(0, "query"),
    ),
)


def get_version() -> str:
    return getattr(aiomysql, "__version__", "")


def _supported_versions() -> dict[str, str]:
    return {"aiomysql": ">=0.1.0"}


CONN_ATTR_BY_TAG = {
    net.TARGET_HOST: "host",
    net.TARGET_PORT: "port",
    net.SERVER_ADDRESS: "host",
    db.USER: "user",
    db.NAME: "db",
}


async def patched_connect(connect_func, _, args, kwargs):
    conn = await connect_func(*args, **kwargs)
    tags = {}
    for tag, attr in CONN_ATTR_BY_TAG.items():
        if hasattr(conn, attr):
            tags[tag] = _convert_to_string(getattr(conn, attr, None))
    tags[db.SYSTEM] = "mysql"

    return AIOTracedConnection(conn, db_tags=_normalize_db_tags(tags))


class AIOTracedCursor(ConnectionEncodingMixin, dbapi_async.TracedAsyncCursor):
    """Trace an aiomysql cursor through the shared async DB-API cursor."""

    def __init__(self, cursor, db_tags):
        super().__init__(cursor, cfg=config.aiomysql, db_tags=db_tags, _db_system="mysql")

    def _get_post_execute_result(self, context):
        return DatabaseResultEvent(context=context, row_count=self.rowcount, row_number=self.rownumber)

    def callproc(self, *args, **kwargs):
        # Not traced, as before.
        return self.__wrapped__.callproc(*args, **kwargs)


class AIOTracedConnection(dbapi_async.TracedCursorContextConnection):
    def __init__(self, conn, db_tags, cursor_cls=AIOTracedCursor):
        super().__init__(conn, cursor_cls, db_tags)

    async def __aenter__(self):
        # The connection's own context manager yields the untraced connection.
        return await self.__wrapped__.__aenter__()


def patch():
    if getattr(aiomysql, "__datadog_patch", False):
        return
    aiomysql.__datadog_patch = True
    wrapt.wrap_function_wrapper(aiomysql.connection, "_connect", patched_connect)


def unpatch():
    if getattr(aiomysql, "__datadog_patch", False):
        aiomysql.__datadog_patch = False
        unwrap(aiomysql.connection, "_connect")
