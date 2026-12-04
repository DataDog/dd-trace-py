from ddtrace import config
from ddtrace.contrib.internal.redis_utils import _instrument_redis_cmd
from ddtrace.contrib.internal.redis_utils import _instrument_redis_execute_pipeline
from ddtrace.contrib.internal.redis_utils import _run_redis_command_async
from ddtrace.internal.utils.formats import stringify_cache_args


async def instrumented_async_execute_command(func, instance, args, kwargs):
    with _instrument_redis_cmd(config.redis, instance, args) as ctx:
        return await _run_redis_command_async(ctx=ctx, func=func, args=args, kwargs=kwargs)


async def instrumented_async_execute_pipeline(func, instance, args, kwargs):
    cmds = [stringify_cache_args(c, cmd_max_len=config.redis.cmd_max_length) for c, _ in instance.command_stack]
    with _instrument_redis_execute_pipeline(config.redis, cmds, instance):
        return await func(*args, **kwargs)


def make_instrumented_async_execute_cluster_pipeline(cluster_accessor):
    async def _instrumented_async_execute_cluster_pipeline(func, instance, args, kwargs):
        cmds = [
            stringify_cache_args(c.args, cmd_max_len=config.redis.cmd_max_length) for c in cluster_accessor(instance)
        ]
        with _instrument_redis_execute_pipeline(config.redis, cmds, instance):
            return await func(*args, **kwargs)

    return _instrumented_async_execute_cluster_pipeline
