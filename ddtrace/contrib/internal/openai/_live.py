"""Observe primary Live SDK transports without owning their reads, queues, or retries.

Wrapping the socket returned by a connection manager observes successful sends
even when the SDK flushes pre-open or reconnect queues before returning control.
Raw receive observation also covers typed iteration without double parsing.
"""

from collections.abc import AsyncIterator
from collections.abc import Generator
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import sys
from types import ModuleType
from typing import Any
from typing import Callable
from typing import Optional
import weakref

from ddtrace.contrib._events.openai_live import LiveSessionObserver
from ddtrace.contrib._events.openai_live import OpenAILiveSessionEvent
from ddtrace.contrib.trace_utils import unwrap
from ddtrace.contrib.trace_utils import wrap
from ddtrace.internal import core
from ddtrace.internal.logger import get_logger
from ddtrace.internal.module import ModuleWatchdog


log = get_logger(__name__)
_MODULES = ("openai.resources.live.live", "openai.resources.live.forks")
_registered = False
_CONNECTIONS = ("LiveConnection", "AsyncLiveConnection", "ForksConnection", "AsyncForksConnection")


class _ReceiveScope:
    def __init__(self, connection: Any) -> None:
        self.connection = connection


_ITERATING: ContextVar[Optional[_ReceiveScope]] = ContextVar("openai_live_iterating", default=None)


def _observe(observer: LiveSessionObserver, method: str, event: Any = None) -> None:
    try:
        if method == "finish_session":
            observer.finish_session()
        else:
            getattr(observer, method)(event)
    except Exception:
        log.debug("Error observing OpenAI Live transport", exc_info=True)


class _LiveTransport:
    def __init__(self, transport: Any, observer: LiveSessionObserver) -> None:
        self._transport = transport
        self._observer = observer
        self._disconnected = False
        # The observer must not retain the socket or its proxy.
        weakref.finalize(self, _observe, observer, "finish_session")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._transport, name)

    def send(self, data: Any, *args: Any, **kwargs: Any) -> Any:
        result = self._transport.send(data, *args, **kwargs)
        _observe(self._observer, "on_client_event", data)
        return result

    def recv(self, *args: Any, **kwargs: Any) -> Any:
        try:
            data = self._transport.recv(*args, **kwargs)
        except BaseException as error:
            if "ConnectionClosed" in type(error).__name__:
                self._socket_disconnected()
            raise
        _observe(self._observer, "on_server_event", data)
        return data

    def _socket_disconnected(self) -> None:
        self._disconnected = True
        scope = _ITERATING.get()
        if scope is None or getattr(scope.connection, "_connection", None) is not self:
            self._finish_disconnected()

    def _finish_disconnected(self) -> None:
        if self._disconnected:
            self._disconnected = False
            _observe(self._observer, "finish_session")

    def close(self, *args: Any, **kwargs: Any) -> Any:
        try:
            return self._transport.close(*args, **kwargs)
        finally:
            self._socket_disconnected()


class _AsyncLiveTransport(_LiveTransport):
    async def send(self, data: Any, *args: Any, **kwargs: Any) -> Any:
        result = await self._transport.send(data, *args, **kwargs)
        _observe(self._observer, "on_client_event", data)
        return result

    async def recv(self, *args: Any, **kwargs: Any) -> Any:
        try:
            data = await self._transport.recv(*args, **kwargs)
        except BaseException as error:
            if "ConnectionClosed" in type(error).__name__:
                self._socket_disconnected()
            raise
        _observe(self._observer, "on_server_event", data)
        return data

    async def close(self, *args: Any, **kwargs: Any) -> Any:
        try:
            return await self._transport.close(*args, **kwargs)
        finally:
            self._socket_disconnected()


@contextmanager
def _receive_step(connection: Any, previous: _LiveTransport) -> Generator[None, None, None]:
    scope = _ReceiveScope(connection)
    token = _ITERATING.set(scope)
    try:
        yield
    finally:
        # Tasks started by reconnect callbacks can inherit this context.
        scope.connection = None
        _ITERATING.reset(token)
        # The SDK handles reconnect inside one iterator step. Finish the retired
        # socket after the new observer has had a chance to take over its capture.
        previous._finish_disconnected()
        current = getattr(connection, "_connection", None)
        if current is not previous and isinstance(current, _LiveTransport):
            current._finish_disconnected()


def patched_live_iter(
    func: Callable[..., Iterator[Any]], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Iterator[Any]:
    stream = func(*args, **kwargs)
    while True:
        transport = getattr(instance, "_connection", None)
        try:
            if isinstance(transport, _LiveTransport):
                with _receive_step(instance, transport):
                    event = next(stream)
            else:
                event = next(stream)
        except StopIteration:
            return
        yield event


async def patched_live_aiter(
    func: Callable[..., AsyncIterator[Any]], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> AsyncIterator[Any]:
    stream = func(*args, **kwargs)
    while True:
        transport = getattr(instance, "_connection", None)
        try:
            if isinstance(transport, _LiveTransport):
                with _receive_step(instance, transport):
                    event = await stream.__anext__()
            else:
                event = await stream.__anext__()
        except StopAsyncIteration:
            return
        yield event


def patched_manager_init(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    result = func(*args, **kwargs)
    try:
        instance._dd_live_client = kwargs.get("client")
    except Exception:
        log.debug("Error recording Live connection client", exc_info=True)
    _reset_capture_context(instance)
    return result


def _reset_capture_context(instance: Any) -> None:
    try:
        instance._dd_live_capture_context = None
    except Exception:
        log.debug("Error resetting Live capture context", exc_info=True)


def patched_manager_enter(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    _reset_capture_context(instance)
    return func(*args, **kwargs)


async def patched_async_manager_enter(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    _reset_capture_context(instance)
    return await func(*args, **kwargs)


def _attach(transport: Any, instance: Any, is_async: bool) -> Any:
    if not core.has_listeners(OpenAILiveSessionEvent.event_name):
        return transport
    try:
        event = OpenAILiveSessionEvent(
            client=getattr(instance, "_dd_live_client", None),
            capture_context=getattr(instance, "_dd_live_capture_context", None),
        )
        core.dispatch_event(event)
        if event.observer is not None:
            instance._dd_live_capture_context = event.capture_context
            proxy = _AsyncLiveTransport if is_async else _LiveTransport
            return proxy(transport, event.observer)
    except Exception:
        log.debug("Error attaching Live session observer", exc_info=True)
    return transport


def patched_connect_ws(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    return _attach(func(*args, **kwargs), instance, False)


async def patched_async_connect_ws(
    func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    return _attach(await func(*args, **kwargs), instance, True)


def _patch_module(module: ModuleType) -> None:
    if getattr(module, "_dd_live_patched", False):
        return
    for name in (
        "LiveConnectionManager",
        "AsyncLiveConnectionManager",
        "ForksConnectionManager",
        "AsyncForksConnectionManager",
    ):
        cls = getattr(module, name, None)
        if cls is None or not hasattr(cls, "_connect_ws"):
            continue
        try:
            wrap(module, name + ".__init__", patched_manager_init)
            is_async = name.startswith("Async")
            # enter is a separate class-level alias in the SDK, not a call through the dunder.
            entry_wrapper = patched_async_manager_enter if is_async else patched_manager_enter
            for entry in ("__aenter__" if is_async else "__enter__", "enter"):
                if hasattr(cls, entry):
                    wrap(module, name + "." + entry, entry_wrapper)
            wrapper = patched_async_connect_ws if is_async else patched_connect_ws
            wrap(module, name + "._connect_ws", wrapper)
        except Exception:
            log.debug("Error wrapping Live connection manager", exc_info=True)
    for name in _CONNECTIONS:
        cls = getattr(module, name, None)
        is_async = name.startswith("Async")
        entry = "__aiter__" if is_async else "__iter__"
        if cls is not None and hasattr(cls, entry):
            wrap(module, name + "." + entry, patched_live_aiter if is_async else patched_live_iter)
    setattr(module, "_dd_live_patched", True)


def patch_live() -> None:
    global _registered
    if _registered:
        return
    _registered = True
    # Older SDKs have no Live API. Do not import its large optional schema on startup.
    for module in _MODULES:
        ModuleWatchdog.register_module_hook(module, _patch_module)


def unpatch_live() -> None:
    global _registered
    if not _registered:
        return
    _registered = False
    for path in _MODULES:
        ModuleWatchdog.unregister_module_hook(path, _patch_module)
        module = sys.modules.get(path)
        if module is None or not getattr(module, "_dd_live_patched", False):
            continue
        for name in (
            "LiveConnectionManager",
            "AsyncLiveConnectionManager",
            "ForksConnectionManager",
            "AsyncForksConnectionManager",
        ):
            cls = getattr(module, name, None)
            if cls is not None:
                entry = "__aenter__" if name.startswith("Async") else "__enter__"
                for method in ("__init__", "_connect_ws", entry, "enter"):
                    if hasattr(cls, method):
                        unwrap(cls, method)
        for name in _CONNECTIONS:
            cls = getattr(module, name, None)
            entry = "__aiter__" if name.startswith("Async") else "__iter__"
            if cls is not None and hasattr(cls, entry):
                unwrap(cls, entry)
        delattr(module, "_dd_live_patched")
