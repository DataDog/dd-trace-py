from contextlib import nullcontext

from ddtrace import config
from ddtrace.contrib import dbapi
from ddtrace.contrib.internal.psycopg.cursor import Psycopg2FetchTracedCursor
from ddtrace.contrib.internal.psycopg.cursor import Psycopg2TracedCursor
from ddtrace.contrib.internal.psycopg.cursor import Psycopg3FetchTracedCursor
from ddtrace.contrib.internal.psycopg.cursor import Psycopg3TracedCursor
from ddtrace.contrib.internal.psycopg.extensions import _patch_extensions
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import trace_connect
from ddtrace.ext import db
from ddtrace.ext import net
from ddtrace.ext import sql


class Psycopg3TracedConnection(dbapi.TracedConnection):
    def __init__(self, conn, cursor_cls=None, db_tags=None):
        if not cursor_cls:
            # Do not trace `fetch*` methods by default
            cursor_cls = Psycopg3FetchTracedCursor if config.psycopg.trace_fetch_methods else Psycopg3TracedCursor

        super().__init__(conn, cfg=config.psycopg, cursor_cls=cursor_cls, db_tags=db_tags)

    def execute(self, *args, **kwargs):
        """Execute a query and return a cursor to read its results."""

        def patched_execute(*args, **kwargs):
            try:
                cur = self.cursor()
                if kwargs.get("binary", None):
                    cur.format = 1  # set to 1 for binary or 0 if not
                return cur.execute(*args, **kwargs)
            except Exception as ex:
                raise ex.with_traceback(None)

        return patched_execute(*args, **kwargs)


class Psycopg2TracedConnection(dbapi.TracedConnection):
    """TracedConnection wraps a Connection with tracing code."""

    def __init__(self, conn, cursor_cls=None, db_tags=None):
        if not cursor_cls:
            # Do not trace `fetch*` methods by default
            cursor_cls = Psycopg2FetchTracedCursor if config.psycopg.trace_fetch_methods else Psycopg2TracedCursor

        super().__init__(conn, cfg=config.psycopg, cursor_cls=cursor_cls, db_tags=db_tags)


def patch_conn(conn, traced_conn_cls):
    """Wrap will patch the instance so that its queries are traced."""

    # Return the plain connection if it has already been closed
    if hasattr(conn, "closed") and conn.closed:
        return conn

    # ensure we've patched extensions (this is idempotent) in
    # case we're only tracing some connections.
    extensions_to_patch = config.psycopg.get("_extensions_to_patch", None)
    if extensions_to_patch:
        _patch_extensions(extensions_to_patch)

    tags = {
        db.SYSTEM: "postgresql",
    }

    try:
        # if the connection has an info attr, we are using psycopg3
        if hasattr(conn, "dsn"):
            dsn = sql.parse_pg_dsn(conn.dsn)
        else:
            dsn = sql.parse_pg_dsn(conn.info.dsn)
    except Exception:
        # If for any reason we fail to parse the dsn, use an empty placeholder
        dsn = {}

    if dsn:
        # Only add the dsn related tags if available
        tags.update(
            {
                net.TARGET_HOST: dsn.get("host"),
                net.TARGET_PORT: dsn.get("port", 5432),
                net.SERVER_ADDRESS: dsn.get("host"),
                db.NAME: dsn.get("dbname"),
                db.USER: dsn.get("user"),
                "db.application": dsn.get("application_name"),
            }
        )

    c = traced_conn_cls(conn, db_tags=tags)
    return c


def connect_context(psycopg_module, connect_func):
    """Return the context of the connect span, shared by the sync and async wrappers."""
    # trace_connect checks the settings too, but the function that replaces connect may have no name.
    if (
        not getattr(psycopg_module, "_datadog_patch", False)
        or not config.psycopg.trace_connect
        or not is_tracing_enabled()
    ):
        return nullcontext()
    return trace_connect(config.psycopg, f"{connect_func.__module__}.{connect_func.__name__}", config.psycopg.dbms_name)


def patched_connect_factory(psycopg_module):
    def patched_connect(connect_func, _, args, kwargs):
        traced_conn_cls = Psycopg3TracedConnection if psycopg_module.__name__ == "psycopg" else Psycopg2TracedConnection

        with connect_context(psycopg_module, connect_func):
            conn = connect_func(*args, **kwargs)

        return patch_conn(conn, traced_conn_cls=traced_conn_cls)

    return patched_connect
