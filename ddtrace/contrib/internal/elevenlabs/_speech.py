from contextlib import AsyncExitStack
from contextlib import ExitStack
from contextlib import asynccontextmanager
from contextlib import contextmanager
from contextvars import copy_context
from functools import partial
import time
from typing import Any
from typing import AsyncGenerator
from typing import AsyncIterator
from typing import Callable
from typing import Generator
from typing import Iterator
from typing import Optional
from typing import Protocol
from typing import cast

from elevenlabs import realtime_tts
from elevenlabs.speech_to_text import raw_client as stt
from elevenlabs.text_to_speech import raw_client as tts
import wrapt

from ddtrace import config
from ddtrace.contrib._events.llm import LlmRequestEvent
from ddtrace.contrib.internal.trace_utils import unwrap
from ddtrace.contrib.internal.trace_utils import wrap
from ddtrace.internal import core
from ddtrace.internal.logger import get_logger
from ddtrace.internal.span_bus import find_span_on_context


log = get_logger(__name__)
DEFAULT_TTS_MODEL = "eleven_multilingual_v2"
_TTS = "text_to_speech."
_STT = "speech_to_text.convert"


class SpeechCapture(Protocol):
    def audio(self, chunk: Any) -> None: ...
    def text(self, chunk: str) -> None: ...


def _start(event: LlmRequestEvent) -> core.ExecutionContext[LlmRequestEvent]:
    with core.context_with_event(event, dispatch_end_event=False) as ctx:
        pass
    return ctx


def _event(operation: str, instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> LlmRequestEvent:
    params = {
        key: value
        for key, value in kwargs.items()
        if key
        in (
            "model_id",
            "voice_id",
            "text",
            "file",
            "file_format",
            "cloud_storage_url",
            "source_url",
            "output_format",
            "language_code",
            "enable_logging",
            "diarize",
            "timestamps_granularity",
            "tag_audio_events",
            "use_multi_channel",
            "webhook",
            "entity_redaction",
        )
    }
    request_options = kwargs.get("request_options")
    if operation != _TTS + "convert_realtime" and isinstance(request_options, dict):
        query_params = request_options.get("additional_query_parameters")
        enable_logging = query_params.get("enable_logging") if isinstance(query_params, dict) else None
        if enable_logging is False or (isinstance(enable_logging, str) and enable_logging.lower() == "false"):
            params["enable_logging"] = False
    model = params.get("model_id")
    if not isinstance(model, str):
        model = DEFAULT_TTS_MODEL if operation.startswith(_TTS) else None
    params["model_id"] = model
    if operation.startswith(_TTS):
        if params.get("output_format") in (None, Ellipsis):
            params["output_format"] = "mp3_44100_128"
        params["voice_id"] = args[0] if args else params.get("voice_id")
    if operation == _TTS + "convert_realtime" or params.get("enable_logging") is False:
        params.pop("text", None)
    # Only a flag is needed for remote sources. URLs may contain signed credentials.
    storage_url = params.pop("cloud_storage_url", None)
    source_url = params.pop("source_url", None)
    params["remote_audio"] = isinstance(storage_url, str) or isinstance(source_url, str)
    return LlmRequestEvent(
        component="elevenlabs",
        integration_config=config.elevenlabs,
        provider="elevenlabs",
        model=model,
        operation=operation,
        resource=operation,
        request_kwargs=params,
        instance=instance,
        submit_to_llmobs=True,
    )


def _headers(response: Any) -> dict[str, str]:
    try:
        headers = response.headers
        return {
            key: headers[key]
            for key in ("request-id", "transcription-id", "character-cost", "content-type")
            if key in headers
        }
    except Exception:
        log.debug("Could not read ElevenLabs response headers", exc_info=True)
        return {}


def _capture(event: LlmRequestEvent) -> Optional[SpeechCapture]:
    return cast(
        Optional[SpeechCapture],
        core.dispatch_with_results(  # ast-grep-ignore: core-dispatch-with-results
            "elevenlabs.speech.capture", (event.request_kwargs,)
        ).capture.value,
    )


def _request(
    operation: str, wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    event = _event(operation, instance, args, kwargs)
    with core.context_with_event(event):
        result = wrapped(*args, **kwargs)
        event.response = {"data": result.data, "headers": _headers(result)}
        return result


async def _async_request(
    operation: str, wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    event = _event(operation, instance, args, kwargs)
    with core.context_with_event(event):
        result = await wrapped(*args, **kwargs)
        event.response = {"data": result.data, "headers": _headers(result)}
        return result


class _Stream:
    def __init__(self, event: LlmRequestEvent) -> None:
        # Both tracing contexts must stay scoped to the stream even if it is
        # consumed by a different task or the caller interleaves other work.
        event.activate = False
        self.ctx = copy_context().run(_start, event)
        self.capture = _capture(event)
        self.started = time.monotonic()
        self.response: dict[str, Any] = {"capture": self.capture, "complete": False}
        event.response = self.response

    @contextmanager
    def activate(self) -> Generator[None, None, None]:
        tracer = core.root.get_item("tracer")
        span = find_span_on_context(self.ctx)
        if tracer is None or span is None:
            yield
            return
        previous = tracer.context_provider.active()
        tracer.context_provider.activate(span)
        try:
            yield
        finally:
            tracer.context_provider.activate(previous)

    def finish(self, error: Optional[BaseException] = None) -> None:
        if error is None or isinstance(error, GeneratorExit):
            self.ctx.dispatch_ended_event()
        else:
            self.ctx.dispatch_ended_event(type(error), error, error.__traceback__)

    def observe(self, chunk: Any) -> None:
        has_audio = chunk if isinstance(chunk, bytes) else getattr(chunk, "audio_base_64", None)
        if has_audio and "first_audio_seconds" not in self.response:
            self.response["first_audio_seconds"] = time.monotonic() - self.started
        if self.capture is not None:
            try:
                self.capture.audio(chunk)
            except Exception:
                log.debug("Could not capture ElevenLabs speech chunk", exc_info=True)

    def iterate(self, source: Iterator[Any]) -> Iterator[Any]:
        try:
            while True:
                try:
                    with self.activate():
                        chunk = next(source)
                except StopIteration:
                    self.response["complete"] = True
                    return
                self.observe(chunk)
                yield chunk
        except BaseException as error:
            self.finish(error)
            raise
        finally:
            self.finish()

    async def aiterate(self, source: AsyncIterator[Any]) -> AsyncIterator[Any]:
        try:
            while True:
                try:
                    with self.activate():
                        chunk = await source.__anext__()
                except StopAsyncIteration:
                    self.response["complete"] = True
                    return
                self.observe(chunk)
                yield chunk
        except BaseException as error:
            self.finish(error)
            raise
        finally:
            self.finish()

    def text(self, source: Iterator[str]) -> Iterator[str]:
        for chunk in source:
            if self.capture is not None:
                try:
                    self.capture.text(chunk)
                except Exception:
                    log.debug("Could not capture ElevenLabs speech input", exc_info=True)
            yield chunk


class _Response(wrapt.ObjectProxy):  # type: ignore[misc]
    def __init__(self, response: Any, data: Any) -> None:
        super().__init__(response)
        self._self_data = data

    @property
    def data(self) -> Any:
        return self._self_data


@contextmanager
def _stream(
    operation: str, wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Generator[Any, None, None]:
    stream = _Stream(_event(operation, instance, args, kwargs))
    try:
        with ExitStack() as stack:
            # Leave the span active during the HTTP handshake only.
            with stream.activate():
                response = stack.enter_context(wrapped(*args, **kwargs))
            stream.response["headers"] = _headers(response)
            yield _Response(response, stream.iterate(response.data))
    except BaseException as error:
        stream.finish(error)
        raise
    finally:
        stream.finish()


@asynccontextmanager
async def _async_stream(
    operation: str, wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> AsyncGenerator[Any, None]:
    stream = _Stream(_event(operation, instance, args, kwargs))
    try:
        async with AsyncExitStack() as stack:
            with stream.activate():
                response = await stack.enter_async_context(wrapped(*args, **kwargs))
            stream.response["headers"] = _headers(response)
            yield _Response(response, stream.aiterate(response.data))
    except BaseException as error:
        stream.finish(error)
        raise
    finally:
        stream.finish()


def _realtime_tts(
    wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Iterator[bytes]:
    # Calling the SDK method still returns a native generator without pulling text.
    stream = _Stream(_event(_TTS + "convert_realtime", instance, args, kwargs))
    if "text" in kwargs and stream.capture is not None:
        kwargs = {**kwargs, "text": stream.text(kwargs["text"])}
    try:
        source = wrapped(*args, **kwargs)
        try:
            yield from stream.iterate(source)
        finally:
            source.close()
    except BaseException as error:
        stream.finish(error)
        raise
    finally:
        stream.finish()


_TARGETS = (
    (stt, stt.RawSpeechToTextClient, "convert", partial(_request, _STT)),
    (stt, stt.AsyncRawSpeechToTextClient, "convert", partial(_async_request, _STT)),
    (tts, tts.RawTextToSpeechClient, "convert_with_timestamps", partial(_request, _TTS + "convert_with_timestamps")),
    (
        tts,
        tts.AsyncRawTextToSpeechClient,
        "convert_with_timestamps",
        partial(_async_request, _TTS + "convert_with_timestamps"),
    ),
    (realtime_tts, realtime_tts.RealtimeTextToSpeechClient, "convert_realtime", _realtime_tts),
    *(
        (tts, cls, method, partial(wrapper, _TTS + method))
        for cls, wrapper in ((tts.RawTextToSpeechClient, _stream), (tts.AsyncRawTextToSpeechClient, _async_stream))
        for method in ("convert", "stream", "stream_with_timestamps")
    ),
)


def patch_speech() -> None:
    for module, cls, method, wrapper in _TARGETS:
        wrap(module, cls.__name__ + "." + method, wrapper)


def unpatch_speech() -> None:
    for _, cls, method, _ in _TARGETS:
        unwrap(cls, method)
