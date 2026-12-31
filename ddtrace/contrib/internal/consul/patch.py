from typing import Any
from typing import Callable

import consul
from wrapt import wrap_function_wrapper as _w

from ddtrace import config
from ddtrace._trace.events import TracingEvent
from ddtrace.contrib.internal.trace_utils import ext_service
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.ext import consul as consulx
from ddtrace.ext import net
from ddtrace.internal import core
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.schema import schematize_url_operation
from ddtrace.internal.schema.span_attribute_schema import SpanDirection
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils.wrappers import unwrap as _u


_KV_FUNCS = ["put", "get", "delete"]


def get_version() -> str:
    return getattr(consul, "__version__", "")


def _supported_versions() -> dict[str, str]:
    return {"consul": ">=1.1"}


def patch() -> None:
    if getattr(consul, "__datadog_patch", False):
        return
    consul.__datadog_patch = True

    for f_name in _KV_FUNCS:
        _w("consul", "Consul.KV.%s" % f_name, wrap_function(f_name))


def unpatch() -> None:
    if not getattr(consul, "__datadog_patch", False):
        return
    consul.__datadog_patch = False

    for f_name in _KV_FUNCS:
        _u(consul.Consul.KV, f_name)


def wrap_function(name: str) -> Callable[..., Any]:
    def trace_func(wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        if not is_tracing_enabled():
            return wrapped(*args, **kwargs)

        # Only patch the synchronous implementation
        if not isinstance(instance.agent.http, consul.std.HTTPClient):
            return wrapped(*args, **kwargs)

        path: Any = get_argument_value(args, kwargs, 0, "key")
        resource = name.upper()

        event = TracingEvent.create(
            component=config.consul.integration_name,
            integration_config=config.consul,
            operation_name=schematize_url_operation(consulx.CMD, protocol="http", direction=SpanDirection.OUTBOUND),
            span_type=SpanTypes.HTTP,
            span_kind=SpanKind.CLIENT,
            resource=resource,
            resolve_service_on_end=False,
            tags={net.TARGET_HOST: instance.agent.http.host, consulx.KEY: path, consulx.CMD: resource},
        )
        ctx = core.context_with_event(event)
        # Not on the event: the span starts with the inherited service, which decides its version tag.
        ctx.set_item("service", ext_service(None, config.consul, default=schematize_service_name(consulx.SERVICE)))
        with ctx:
            return wrapped(*args, **kwargs)

    return trace_func
