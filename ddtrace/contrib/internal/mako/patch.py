from typing import Any
from typing import Callable
from typing import Optional

import mako
from mako.template import DefTemplate

from ddtrace import config
from ddtrace._trace.template import TemplateRenderEvent
from ddtrace.contrib.internal.trace_utils import int_service
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import unwrap as _u
from ddtrace.contrib.internal.trace_utils import wrap as _w
from ddtrace.internal import core
from ddtrace.internal.core.events.update import ContextUpdateEvent
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.utils.importlib import func_name

from .constants import DEFAULT_TEMPLATE_NAME


def get_version() -> str:
    return getattr(mako, "__version__", "")


def _supported_versions() -> dict[str, str]:
    return {"mako": ">=1.0.0"}


def patch() -> None:
    if getattr(mako, "__datadog_patch", False):
        # already patched
        return
    mako.__datadog_patch = True

    _w(mako, "template.Template.render", _wrap_render)
    _w(mako, "template.Template.render_unicode", _wrap_render)
    _w(mako, "template.Template.render_context", _wrap_render)


def unpatch() -> None:
    if not getattr(mako, "__datadog_patch", False):
        return
    mako.__datadog_patch = False

    _u(mako.template.Template, "render")
    _u(mako.template.Template, "render_unicode")
    _u(mako.template.Template, "render_context")


def _wrap_render(wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    if not is_tracing_enabled():
        return wrapped(*args, **kwargs)

    # Determine the resource and `mako.template_name` tag value
    # DefTemplate is a wrapper around a callable from another template, it does not have a filename
    # https://github.com/sqlalchemy/mako/blob/c2c690ac9add584f2216dc655cdf8215b24ef03c/mako/template.py#L603-L622
    template_name: Optional[str]
    if isinstance(instance, DefTemplate) and hasattr(instance, "callable_"):
        template_name = func_name(instance.callable_)
    else:
        template_name = getattr(instance, "filename", None)
    template_name = template_name or DEFAULT_TEMPLATE_NAME

    with core.context_with_event(
        TemplateRenderEvent(
            component=config.mako.integration_name,
            integration_config=config.mako,
            operation_name=func_name(wrapped),
            service=int_service(None, config.mako, schematize_service_name("mako")),
            measured=True,
        )
    ) as ctx:
        try:
            return wrapped(*args, **kwargs)
        finally:
            core.dispatch_event(
                ContextUpdateEvent(context=ctx, resource=template_name, tags={"mako.template_name": template_name})
            )
