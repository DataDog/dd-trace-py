from asyncio import CancelledError
from contextvars import ContextVar
import json
from typing import Any
from typing import AsyncIterator
from typing import Callable
from typing import Optional
from typing import Protocol
from typing import cast

from elevenlabs.realtime import connection
from elevenlabs.realtime import scribe
from websockets.exceptions import ConnectionClosedError
import wrapt

from ddtrace.contrib.internal.trace_utils import unwrap
from ddtrace.contrib.internal.trace_utils import wrap
from ddtrace.internal import core
from ddtrace.internal.logger import get_logger


log = get_logger(__name__)


class RealtimeCapture(Protocol):
    def send(self, message: dict[str, Any]) -> None: ...
    def receive(self, message: dict[str, Any]) -> None: ...
    def finish(self, error: Optional[BaseException]) -> None: ...


_CURRENT: ContextVar[Optional[RealtimeCapture]] = ContextVar("elevenlabs_scribe_capture", default=None)


def _observe(capture: RealtimeCapture, raw: Any, inbound: bool) -> None:
    try:
        if isinstance(raw, (str, bytes)):
            message = json.loads(raw)
            if isinstance(message, dict):
                (capture.receive if inbound else capture.send)(message)
    except Exception:
        log.debug("Could not observe ElevenLabs realtime STT event", exc_info=True)


def _finish(capture: RealtimeCapture, error: Optional[BaseException] = None) -> None:
    try:
        capture.finish(error)
    except Exception:
        log.debug("Could not finish ElevenLabs realtime STT capture", exc_info=True)


class _Socket(wrapt.ObjectProxy):  # type: ignore[misc]
    def __init__(self, socket: Any, capture: RealtimeCapture) -> None:
        super().__init__(socket)
        self._self_capture = capture
        self._self_closing = False

    async def send(self, raw: Any, *args: Any, **kwargs: Any) -> Any:
        result = await self.__wrapped__.send(raw, *args, **kwargs)
        _observe(self._self_capture, raw, inbound=False)
        return result

    async def __aiter__(self) -> AsyncIterator[Any]:
        error: Optional[BaseException] = None
        try:
            async for raw in self.__wrapped__:
                _observe(self._self_capture, raw, inbound=True)
                yield raw
        except BaseException as exc:
            # Some servers omit a reply to the application's normal close frame.
            local_close = (
                self._self_closing
                and isinstance(exc, ConnectionClosedError)
                and exc.sent is not None
                and exc.sent.code == 1000
                and exc.rcvd is None
            )
            if not local_close and not (self._self_closing and isinstance(exc, CancelledError)):
                error = exc
            raise
        finally:
            _finish(self._self_capture, error)

    async def close(self, *args: Any, **kwargs: Any) -> Any:
        self._self_closing = True
        try:
            return await self.__wrapped__.close(*args, **kwargs)
        except BaseException as error:
            _finish(self._self_capture, error)
            raise
        finally:
            _finish(self._self_capture)


async def _connect(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    options = args[0] if args else kwargs.get("options")
    if not isinstance(options, dict):
        return await func(*args, **kwargs)
    tracer = core.root.get_item("tracer")
    parent = tracer.context_provider.active() if tracer is not None else None
    capture = cast(
        Optional[RealtimeCapture],
        core.dispatch_with_results(  # ast-grep-ignore: core-dispatch-with-results
            "elevenlabs.scribe.start", (options, parent)
        ).capture.value,
    )
    if capture is None:
        return await func(*args, **kwargs)
    token = _CURRENT.set(capture)
    try:
        return await func(*args, **kwargs)
    except BaseException as error:
        _finish(capture, error)
        raise
    finally:
        _CURRENT.reset(token)


def _init(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    result = func(*args, **kwargs)
    capture = _CURRENT.get()
    if capture is not None:
        # The SDK creates the connection before starting its reader and URL
        # producer tasks. Both tasks then see the same connection-local proxy.
        instance.websocket = _Socket(instance.websocket, capture)
    return result


def patch_scribe() -> None:
    wrap(scribe, "ScribeRealtime.connect", _connect)
    wrap(connection, "RealtimeConnection.__init__", _init)


def unpatch_scribe() -> None:
    unwrap(scribe.ScribeRealtime, "connect")
    unwrap(connection.RealtimeConnection, "__init__")
