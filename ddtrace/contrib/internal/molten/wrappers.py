from typing import Any
from typing import Callable
from typing import cast

import molten
import wrapt

from ddtrace import config
from ddtrace._trace.events import TracingEvent
from ddtrace.contrib import trace_utils
from ddtrace.contrib._events.molten import MoltenRouteEvent
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.ext import SpanKind
from ddtrace.internal import core
from ddtrace.internal.utils.importlib import func_name


MOLTEN_REQUEST_CONTEXT_KEY = "molten.request.context"


def trace_wrapped(resource: str, wrapped: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    if not getattr(molten, "_datadog_patch", False) or not is_tracing_enabled():
        return wrapped(*args, **kwargs)

    with core.context_with_event(
        TracingEvent.create(
            operation_name=func_name(wrapped),
            component=config.molten.integration_name,
            integration_config=config.molten,
            service=trace_utils.int_service(None, config.molten),
            resource=resource,
            span_type="",  # no SpanType matches
            span_kind=SpanKind.SERVER,
            measured=False,
        )
    ):
        return wrapped(*args, **kwargs)


_RouteDecorator = Callable[[Callable[..., Any]], Callable[..., Any]]


def trace_func(resource: str) -> _RouteDecorator:
    def _trace_func(wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        return trace_wrapped(resource, wrapped, *args, **kwargs)

    return cast(_RouteDecorator, wrapt.function_wrapper(_trace_func))


class WrapperComponent(wrapt.ObjectProxy):  # type: ignore[misc]
    def can_handle_parameter(self, *args: Any, **kwargs: Any) -> Any:
        func = self.__wrapped__.can_handle_parameter
        cname = func_name(self.__wrapped__)
        resource = f"{cname}.{func.__name__}"
        return trace_wrapped(resource, func, *args, **kwargs)


class WrapperRenderer(wrapt.ObjectProxy):  # type: ignore[misc]
    def render(self, *args: Any, **kwargs: Any) -> Any:
        func = self.__wrapped__.render
        cname = func_name(self.__wrapped__)
        resource = f"{cname}.{func.__name__}"
        return trace_wrapped(resource, func, *args, **kwargs)


class WrapperMiddleware(wrapt.ObjectProxy):  # type: ignore[misc]
    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        func = self.__wrapped__.__call__
        resource = func_name(self.__wrapped__)
        return trace_wrapped(resource, func, *args, **kwargs)


class WrapperRouter(wrapt.ObjectProxy):  # type: ignore[misc]
    def match(self, *args: Any, **kwargs: Any) -> Any:
        func = self.__wrapped__.match
        route_and_params = func(*args, **kwargs)

        if not getattr(molten, "_datadog_patch", False) or not is_tracing_enabled():
            return route_and_params

        if route_and_params is not None:
            route, params = route_and_params
            route.handler = trace_func(func_name(route.handler))(route.handler)

            request_context = core.find_item(MOLTEN_REQUEST_CONTEXT_KEY)
            if request_context is not None:
                core.dispatch_event(
                    MoltenRouteEvent(
                        request_context=request_context,
                        resource=f"{route.method} {route.template}",
                        request_route=route.template,
                        route_name=route.name,
                    )
                )

            return route, params
        return route_and_params
