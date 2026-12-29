from typing import Any
from typing import Callable

import consul
from wrapt import wrap_function_wrapper as _w

from ddtrace import config
from ddtrace.constants import _SPAN_MEASURED_KEY
from ddtrace.constants import SPAN_KIND
from ddtrace.contrib.internal.trace_utils import ext_service
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import set_service_and_source
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.ext import consul as consulx
from ddtrace.ext import net
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.schema import schematize_url_operation
from ddtrace.internal.schema.span_attribute_schema import SpanDirection
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils.wrappers import unwrap as _u
from ddtrace.trace import tracer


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

        with tracer.trace(
            schematize_url_operation(consulx.CMD, protocol="http", direction=SpanDirection.OUTBOUND),
            resource=resource,
            span_type=SpanTypes.HTTP,
        ) as span:
            set_service_and_source(
                span, ext_service(None, config.consul, default=schematize_service_name(consulx.SERVICE)), config.consul
            )
            span._set_attribute(COMPONENT, config.consul.integration_name)

            span._set_attribute(net.TARGET_HOST, instance.agent.http.host)

            # set span.kind to the type of request being performed
            span._set_attribute(SPAN_KIND, SpanKind.CLIENT)

            span._set_attribute(_SPAN_MEASURED_KEY, 1)
            span._set_attribute(consulx.KEY, path)
            span._set_attribute(consulx.CMD, resource)
            return wrapped(*args, **kwargs)

    return trace_func
