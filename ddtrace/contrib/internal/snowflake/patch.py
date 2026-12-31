import wrapt

from ddtrace import config
from ddtrace._trace.events import DatabaseOperationEvent
from ddtrace.contrib.dbapi import TracedConnection
from ddtrace.contrib.dbapi import TracedCursor
from ddtrace.contrib.internal.trace_utils import unwrap
from ddtrace.ext import db
from ddtrace.ext import net
from ddtrace.internal import core
from ddtrace.internal.core.events.database import DatabaseResultEvent
from ddtrace.internal.core.events.update import ContextUpdateEvent
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.settings import env
from ddtrace.internal.utils.formats import asbool


config._add(
    "snowflake",
    dict(
        _default_service=schematize_service_name("snowflake"),
        # FIXME: consistent prefix span names with other dbapi integrations
        # The snowflake integration was introduced following a different pattern
        # than all other dbapi-compliant integrations. It sets span names to
        # `sql.query` whereas other dbapi-compliant integrations are set to
        # `<integration>.query`.
        _dbapi_span_name_prefix="sql",
        trace_fetch_methods=asbool(env.get("DD_SNOWFLAKE_TRACE_FETCH_METHODS", default=False)),
    ),
)


def get_version() -> str:
    try:
        import snowflake.connector as c
    except AttributeError:
        import sys

        c = sys.modules.get("snowflake.connector")
    return str(c.__version__)


def _supported_versions() -> dict[str, str]:
    return {"snowflake": ">=2.4.6"}


class _SFTracedCursor(TracedCursor):
    def execute(self, command: str, *args: object, **kwargs: object) -> object:
        return super().execute(command, *args, **kwargs)

    def executemany(self, command: str, *args: object, **kwargs: object) -> object:
        return super().executemany(command, *args, **kwargs)

    def _get_post_execute_result(self, context: core.ExecutionContext[DatabaseOperationEvent]) -> DatabaseResultEvent:
        core.dispatch_event(ContextUpdateEvent(context=context, tags={"sfqid": self.__wrapped__.sfqid}))
        return super()._get_post_execute_result(context)


def patch():
    try:
        import snowflake.connector as c
    except AttributeError:
        import sys

        c = sys.modules.get("snowflake.connector")

    if getattr(c, "_datadog_patch", False):
        return
    c._datadog_patch = True

    # snowflake-connector-python 5.0 removed the Connect alias.
    if hasattr(c, "Connect"):
        wrapt.wrap_function_wrapper(c, "Connect", patched_connect)
    wrapt.wrap_function_wrapper(c, "connect", patched_connect)


def unpatch():
    try:
        import snowflake.connector as c
    except AttributeError:
        import sys

        c = sys.modules.get("snowflake.connector")

    if getattr(c, "_datadog_patch", False):
        c._datadog_patch = False

        if hasattr(c, "Connect"):
            unwrap(c, "Connect")
        unwrap(c, "connect")


def patched_connect(connect_func, _, args, kwargs):
    conn = connect_func(*args, **kwargs)
    if isinstance(conn, TracedConnection):
        return conn

    # Add default tags to each query
    tags = {
        net.TARGET_HOST: conn.host,
        net.TARGET_PORT: conn.port,
        net.SERVER_ADDRESS: conn.host,
        db.NAME: conn.database,
        db.SYSTEM: "snowflake",
        db.USER: conn.user,
        "db.application": conn.application,
        "db.schema": conn.schema,
        "db.warehouse": conn.warehouse,
    }

    return TracedConnection(conn, cfg=config.snowflake, cursor_cls=_SFTracedCursor, db_tags=tags)
