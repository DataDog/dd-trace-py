import sqlalchemy
from wrapt import wrap_function_wrapper as _w

from ddtrace.contrib.internal.trace_utils import unwrap
from ddtrace.internal import core

from .engine import _wrap_create_engine


def get_version() -> str:
    return getattr(sqlalchemy, "__version__", "")


def _supported_versions() -> dict[str, str]:
    return {"sqlalchemy": ">=1.3"}


def patch() -> None:
    if getattr(sqlalchemy.engine, "__datadog_patch", False):
        return
    sqlalchemy.engine.__datadog_patch = True

    # patch the engine creation function
    _w("sqlalchemy", "create_engine", _wrap_create_engine)
    _w("sqlalchemy.engine", "create_engine", _wrap_create_engine)

    core.dispatch("sql.patch", ())


def unpatch() -> None:
    # unpatch sqlalchemy
    if getattr(sqlalchemy.engine, "__datadog_patch", False):
        sqlalchemy.engine.__datadog_patch = False
        unwrap(sqlalchemy, "create_engine")
        unwrap(sqlalchemy.engine, "create_engine")
