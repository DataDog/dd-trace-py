from typing import Any
from typing import Callable

import jinja2
from wrapt import wrap_function_wrapper as _w

from ddtrace import config
from ddtrace._trace.template import TemplateRenderEvent
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import unwrap as _u
from ddtrace.internal import core
from ddtrace.internal.core.events.update import ContextUpdateEvent
from ddtrace.internal.settings import env
from ddtrace.internal.utils import ArgumentError
from ddtrace.internal.utils import get_argument_value

from .constants import DEFAULT_TEMPLATE_NAME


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


def _template_event(operation_name: str, measured: bool = False) -> TemplateRenderEvent:
    return TemplateRenderEvent(
        component=config.jinja2.integration_name,
        integration_config=config.jinja2,
        operation_name=operation_name,
        service=config.jinja2.service_name,
        measured=measured,
    )


def _report_template(ctx: core.ExecutionContext[Any], name: Any, path: Any = None) -> None:
    """Report the template when the operation ends, over what user code set. Unnamed ones get the tag "None"."""
    tags = {"jinja2.template_name": "None" if name is None else name}
    if path is not None:
        tags["jinja2.template_path"] = path
    core.dispatch_event(ContextUpdateEvent(context=ctx, resource=name, tags=tags))


def _wrap_render(
    wrapped: Callable[..., Any], instance: jinja2.Template, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    """Wrap `Template.render()` or `Template.generate()`"""
    if not is_tracing_enabled():
        return wrapped(*args, **kwargs)

    template_name = str(instance.name or DEFAULT_TEMPLATE_NAME)
    with core.context_with_event(_template_event("jinja2.render", measured=True)) as ctx:
        try:
            return wrapped(*args, **kwargs)
        finally:
            _report_template(ctx, template_name)


def _wrap_compile(
    wrapped: Callable[..., Any], instance: jinja2.Environment, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    if not is_tracing_enabled():
        return wrapped(*args, **kwargs)

    try:
        template_name: Any = get_argument_value(args, kwargs, 1, "name")
    except ArgumentError:
        template_name = DEFAULT_TEMPLATE_NAME

    with core.context_with_event(_template_event("jinja2.compile")) as ctx:
        try:
            return wrapped(*args, **kwargs)
        finally:
            _report_template(ctx, template_name)


def _wrap_load_template(
    wrapped: Callable[..., Any], instance: jinja2.Environment, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    if not is_tracing_enabled():
        return wrapped(*args, **kwargs)

    template_name: Any = get_argument_value(args, kwargs, 0, "name")
    with core.context_with_event(_template_event("jinja2.load")) as ctx:
        template = None
        try:
            template = wrapped(*args, **kwargs)
            return template
        finally:
            _report_template(ctx, template_name, getattr(template, "filename", None))
