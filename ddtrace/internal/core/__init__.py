"""
This file implements the Core API, the abstraction layer between Integrations and Product code.
The Core API enables two primary use cases: maintaining a tree of ``ExecutionContext`` objects
and dispatching events.

Contexts created with ``context_with_event`` preserve the concrete type of ``ctx.event``.
Parents, roots, and the current context can contain different event types. String-keyed
context items retain their dynamic value types.

When using the Core API, keep concerns separate between Products and Integrations. Integrations
should not contain any code that references Products (Tracing, AppSec, Spans, WAF, Debugging, et cetera)
and Product code should never reference the library being integrated with (for example by importing ``flask``).

It's helpful to think of the context tree as a Trace with extra data on each Span. It's similar
to a tree of Spans in that it represents the parts of the execution state that Datadog products
care about.

This example shows how ``core.context_with_data`` might be used to create a node in this context tree::


    import flask


    def _patched_request(wrapped, instance, args, kwargs):
        with core.context_with_data(
            "flask._patched_request",
            flask_request=flask.request,
            block_request_callable=_block_request_callable,
        ) as ctx, span_from_context(ctx):
            return wrapped(*args, **kwargs)


This example looks a bit like a span created by ``tracer.trace()``: it has a name and
``__enter__`` and ``__exit__`` functionality as a context manager. In fact, it's so similar to a span that
the Tracing code in ``ddtrace/tracing`` can create a span directly from it (that's what ``flask_request_call``
is in this example).

The ``ExecutionContext`` object in this example also holds some data that you wouldn't typically find on
spans, like ``flask_request`` and ``block_request_callable``. These illustrate the context's utility as a
generic container for data that Datadog products need related to the current execution. ``block_request_callable``
happens to be used in ``ddtrace/appsec`` by the AppSec product code to make request-blocking decisions, and
``flask_request`` is a reference to a library-specific function that Tracing uses.

The first argument to ``context_with_data`` is the unique name of the context. When choosing this name,
consider how to differentiate it from other similar contexts while making its purpose clear. An easy default
is to use the name of the function within which ``context_with_data`` is being called, prefixed with the
integration name and a dot, for example ``flask._patched_request``.

The integration code finds all of the library-specific objects that products need, and puts them into
the context tree it's building via ``context_with_data``. Product code then accesses the data it needs
by calling ``ExecutionContext.get_item`` like this::

    current_span = tracer.current_span()
    ctx.set_item("current_span", current_span)
    flask_config = ctx.get_item("flask_config")
    _set_request_tags(ctx.get_item("flask_request"), current_span, flask_config)


Integration code can also call ``get_item`` when necessary, for example when the Flask integration checks
the request blocking flag that may have been set on the context by AppSec code and then runs Flask-specific
response logic::


    if core.get_item(HTTP_REQUEST_BLOCKED):
        result = start_response("403", [("content-type", "application/json")])


In order for ``get_item`` calls in Product code like ``ddtrace/appsec`` to find what they're looking for,
they need to happen at the right time. That's the problem that the ``core.dispatch`` and ``core.on``
functions solve.

The common pattern is that integration code generates events by calling ``dispatch`` and product code
listens to those events by calling ``on``. This allows product code to react to integration code at the
appropriate moments while maintaining clear separation of concerns.

For example, the Flask integration calls ``dispatch`` to indicate that a blocked response just started,
passing some data along with the event::


    call = tracer.trace("operation")
    core.dispatch("flask.blocked_request_callable", call)


The AppSec code listens for this event and does some AppSec-specific stuff in the handler::


    def _on_flask_blocked_request():
        core.set_item(HTTP_REQUEST_BLOCKED, True)
    core.on("flask.blocked_request_callable", _on_flask_blocked_request)


``ExecutionContexts`` also generate their own start and end events that Product code can respond to
like this::


    def _on_jsonify_context_started_flask(ctx):
        span = tracer.trace(ctx.get_item("name"))
        ctx.set_item("flask_jsonify_call", span)
    core.on("context.started.flask.jsonify", _on_jsonify_context_started_flask)


The names of these events follow the pattern ``context.[started|ended].<context_name>``.

For async integrations, ``context.ended`` may need to be emitted later, for example, from a callback,
after the ``with`` block exits. For example::

    with core.context_with_data("integration.operation", dispatch_end_event=False) as ctx:

        try:
            future = await async_func(*args, **kwargs)
        except BaseException as e:
            ctx.dispatch_ended_event(type(e), e, e.__traceback__)
            raise

        def done_callback(f):
            try:
                ctx.dispatch_ended_event()
            except Exception as e:
                ctx.dispatch_ended_event(type(e), e, e.__traceback__)

        future.add_done_callback(done_callback)
        return future

If the context stays open only when the block succeeds, for example for a stream, call ``keep_open`` in the block
instead. An exception that leaves the block then still ends the context::

    with core.context_with_event(IntegrationOperationEvent(...)) as ctx:
        stream = wrapped(*args, **kwargs)
        ctx.keep_open()
        return TracedStream(stream, ctx)
"""

from collections.abc import Generator
from collections.abc import Mapping
import contextlib
import contextvars
import logging
import types
from typing import TYPE_CHECKING
from typing import Any
from typing import Callable
from typing import Generic
from typing import Optional
from typing import TypeVar
from typing import Union

from . import event_hub as event_hub
from .event_hub import EventResultDict as EventResultDict
from .event_hub import dispatch as dispatch
from .event_hub import dispatch_event as dispatch_event
from .event_hub import dispatch_with_results as dispatch_with_results
from .event_hub import has_listeners as has_listeners
from .event_hub import on as on
from .event_hub import reset_listeners as reset_listeners
from .events import Event as Event
from .events import EventType as EventType


if TYPE_CHECKING:
    import asyncio
    import concurrent.futures

_MISSING = object()

log = logging.getLogger(__name__)


ROOT_CONTEXT_ID = "__root"

ContextEventType_co = TypeVar("ContextEventType_co", bound=Event, covariant=True)


class ExecutionContext(Generic[ContextEventType_co]):
    """A context's event reference can be cleared on completion, but its event type must stay fixed."""

    __slots__ = (
        "identifier",
        "_data",
        "_event",
        "_suppress_exceptions",
        "_parent",
        "_token",
        "_dispatch_end_event",
        "_keep_open",
        "_end_event_dispatched",
    )

    def __init__(
        self,
        identifier: str,
        parent: Optional["ExecutionContext[Event]"] = None,
        event: Optional[ContextEventType_co] = None,
        dispatch_end_event: bool = True,
        **kwargs: object,
    ) -> None:
        self.identifier: str = identifier
        self._data: dict[str, Any] = kwargs
        self._event: Optional[ContextEventType_co] = event
        # PERF: most contexts never suppress exceptions; allocate the list lazily.
        self._suppress_exceptions: Optional[list[type[BaseException]]] = None
        self._parent: Optional[ExecutionContext[Event]] = parent
        self._token: Optional[contextvars.Token[ExecutionContext[Event]]] = None
        self._dispatch_end_event: bool = dispatch_end_event
        self._keep_open: bool = False
        self._end_event_dispatched: bool = False

    def __enter__(self) -> "ExecutionContext[ContextEventType_co]":
        if "_CURRENT_CONTEXT" in globals():
            self._token = _CURRENT_CONTEXT.set(self)
        try:
            dispatch("context.started." + self.identifier, (self,))
        except BaseException:
            # If dispatch raises, __exit__ won't be called — reset the context ourselves
            # to avoid leaving _CURRENT_CONTEXT pointing at this partially-entered context.
            if self._token is not None:
                try:
                    _CURRENT_CONTEXT.reset(self._token)
                except ValueError:
                    log.debug("Encountered ValueError resetting context in __enter__ error path for %s", self)
                except LookupError:
                    log.debug("Encountered LookupError resetting context in __enter__ error path for %s", self)
                self._token = None
            raise
        return self

    def __repr__(self) -> str:
        return f"{self.__class__.__name__} '{self.identifier}' @ {id(self)}"

    @property
    def parent(self) -> Optional["ExecutionContext[Event]"]:
        return self._parent

    @parent.setter
    def parent(self, value: "ExecutionContext[Event]") -> None:
        if self._parent is not None:
            raise ValueError("Cannot overwrite ExecutionContext parent")
        self._parent = value

    def add_suppress_exception(self, exc_type: type[BaseException]) -> None:
        if self._suppress_exceptions is None:
            self._suppress_exceptions = []
        self._suppress_exceptions.append(exc_type)

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc_value: Optional[BaseException],
        traceback: Optional[types.TracebackType],
    ) -> bool:
        try:
            if (
                self._dispatch_end_event
                and not self._end_event_dispatched
                and (exc_type is not None or not self._keep_open)
            ):
                # PERF: inline `dispatch_ended_event` here to avoid function call overhead in this branch
                try:
                    dispatch("context.ended." + self.identifier, (self, (exc_type, exc_value, traceback)))
                finally:
                    self._end_event_dispatched = True
                    self._event = None
        finally:
            try:
                if self._token is not None:
                    _CURRENT_CONTEXT.reset(self._token)
            except ValueError:
                log.debug(
                    "Encountered ValueError during core contextvar reset() call. "
                    "This can happen when a span holding an executioncontext is "
                    "finished in a Context other than the one that started it."
                )
            except LookupError:
                log.debug(
                    "Encountered LookupError during core contextvar reset() call. I don't know why this is possible."
                )
            finally:
                self._token = None
        return (
            True
            if exc_type is None
            else bool(self._suppress_exceptions and any(issubclass(exc_type, t) for t in self._suppress_exceptions))
        )

    def dispatch_ended_event(
        self,
        exc_type: Optional[type[BaseException]] = None,
        exc_value: Optional[BaseException] = None,
        traceback: Optional[types.TracebackType] = None,
    ) -> None:
        """For async flows, caller may need to dispatch context.ended after exiting
        the context. This methods allows to dispatch context.ended manually for a context
        that already exited.
        """
        if self._end_event_dispatched:
            return
        try:
            dispatch("context.ended." + self.identifier, (self, (exc_type, exc_value, traceback)))
        finally:
            self._end_event_dispatched = True
            self._event = None

    def keep_open(self) -> None:
        """Leave the context open when its ``with`` block succeeds. An exception that leaves the block still ends it.

        The new owner of the context ends it with dispatch_ended_event().
        """
        self._keep_open = True

    def end_when_done(
        self,
        future: Union["asyncio.Future[Any]", "concurrent.futures.Future[Any]"],
        on_result: Optional[Callable[[Any], None]] = None,
    ) -> None:
        """Keep the context open until the future is done, then end it with the exception of the future, if any.

        A cancelled future ends it with CancelledError. on_result receives the result before the context ends. If it
        raises, the context ends with that exception.

        Call it last in the block: an exception that leaves the block after this call does not end the context.
        """

        def _end(future: Union["asyncio.Future[Any]", "concurrent.futures.Future[Any]"]) -> None:
            if self._end_event_dispatched:
                # Something else ended the context in the meantime.
                return
            error: Optional[BaseException] = None
            try:
                # exception() and not result(), which would add this function to the traceback.
                error = future.exception()
                if error is None:
                    if on_result is not None:
                        on_result(future.result())
                elif error.__traceback__ is None:
                    # The exception was set on the future without being raised. Raise it here, so that it has a stack.
                    # Whatever its type, it belongs to the operation and must not reach the event loop.
                    try:
                        future.result()
                    except BaseException as e:
                        if e is not error:
                            raise
            except BaseException as e:
                error = e
                # The CancelledError of asyncio is not an Exception. The callback should not raise it.
                if not isinstance(e, Exception) and not future.cancelled():
                    raise
            finally:
                if error is None:
                    self.dispatch_ended_event()
                else:
                    self.dispatch_ended_event(type(error), error, error.__traceback__)
                # Its traceback can refer to this frame. Without the cycle, both are released with the last reference.
                del error

        future.add_done_callback(_end)
        # After the callback is set: until then, an exception that leaves the block still ends the context.
        self._dispatch_end_event = False

    def find_item(self, data_key: str, default: Optional[Any] = None) -> Any:
        """Traverse up the context tree to find the first occurrence of `data_key`."""
        # NB mimic the behavior of `ddtrace.internal._context` by doing lazy inheritance
        current: Optional[ExecutionContext[Event]] = self
        while current is not None:
            value = current._data.get(data_key, _MISSING)
            if value is not _MISSING:
                return value
            current = current._parent
        return default

    def find_item_with_event(self, data_key: str, default: Optional[Any] = None) -> Any:
        """Find the nearest non-None value in context data or event attributes.

        At each context, local data takes precedence over the event, followed by the parent.
        Unlike find_item(), None values do not stop the search.
        """
        current: Optional[ExecutionContext[Event]] = self
        while current is not None:
            value = current._data.get(data_key)
            if value is None:
                value = getattr(current._event, data_key, None)
            if value is not None:
                return value
            current = current._parent
        return default

    def get_item(self, data_key: str, default: Optional[Any] = None) -> Any:
        """Get an item from the local context only, without traversing up the context tree."""
        return self._data.get(data_key, default)

    def __getitem__(self, key: str) -> Any:
        """Get an item from the context, traversing up the context tree. Raises KeyError if not found."""
        value = self.find_item(key)
        if value is None and key not in self._data:
            raise KeyError
        return value

    def find_items(self, data_keys: list[str]) -> list[Optional[Any]]:
        """Find multiple items by their keys, traversing up the context tree for each key."""
        return [self.find_item(key) for key in data_keys]

    def get_items(self, data_keys: list[str]) -> list[Optional[Any]]:
        """Return multiple items by their keys, only in the local context."""
        return [self.get_item(key) for key in data_keys]

    def set_item(self, data_key: str, data_value: Any) -> None:
        self._data[data_key] = data_value

    def set_safe(self, data_key: str, data_value: Any) -> None:
        if data_key in self._data:
            raise ValueError("Cannot overwrite ExecutionContext data key '%s'", data_key)
        return self.set_item(data_key, data_value)

    def set_items(self, keys_values: Mapping[str, Any]) -> None:
        for data_key, data_value in keys_values.items():
            self.set_item(data_key, data_value)

    def discard_item(self, data_key: str) -> None:
        """Traverse up the context tree to find and delete the first occurrence of `data_key`."""
        # NB mimic the behavior of `ddtrace.internal._context` by doing lazy inheritance
        current: Optional[ExecutionContext[Event]] = self
        while current is not None:
            if data_key in current._data:
                del current._data[data_key]
                return
            current = current._parent

    def discard_local_item(self, data_key: str) -> None:
        """Delete an item from the local context only, without traversing up the context tree."""
        self._data.pop(data_key, None)

    def root(self) -> "ExecutionContext[Event]":
        if self.identifier == ROOT_CONTEXT_ID:
            return self
        current: ExecutionContext[Event] = self
        while current._parent is not None:
            current = current._parent
        return current

    @property
    def event(self) -> ContextEventType_co:
        if self._event is None:
            raise AttributeError("ExecutionContext has no event. Use context_with_event(...)")
        return self._event


def _get_context_attribute(name: str) -> ExecutionContext[Event]:
    if name == "root":
        return _CURRENT_CONTEXT.get().root()
    if name == "current":
        return _CURRENT_CONTEXT.get()
    raise AttributeError


if TYPE_CHECKING:
    root: ExecutionContext[Event]
    current: ExecutionContext[Event]
else:
    __getattr__ = _get_context_attribute


_CURRENT_CONTEXT: contextvars.ContextVar[ExecutionContext[Event]] = contextvars.ContextVar(
    "ExecutionContext_var", default=ExecutionContext(ROOT_CONTEXT_ID)
)
_CONTEXT_CLASS = ExecutionContext


def _reset_context() -> None:
    """private function to reset the context. Only used in testing"""
    global _CURRENT_CONTEXT
    _CURRENT_CONTEXT = contextvars.ContextVar("ExecutionContext_var", default=ExecutionContext(ROOT_CONTEXT_ID))


def context_with_data(
    identifier: str,
    parent: Optional[ExecutionContext[Event]] = None,
    *,
    event: Optional[Event] = None,
    dispatch_end_event: bool = True,
    **kwargs: object,
) -> ExecutionContext[Event]:
    return _CONTEXT_CLASS(
        identifier,
        parent=(parent or _CURRENT_CONTEXT.get()),
        event=event,
        dispatch_end_event=dispatch_end_event,
        **kwargs,
    )


def context_with_event(
    event: "EventType",
    parent: Optional[ExecutionContext[Event]] = None,
    context_name_override: Optional[str] = None,
    dispatch_end_event: bool = True,
) -> ExecutionContext[EventType]:
    identifier = context_name_override or event.event_name
    return _CONTEXT_CLASS(
        identifier, parent=(parent or _CURRENT_CONTEXT.get()), event=event, dispatch_end_event=dispatch_end_event
    )


@contextlib.contextmanager
def activate_context(ctx: ExecutionContext[Event]) -> Generator[ExecutionContext[Event], None, None]:
    """Make an already-started context current without dispatching its started or ended events.

    Use this to run code for a context from outside its lifecycle, for example when a deferred
    callback fires while another request's context is current.
    """
    token = _CURRENT_CONTEXT.set(ctx)
    try:
        yield ctx
    finally:
        try:
            _CURRENT_CONTEXT.reset(token)
        except (ValueError, LookupError):
            log.debug("Encountered error resetting context after activate_context for %s", ctx)


def add_suppress_exception(exc_type: type[BaseException]) -> None:
    _CURRENT_CONTEXT.get().add_suppress_exception(exc_type)


def get_current_event() -> Optional[Event]:
    """Return the event attached to the current context, or None if it has none."""
    return _CURRENT_CONTEXT.get()._event


def find_item(data_key: str, default: Optional[Any] = None) -> Any:
    """Find an item by its key, traversing up the context tree."""
    return _CURRENT_CONTEXT.get().find_item(data_key, default=default)


def find_item_with_event(data_key: str, default: Optional[Any] = None) -> Any:
    """Find the nearest non-None context data value or event attribute, preferring local data."""
    return _CURRENT_CONTEXT.get().find_item_with_event(data_key, default=default)


def get_item(data_key: str, default: Optional[Any] = None) -> Any:
    """Get an item from the local context only, without traversing up the context tree."""
    return _CURRENT_CONTEXT.get().get_item(data_key, default=default)


def find_items(data_keys: list[str]) -> list[Optional[Any]]:
    """Find multiple items by their keys, traversing up the context tree for each key."""
    return _CURRENT_CONTEXT.get().find_items(data_keys)


def get_items(data_keys: list[str]) -> list[Optional[Any]]:
    """Return multiple items by their keys, only in the local context."""
    return _CURRENT_CONTEXT.get().get_items(data_keys)


def set_safe(data_key: str, data_value: Any) -> None:
    _CURRENT_CONTEXT.get().set_safe(data_key, data_value)


# NB Don't call these set_* functions from `ddtrace.contrib`, only from product code!
def set_item(data_key: str, data_value: Any) -> None:
    _CURRENT_CONTEXT.get().set_item(data_key, data_value)


def set_items(keys_values: Mapping[str, Any]) -> None:
    _CURRENT_CONTEXT.get().set_items(keys_values)


def discard_item(data_key: str) -> None:
    """Traverse up the context tree to find and delete the first occurrence of `data_key`."""
    _CURRENT_CONTEXT.get().discard_item(data_key)


def discard_local_item(data_key: str) -> None:
    """Delete an item from the local context only, without traversing up the context tree."""
    _CURRENT_CONTEXT.get().discard_local_item(data_key)
