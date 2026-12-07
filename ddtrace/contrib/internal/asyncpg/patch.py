from __future__ import annotations

from contextlib import nullcontext
from types import ModuleType
from typing import TYPE_CHECKING
from typing import Any
from typing import Callable
from typing import Union

import asyncpg

from ddtrace import config
from ddtrace._trace.events import DatabaseOperationEvent
from ddtrace.contrib.internal.trace_utils import ext_service
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import iswrapped
from ddtrace.contrib.internal.trace_utils import unwrap
from ddtrace.contrib.internal.trace_utils import wrap
from ddtrace.contrib.internal.trace_utils_async import with_traced_module
from ddtrace.ext import db
from ddtrace.ext import net
from ddtrace.internal import core
from ddtrace.internal import integration_hooks
from ddtrace.internal.core.events.database import DatabaseQueryAdapter
from ddtrace.internal.core.events.database import DatabaseQueryPrepareEvent
from ddtrace.internal.core.events.database import DatabaseResultEvent
from ddtrace.internal.core.events.database import configure_database
from ddtrace.internal.logger import get_logger
from ddtrace.internal.schema import schematize_database_operation
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.utils import get_argument_value


if TYPE_CHECKING:  # pragma: no cover
    from asyncpg.prepared_stmt import PreparedStatement


DBMS_NAME = "postgresql"

_PROTOCOL_METHODS = ("execute", "bind_execute", "query", "bind_execute_many")


config._add(
    "asyncpg",
    dict(
        _default_service=schematize_service_name("postgres"),
        _query_adapter=DatabaseQueryAdapter(0, "query"),
    ),
)


log = get_logger(__name__)


def get_version() -> str:
    return getattr(asyncpg, "__version__", "")


def _supported_versions() -> dict[str, str]:
    return {"asyncpg": ">=0.23.0"}


def _get_connection_tags(conn: asyncpg.Connection) -> dict[str, str]:
    addr = conn._addr
    params = conn._params
    host = port = ""
    if isinstance(addr, tuple) and len(addr) == 2:
        host, port = addr
    return {
        net.TARGET_HOST: host,
        net.TARGET_PORT: port,
        net.SERVER_ADDRESS: host,
        db.USER: params.user,
        db.NAME: params.database,
    }


async def _traced_connect(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    """Store connection metadata on the protocol used to execute queries."""
    event = DatabaseOperationEvent(
        component=config.asyncpg.integration_name,
        integration_config=config.asyncpg,
        operation_name="postgres.connect",
        service=ext_service(None, config.asyncpg),
        measured=False,
        tags={db.SYSTEM: DBMS_NAME},
    )
    with core.context_with_event(event) if is_tracing_enabled() else nullcontext() as ctx:
        conn = await func(*args, **kwargs)
        tags = _get_connection_tags(conn)
        tags[db.SYSTEM] = DBMS_NAME
        conn._protocol._datadog_db_tags = tags
        if ctx is not None:
            # Connection metadata is only known once connected, so it is published as the result.
            event.result = DatabaseResultEvent(context=ctx, tags=tags)
        return conn


async def _traced_query(
    tags: dict[str, Any], method: Callable[..., Any], query: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    event = DatabaseOperationEvent(
        component=config.asyncpg.integration_name,
        integration_config=config.asyncpg,
        operation_name=schematize_database_operation("postgres.query", database_provider="postgresql"),
        service=ext_service(None, config.asyncpg),
        resource=query,
        tags={db.SYSTEM: DBMS_NAME, **tags},
    )
    with core.context_with_event(event) as ctx:
        # bind_execute_many uses prepared statements which we want to avoid injection for.
        injection = DatabaseQueryPrepareEvent(
            context=ctx, args=args, kwargs=kwargs, supports_query_rewriting=method.__name__ != "bind_execute_many"
        )
        core.dispatch_event(injection)
        args, kwargs = injection.args, injection.kwargs
        return await method(*args, **kwargs)


@with_traced_module
async def _traced_protocol_execute(asyncpg, func, instance, args, kwargs):
    state: Union[str, PreparedStatement] = get_argument_value(args, kwargs, 0, "state")
    query = state if isinstance(state, str) or isinstance(state, bytes) else state.query
    return await _traced_query(getattr(instance, "_datadog_db_tags", {}), func, query, args, kwargs)


def _patch(asyncpg: ModuleType) -> None:
    wrap(asyncpg, "connect", _traced_connect)
    for method in _PROTOCOL_METHODS:
        wrap(asyncpg.protocol, "Protocol.%s" % method, _traced_protocol_execute(asyncpg))


def patch() -> None:
    import asyncpg

    if getattr(asyncpg, "_datadog_patch", False):
        return

    _patch(asyncpg)

    asyncpg._datadog_patch = True
    integration_hooks.on_patch("asyncpg")
    configure_database(config.asyncpg)


def _unpatch(asyncpg: ModuleType) -> None:
    if iswrapped(asyncpg, "connect"):
        unwrap(asyncpg, "connect")
    for method in _PROTOCOL_METHODS:
        # DEV: Use vars(cls) + delattr rather than iswrapped(cls.attr) + unwrap.
        # iswrapped/getattr access reads the descriptor; under wrapt 2.2.0,
        # FunctionWrapper.__get__ calls the inner Cython method_descriptor's tp_descr_get
        # with Py_None instead of NULL, raising:
        #   TypeError: descriptor 'execute' for 'asyncpg.protocol.protocol.BaseProtocol'
        #              objects doesn't apply to a 'NoneType' object
        # vars()/__dict__ lookup and delattr bypass the descriptor entirely.
        # Using delattr (rather than setattr to the original) also avoids leaving a Cython
        # descriptor shadow in Protocol.__dict__ that a later patch() would re-wrap instead
        # of resolving the method naturally via MRO from BaseProtocol.
        if method in asyncpg.protocol.Protocol.__dict__:
            delattr(asyncpg.protocol.Protocol, method)


def unpatch() -> None:
    import asyncpg

    if not getattr(asyncpg, "_datadog_patch", False):
        return

    _unpatch(asyncpg)

    asyncpg._datadog_patch = False
    integration_hooks.on_unpatch("asyncpg")
