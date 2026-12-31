from typing import Any
from typing import Callable

import aiohttp_jinja2

from ddtrace import config
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import unwrap
from ddtrace.contrib.internal.trace_utils import wrap
from ddtrace.ext import SpanTypes
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.utils import get_argument_value
from ddtrace.trace import tracer


config._add(
    "aiohttp_jinja2",
    dict(),
)


def get_version() -> str:
    return getattr(aiohttp_jinja2, "__version__", "")


def _supported_versions() -> dict[str, str]:
    return {"aiohttp_jinja2": ">=1.5.0"}


def traced_render_template(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    if not is_tracing_enabled():
        return func(*args, **kwargs)

    # original signature:
    # render_template(template_name, request, context, *, app_key=APP_KEY, encoding='utf-8')
    template_name = get_argument_value(args, kwargs, 0, "template_name")
    request: Any = get_argument_value(args, kwargs, 1, "request")
    get_env_kwargs = {}
    if "app_key" in kwargs:
        get_env_kwargs["app_key"] = kwargs["app_key"]
    env = aiohttp_jinja2.get_env(request.app, **get_env_kwargs)

    # the prefix is available only on PackageLoader
    template_prefix = getattr(env.loader, "package_path", "")
    template_meta = "%s/%s" % (template_prefix, template_name)

    with tracer.trace("aiohttp.template", span_type=SpanTypes.TEMPLATE) as span:
        span._set_attribute(COMPONENT, config.aiohttp_jinja2.integration_name)

        span._set_attribute("aiohttp.template", template_meta)
        return func(*args, **kwargs)


def _patch(aiohttp_jinja2: Any) -> None:
    wrap("aiohttp_jinja2", "render_template", traced_render_template)


def patch() -> None:
    import aiohttp_jinja2

    if getattr(aiohttp_jinja2, "_datadog_patch", False):
        return

    _patch(aiohttp_jinja2)

    aiohttp_jinja2._datadog_patch = True


def _unpatch(aiohttp_jinja2: Any) -> None:
    unwrap(aiohttp_jinja2, "render_template")


def unpatch() -> None:
    import aiohttp_jinja2

    if not getattr(aiohttp_jinja2, "_datadog_patch", False):
        return

    _unpatch(aiohttp_jinja2)

    aiohttp_jinja2._datadog_patch = False
