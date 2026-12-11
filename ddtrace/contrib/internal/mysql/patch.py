import mysql.connector
from wrapt import wrap_function_wrapper as _w

from ddtrace import config
from ddtrace.contrib.dbapi import TracedConnection
from ddtrace.contrib.dbapi_async import TracedAsyncConnection
from ddtrace.contrib.internal.database_utils import configure_database
from ddtrace.contrib.internal.mysql.cursor import MySQLFetchTracedAsyncCursor
from ddtrace.contrib.internal.mysql.cursor import MySQLFetchTracedCursor
from ddtrace.contrib.internal.mysql.cursor import MySQLTracedAsyncCursor
from ddtrace.contrib.internal.mysql.cursor import MySQLTracedCursor
from ddtrace.contrib.internal.trace_utils import _convert_to_string
from ddtrace.ext import db
from ddtrace.ext import net
from ddtrace.internal import core
from ddtrace.internal import integration_hooks
from ddtrace.internal.core.events.database import DatabaseQueryAdapter
from ddtrace.internal.schema import schematize_database_operation
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.settings import env
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.wrappers import unwrap as _u


config._add(
    "mysql",
    dict(
        _default_service=schematize_service_name("mysql"),
        _dbapi_span_name_prefix="mysql",
        _dbapi_span_operation_name=schematize_database_operation("mysql.query", database_provider="mysql"),
        trace_fetch_methods=asbool(env.get("DD_MYSQL_TRACE_FETCH_METHODS", default=False)),
        _query_adapter=DatabaseQueryAdapter(0, "query"),
    ),
)


def get_version() -> str:
    return mysql.connector.version.VERSION_TEXT


def _supported_versions() -> dict[str, str]:
    return {"mysql": ">=8.0.5"}


CONN_ATTR_BY_TAG = {
    net.TARGET_HOST: "server_host",
    net.TARGET_PORT: "server_port",
    net.SERVER_ADDRESS: "server_host",
    db.USER: "user",
}


def _build_common_conn_tags(conn):
    tags = {}
    for tag_name, attr_name in CONN_ATTR_BY_TAG.items():
        if value := getattr(conn, attr_name, None):
            value = _convert_to_string(value)
            if value is not None:
                tags[tag_name] = value
    return tags


def patch_conn(conn, traced_conn_cls=TracedConnection):
    tags = _build_common_conn_tags(conn)
    # for aio.connector, we cannot access directly database so we have
    # to treat it differently
    if database := _convert_to_string(getattr(conn, "database", None)):
        tags[db.NAME] = database
    tags[db.SYSTEM] = "mysql"
    cursor_cls = MySQLFetchTracedCursor if config.mysql.trace_fetch_methods else MySQLTracedCursor
    return traced_conn_cls(conn, cfg=config.mysql, cursor_cls=cursor_cls, db_tags=tags)


def _connect(func, instance, args, kwargs):
    conn = func(*args, **kwargs)
    return patch_conn(conn)


async def _connect_async(func, instance, args, kwargs):
    conn = await func(*args, **kwargs)
    tags = _build_common_conn_tags(conn)

    try:
        database = await conn.get_database()
        tags[db.NAME] = database
    except Exception:
        database = None

    tags[db.SYSTEM] = "mysql"
    cursor_cls = MySQLFetchTracedAsyncCursor if config.mysql.trace_fetch_methods else MySQLTracedAsyncCursor
    return TracedAsyncConnection(conn, cfg=config.mysql, cursor_cls=cursor_cls, db_tags=tags)


def patch():
    if getattr(mysql, "_datadog_patch", False):
        return

    mysql._datadog_patch = True
    _w("mysql.connector", "connect", _connect)
    # Connect is a separate module binding for the same function, so it must be wrapped independently.
    if hasattr(mysql.connector, "Connect"):
        _w("mysql.connector", "Connect", _connect)

    if getattr(mysql.connector, "aio", None):
        _w("mysql.connector.aio", "connect", _connect_async)

    core.dispatch("sql.patch", ())
    integration_hooks.on_patch("mysql")
    configure_database(config.mysql)


def unpatch():
    if not getattr(mysql, "_datadog_patch", False):
        return

    mysql._datadog_patch = False
    integration_hooks.on_unpatch("mysql")
    _u(mysql.connector, "connect")
    if hasattr(mysql.connector, "Connect"):
        _u(mysql.connector, "Connect")

    if getattr(mysql.connector, "aio", None):
        _u(mysql.connector.aio, "connect")
