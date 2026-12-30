from wrapt import function_wrapper

from ddtrace import config
from ddtrace._trace.events import ServiceMode
from ddtrace._trace.events import TracingEvent
from ddtrace.contrib import trace_utils
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.internal import core
from ddtrace.internal.core.events.web import WebViewCallEvent
from ddtrace.internal.logger import get_logger
from ddtrace.internal.utils.importlib import func_name


log = get_logger(__name__)


def wrap_view(instance, func, name=None, resource=None):
    return _wrap_call_with_tracing_check(func, instance, name or func_name(func), resource=resource, is_view=True)


def flask_span_event(operation_name, span_type=None, service_mode=ServiceMode.RESOLVE, **fields):
    """A span of the Flask integration below the request span, other than templates."""
    return TracingEvent.create(
        component=config.flask.integration_name,
        integration_config=config.flask,
        operation_name=operation_name,
        span_type=span_type,
        span_kind="",
        measured=False,
        service_mode=service_mode,
        # Application code can change the service of these spans while they run.
        resolve_service_on_end=False,
        **fields,
    )


def _wrap_call(wrapped, name, resource=None, signal=None, span_type=None, is_view=False, args=None, kwargs=None):
    args = args or []
    kwargs = kwargs or {}
    event = flask_span_event(
        name,
        span_type=span_type,
        resource=resource,
        service=trace_utils.int_service(None, config.flask),
        tags={"flask.signal": signal} if signal else None,
    )
    with core.context_with_event(event) as ctx:
        if is_view and core.has_listeners(WebViewCallEvent.event_name):
            call = WebViewCallEvent(context=ctx, kwargs=kwargs)
            core.dispatch_event(call)
            if call.response_override is not None:
                # Returning a tuple avoids Flask's error handling (handle_exception, handle_http_exception), which
                # would create extra spans.
                status, headers, body = call.response_override
                return body, status, headers
            kwargs = call.kwargs

        return wrapped(*args, **kwargs)


def _wrap_call_with_tracing_check(func, instance, name, resource=None, signal=None, is_view=False):
    @function_wrapper
    def patch_func(wrapped, _instance, args, kwargs):
        if not is_tracing_enabled():
            return wrapped(*args, **kwargs)
        return _wrap_call(wrapped, name, resource=resource, signal=signal, is_view=is_view, args=args, kwargs=kwargs)

    return patch_func(func)


def wrap_function(instance, func, name=None, resource=None):
    return _wrap_call_with_tracing_check(func, instance, name or func_name(func), resource=resource)


def simple_call_wrapper(name, span_type=None):
    @with_tracing_enabled
    def wrapper(wrapped, instance, args, kwargs):
        return _wrap_call(wrapped, name, span_type=span_type, args=args, kwargs=kwargs)

    return wrapper


def with_tracing_enabled(func):
    """Helper to wrap a function wrapper and ensure tracing is enabled."""

    def wrapper(wrapped, instance, args, kwargs):
        if not is_tracing_enabled():
            return wrapped(*args, **kwargs)
        return func(wrapped, instance, args, kwargs)

    return wrapper
