import inspect
import sys
from typing import Any
from typing import Callable

import anthropic

from ddtrace import config
from ddtrace.contrib._events.llm import LlmRequestEvent
from ddtrace.contrib.internal._sdk_streams import ANTHROPIC_STREAM_CREATED
from ddtrace.contrib.internal._sdk_streams import traced_stream_events
from ddtrace.contrib.internal.anthropic._constants import COMPONENT
from ddtrace.contrib.internal.anthropic._constants import TAG_MODEL
from ddtrace.contrib.internal.anthropic._streaming import handle_streamed_response
from ddtrace.contrib.internal.anthropic._streaming import is_streaming_operation
from ddtrace.contrib.internal.trace_utils import int_service
from ddtrace.contrib.internal.trace_utils import unwrap
from ddtrace.contrib.internal.trace_utils import wrap
from ddtrace.internal import core
from ddtrace.internal import integration_hooks
from ddtrace.internal._exceptions import DDBlockException
from ddtrace.internal.logger import get_logger
from ddtrace.internal.utils.version import parse_version


log = get_logger(__name__)


def get_version() -> str:
    return getattr(anthropic, "__version__", "")


ANTHROPIC_VERSION = parse_version(get_version())


def _supported_versions() -> dict[str, str]:
    return {"anthropic": ">=0.28.0"}


config._add("anthropic", {})


def _is_wrapped_response(resp: Any) -> bool:
    # messages.with_raw_response and messages.with_streaming_response return an
    # APIResponse/LegacyAPIResponse wrapper; the parsed Message sits behind parse().
    return resp is not None and hasattr(resp, "parse") and hasattr(resp, "http_response")


def _close_wrapped_response(resp: Any) -> Any:
    # with_streaming_response reads the body inside the SDK's __enter__/__aenter__, so when the
    # read raises, the caller's __exit__ never runs and nothing else closes the response.
    # AsyncAPIResponse.close() is a coroutine, which the async caller awaits.
    try:
        return resp.close()
    except Exception:
        log.debug("Failed to close anthropic response wrapper", exc_info=True)
        return None


def _parse_wrapped_response(resp: Any) -> Any:
    """Return the parsed Message behind a raw or streaming response wrapper.

    parse() caches its result on the wrapper, so the caller's own parse() returns
    the same object. Any other response, or a failed parse, is returned unchanged.
    A failed body read propagates: the stream is spent by then, so the caller would
    only get StreamAlreadyConsumed in place of the transport error. LegacyAPIResponse
    has no read() because its body is already in memory.
    """
    if not _is_wrapped_response(resp):
        return resp
    if hasattr(resp, "read"):
        try:
            resp.read()
        except BaseException:
            _close_wrapped_response(resp)
            raise
    try:
        return resp.parse()
    except Exception:
        log.debug("Failed to parse anthropic response wrapper", exc_info=True)
        return resp


async def _async_parse_wrapped_response(resp: Any) -> Any:
    """Async counterpart of _parse_wrapped_response.

    AsyncAPIResponse.parse() is a coroutine, while LegacyAPIResponse.parse() stays
    synchronous on the async client, so the result is awaited only when it is awaitable.
    """
    if not _is_wrapped_response(resp):
        return resp
    if hasattr(resp, "read"):
        try:
            body = resp.read()
            if inspect.isawaitable(body):
                await body
        except BaseException:
            closed = _close_wrapped_response(resp)
            if inspect.isawaitable(closed):
                # The coroutine only raises when awaited, outside _close_wrapped_response's
                # handler, and a close error must not replace the read error being re-raised.
                try:
                    await closed
                except Exception:
                    log.debug("Failed to close anthropic response wrapper", exc_info=True)
            raise
    try:
        parsed = resp.parse()
        if inspect.isawaitable(parsed):
            parsed = await parsed
        return parsed
    except Exception:
        log.debug("Failed to parse anthropic response wrapper", exc_info=True)
        return resp


def _parse_wrapped_stream(resp: Any) -> Any:
    """Return the Stream behind a raw or streaming response wrapper called with stream=True.

    Unlike _parse_wrapped_response it never reads the body, which the Stream consumes.
    AsyncAPIResponse.parse() returns a coroutine, which the caller awaits.
    """
    try:
        return resp.parse()
    except Exception:
        log.debug("Failed to parse anthropic stream wrapper", exc_info=True)
        return None


def _replace_parsed_stream(resp: Any, stream: Any, traced_stream: Any) -> None:
    """Make the wrapper's cached parse() result the traced stream.

    With stream=True, parse() on a raw or streaming response wrapper builds the Stream
    without reading the body and caches it, so the caller's own parse() returns
    traced_stream and its iteration finishes the span. The cache is private SDK state:
    _parsed_by_type in current releases, _parsed in older ones.
    """
    try:
        cache = getattr(resp, "_parsed_by_type", None)
        if isinstance(cache, dict):
            for key, value in cache.items():
                if value is stream:
                    cache[key] = traced_stream
        elif getattr(resp, "_parsed", None) is stream:
            resp._parsed = traced_stream
    except Exception:
        log.debug("Failed to replace the parsed anthropic stream", exc_info=True)
    _finish_span_on_close(resp, traced_stream)


def _finish_span_on_close(resp: Any, traced_stream: Any) -> None:
    """Finish the span when the wrapper closes, even if the caller never iterates parse().

    with_streaming_response closes the wrapper on context exit. A caller that reads
    iter_bytes() or nothing at all never reaches the traced stream, whose span would
    stay open and parent later spans. close_stream is a no-op once iteration finished it.
    """
    close = getattr(resp, "close", None)
    handler = getattr(traced_stream, "handler", None)
    if close is None or handler is None:
        return

    def traced_close(*args: Any, **kwargs: Any) -> Any:
        try:
            return close(*args, **kwargs)
        finally:
            handler.close_stream()

    async def traced_async_close(*args: Any, **kwargs: Any) -> Any:
        try:
            return await close(*args, **kwargs)
        finally:
            handler.close_stream()

    try:
        resp.close = traced_async_close if inspect.iscoroutinefunction(close) else traced_close
    except Exception:
        log.debug("Failed to wrap the anthropic response close", exc_info=True)


def _request_event(func: Callable[..., Any], instance: Any, kwargs: Any) -> LlmRequestEvent:
    model = kwargs.get("model", "")
    return LlmRequestEvent(
        component=COMPONENT,
        integration_config=config.anthropic,
        service=int_service(None, config.anthropic),
        resource=f"{instance.__class__.__name__}.{func.__name__}",
        provider="anthropic",
        model=model,
        tags={TAG_MODEL: model},
        submit_to_llmobs=True,
        request_kwargs=kwargs,
        instance=instance,
    )


def traced_chat_model_generate(func: Callable[..., Any], instance: Any, args: Any, kwargs: Any) -> Any:
    event = _request_event(func, instance, kwargs)

    # For streaming, dispatch_end_event=False defers the ended event
    # until the stream handler calls ctx.dispatch_ended_event() in finalize_stream().
    # For errors, we must manually dispatch so the span finishes with error info.
    with core.context_with_event(event, dispatch_end_event=False) as ctx:
        try:
            core.dispatch("anthropic.messages.create.before", (kwargs,), allow_raise=True)
            resp = func(*args, **kwargs)
        except (DDBlockException, Exception):
            ctx.dispatch_ended_event(*sys.exc_info())
            raise
        if is_streaming_operation(resp):
            return handle_streamed_response(resp, args, kwargs, ctx)
        if kwargs.get("stream") and _is_wrapped_response(resp):
            stream = _parse_wrapped_stream(resp)
            if is_streaming_operation(stream):
                _replace_parsed_stream(resp, stream, handle_streamed_response(stream, args, kwargs, ctx))
                return resp
        try:
            parsed_resp = _parse_wrapped_response(resp) if not kwargs.get("stream") else resp
        except BaseException:
            ctx.dispatch_ended_event(*sys.exc_info())
            raise
        # Attach the response to the event before the after-hook so that an AI
        # Guard block raised by that hook still records the model output in
        # LLMObs, even though the block errors the span (APPSEC-68147).
        event.response = parsed_resp
        try:
            core.dispatch("anthropic.messages.create.after", (kwargs, parsed_resp), allow_raise=True)
        except (DDBlockException, Exception):
            ctx.dispatch_ended_event(*sys.exc_info())
            raise
        ctx.dispatch_ended_event()
        return resp


async def traced_async_chat_model_generate(func: Callable[..., Any], instance: Any, args: Any, kwargs: Any) -> Any:
    event = _request_event(func, instance, kwargs)

    with core.context_with_event(event, dispatch_end_event=False) as ctx:
        try:
            core.dispatch("anthropic.messages.create.before", (kwargs,), allow_raise=True)
            resp = await func(*args, **kwargs)
        except (DDBlockException, Exception):
            ctx.dispatch_ended_event(*sys.exc_info())
            raise
        if is_streaming_operation(resp):
            return handle_streamed_response(resp, args, kwargs, ctx)
        if kwargs.get("stream") and _is_wrapped_response(resp):
            stream = _parse_wrapped_stream(resp)
            if inspect.isawaitable(stream):
                try:
                    stream = await stream
                except Exception:
                    log.debug("Failed to parse anthropic stream wrapper", exc_info=True)
                    stream = None
            if is_streaming_operation(stream):
                _replace_parsed_stream(resp, stream, handle_streamed_response(stream, args, kwargs, ctx))
                return resp
        try:
            parsed_resp = await _async_parse_wrapped_response(resp) if not kwargs.get("stream") else resp
        except BaseException:
            # BaseException, so a cancelled body read still finishes the span.
            ctx.dispatch_ended_event(*sys.exc_info())
            raise
        # Attach the response to the event before the after-hook so that an AI
        # Guard block raised by that hook still records the model output in
        # LLMObs, even though the block errors the span (APPSEC-68147).
        event.response = parsed_resp
        try:
            core.dispatch("anthropic.messages.create.after", (kwargs, parsed_resp), allow_raise=True)
        except (DDBlockException, Exception):
            ctx.dispatch_ended_event(*sys.exc_info())
            raise
        ctx.dispatch_ended_event()
        return resp


def patch() -> None:
    if getattr(anthropic, "_datadog_patch", False):
        return

    anthropic._datadog_patch = True

    # Every streamed response is a Stream or AsyncStream: anthropic.stream.created lets products
    # see its events before any SDK consumer does.
    wrap("anthropic", "_streaming.Stream.__stream__", traced_stream_events(ANTHROPIC_STREAM_CREATED, is_async=False))
    wrap(
        "anthropic", "_streaming.AsyncStream.__stream__", traced_stream_events(ANTHROPIC_STREAM_CREATED, is_async=True)
    )
    # AI Guard mirrors this wrap-target list in
    # ddtrace/appsec/_ai_guard/_listener.py::_install_anthropic_wrappers to
    # install its outermost streaming buffer. If you add/rename a target or
    # change the >= (0, 37) beta gate below, update that list too or the new
    # surface goes unbuffered for stream-response evaluation.
    wrap("anthropic", "resources.messages.Messages.create", traced_chat_model_generate)
    wrap("anthropic", "resources.messages.Messages.stream", traced_chat_model_generate)
    wrap("anthropic", "resources.messages.AsyncMessages.create", traced_async_chat_model_generate)
    # AsyncMessages.stream is a sync function
    wrap("anthropic", "resources.messages.AsyncMessages.stream", traced_chat_model_generate)

    if ANTHROPIC_VERSION >= (0, 37):
        wrap("anthropic", "resources.beta.messages.messages.Messages.create", traced_chat_model_generate)
        wrap("anthropic", "resources.beta.messages.messages.Messages.stream", traced_chat_model_generate)
        wrap(
            "anthropic",
            "resources.beta.messages.messages.AsyncMessages.create",
            traced_async_chat_model_generate,
        )
        wrap("anthropic", "resources.beta.messages.messages.AsyncMessages.stream", traced_chat_model_generate)

    # Notify AI Guard (and any other plugin) that wrapping is complete so they
    # can install their own outermost wrappers on the same targets.
    core.dispatch("anthropic.patch", tuple())
    integration_hooks.on_patch("anthropic")


def unpatch() -> None:
    if not getattr(anthropic, "_datadog_patch", False):
        return

    anthropic._datadog_patch = False
    # Notify AI Guard first so it can peel its outermost wrappers before the
    # contrib's own unwrap calls restore the layer below.
    core.dispatch("anthropic.unpatch", tuple())
    integration_hooks.on_unpatch("anthropic")

    unwrap(anthropic._streaming.Stream, "__stream__")
    unwrap(anthropic._streaming.AsyncStream, "__stream__")
    unwrap(anthropic.resources.messages.Messages, "create")
    unwrap(anthropic.resources.messages.Messages, "stream")
    unwrap(anthropic.resources.messages.AsyncMessages, "create")
    unwrap(anthropic.resources.messages.AsyncMessages, "stream")

    if ANTHROPIC_VERSION >= (0, 37):
        unwrap(anthropic.resources.beta.messages.messages.Messages, "create")
        unwrap(anthropic.resources.beta.messages.messages.Messages, "stream")
        unwrap(anthropic.resources.beta.messages.messages.AsyncMessages, "create")
        unwrap(anthropic.resources.beta.messages.messages.AsyncMessages, "stream")
