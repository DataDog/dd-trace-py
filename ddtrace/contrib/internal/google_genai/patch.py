import functools
import sys

from google import genai
from wrapt.importer import when_imported

from ddtrace import config
from ddtrace.contrib._events.llm import LlmRequestEvent
from ddtrace.contrib._events.llm import LlmRequestSendEvent
from ddtrace.contrib.internal.google_genai._constants import COMPONENT
from ddtrace.contrib.internal.google_genai._constants import TAG_MODEL
from ddtrace.contrib.internal.google_genai._constants import TAG_PROVIDER
from ddtrace.contrib.internal.google_genai._utils import GoogleGenAIAsyncStreamHandler
from ddtrace.contrib.internal.google_genai._utils import GoogleGenAIStreamHandler
from ddtrace.contrib.internal.google_genai._utils import extract_provider_and_model_name
from ddtrace.contrib.internal.trace_utils import int_service
from ddtrace.contrib.internal.trace_utils import unwrap
from ddtrace.contrib.internal.trace_utils import wrap
from ddtrace.internal import core
from ddtrace.internal import integration_hooks
from ddtrace.internal.span_bus import span_from_context
from ddtrace.internal.utils.streaming import make_traced_stream


config._add("google_genai", {})

# The Decisions API (google-genai>=3.2.0) lives in a module the SDK imports on first use
DECISIONS_MODULE = "google.genai._gaos.google_genai"
DECISION_MODEL_PROVIDER = "google"


def _supported_versions():
    return {"google.genai": ">=1.21.1"}


def get_version() -> str:
    return getattr(genai, "__version__", "")


def _request_event(func, instance, kwargs, operation, provider_name=None, resource=None):
    extracted_provider_name, model_name = extract_provider_and_model_name(kwargs=kwargs)
    provider_name = provider_name or extracted_provider_name
    return LlmRequestEvent(
        component=COMPONENT,
        integration_config=config.google_genai,
        service=int_service(None, config.google_genai),
        resource=resource or "%s.%s" % (instance.__class__.__name__, func.__name__),
        provider=provider_name,
        model=model_name,
        tags={TAG_PROVIDER: provider_name, TAG_MODEL: model_name},
        submit_to_llmobs=True,
        request_kwargs=kwargs,
        instance=instance,
        operation=operation,
    )


def _send(span, func, args, kwargs):
    """Issue one attempt of the provider call, recording the model it actually sends.

    The request event tagged the model before any product changed the request.
    """
    if span is not None:
        provider_name, model_name = extract_provider_and_model_name(kwargs=kwargs)
        span._set_attribute(TAG_PROVIDER, provider_name)
        span._set_attribute(TAG_MODEL, model_name)
    return func(*args, **kwargs)


class _PendingAsyncStream:
    """An async stream whose SDK coroutine is awaited once: on open(), or else on the first pull.

    The SDK's coroutine only builds the stream; the request goes out on the first pull. Iterating this lets a
    product treat it as a lazy stream, while open() keeps what the coroutine raises at the caller's await.
    """

    def __init__(self, coro):
        self._coro = coro
        self._stream = None

    async def open(self):
        if self._stream is None:
            self._stream = await self._coro
        return self._stream

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        stream = await self.open()
        try:
            async for chunk in stream:
                yield chunk
        finally:
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                await aclose()


def _request_send_invoke(span, instance, kwargs, is_async=False, stream=False):
    """The invoke of a product that takes part in sending this request (model A/B), or None."""
    if span is None or not core.has_listeners(LlmRequestSendEvent.event_name):
        return None
    event = LlmRequestSendEvent(
        component=COMPONENT,
        request_kwargs=kwargs,
        span=span,
        instance=instance,
        is_async=is_async,
        stream=stream,
    )
    core.dispatch_event(event)
    return event.invoke


def traced_generate(func, instance, args, kwargs):
    event = _request_event(func, instance, kwargs, "llm")
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        send = functools.partial(_send, span, func, args, kwargs)
        invoke = _request_send_invoke(span, instance, kwargs)
        event.response = invoke(send) if invoke is not None else send()
        return event.response


async def traced_async_generate(func, instance, args, kwargs):
    event = _request_event(func, instance, kwargs, "llm")
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        send = functools.partial(_send, span, func, args, kwargs)
        invoke = _request_send_invoke(span, instance, kwargs, is_async=True)
        event.response = await (invoke(send) if invoke is not None else send())
        return event.response


def traced_generate_stream(func, instance, args, kwargs):
    event = _request_event(func, instance, kwargs, "llm")
    # The stream handler dispatches the ended event once the stream is consumed or closed.
    with core.context_with_event(event, dispatch_end_event=False) as ctx:
        span = span_from_context(ctx)
        try:
            # The SDK's stream is a generator: nothing is sent before the first pull.
            send = functools.partial(_send, span, func, args, kwargs)
            invoke = _request_send_invoke(span, instance, kwargs, stream=True)
            resp = invoke(send) if invoke is not None else send()
        except Exception:
            ctx.dispatch_ended_event(*sys.exc_info())
            raise
        handler = GoogleGenAIStreamHandler(None, span, args, kwargs, ctx=ctx)
        return make_traced_stream(resp, handler)


async def traced_async_generate_stream(func, instance, args, kwargs):
    event = _request_event(func, instance, kwargs, "llm")
    with core.context_with_event(event, dispatch_end_event=False) as ctx:
        span = span_from_context(ctx)
        try:
            invoke = _request_send_invoke(span, instance, kwargs, is_async=True, stream=True)
            if invoke is None:
                resp = await _send(span, func, args, kwargs)
            else:
                pending = []

                def send():
                    stream = _PendingAsyncStream(_send(span, func, args, kwargs))
                    pending.append(stream)
                    return stream

                resp = invoke(send)
                if pending:
                    stream = await pending[0].open()
                    if resp is pending[0]:
                        # Left as sent: hand back the SDK's own stream, as without the product.
                        resp = stream
        except Exception:
            ctx.dispatch_ended_event(*sys.exc_info())
            raise
        handler = GoogleGenAIAsyncStreamHandler(None, span, args, kwargs, ctx=ctx)
        return make_traced_stream(resp, handler)


def traced_embed_content(func, instance, args, kwargs):
    event = _request_event(func, instance, kwargs, "embedding")
    with core.context_with_event(event):
        event.response = func(*args, **kwargs)
        return event.response


async def traced_async_embed_content(func, instance, args, kwargs):
    event = _request_event(func, instance, kwargs, "embedding")
    with core.context_with_event(event):
        event.response = await func(*args, **kwargs)
        return event.response


def traced_decision_create(func, instance, args, kwargs):
    event = _request_event(func, instance, kwargs, "decision", DECISION_MODEL_PROVIDER, "Decisions.create")
    with core.context_with_event(event):
        event.response = func(*args, **kwargs)
        return event.response


async def traced_async_decision_create(func, instance, args, kwargs):
    event = _request_event(func, instance, kwargs, "decision", DECISION_MODEL_PROVIDER, "AsyncDecisions.create")
    with core.context_with_event(event):
        event.response = await func(*args, **kwargs)
        return event.response


def _patch_decisions(module):
    if not getattr(genai, "_datadog_patch", False) or getattr(module, "_datadog_decisions_patch", False):
        return
    if not hasattr(module, "GeminiNextGenDecisions"):
        return
    module._datadog_decisions_patch = True
    wrap(module, "GeminiNextGenDecisions.create", traced_decision_create)
    wrap(module, "AsyncGeminiNextGenDecisions.create", traced_async_decision_create)


def _unpatch_decisions():
    module = sys.modules.get(DECISIONS_MODULE)
    if module is None or not getattr(module, "_datadog_decisions_patch", False):
        return
    module._datadog_decisions_patch = False
    unwrap(module.GeminiNextGenDecisions, "create")
    unwrap(module.AsyncGeminiNextGenDecisions, "create")


def patch():
    if getattr(genai, "_datadog_patch", False):
        return

    genai._datadog_patch = True

    wrap("google.genai", "models.Models.generate_content", traced_generate)
    wrap("google.genai", "models.Models.generate_content_stream", traced_generate_stream)
    wrap("google.genai", "models.AsyncModels.generate_content", traced_async_generate)
    wrap("google.genai", "models.AsyncModels.generate_content_stream", traced_async_generate_stream)
    wrap("google.genai", "models.Models.embed_content", traced_embed_content)
    wrap("google.genai", "models.AsyncModels.embed_content", traced_async_embed_content)
    when_imported(DECISIONS_MODULE)(_patch_decisions)

    # Let products (LLMObs) attach their own LlmEvents subscribers without this
    # module importing them.
    integration_hooks.on_patch("google_genai")


def unpatch():
    if not getattr(genai, "_datadog_patch", False):
        return

    genai._datadog_patch = False

    integration_hooks.on_unpatch("google_genai")

    unwrap(genai.models.Models, "generate_content")
    unwrap(genai.models.Models, "generate_content_stream")
    unwrap(genai.models.AsyncModels, "generate_content")
    unwrap(genai.models.AsyncModels, "generate_content_stream")
    unwrap(genai.models.Models, "embed_content")
    unwrap(genai.models.AsyncModels, "embed_content")
    _unpatch_decisions()
