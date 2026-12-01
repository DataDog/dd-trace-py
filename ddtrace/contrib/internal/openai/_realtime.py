"""Instrumentation for the OpenAI Realtime API (bidirectional WebSocket event stream).

The Realtime API is not request/response, so it can't reuse the streaming path. Instead we wrap
the connection's send/parse_event/close methods (all typed sub-resource sends funnel through
RealtimeConnection.send, and recv/iteration/recv_bytes() all funnel through parse_event) and hand
each observed event to the session observer that a product (LLM Observability) attaches when the
connection opens. No session events are forwarded when no product attaches one.
"""

import importlib
import json
from types import ModuleType
from typing import Any
from typing import Callable
import weakref

from ddtrace.contrib._events.openai_realtime import OpenAIRealtimeSessionEvent
from ddtrace.contrib._events.openai_realtime import RealtimeSessionObserver
from ddtrace.contrib.trace_utils import unwrap
from ddtrace.contrib.trace_utils import wrap
from ddtrace.internal import core
from ddtrace.internal.forksafe import RLock
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings import env
from ddtrace.internal.utils.formats import _get_attr
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.formats import deep_getattr
from ddtrace.internal.utils.formats import safe_load_json


log = get_logger(__name__)

# Realtime SDK classes have lived in two locations across versions; wrap whichever exist.
_REALTIME_MODULE_PATHS = (
    "openai.resources.realtime.realtime",
    "openai.resources.beta.realtime.realtime",
)


# -- wrappers ---------------------------------------------------------------


_RECOVERY_MAX_BYTES = 1_048_576
_RECOVERY_MAX_EVENTS = 1024
_MISSING = object()


def patched_connect(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    manager = func(*args, **kwargs)
    try:
        manager._dd_client = getattr(instance, "_client", None)
        model = kwargs.get("model")
        manager._dd_model = model if isinstance(model, str) else None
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


def _attach_session(instance: Any, connection: Any) -> None:
    if getattr(connection, "_dd_realtime_state", None) is not None:
        return
    try:
        event = OpenAIRealtimeSessionEvent(
            client=getattr(instance, "_dd_client", None),
            model=getattr(instance, "_dd_model", None),
            initial_prompt_override=bool(getattr(instance, "_dd_initial_prompt_override", False)),
        )
        core.dispatch_event(event)
        if event.observer is None:
            return
        connection._dd_realtime_state = event.observer
        _register_session_finalizer(connection, event.observer)
    except Exception:
        log.debug("error starting realtime session observer", exc_info=True)


def _register_session_finalizer(connection: Any, state: RealtimeSessionObserver) -> None:
    _recovery_lock(connection)
    previous = getattr(connection, "_dd_realtime_finalizer", None)
    if previous is not None:
        previous.detach()
    connection._dd_realtime_finalizer = weakref.finalize(connection, _finish_session_on_gc, state)


def _recovery_lock(connection: Any) -> Any:
    lock = getattr(connection, "_dd_realtime_recovery_lock", None)
    if lock is None:
        lock = RLock()
        connection._dd_realtime_recovery_lock = lock
    return lock


def _buffer_recovery_event(connection: Any, event: Any) -> None:
    # The caller holds the connection's recovery lock. Retain a bounded copy,
    # not mutable application-owned objects or SDK-private queue contents.
    try:
        to_json = getattr(event, "to_json", None)
        encoded = (
            to_json(use_api_names=True, exclude_defaults=True, exclude_unset=True)
            if callable(to_json)
            else json.dumps(event)
        )
        fields = safe_load_json(encoded)
        events = getattr(connection, "_dd_realtime_recovery_events", None)
        if events is None:
            events = connection._dd_realtime_recovery_events = []
        size = getattr(connection, "_dd_realtime_recovery_bytes", 0) + len(encoded.encode("utf-8"))
        if not isinstance(fields, dict) or len(events) >= _RECOVERY_MAX_EVENTS or size > _RECOVERY_MAX_BYTES:
            connection._dd_realtime_recovery_lost = True
            return
        events.append(fields)
        connection._dd_realtime_recovery_bytes = size
    except Exception:
        connection._dd_realtime_recovery_lost = True
        log.debug("error retaining realtime recovery observation", exc_info=True)


def _observe_successful_send(connection: Any, original: Any, event: Any) -> None:
    try:
        while True:
            current = getattr(connection, "_dd_realtime_state", None)
            if current is None or getattr(connection, "_intentionally_closed", False):
                return
            observe_send = getattr(current, "on_observed_send", None)
            if not callable(observe_send):
                current.on_client_event(event)
                return
            if observe_send(event, current is original) is not False:
                return
            with _recovery_lock(connection):
                current = getattr(connection, "_dd_realtime_state", None)
                if getattr(connection, "_intentionally_closed", False):
                    return
                if current is None or getattr(current, "closed", False):
                    _buffer_recovery_event(connection, event)
                    return
                # Replacement won the race: observe on that generation instead.
    except Exception:
        log.debug("error observing realtime send completion", exc_info=True)


def _observe_failed_send(connection: Any, event: Any, error: BaseException) -> None:
    try:
        if not callable(getattr(getattr(connection, "_dd_realtime_state", None), "new_session", None)):
            return
        with _recovery_lock(connection):
            if getattr(connection, "_intentionally_closed", False):
                return
            if _is_connection_closed(error):
                # The SDK queues a closed-socket send before re-raising it.
                _buffer_recovery_event(connection, event)
            else:
                # Other failures/cancellation do not prove that a queued frame
                # reached the replacement; never invent a valid buffer clock.
                connection._dd_realtime_recovery_lost = True
    except Exception:
        log.debug("error observing failed realtime send", exc_info=True)


def _rearm_session(connection: Any) -> None:
    try:
        state = getattr(connection, "_dd_realtime_state", None)
        new_session = getattr(state, "new_session", None)
        if state is None or not callable(new_session) or getattr(connection, "_intentionally_closed", False):
            return
        state.finish_session()
        if getattr(connection, "_intentionally_closed", False):
            return
        replacement = new_session()
        with _recovery_lock(connection):
            replacement.observe_recovery(
                getattr(connection, "_dd_realtime_recovery_events", []),
                getattr(connection, "_dd_realtime_recovery_lost", False),
            )
            connection._dd_realtime_recovery_events = []
            connection._dd_realtime_recovery_bytes = 0
            connection._dd_realtime_recovery_lost = False
            connection._dd_realtime_state = replacement
            _register_session_finalizer(connection, replacement)
        if getattr(connection, "_intentionally_closed", False):
            replacement.finish_session()
    except Exception:
        log.debug("error restarting realtime observation after reconnect", exc_info=True)


def patched_reconnect(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    result = func(*args, **kwargs)
    if result:
        _rearm_session(instance)
    return result


async def patched_async_reconnect(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    result = await func(*args, **kwargs)
    if result:
        _rearm_session(instance)
    return result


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
    state = getattr(instance, "_dd_realtime_state", None)
    event = args[0] if args else kwargs.get("event")
    before_send = getattr(state, "before_client_send", None)
    pending = before_send(event) if callable(before_send) else None
    try:
        result = func(*args, **kwargs)
    except BaseException as error:
        if state is not None:
            failed_send = getattr(state, "client_send_failed", None)
            if callable(failed_send):
                failed_send(pending)
            _observe_failed_send(instance, event, error)
        raise
    _observe_successful_send(instance, state, event)
    return result


async def patched_async_send(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    state = getattr(instance, "_dd_realtime_state", None)
    event = args[0] if args else kwargs.get("event")
    before_send = getattr(state, "before_client_send", None)
    pending = before_send(event) if callable(before_send) else None
    try:
        result = await func(*args, **kwargs)
    except BaseException as error:
        if state is not None:
            failed_send = getattr(state, "client_send_failed", None)
            if callable(failed_send):
                failed_send(pending)
            _observe_failed_send(instance, event, error)
        raise
    _observe_successful_send(instance, state, event)
    return result


def patched_manager_send(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    # Managers flush their queue before connection entry returns, before a state
    # can be attached. Keep only whether provider-derived prompt identity is unknown.
    try:
        event = args[0] if args else kwargs.get("event")
        to_json = getattr(event, "to_json", None)
        if callable(to_json):
            event = safe_load_json(to_json(use_api_names=True, exclude_defaults=True, exclude_unset=True))
        if (
            _get_attr(event, "type", "") == "response.create"
            and _get_attr(_get_attr(event, "response", None), "prompt", _MISSING) is not _MISSING
        ):
            instance._dd_initial_prompt_override = True
    except Exception:
        log.debug("error observing queued realtime prompt override", exc_info=True)
    return func(*args, **kwargs)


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


def patched_recv(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    # Server events are observed via parse_event; here we only need to catch the connection closing
    # (which raises out of recv) so the session is finalized even when the caller iterates/recvs
    # without using `with`/`close()`. finish_session is idempotent, so this is safe alongside close.
    try:
        return func(*args, **kwargs)
    except BaseException as exc:
        if _is_connection_closed(exc):
            state = getattr(instance, "_dd_realtime_state", None)
            if state is not None:
                state.finish_session()
        raise


async def patched_async_recv(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    try:
        return await func(*args, **kwargs)
    except BaseException as exc:
        if _is_connection_closed(exc):
            state = getattr(instance, "_dd_realtime_state", None)
            if state is not None:
                state.finish_session()
        raise


# (class_name, method_name, wrapper)
_REALTIME_WRAPS = (
    ("Realtime", "connect", patched_connect),
    ("AsyncRealtime", "connect", patched_connect),
    ("RealtimeConnectionManager", "__enter__", patched_enter),
    ("RealtimeConnectionManager", "enter", patched_enter),
    ("RealtimeConnectionManager", "send", patched_manager_send),
    ("AsyncRealtimeConnectionManager", "__aenter__", patched_async_enter),
    ("AsyncRealtimeConnectionManager", "enter", patched_async_enter),
    ("AsyncRealtimeConnectionManager", "send", patched_manager_send),
    ("RealtimeConnection", "parse_event", patched_parse_event),
    ("RealtimeConnection", "send", patched_send),
    ("RealtimeConnection", "recv", patched_recv),
    ("RealtimeConnection", "close", patched_close),
    ("RealtimeConnection", "_reconnect", patched_reconnect),
    ("AsyncRealtimeConnection", "parse_event", patched_parse_event),
    ("AsyncRealtimeConnection", "send", patched_async_send),
    ("AsyncRealtimeConnection", "recv", patched_async_recv),
    ("AsyncRealtimeConnection", "close", patched_async_close),
    ("AsyncRealtimeConnection", "_reconnect", patched_async_reconnect),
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
