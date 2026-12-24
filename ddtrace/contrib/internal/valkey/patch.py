import valkey
import wrapt

from ddtrace import config
from ddtrace.contrib._events.valkey import ValkeyCommandEvent
from ddtrace.contrib.internal.redis_utils import _async_execute_command_wrapper
from ddtrace.contrib.internal.redis_utils import _async_execute_pipeline_wrapper
from ddtrace.contrib.internal.redis_utils import _cluster_stack_commands
from ddtrace.contrib.internal.redis_utils import _execute_command_wrapper
from ddtrace.contrib.internal.redis_utils import _execute_pipeline_wrapper
from ddtrace.contrib.internal.redis_utils import _RedisFamily
from ddtrace.contrib.internal.redis_utils import _stack_commands
from ddtrace.contrib.trace_utils import unwrap
from ddtrace.ext import valkey as valkeyx
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.settings import env
from ddtrace.internal.utils.formats import CMD_MAX_LEN
from ddtrace.internal.utils.formats import asbool


config._add(
    "valkey",
    {
        "_default_service": schematize_service_name("valkey"),
        "cmd_max_length": int(env.get("DD_VALKEY_CMD_MAX_LENGTH", CMD_MAX_LEN)),
        "resource_only_command": asbool(env.get("DD_VALKEY_RESOURCE_ONLY_COMMAND", True)),
    },
)


def get_version() -> str:
    return getattr(valkey, "__version__", "")


def _supported_versions() -> dict[str, str]:
    return {"valkey": ">=6.0.0"}


_VALKEY = _RedisFamily(ext=valkeyx, event_class=ValkeyCommandEvent)


def _pipeline_commands(config_integration, instance):
    return _stack_commands(config_integration, instance.command_stack)


def _cluster_pipeline_commands(config_integration, instance):
    return _cluster_stack_commands(config_integration, instance.command_stack)


def _async_cluster_pipeline_commands(config_integration, instance):
    return _cluster_stack_commands(config_integration, instance._command_stack)


def patch():
    """Patch the instrumented methods

    This duplicated doesn't look nice. The nicer alternative is to use an ObjectProxy on top
    of Valkey and StrictValkey. However, it means that any "import valkey.Valkey" won't be instrumented.
    """
    if getattr(valkey, "_datadog_patch", False):
        return
    valkey._datadog_patch = True

    _w = wrapt.wrap_function_wrapper
    execute_command = _execute_command_wrapper(_VALKEY, config.valkey)
    async_execute_command = _async_execute_command_wrapper(_VALKEY, config.valkey)

    _w("valkey", "Valkey.execute_command", execute_command)
    _w("valkey.client", "Pipeline.execute", _execute_pipeline_wrapper(_VALKEY, config.valkey, _pipeline_commands))
    _w("valkey.client", "Pipeline.immediate_execute_command", execute_command)
    _w("valkey.cluster", "ValkeyCluster.execute_command", execute_command)
    _w(
        "valkey.cluster",
        "ClusterPipeline.execute",
        _execute_pipeline_wrapper(_VALKEY, config.valkey, _cluster_pipeline_commands),
    )

    _w("valkey.asyncio.client", "Valkey.execute_command", async_execute_command)
    _w(
        "valkey.asyncio.client",
        "Pipeline.execute",
        _async_execute_pipeline_wrapper(_VALKEY, config.valkey, _pipeline_commands),
    )
    _w("valkey.asyncio.client", "Pipeline.immediate_execute_command", async_execute_command)

    _w("valkey.asyncio.cluster", "ValkeyCluster.execute_command", async_execute_command)
    _w(
        "valkey.asyncio.cluster",
        "ClusterPipeline.execute",
        _async_execute_pipeline_wrapper(_VALKEY, config.valkey, _async_cluster_pipeline_commands),
    )


def unpatch():
    if getattr(valkey, "_datadog_patch", False):
        valkey._datadog_patch = False

        unwrap(valkey.Valkey, "execute_command")
        unwrap(valkey.client.Pipeline, "execute")
        unwrap(valkey.client.Pipeline, "immediate_execute_command")
        unwrap(valkey.cluster.ValkeyCluster, "execute_command")
        unwrap(valkey.cluster.ClusterPipeline, "execute")
        unwrap(valkey.asyncio.client.Valkey, "execute_command")
        unwrap(valkey.asyncio.client.Pipeline, "execute")
        unwrap(valkey.asyncio.client.Pipeline, "immediate_execute_command")
        unwrap(valkey.asyncio.cluster.ValkeyCluster, "execute_command")
        unwrap(valkey.asyncio.cluster.ClusterPipeline, "execute")
