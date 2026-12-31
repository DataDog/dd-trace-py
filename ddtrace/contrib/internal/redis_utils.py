from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from types import ModuleType
from typing import Any
from typing import Optional
from typing import Union

from ddtrace._trace.events import DatabaseOperationEvent
from ddtrace.constants import SPAN_KIND
from ddtrace.contrib.internal import trace_utils
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.ext import db
from ddtrace.ext import net
from ddtrace.ext import redis as redisx
from ddtrace.internal import core
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.core.events.database import DatabaseResultEvent
from ddtrace.internal.logger import get_logger
from ddtrace.internal.schema import schematize_cache_operation
from ddtrace.internal.span_bus import span_from_context
from ddtrace.internal.utils.formats import stringify_cache_args


log = get_logger(__name__)


SINGLE_KEY_COMMANDS = [
    "GET",
    "GETDEL",
    "GETEX",
    "GETRANGE",
    "GETSET",
    "LINDEX",
    "LRANGE",
    "RPOP",
    "LPOP",
    "HGET",
    "HGETALL",
    "HKEYS",
    "HMGET",
    "HRANDFIELD",
    "HVALS",
]
MULTI_KEY_COMMANDS = ["MGET"]
ROW_RETURNING_COMMANDS = SINGLE_KEY_COMMANDS + MULTI_KEY_COMMANDS


def determine_row_count(redis_command: str, result: Optional[Union[list, dict, str]]) -> int:
    empty_results = [b"", [], {}, None]
    # result can be an empty list / dict / string
    if result not in empty_results:
        if redis_command == "MGET":
            # only include valid key results within count
            result = [x for x in result if x not in empty_results]
            return len(result)
        elif redis_command == "HMGET":
            # only include valid key results within count
            result = [x for x in result if x not in empty_results]
            return 1 if len(result) > 0 else 0
        else:
            return 1
    else:
        return 0


async def _run_redis_command_async(ctx: core.ExecutionContext, func, args, kwargs):
    parsed_command = stringify_cache_args(args)
    redis_command = parsed_command.split(" ")[0]
    rowcount = None
    result = None
    try:
        result = await func(*args, **kwargs)
        return result
    except BaseException:
        rowcount = 0
        raise
    finally:
        if rowcount is None:
            rowcount = determine_row_count(redis_command=redis_command, result=result)
        if redis_command not in ROW_RETURNING_COMMANDS:
            rowcount = None
        core.dispatch("redis.async_command.post", (ctx, rowcount))


def _extract_conn_tags(conn_kwargs, ext: ModuleType = redisx) -> dict[str, str]:
    try:
        conn_tags = {
            net.TARGET_HOST: conn_kwargs["host"],
            net.TARGET_PORT: conn_kwargs["port"],
            net.SERVER_ADDRESS: conn_kwargs["host"],
            ext.DB: conn_kwargs.get("db") or 0,
        }
        client_name = conn_kwargs.get("client_name")
        if client_name:
            conn_tags[ext.CLIENT_NAME] = client_name
        return conn_tags
    except Exception:
        return {}


def _extract_cluster_conn_tags(instance) -> dict:
    # startup_nodes is a list in redis-py 4.x and a dict keyed by "host:port" in 5.x;
    # first node is used as the representative host.
    # Node values may be ClusterNode objects (.host/.port) or plain dicts depending on the version.
    try:
        startup_nodes = instance.nodes_manager.startup_nodes

        if isinstance(startup_nodes, dict):
            first_node = next(iter(startup_nodes.values()), None)
        else:
            first_node = startup_nodes[0] if startup_nodes else None

        if not first_node:
            return {}

        if isinstance(first_node, dict):
            host = first_node.get("host")
            port = first_node.get("port")
        else:
            host = first_node.host
            port = first_node.port

        if not host:
            return {}

        return {
            net.TARGET_HOST: host,
            net.TARGET_PORT: port,
            net.SERVER_ADDRESS: host,
            redisx.DB: 0,
        }
    except Exception:
        log.debug("Failed to extract cluster connection tags", exc_info=True)
        return {}


def _build_tags(query, instance, integration_name):
    ret = dict()
    ret[SPAN_KIND] = SpanKind.CLIENT
    ret[COMPONENT] = integration_name
    ret[db.SYSTEM] = redisx.APP
    if query is not None:
        span_name = schematize_cache_operation(redisx.RAWCMD, cache_provider=redisx.APP)  # type: ignore[operator]
        ret[span_name] = query
    if hasattr(instance, "connection_pool"):
        for key, value in _extract_conn_tags(instance.connection_pool.connection_kwargs).items():
            ret[key] = value
    elif hasattr(instance, "nodes_manager"):
        # RedisCluster has no connection_pool; extract peer tags from nodes_manager instead.
        ret.update(_extract_cluster_conn_tags(instance))
    return ret


def _make_cluster_pipeline_accessor(is_async: bool = False) -> Callable[[object], list]:
    """Return a function that reads the command stack from a ClusterPipeline.

    The sync and async ClusterPipeline implementations switched to the
    _execution_strategy pattern at different versions:
      - sync:  >=6.1 uses _execution_strategy._command_queue, <6.1 uses command_stack
      - async: >=6.2 uses _execution_strategy._command_queue, <6.2 uses _command_stack

    Resolved once at patch time so the hot path is a single attribute lookup.
    """
    import redis as _redis

    strategy_version = (6, 2) if is_async else (6, 1)

    if _redis.VERSION >= strategy_version:

        def _get_commands(instance: object) -> list:
            return instance._execution_strategy._command_queue  # type: ignore[attr-defined]

    elif is_async:

        def _get_commands(instance: object) -> list:
            return instance._command_stack  # type: ignore[attr-defined]

    else:

        def _get_commands(instance: object) -> list:
            return instance.command_stack  # type: ignore[attr-defined]

    return _get_commands


@contextmanager
def _instrument_redis_execute_pipeline(config_integration, cmds, instance):
    cmd_string = resource = "\n".join(cmds)
    if config_integration.resource_only_command:
        resource = "\n".join([cmd.split(" ")[0] for cmd in cmds])

    with core.context_with_data(
        "redis.execute_pipeline",
        span_name=schematize_cache_operation(redisx.CMD, cache_provider=redisx.APP),
        resource=resource,
        service=trace_utils.ext_service(None, config_integration),
        span_type=SpanTypes.REDIS,
        measured=True,
        tags=_build_tags(cmd_string, instance, config_integration.integration_name),
        integration_config=config_integration,
    ) as ctx:
        core.dispatch("redis.execute_pipeline", (ctx, config_integration, len(cmds), instance, cmd_string))
        yield span_from_context(ctx)


@contextmanager
def _instrument_redis_cmd(config_integration, instance, args):
    query = stringify_cache_args(args, cmd_max_len=config_integration.cmd_max_length)
    with core.context_with_data(
        "redis.command",
        span_name=schematize_cache_operation(redisx.CMD, cache_provider=redisx.APP),
        service=trace_utils.ext_service(None, config_integration),
        span_type=SpanTypes.REDIS,
        resource=query.split(" ")[0] if config_integration.resource_only_command else query,
        measured=True,
        tags=_build_tags(query, instance, config_integration.integration_name),
        integration_config=config_integration,
    ) as ctx:
        core.dispatch("redis.execute_pipeline", (ctx, config_integration, args, instance, query))
        yield ctx


# TODO: move redis, aredis, yaaredis and rediscluster onto the event-based helpers below, then delete
# _instrument_redis_cmd, _instrument_redis_execute_pipeline and _run_redis_command_async.
@dataclass(frozen=True)
class _RedisFamily:
    """What differs between client libraries that share the event-based helpers below."""

    ext: ModuleType  # ddtrace.ext.redis or ddtrace.ext.valkey: tag names and the db.system value
    event_class: type[DatabaseOperationEvent]


def _conn_tag_value(key: str, value: Any) -> Any:
    # Match Span.set_tag: the subscriber writes tags as given, so coerce the port to int and bytes/bool to str.
    if key == net.TARGET_PORT:
        try:
            return int(value)
        except (TypeError, ValueError):
            return value
    if isinstance(value, (bool, bytes)):
        return str(value)
    return value


def _family_tags(family: _RedisFamily, query: str, instance: Any) -> dict[str, Any]:
    tags: dict[str, Any] = {
        db.SYSTEM: family.ext.APP,
        schematize_cache_operation(family.ext.RAWCMD, cache_provider=family.ext.APP): query,
    }
    # some clients have no connection_pool attribute (cluster clients, aiovalkey v1.3)
    if hasattr(instance, "connection_pool"):
        for key, value in _extract_conn_tags(instance.connection_pool.connection_kwargs, family.ext).items():
            tags[key] = _conn_tag_value(key, value)
    return tags


def _command_event(family: _RedisFamily, config_integration, resource: str, tags: dict[str, Any]):
    return family.event_class(
        component=config_integration.integration_name,
        integration_config=config_integration,
        operation_name=schematize_cache_operation(family.ext.CMD, cache_provider=family.ext.APP),
        service=trace_utils.ext_service(None, config_integration),
        resource=resource,
        tags=tags,
    )


@contextmanager
def _instrument_command(family: _RedisFamily, config_integration, instance, args):
    query = stringify_cache_args(args, cmd_max_len=config_integration.cmd_max_length)
    tags = _family_tags(family, query, instance)
    tags[family.ext.ARGS_LEN] = len(args)
    resource = query.split(" ")[0] if config_integration.resource_only_command else query
    with core.context_with_event(_command_event(family, config_integration, resource, tags)) as ctx:
        yield ctx


@contextmanager
def _instrument_pipeline(family: _RedisFamily, config_integration, cmds: list[str], instance):
    cmd_string = resource = "\n".join(cmds)
    if config_integration.resource_only_command:
        resource = "\n".join([cmd.split(" ")[0] for cmd in cmds])
    tags = _family_tags(family, cmd_string, instance)
    tags[family.ext.PIPELINE_LEN] = len(cmds)
    with core.context_with_event(_command_event(family, config_integration, resource, tags)) as ctx:
        yield ctx


def _command_name(args) -> str:
    return stringify_cache_args(args).split(" ")[0]


def _record_row_count(ctx: core.ExecutionContext, command: str, result: Any, failed: bool) -> None:
    if command not in ROW_RETURNING_COMMANDS:
        return
    row_count = 0 if failed else determine_row_count(redis_command=command, result=result)
    ctx.event.result = DatabaseResultEvent(context=ctx, row_count=row_count)


def _run_command(ctx: core.ExecutionContext, func, args, kwargs):
    command = _command_name(args)
    result = None
    failed = False
    try:
        result = func(*args, **kwargs)
        return result
    except Exception:
        failed = True
        raise
    finally:
        _record_row_count(ctx, command, result, failed)


async def _run_command_async(ctx: core.ExecutionContext, func, args, kwargs):
    command = _command_name(args)
    result = None
    failed = False
    try:
        result = await func(*args, **kwargs)
        return result
    except BaseException:
        failed = True
        raise
    finally:
        _record_row_count(ctx, command, result, failed)


def _execute_command_wrapper(family: _RedisFamily, config_integration):
    def _traced_execute_command(func, instance, args, kwargs):
        with _instrument_command(family, config_integration, instance, args) as ctx:
            return _run_command(ctx, func, args, kwargs)

    return _traced_execute_command


def _async_execute_command_wrapper(family: _RedisFamily, config_integration):
    async def _traced_execute_command(func, instance, args, kwargs):
        with _instrument_command(family, config_integration, instance, args) as ctx:
            return await _run_command_async(ctx, func, args, kwargs)

    return _traced_execute_command


def _stack_commands(config_integration, stack) -> list[str]:
    """Stringify a pipeline stack of (args, options) tuples."""
    return [stringify_cache_args(c, cmd_max_len=config_integration.cmd_max_length) for c, _ in stack]


def _cluster_stack_commands(config_integration, stack) -> list[str]:
    """Stringify a cluster pipeline stack of command objects carrying .args."""
    return [stringify_cache_args(c.args, cmd_max_len=config_integration.cmd_max_length) for c in stack]


def _execute_pipeline_wrapper(family: _RedisFamily, config_integration, get_commands):
    """get_commands(config_integration, instance) returns the stringified queued commands."""

    def _traced_execute_pipeline(func, instance, args, kwargs):
        with _instrument_pipeline(family, config_integration, get_commands(config_integration, instance), instance):
            return func(*args, **kwargs)

    return _traced_execute_pipeline


def _async_execute_pipeline_wrapper(family: _RedisFamily, config_integration, get_commands):
    async def _traced_execute_pipeline(func, instance, args, kwargs):
        with _instrument_pipeline(family, config_integration, get_commands(config_integration, instance), instance):
            return await func(*args, **kwargs)

    return _traced_execute_pipeline
