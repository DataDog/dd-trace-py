from typing import Any
from typing import Callable
from typing import TypeVar

import jinja2
from wrapt import wrap_function_wrapper as _w

from ddtrace import config
from ddtrace.constants import _SPAN_MEASURED_KEY
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import unwrap as _u
from ddtrace.ext import SpanTypes
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.settings import env
from ddtrace.internal.utils import ArgumentError
from ddtrace.internal.utils import get_argument_value
from ddtrace.trace import tracer

from .constants import DEFAULT_TEMPLATE_NAME


_T = TypeVar("_T")


# default settings
config._add(
    "jinja2",
    {
        "service_name": env.get("DD_JINJA2_SERVICE"),
    },
)


def get_version() -> str:
    return getattr(jinja2, "__version__", "")


def _supported_versions() -> dict[str, str]:
    return {"jinja2": ">=2.10"}


def patch() -> None:
    if getattr(jinja2, "__datadog_patch", False):
        # already patched
        return
    setattr(jinja2, "__datadog_patch", True)
    _w(jinja2, "environment.Template.render", _wrap_render)
    _w(jinja2, "environment.Template.generate", _wrap_render)
    _w(jinja2, "environment.Environment.compile", _wrap_compile)
    _w(jinja2, "environment.Environment._load_template", _wrap_load_template)


def unpatch() -> None:
    if not getattr(jinja2, "__datadog_patch", False):
        return
    setattr(jinja2, "__datadog_patch", False)
    _u(jinja2.Template, "render")
    _u(jinja2.Template, "generate")
    _u(jinja2.Environment, "compile")
    _u(jinja2.Environment, "_load_template")


def _wrap_render(
    wrapped: Callable[..., _T], instance: jinja2.Template, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> _T:
    """Wrap `Template.render()` or `Template.generate()`"""
    if not is_tracing_enabled():
        return wrapped(*args, **kwargs)

    template_name = str(instance.name or DEFAULT_TEMPLATE_NAME)
    with tracer.trace("jinja2.render", config.jinja2.service_name, span_type=SpanTypes.TEMPLATE) as span:
        span._set_attribute(COMPONENT, config.jinja2.integration_name)

        span._set_attribute(_SPAN_MEASURED_KEY, 1)
        try:
            return wrapped(*args, **kwargs)
        finally:
            span.resource = template_name
            span._set_attribute("jinja2.template_name", template_name)


def _wrap_compile(
    wrapped: Callable[..., _T], instance: jinja2.Environment, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> _T:
    if not is_tracing_enabled():
        return wrapped(*args, **kwargs)

    try:
        template_name: Any = get_argument_value(args, kwargs, 1, "name")
    except ArgumentError:
        template_name = DEFAULT_TEMPLATE_NAME

    with tracer.trace("jinja2.compile", config.jinja2.service_name, span_type=SpanTypes.TEMPLATE) as span:
        try:
            return wrapped(*args, **kwargs)
        finally:
            span._set_attribute(COMPONENT, config.jinja2.integration_name)

            span.resource = template_name
            span._set_attribute("jinja2.template_name", template_name)


def _wrap_load_template(
    wrapped: Callable[..., jinja2.Template], instance: jinja2.Environment, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> jinja2.Template:
    if not is_tracing_enabled():
        return wrapped(*args, **kwargs)

    template_name: Any = get_argument_value(args, kwargs, 0, "name")
    with tracer.trace("jinja2.load", config.jinja2.service_name, span_type=SpanTypes.TEMPLATE) as span:
        template = None
        try:
            template = wrapped(*args, **kwargs)
            return template
        finally:
            span.resource = template_name
            span._set_attribute("jinja2.template_name", template_name)
            if template and template.filename is not None:
                span._set_attribute("jinja2.template_path", template.filename)
