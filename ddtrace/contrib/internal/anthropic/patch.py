import inspect
import sys
from typing import Any
from typing import Callable

import anthropic

from ddtrace import config
from ddtrace.contrib._events.llm import LlmRequestEvent
from ddtrace.contrib._events.llm import LlmRequestSendEvent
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
from ddtrace.internal.span_bus import span_from_context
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


def _send(span: Any, func: Callable[..., Any], args: Any, kwargs: dict[str, Any]) -> Any:
    """Issue one attempt of the provider call, recording the model it actually sends.

    The request event recorded the model before any product changed the request, and LLMObs reads
    model_name from that tag.
    """
    if kwargs.get("model") is not None:
        span._set_attribute(TAG_MODEL, str(kwargs["model"]))
    return func(*args, **kwargs)


def _send_request(
    ctx: core.ExecutionContext[Any], func: Callable[..., Any], instance: Any, args: Any, kwargs: Any, is_async: bool
) -> Any:
    """Send the request, letting a product that takes part in sending (model A/B) wrap the attempt.

    Only create() takes part: it raises HTTP errors before returning, even when streaming. stream() returns a
    manager that sends on enter, after this wrapper has returned, so it is sent as is.
    """
    operation_id = getattr(func, "__name__", None)
    if operation_id != "create" or not core.has_listeners(LlmRequestSendEvent.event_name):
        return func(*args, **kwargs)
    span = span_from_context(ctx)
    send = lambda: _send(span, func, args, kwargs)  # noqa: E731
    event = LlmRequestSendEvent(
        component=COMPONENT,
        request_kwargs=kwargs,
        span=span,
        instance=instance,
        operation_id=operation_id,
        is_async=is_async,
    )
    core.dispatch_event(event)
    return event.invoke(send) if event.invoke is not None else send()


def traced_chat_model_generate(func: Callable[..., Any], instance: Any, args: Any, kwargs: Any) -> Any:
    event = _request_event(func, instance, kwargs)

    # For streaming, dispatch_end_event=False defers the ended event
    # until the stream handler calls ctx.dispatch_ended_event() in finalize_stream().
    # For errors, we must manually dispatch so the span finishes with error info.
    with core.context_with_event(event, dispatch_end_event=False) as ctx:
        try:
            core.dispatch("anthropic.messages.create.before", (kwargs,), allow_raise=True)
            resp = _send_request(ctx, func, instance, args, kwargs, is_async=False)
        except (DDBlockException, Exception):
            ctx.dispatch_ended_event(*sys.exc_info())
            raise
        if is_streaming_operation(resp):
            return handle_streamed_response(resp, args, kwargs, ctx)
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
            resp = await _send_request(ctx, func, instance, args, kwargs, is_async=True)
        except (DDBlockException, Exception):
            ctx.dispatch_ended_event(*sys.exc_info())
            raise
        if is_streaming_operation(resp):
            return handle_streamed_response(resp, args, kwargs, ctx)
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
