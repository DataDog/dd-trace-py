from typing import Any

from opentelemetry import trace
from opentelemetry.instrumentation.psycopg2 import CursorTracer
from opentelemetry.instrumentation.psycopg2 import Psycopg2Instrumentor
from opentelemetry.trace import TracerProvider
import psycopg2
from psycopg2 import sql
from wrapt import wrap_function_wrapper

from ddtrace.contrib.internal.v2._utils import check_patch
from ddtrace.contrib.internal.v2._utils import native_span
from ddtrace.internal import core
from ddtrace.internal.utils.wrappers import unwrap
from ddtrace.propagation._database_monitoring import _DBM_Propagator
from ddtrace.propagation._database_monitoring import default_sql_injector


_patched = False


def get_version() -> str:
    return str(psycopg2.__version__).split()[0]


def _supported_versions() -> dict[str, str]:
    return {"psycopg2": ">=2.7"}


def _inject(comment: str, query: Any) -> Any:
    if isinstance(query, sql.Composable):
        return sql.SQL(comment) + query
    return default_sql_injector(comment, query)


# Reuse the existing untyped DBM helper without changing its API.
_propagator = _DBM_Propagator(0, "query", comment_injector=_inject)  # type: ignore[no-untyped-call]


def _execute(wrapped: Any, instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    cursor, execute, *query_args = args

    def invoke(*call_args: Any, **call_kwargs: Any) -> Any:
        span = native_span(trace.get_current_span(), "psycopg", "sql")
        info = cursor.connection.info
        span.set_tag("db.name", info.dbname)
        span.set_tag("out.host", info.host)
        # Analyze the original tainted query before adding a correlation comment.
        core.dispatch("db_query_check", (call_args, call_kwargs, "psycopg", execute))
        if execute.__name__ in ("execute", "executemany"):
            call_args, call_kwargs = _propagator.inject(span, call_args, call_kwargs)  # type: ignore[no-untyped-call]
        return execute(*call_args, **call_kwargs)

    return wrapped(cursor, invoke, *query_args, **kwargs)


def patch(provider: TracerProvider) -> None:
    global _patched
    if _patched:
        return
    instrumentor = Psycopg2Instrumentor()
    check_patch(psycopg2, instrumentor)
    wrap_function_wrapper(CursorTracer, "traced_execution", _execute)
    try:
        instrumentor.instrument(tracer_provider=provider)
    except BaseException:
        unwrap(CursorTracer, "traced_execution")
        raise
    core.dispatch("sql.patch", ())
    _patched = True


def unpatch() -> None:
    global _patched
    if _patched:
        Psycopg2Instrumentor().uninstrument()
        unwrap(CursorTracer, "traced_execution")
        _patched = False
