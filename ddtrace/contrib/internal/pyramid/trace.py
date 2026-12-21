from typing import Any
from typing import Callable

from pyramid.config import Configurator
from pyramid.httpexceptions import HTTPException
from pyramid.registry import Registry
import pyramid.renderers
from pyramid.request import Request
from pyramid.response import Response
from pyramid.settings import asbool
import wrapt

from ddtrace import config
from ddtrace.contrib._events.web_framework import WebFrameworkRequestEvent
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from ddtrace.internal.compat import is_wrapted
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.logger import get_logger
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.span_bus import span_from_context

# project
from ddtrace.trace import tracer

from .constants import SETTINGS_DISTRIBUTED_TRACING
from .constants import SETTINGS_SERVICE
from .constants import SETTINGS_TRACE_ENABLED


log = get_logger(__name__)

DD_TWEEN_NAME = "ddtrace.contrib.pyramid:trace_tween_factory"


def trace_pyramid(config: Configurator) -> None:
    config.include("ddtrace.contrib.pyramid")


def includeme(config: Configurator) -> None:
    # Add our tween just before the default exception handler
    config.add_tween(DD_TWEEN_NAME, over=pyramid.tweens.EXCVIEW)
    # ensure we only patch the renderer once.
    if not is_wrapted(pyramid.renderers.RendererHelper.render):
        wrapt.wrap_function_wrapper("pyramid.renderers", "RendererHelper.render", trace_render)


def trace_render(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    # If the request is not traced, we do not trace
    request = kwargs.get("request", {})
    if not request:
        log.debug("No request passed to render, will not be traced")
        return func(*args, **kwargs)

    with tracer.trace("pyramid.render", span_type=SpanTypes.TEMPLATE) as span:
        span._set_attribute(COMPONENT, config.pyramid.integration_name)

        return func(*args, **kwargs)


def trace_tween_factory(handler: Callable[[Request], Response], registry: Registry) -> Callable[[Request], Response]:
    # configuration
    settings = registry.settings
    service = settings.get(SETTINGS_SERVICE) or schematize_service_name("pyramid")
    enabled = asbool(settings.get(SETTINGS_TRACE_ENABLED, tracer.enabled))

    # ensure distributed tracing within pyramid settings matches config
    config.pyramid.distributed_tracing_enabled = asbool(settings.get(SETTINGS_DISTRIBUTED_TRACING, True))

    if enabled:
        # make a request tracing function
        def trace_tween(request: Request) -> Response:
            with core.context_with_event(
                WebFrameworkRequestEvent(
                    http_operation="pyramid.request",
                    service=service,
                    resource="404",
                    integration_config=config.pyramid,
                    component=config.pyramid.integration_name,
                    request_headers=request.headers,
                    request_url=request.url,
                    request_method=request.method,
                    request_route=None,
                    query=request.query_string,
                    activate_distributed_headers=True,
                    headers_case_sensitive=True,
                )
            ) as ctx:
                response = None
                status = None
                try:
                    response = handler(request)
                except HTTPException as e:
                    # If the exception is a pyramid HTTPException,
                    # that's still valuable information that isn't necessarily
                    # a 500. For instance, HTTPFound is a 302.
                    # As described in docs, Pyramid exceptions are all valid
                    # response types
                    response = e
                    raise
                except BaseException:
                    status = 500
                    raise
                finally:
                    event: WebFrameworkRequestEvent = ctx.event
                    # set request tags
                    if request.matched_route:
                        event.resource = f"{request.method} {request.matched_route.name}"
                        event.request_route = request.matched_route.pattern
                        span_from_context(ctx)._set_attribute("pyramid.route.name", request.matched_route.name)
                    # set response tags
                    if response:
                        status = response.status_code
                        response_headers = response.headers
                    else:
                        response_headers = {}
                    event.response_headers = response_headers
                    event.response_status_code = status

                return response

        return trace_tween

    # if timing support is not enabled, return the original handler
    return handler
