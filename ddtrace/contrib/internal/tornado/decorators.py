from functools import partial
from types import TracebackType
from typing import Optional

from ddtrace import config
from ddtrace._trace.events import TracingEvent
from ddtrace.internal import core


def _end_with_future(ctx, future):
    """End the context with the exception of the future, if it was raised.

    It takes any object that has `add_done_callback`, even if it cannot tell its exception.
    """
    exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]] = (None, None, None)
    try:
        if callable(getattr(future, "exc_info", None)):
            exc_info = future.exc_info() or exc_info
        elif callable(getattr(future, "exception", None)):
            if callable(getattr(future, "exception_info", None)):
                error, traceback = future.exception_info()
            else:
                error = future.exception()
                traceback = getattr(error, "__traceback__", None)
            if error is not None:
                exc_info = (type(error), error, traceback)
    except BaseException as e:
        # A cancelled future raises CancelledError.
        exc_info = (type(e), e, e.__traceback__)
    finally:
        ctx.dispatch_ended_event(*exc_info)


def wrap_executor(tracer, fn, args, kwargs, span_name, service=None, resource=None, span_type=None):
    """
    Wrap executor function used to change the default behavior of
    ``Tracer.wrap()`` method. A decorated Tornado function can be
    a regular function or a coroutine; if a coroutine is decorated, the
    span is finished when the returned ``Future`` is done.
    """
    event = TracingEvent.create(
        component=config.tornado.integration_name,
        integration_config=config.tornado,
        operation_name=span_name,
        resource=resource,
        span_type=span_type,
        span_kind="",
        measured=False,
        resolve_service_on_end=False,
    )

    ctx = core.context_with_event(event, dispatch_end_event=False)
    # Not on the event: the span starts with the inherited service, which decides its version tag.
    ctx.set_item("service", service)
    with ctx:
        try:
            result = fn(*args, **kwargs)
            # duck-typing: if it has `add_done_callback` it's a Future
            # object whatever is the underlying implementation
            is_future = callable(getattr(result, "add_done_callback", None))
            if is_future:
                result.add_done_callback(partial(_end_with_future, ctx))
        except BaseException as e:
            ctx.dispatch_ended_event(type(e), e, e.__traceback__)
            raise
        if not is_future:
            ctx.dispatch_ended_event()
        return result
