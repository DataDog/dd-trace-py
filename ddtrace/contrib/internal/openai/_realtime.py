"""Instrumentation for the OpenAI Realtime API (bidirectional WebSocket event stream).

The Realtime API is not request/response, so it can't reuse the streaming path. Instead we wrap
the connection's send/parse_event/close methods (all typed sub-resource sends funnel through
RealtimeConnection.send, and recv/iteration/recv_bytes() all funnel through parse_event) and hand
each observed event to the session observer that a product (LLM Observability) attaches when the
connection opens. Nothing is observed when no product attaches one.
"""

from asyncio import current_task
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
import importlib
from types import ModuleType
from typing import Any
from typing import AsyncIterator
from typing import Callable
from typing import Iterator
from typing import Optional
from urllib.parse import parse_qsl
from urllib.parse import urlsplit
import weakref

from ddtrace.contrib._events.openai_realtime import OpenAIRealtimeSessionEvent
from ddtrace.contrib._events.openai_realtime import RealtimeSessionObserver
from ddtrace.contrib.trace_utils import unwrap
from ddtrace.contrib.trace_utils import wrap
from ddtrace.internal import core
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings import env
from ddtrace.internal.threads import current_thread
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.formats import deep_getattr


log = get_logger(__name__)

# Realtime SDK classes have lived in two locations across versions; wrap whichever exist.
_REALTIME_MODULE_PATHS = (
    "openai.resources.realtime.realtime",
    "openai.resources.beta.realtime.realtime",
)


# -- wrappers ---------------------------------------------------------------


def patched_connect(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    manager = func(*args, **kwargs)
    if not core.has_listeners(OpenAIRealtimeSessionEvent.event_name):
        return manager
    try:
        manager._dd_client = getattr(instance, "_client", None)
        model = kwargs.get("model")
        manager._dd_model = model if isinstance(model, str) else None
        call_id = kwargs.get("call_id")
        manager._dd_realtime_explicit_call_id = call_id if isinstance(call_id, str) else None
        query = kwargs.get("extra_query")
        if not isinstance(call_id, str) and isinstance(query, Mapping):
            call_id = query.get("call_id")
        manager._dd_realtime_call_id = call_id if isinstance(call_id, str) else None
    except Exception:
        log.debug("error annotating realtime connection manager", exc_info=True)
    return manager


def _finish_session_on_gc(state: RealtimeSessionObserver) -> None:
    """Last-resort finalizer: submit whatever the session still holds when the connection is dropped.

    Runs from a `weakref.finalize` callback (garbage collection, or interpreter exit), so it must
    never raise - by then there is no caller left to handle it.
    """
    try:
        state.finish_session()
    except Exception:
        log.debug("error finalizing realtime session on connection drop", exc_info=True)


def _connection_call_id(connection: Any, fallback: Any) -> Optional[str]:
    """Use the actual handshake, including SDK defaults and base-URL parameters."""
    socket = getattr(connection, "_connection", None)
    path = getattr(getattr(socket, "request", None), "path", None)
    if not isinstance(path, str):
        path = getattr(socket, "path", None)  # Older websockets clients expose the path directly.
    if isinstance(path, str):
        try:
            return next((value or None for key, value in parse_qsl(urlsplit(path).query) if key == "call_id"), None)
        except ValueError:
            log.debug("error reading realtime handshake query", exc_info=True)
    # Custom transports need not expose a handshake request.
    return fallback if isinstance(fallback, str) and fallback else None


def _attach_session(instance: Any, connection: Any) -> None:
    if not core.has_listeners(OpenAIRealtimeSessionEvent.event_name):
        return
    try:
        event = OpenAIRealtimeSessionEvent(
            client=getattr(instance, "_dd_client", None), model=getattr(instance, "_dd_model", None)
        )
        core.dispatch_event(event)
        state = event.observer
        if state is None:
            return
        connection._dd_realtime_state = state
        connection._dd_realtime_call_id = _connection_call_id(
            connection, getattr(instance, "_dd_realtime_call_id", None)
        )
        connection._dd_realtime_explicit_call_id = getattr(instance, "_dd_realtime_explicit_call_id", None)
        connection._dd_realtime_persistent_session = bool(connection._dd_realtime_call_id)
        # An observer may hold events until a later one, or until `finish_session`, so a caller that
        # drops the connection without `close()` - and without `recv()` raising ConnectionClosed - would
        # lose them entirely. `with` blocks are already covered (the SDK's `__exit__` closes), so this
        # catches the un-managed case and process exit. `finish_session` must be idempotent, so it is
        # safe alongside the close paths. The observer must not reference the connection, so this
        # creates no cycle that would keep the connection alive.
        weakref.finalize(connection, _finish_session_on_gc, state)
    except Exception:
        log.debug("error starting realtime session observer", exc_info=True)


def patched_enter(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    connection = func(*args, **kwargs)
    _attach_session(instance, connection)
    return connection


async def patched_async_enter(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    connection = await func(*args, **kwargs)
    _attach_session(instance, connection)
    return connection


def patched_parse_event(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    # `parse_event` is the single sync observation point for server events: `recv()`,
    # connection iteration, and the manual `recv_bytes()` + `parse_event()` path all funnel
    # through it (it is synchronous on both the sync and async connection classes).
    event = func(*args, **kwargs)
    state = getattr(instance, "_dd_realtime_state", None)
    if state is not None:
        state.on_server_event(event)
    return event


def patched_send(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    # Record the client event only after the send succeeds, so a failed send doesn't attribute
    # unsent audio/text to the next turn.
    result = func(*args, **kwargs)
    state = getattr(instance, "_dd_realtime_state", None)
    if state is not None:
        state.on_client_event(args[0] if args else kwargs.get("event"))
    return result


async def patched_async_send(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    result = await func(*args, **kwargs)
    state = getattr(instance, "_dd_realtime_state", None)
    if state is not None:
        state.on_client_event(args[0] if args else kwargs.get("event"))
    return result


def patched_close(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    try:
        return func(*args, **kwargs)
    finally:
        state = getattr(instance, "_dd_realtime_state", None)
        if state is not None:
            state.finish_session()


async def patched_async_close(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    try:
        return await func(*args, **kwargs)
    finally:
        state = getattr(instance, "_dd_realtime_state", None)
        if state is not None:
            state.finish_session()


def _is_connection_closed(exc: BaseException) -> bool:
    # Match by class name to avoid importing/handling the optional `websockets` dependency here.
    return "ConnectionClosed" in type(exc).__name__


class _Iteration:
    def __init__(self, connection: Any) -> None:
        self.connection = connection


# Expire the shared marker before resetting the context variable: a task created by an SDK
# callback inherits its context, but must not retain iteration ownership after that advance ends.
_iteration: ContextVar[Optional[_Iteration]] = ContextVar("openai_realtime_iteration", default=None)


def _finish_connection(instance: Any) -> None:
    state = getattr(instance, "_dd_realtime_state", None)
    if state is not None:
        state.finish_session()


def patched_iter(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Iterator[Any]:
    iterator = func(*args, **kwargs)
    if getattr(instance, "_dd_realtime_state", None) is None:
        yield from iterator
        return
    while True:
        try:
            scope = _Iteration(instance)
            token = _iteration.set(scope)
            try:
                event = next(iterator)
            finally:
                scope.connection = None
                _iteration.reset(token)
        except StopIteration:
            _finish_connection(instance)
            return
        except BaseException as exc:
            if _is_connection_closed(exc):
                _finish_connection(instance)
            raise
        yield event


async def patched_async_iter(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> AsyncIterator[Any]:
    iterator = func(*args, **kwargs)
    if getattr(instance, "_dd_realtime_state", None) is None:
        async for event in iterator:
            yield event
        return
    while True:
        try:
            scope = _Iteration(instance)
            token = _iteration.set(scope)
            try:
                event = await iterator.__anext__()
            finally:
                scope.connection = None
                _iteration.reset(token)
        except StopAsyncIteration:
            _finish_connection(instance)
            return
        except BaseException as exc:
            if _is_connection_closed(exc):
                _finish_connection(instance)
            raise
        yield event


def _receive_failed(instance: Any) -> None:
    state = getattr(instance, "_dd_realtime_state", None)
    if state is None:
        return
    scope = _iteration.get()
    if scope is None or scope.connection is not instance:
        state.finish_session()
        return
    # A model reconnect creates a new server session, while a call attachment keeps its session.
    # Older observers need not implement this optional lifecycle notification.
    on_transport_lost = getattr(state, "on_transport_lost", None)
    if callable(on_transport_lost):
        try:
            on_transport_lost(session_persists=getattr(instance, "_dd_realtime_persistent_session", False))
        except Exception:
            log.debug("error resetting realtime observer after transport loss", exc_info=True)


def _reconnect_target(instance: Any, query: Any) -> None:
    state = getattr(instance, "_dd_realtime_state", None)
    previous = getattr(instance, "_dd_realtime_call_id", None)
    explicit = getattr(instance, "_dd_realtime_explicit_call_id", None)
    call_id = explicit if isinstance(explicit, str) else query.get("call_id") if isinstance(query, Mapping) else None
    call_id = _connection_call_id(instance, call_id)
    on_target = getattr(state, "on_reconnect_target", None)
    if callable(on_target):
        try:
            on_target(
                session_persists=previous is not None and previous == call_id, session_is_call=call_id is not None
            )
        except Exception:
            log.debug("error updating realtime reconnect target", exc_info=True)
    instance._dd_realtime_call_id = call_id
    instance._dd_realtime_persistent_session = call_id is not None


def _reconnect_attempt(instance: Any, *, audio_delivery_uncertain: bool) -> None:
    state = getattr(instance, "_dd_realtime_state", None)
    try:
        on_lost = getattr(state, "on_transport_lost", None)
        if getattr(instance, "_dd_realtime_call_id", None) and callable(on_lost):
            on_lost(session_persists=True)
        on_attempt = getattr(state, "on_reconnect_attempt", None)
        if callable(on_attempt):
            on_attempt(audio_delivery_uncertain=audio_delivery_uncertain)
    except Exception:
        log.debug("error observing realtime reconnect attempt", exc_info=True)


_recovery_flush: ContextVar[Optional[object]] = ContextVar("openai_realtime_recovery_flush", default=None)


@contextmanager
def _observe_recovery_send(instance: Any, *, asynchronous: bool = False) -> Iterator[bool]:
    """Older SDKs swallow flush failures; observe the transport without changing its result."""
    socket: Any = None
    original_send: Any = None
    installed = False
    remove_override = False
    scope = object()
    active = True
    owner_ident = None
    owner_task = None
    try:
        owner_ident = current_thread().ident
        owner_task = current_task() if asynchronous else None
        socket = instance._connection
        original_send = socket.send
        attributes = getattr(socket, "__dict__", {})
        descriptor = getattr(type(socket), "send", None)
        remove_override = (
            isinstance(attributes, dict) and "send" not in attributes and not hasattr(descriptor, "__set__")
        )

        def send(*args: Any, **kwargs: Any) -> Any:
            observing = active and _recovery_flush.get() is scope and current_thread().ident == owner_ident
            try:
                return original_send(*args, **kwargs)
            except BaseException:
                if observing and active:
                    _reconnect_attempt(instance, audio_delivery_uncertain=True)
                raise

        async def async_send(*args: Any, **kwargs: Any) -> Any:
            observing = (
                active
                and _recovery_flush.get() is scope
                and current_thread().ident == owner_ident
                and current_task() is owner_task
            )
            try:
                return await original_send(*args, **kwargs)
            except BaseException:
                if observing and active:
                    _reconnect_attempt(instance, audio_delivery_uncertain=True)
                raise

        socket.send = async_send if asynchronous else send
        installed = True
    except Exception:
        log.debug("unable to observe realtime recovery delivery", exc_info=True)
    token = _recovery_flush.set(scope) if installed else None
    try:
        yield installed
    finally:
        # A coroutine can retain this wrapper after restoration, or inherit its context.
        active = False
        owner_task = None
        owner_ident = None
        if token is not None:
            _recovery_flush.reset(token)
        if installed:
            try:
                if remove_override:
                    del socket.send
                else:
                    socket.send = original_send
            except Exception:
                log.debug("error restoring realtime recovery transport", exc_info=True)


def patched_reconnect(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    callback = getattr(instance, "_on_reconnecting", None)
    if getattr(instance, "_dd_realtime_state", None) is None or not callable(callback):
        return func(*args, **kwargs)

    original_flush: Any = getattr(instance, "_flush_send_queue", None)
    attributes = getattr(instance, "__dict__", {})
    descriptor = getattr(type(instance), "_flush_send_queue", None)
    remove_flush_override = (
        isinstance(attributes, dict) and "_flush_send_queue" not in attributes and not hasattr(descriptor, "__set__")
    )
    delivery_observable = callable(original_flush)

    def reconnecting(event: Any) -> Any:
        _reconnect_attempt(instance, audio_delivery_uncertain=False)
        return callback(event)

    def flush(*args: Any, **kwargs: Any) -> Any:
        nonlocal delivery_observable
        with _observe_recovery_send(instance) as observed:
            delivery_observable &= observed
            return original_flush(*args, **kwargs)

    instance._on_reconnecting = reconnecting
    if callable(original_flush):
        instance._flush_send_queue = flush
    try:
        recovered = func(*args, **kwargs)
        if recovered:
            if not delivery_observable:
                _reconnect_attempt(instance, audio_delivery_uncertain=True)
            _reconnect_target(instance, getattr(instance, "_extra_query", None))
        return recovered
    finally:
        instance._on_reconnecting = callback
        if callable(original_flush):
            if remove_flush_override:
                del instance._flush_send_queue
            else:
                instance._flush_send_queue = original_flush


async def patched_async_reconnect(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    callback = getattr(instance, "_on_reconnecting", None)
    if getattr(instance, "_dd_realtime_state", None) is None or not callable(callback):
        return await func(*args, **kwargs)

    original_flush: Any = getattr(instance, "_flush_send_queue", None)
    attributes = getattr(instance, "__dict__", {})
    descriptor = getattr(type(instance), "_flush_send_queue", None)
    remove_flush_override = (
        isinstance(attributes, dict) and "_flush_send_queue" not in attributes and not hasattr(descriptor, "__set__")
    )
    delivery_observable = callable(original_flush)

    def reconnecting(event: Any) -> Any:
        _reconnect_attempt(instance, audio_delivery_uncertain=False)
        return callback(event)

    async def flush(*args: Any, **kwargs: Any) -> Any:
        nonlocal delivery_observable
        with _observe_recovery_send(instance, asynchronous=True) as observed:
            delivery_observable &= observed
            return await original_flush(*args, **kwargs)

    instance._on_reconnecting = reconnecting
    if callable(original_flush):
        instance._flush_send_queue = flush
    try:
        recovered = await func(*args, **kwargs)
        if recovered:
            if not delivery_observable:
                _reconnect_attempt(instance, audio_delivery_uncertain=True)
            _reconnect_target(instance, getattr(instance, "_extra_query", None))
        return recovered
    finally:
        instance._on_reconnecting = callback
        if callable(original_flush):
            if remove_flush_override:
                del instance._flush_send_queue
            else:
                instance._flush_send_queue = original_flush


def patched_recv(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    # Server events are observed via parse_event; here we only need to catch the connection closing
    # (which raises out of recv) so the session is finalized even when the caller iterates/recvs
    # without using `with`/`close()`. During SDK iteration, a receive error can trigger a
    # reconnect; that iterator owns the terminal decision instead. Explicit close still wins.
    try:
        return func(*args, **kwargs)
    except BaseException as exc:
        if _is_connection_closed(exc):
            _receive_failed(instance)
        raise


async def patched_async_recv(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    try:
        return await func(*args, **kwargs)
    except BaseException as exc:
        if _is_connection_closed(exc):
            _receive_failed(instance)
        raise


# (class_name, method_name, wrapper)
_REALTIME_WRAPS = (
    ("Realtime", "connect", patched_connect),
    ("AsyncRealtime", "connect", patched_connect),
    ("RealtimeConnectionManager", "__enter__", patched_enter),
    ("RealtimeConnectionManager", "enter", patched_enter),
    ("AsyncRealtimeConnectionManager", "__aenter__", patched_async_enter),
    ("AsyncRealtimeConnectionManager", "enter", patched_async_enter),
    ("RealtimeConnection", "__iter__", patched_iter),
    ("RealtimeConnection", "parse_event", patched_parse_event),
    ("RealtimeConnection", "send", patched_send),
    ("RealtimeConnection", "recv", patched_recv),
    ("RealtimeConnection", "_reconnect", patched_reconnect),
    ("RealtimeConnection", "close", patched_close),
    ("AsyncRealtimeConnection", "__aiter__", patched_async_iter),
    ("AsyncRealtimeConnection", "parse_event", patched_parse_event),
    ("AsyncRealtimeConnection", "send", patched_async_send),
    ("AsyncRealtimeConnection", "recv", patched_async_recv),
    ("AsyncRealtimeConnection", "_reconnect", patched_async_reconnect),
    ("AsyncRealtimeConnection", "close", patched_async_close),
)


def _realtime_modules() -> list[ModuleType]:
    modules: list[ModuleType] = []
    for path in _REALTIME_MODULE_PATHS:
        try:
            modules.append(importlib.import_module(path))
        except ImportError:
            continue
    return modules


def patch_realtime() -> None:
    # Realtime is a large, event-driven wrapping surface; allow disabling just it (while keeping the
    # rest of the OpenAI integration) via DD_OPENAI_REALTIME_ENABLED=false.
    if not asbool(env.get("DD_OPENAI_REALTIME_ENABLED", "true")):
        return
    for module in _realtime_modules():
        for class_name, method_name, wrapper in _REALTIME_WRAPS:
            cls = getattr(module, class_name, None)
            if cls is None or not hasattr(cls, method_name):
                continue
            try:
                wrap(module, f"{class_name}.{method_name}", wrapper)
            except Exception:
                log.debug("failed to wrap realtime %s.%s", class_name, method_name, exc_info=True)


def unpatch_realtime() -> None:
    for module in _realtime_modules():
        for class_name, method_name, _ in _REALTIME_WRAPS:
            cls = getattr(module, class_name, None)
            if cls is None:
                continue
            method = deep_getattr(cls, method_name)
            if method is not None and hasattr(method, "__wrapped__"):
                try:
                    unwrap(cls, method_name)
                except Exception:
                    log.debug("failed to unwrap realtime %s.%s", class_name, method_name, exc_info=True)
