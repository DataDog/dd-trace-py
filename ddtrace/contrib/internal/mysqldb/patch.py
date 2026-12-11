import MySQLdb
from wrapt import wrap_function_wrapper as _w

from ddtrace import config
from ddtrace.constants import _SPAN_MEASURED_KEY
from ddtrace.constants import SPAN_KIND
from ddtrace.contrib.dbapi import TracedConnection
from ddtrace.contrib.internal.database_utils import configure_database
from ddtrace.contrib.internal.mysqldb.cursor import MySQLdbFetchTracedCursor
from ddtrace.contrib.internal.mysqldb.cursor import MySQLdbTracedCursor
from ddtrace.contrib.internal.trace_utils import _convert_to_string
from ddtrace.contrib.internal.trace_utils import ext_service
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import set_service_and_source
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.ext import db
from ddtrace.ext import net
from ddtrace.internal import core
from ddtrace.internal import integration_hooks
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.core.events.database import DatabaseQueryAdapter
from ddtrace.internal.schema import schematize_database_operation
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.settings import env
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.wrappers import unwrap as _u
from ddtrace.trace import tracer


config._add(
    "mysqldb",
    dict(
        _default_service=schematize_service_name("mysql"),
        _dbapi_span_name_prefix="mysql",
        _dbapi_span_operation_name=schematize_database_operation("mysql.query", database_provider="mysql"),
        trace_fetch_methods=asbool(env.get("DD_MYSQLDB_TRACE_FETCH_METHODS", default=False)),
        trace_connect=asbool(env.get("DD_MYSQLDB_TRACE_CONNECT", default=False)),
        _query_adapter=DatabaseQueryAdapter(0, "query"),
    ),
)

KWPOS_BY_TAG = {
    net.TARGET_HOST: ("host", 0),
    net.SERVER_ADDRESS: ("host", 0),
    db.USER: ("user", 1),
    db.NAME: ("db", 3),
}


def get_version() -> str:
    return ".".join(map(str, MySQLdb.version_info[0:3]))


def _supported_versions() -> dict[str, str]:
    return {"MySQLdb": "*"}


def patch():
    # patch only once
    if getattr(MySQLdb, "_datadog_patch", False):
        return
    MySQLdb._datadog_patch = True

    # `Connection` and `connect` are aliases for
    # `Connect`; patch them too
    _w("MySQLdb", "Connect", _connect)
    if hasattr(MySQLdb, "Connection"):
        _w("MySQLdb", "Connection", _connect)
    if hasattr(MySQLdb, "connect"):
        _w("MySQLdb", "connect", _connect)

    core.dispatch("sql.patch", ())
    integration_hooks.on_patch("mysqldb")
    configure_database(config.mysqldb)


def unpatch():
    if not getattr(MySQLdb, "_datadog_patch", False):
        return
    MySQLdb._datadog_patch = False
    integration_hooks.on_unpatch("mysqldb")

    # unpatch MySQLdb
    _u(MySQLdb, "Connect")
    if hasattr(MySQLdb, "Connection"):
        _u(MySQLdb, "Connection")
    if hasattr(MySQLdb, "connect"):
        _u(MySQLdb, "connect")


def _connect(func, instance, args, kwargs):
    if not is_tracing_enabled() or not config.mysqldb.trace_connect:
        conn = func(*args, **kwargs)
    else:
        with tracer.trace("MySQLdb.connection.connect", span_type=SpanTypes.SQL) as span:
            set_service_and_source(span, ext_service(None, config.mysqldb), config.mysqldb)
            span._set_attribute(COMPONENT, config.mysqldb.integration_name)

            # set span.kind to the type of operation being performed
            span._set_attribute(SPAN_KIND, SpanKind.CLIENT)

            span._set_attribute(_SPAN_MEASURED_KEY, 1)
            conn = func(*args, **kwargs)
    return patch_conn(conn, *args, **kwargs)


def patch_conn(conn, *args, **kwargs):
    tags = {
        t: _convert_to_string(kwargs[k]) if k in kwargs else _convert_to_string(args[p])
        for t, (k, p) in KWPOS_BY_TAG.items()
        if k in kwargs or len(args) > p
    }
    tags[db.SYSTEM] = "mysql"
    tags[net.TARGET_PORT] = _convert_to_string(conn.port)
    cursor_cls = MySQLdbFetchTracedCursor if config.mysqldb.trace_fetch_methods else MySQLdbTracedCursor
    return TracedConnection(conn, cfg=config.mysqldb, cursor_cls=cursor_cls, db_tags=tags)
