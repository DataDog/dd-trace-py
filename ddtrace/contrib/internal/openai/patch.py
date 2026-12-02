import asyncio
import importlib
import sys

import openai
from openai import version

from ddtrace import config
from ddtrace.contrib._events.llm import LlmRequestSendEvent
from ddtrace.contrib.internal._sdk_streams import OPENAI_STREAM_CREATED
from ddtrace.contrib.internal._sdk_streams import traced_stream_events
from ddtrace.contrib.internal.openai import _endpoint_hooks
from ddtrace.contrib.internal.openai import _realtime
from ddtrace.contrib.internal.openai._constants import COMPONENT
from ddtrace.contrib.internal.openai.utils import set_default_client
from ddtrace.contrib.internal.openai.utils import start_request
from ddtrace.contrib.trace_utils import unwrap
from ddtrace.contrib.trace_utils import wrap
from ddtrace.internal import core
from ddtrace.internal import integration_hooks
from ddtrace.internal.logger import get_logger
from ddtrace.internal.span_bus import span_from_context
from ddtrace.internal.utils.formats import deep_getattr
from ddtrace.internal.utils.version import parse_version
from ddtrace.trace import tracer


log = get_logger(__name__)


config._add("openai", {})


def get_version() -> str:
    return version.VERSION


def _supported_versions() -> dict[str, str]:
    return {"openai": ">=1.0"}


OPENAI_VERSION = parse_version(get_version())


_RESOURCES = {
    "models.Models": {
        "list": _endpoint_hooks._ModelListHook,
        "retrieve": _endpoint_hooks._ModelRetrieveHook,
        "delete": _endpoint_hooks._ModelDeleteHook,
    },
    "completions.Completions": {
        "create": _endpoint_hooks._CompletionHook,
    },
    "chat.Completions": {
        "create": _endpoint_hooks._ChatCompletionHook,
        "parse": _endpoint_hooks._ChatCompletionParseHook,
    },
    "images.Images": {
        "generate": _endpoint_hooks._ImageCreateHook,
        "edit": _endpoint_hooks._ImageEditHook,
        "create_variation": _endpoint_hooks._ImageVariationHook,
    },
    "audio.Transcriptions": {
        "create": _endpoint_hooks._AudioTranscriptionHook,
    },
    "audio.Translations": {
        "create": _endpoint_hooks._AudioTranslationHook,
    },
    "embeddings.Embeddings": {
        "create": _endpoint_hooks._EmbeddingHook,
    },
    "moderations.Moderations": {
        "create": _endpoint_hooks._ModerationHook,
    },
    "files.Files": {
        "create": _endpoint_hooks._FileCreateHook,
        "retrieve": _endpoint_hooks._FileRetrieveHook,
        "list": _endpoint_hooks._FileListHook,
        "delete": _endpoint_hooks._FileDeleteHook,
        "retrieve_content": _endpoint_hooks._FileDownloadHook,
    },
    "responses.Responses": {
        "create": _endpoint_hooks._ResponseHook,
        "parse": _endpoint_hooks._ResponseParseHook,
    },
    "decisions.Decisions": {
        "create": _endpoint_hooks._DecisionHook,
    },
}

OPENAI_WITH_RAW_RESPONSE_ARG = "_dd.with_raw_response"

_CHAT_COMPLETION_HOOKS = (
    _endpoint_hooks._ChatCompletionHook,
    _endpoint_hooks._ChatCompletionParseHook,
)

_RESPONSE_HOOKS = (
    _endpoint_hooks._ResponseHook,
    _endpoint_hooks._ResponseParseHook,
)

_COMPLETION_HOOKS = (_endpoint_hooks._CompletionHook,)


def patch():
    if getattr(openai, "__datadog_patch", False):
        return

    if OPENAI_VERSION < (1, 0, 0):
        log.warning("openai version %s is not supported, please upgrade to openai version 1.0 or later", OPENAI_VERSION)
        return

    if OPENAI_VERSION >= (1, 8, 0):
        wrap(openai, "_base_client.SyncAPIClient._process_response", traced_convert)
        wrap(openai, "_base_client.AsyncAPIClient._process_response", traced_convert)
    else:
        wrap(openai, "_base_client.BaseClient._process_response", traced_convert)
    # Every streamed response is a Stream or AsyncStream: openai.stream.created lets products
    # see its events before any SDK consumer does.
    wrap(openai, "_streaming.Stream.__stream__", traced_stream_events(OPENAI_STREAM_CREATED, is_async=False))
    wrap(openai, "_streaming.AsyncStream.__stream__", traced_stream_events(OPENAI_STREAM_CREATED, is_async=True))
    wrap(openai, "OpenAI.__init__", traced_client_init)
    wrap(openai, "AsyncOpenAI.__init__", traced_client_init)
    wrap(openai, "AzureOpenAI.__init__", traced_client_init)
    wrap(openai, "AsyncAzureOpenAI.__init__", traced_client_init)
    wrap(openai, "resources.chat.CompletionsWithRawResponse.__init__", traced_completions_with_raw_response_init)
    wrap(openai, "resources.CompletionsWithRawResponse.__init__", traced_completions_with_raw_response_init)
    wrap(
        openai,
        "resources.chat.AsyncCompletionsWithRawResponse.__init__",
        traced_completions_with_raw_response_init,
    )
    wrap(openai, "resources.AsyncCompletionsWithRawResponse.__init__", traced_completions_with_raw_response_init)

    # HACK: openai.resources.responses is not imported by default in openai 1.78.0 and later, so we need to import it
    #       to detect and patch it below.
    try:
        importlib.import_module("openai.resources.responses")
    except ImportError:
        pass

    for resource, method_hook_dict in _RESOURCES.items():
        if deep_getattr(openai.resources, resource) is None:
            log.debug("WARNING: resource %s is not found", resource)
            continue
        for method_name, endpoint_hook in method_hook_dict.items():
            sync_method = f"resources.{resource}.{method_name}"
            async_method = "resources.{}.{}".format(".Async".join(resource.split(".")), method_name)
            if deep_getattr(openai, sync_method) is not None:
                wrap(openai, sync_method, _patched_endpoint(endpoint_hook))
            if deep_getattr(openai, async_method) is not None:
                wrap(openai, async_method, _patched_endpoint_async(endpoint_hook))

    _realtime.patch_realtime()

    openai.__datadog_patch = True

    # Let products (LLMObs) attach their own LlmEvents subscribers without this
    # module importing them.
    integration_hooks.on_patch(COMPONENT)

    # Notify AI Guard (and any other plugin) that wrapping is complete so they
    # can install their own outermost wrappers on the same targets.
    core.dispatch("openai.patch", tuple())


def unpatch():
    if not getattr(openai, "__datadog_patch", False):
        return

    if OPENAI_VERSION < (1, 0, 0):
        log.warning("openai version %s is not supported, please upgrade to openai version 1.0 or later", OPENAI_VERSION)
        return

    openai.__datadog_patch = False

    # Notify AI Guard first so it can peel its outermost wrappers before the
    # contrib's own unwrap calls restore the layer below.
    core.dispatch("openai.unpatch", tuple())
    integration_hooks.on_unpatch(COMPONENT)

    if OPENAI_VERSION >= (1, 8, 0):
        unwrap(openai._base_client.SyncAPIClient, "_process_response")
        unwrap(openai._base_client.AsyncAPIClient, "_process_response")
    else:
        unwrap(openai._base_client.BaseClient, "_process_response")
    unwrap(openai._streaming.Stream, "__stream__")
    unwrap(openai._streaming.AsyncStream, "__stream__")
    unwrap(openai.OpenAI, "__init__")
    unwrap(openai.AsyncOpenAI, "__init__")
    unwrap(openai.AzureOpenAI, "__init__")
    unwrap(openai.AsyncAzureOpenAI, "__init__")
    unwrap(openai.resources.chat.CompletionsWithRawResponse, "__init__")
    unwrap(openai.resources.CompletionsWithRawResponse, "__init__")
    unwrap(openai.resources.chat.AsyncCompletionsWithRawResponse, "__init__")
    unwrap(openai.resources.AsyncCompletionsWithRawResponse, "__init__")

    for resource, method_hook_dict in _RESOURCES.items():
        if deep_getattr(openai.resources, resource) is None:
            continue
        for method_name, _ in method_hook_dict.items():
            sync_resource = deep_getattr(openai.resources, resource)
            async_resource = deep_getattr(openai.resources, ".Async".join(resource.split(".")))
            if sync_resource is not None and hasattr(sync_resource, method_name):
                unwrap(sync_resource, method_name)
            if async_resource is not None and hasattr(async_resource, method_name):
                unwrap(async_resource, method_name)

    _realtime.unpatch_realtime()


def traced_client_init(func, instance, args, kwargs):
    """
    Patch for `openai.OpenAI/AsyncOpenAI` client init methods to record the most recent client, whose base URL
    identifies the provider of requests that do not carry their own.
    """
    func(*args, **kwargs)
    set_default_client(instance)
    return


def traced_completions_with_raw_response_init(func, instance, args, kwargs):
    """
    Patch create method of CompletionsWithRawResponse classes to catch requests that use with_raw_response wrapper
    since the response for these streamed requests cannot be traced and we therefore need to avoid creating
    spans for these cases.
    """
    func(*args, **kwargs)
    if hasattr(instance, "create"):
        if isinstance(instance, openai.resources.completions.CompletionsWithRawResponse):
            wrap(instance, "create", _patched_endpoint(_endpoint_hooks._CompletionWithRawResponseHook))
        elif isinstance(instance, openai.resources.chat.CompletionsWithRawResponse):
            wrap(instance, "create", _patched_endpoint(_endpoint_hooks._ChatCompletionWithRawResponseHook))
        elif isinstance(instance, openai.resources.completions.AsyncCompletionsWithRawResponse):
            wrap(instance, "create", _patched_endpoint_async(_endpoint_hooks._CompletionWithRawResponseHook))
        elif isinstance(instance, openai.resources.chat.AsyncCompletionsWithRawResponse):
            wrap(instance, "create", _patched_endpoint_async(_endpoint_hooks._ChatCompletionWithRawResponseHook))
        return


def _traced_endpoint(endpoint_hook, instance, args, kwargs):
    ctx = start_request(endpoint_hook.OPERATION_ID, instance, kwargs, operation=endpoint_hook.OPERATION)
    span = span_from_context(ctx)
    resp, err = None, None
    try:
        # Start the hook
        hook = endpoint_hook().handle_request(ctx, instance, span, args, kwargs)
        hook.send(None)

        # Hand the span to the caller, which sends the request inside it.
        resp, err = yield span

        # Record any error information
        if err is not None:
            span.set_exc_info(*sys.exc_info())

        # Pass the response and the error to the hook
        try:
            hook.send((resp, err))
        except StopIteration as e:
            if err is None:
                return e.value
    finally:
        # Streamed responses will be finished when the generator exits, so finish non-streamed spans here.
        # Streamed responses with error will need to be finished manually as well.
        if not kwargs.get("stream") or err is not None or resp is None:
            ctx.dispatch_ended_event()


def _send(span, func, args, kwargs):
    """Issue one attempt of the provider call, recording the model it actually sends.

    The hook recorded openai.request.model before any product changed the request, and LLMObs falls
    back to that tag for model_name when a response carries none (e.g. on an error).
    """
    if kwargs.get("model") is not None:
        span._set_attribute("openai.request.model", str(kwargs["model"]))
    return func(*args, **kwargs)


def _send_request(span, instance, patch_hook, func, args, kwargs, is_async):
    """Send the request, letting a product that takes part in sending (model A/B) wrap the attempt."""
    send = lambda: _send(span, func, args, kwargs)  # noqa: E731
    if not core.has_listeners(LlmRequestSendEvent.event_name):
        return send()
    event = LlmRequestSendEvent(
        component=COMPONENT,
        request_kwargs=kwargs,
        span=span,
        instance=instance,
        operation_id=patch_hook.OPERATION_ID,
        is_async=is_async,
    )
    core.dispatch_event(event)
    return event.invoke(send) if event.invoke is not None else send()


def _notify_untraced_request(patch_hook, instance, kwargs):
    # Raw-response streams are sent without a span; a product may still need to know they happened.
    if core.has_listeners(LlmRequestSendEvent.event_name):
        core.dispatch_event(
            LlmRequestSendEvent(
                component=COMPONENT, request_kwargs=kwargs, instance=instance, operation_id=patch_hook.OPERATION_ID
            )
        )


def _patched_endpoint(patch_hook):
    def patched_endpoint(func, instance, args, kwargs):
        if (
            patch_hook is _endpoint_hooks._ChatCompletionWithRawResponseHook
            or patch_hook is _endpoint_hooks._CompletionWithRawResponseHook
        ):
            kwargs[OPENAI_WITH_RAW_RESPONSE_ARG] = True
            return func(*args, **kwargs)
        is_chat = patch_hook in _CHAT_COMPLETION_HOOKS
        is_response = patch_hook in _RESPONSE_HOOKS
        is_completion = patch_hook in _COMPLETION_HOOKS
        if kwargs.pop(OPENAI_WITH_RAW_RESPONSE_ARG, False) and kwargs.get("stream", False):
            # Raw-response streaming: dispatch .before for AppSec listeners but
            # do NOT create an LLMObs span — existing tests assert 0 spans for
            # this path, and there is no response to trace anyway.
            # If dispatch raises (e.g. a future block), open+close a span so the
            # error is recorded before re-raising.
            event = ""
            if is_chat:
                event = "openai.chat.completions.create"
            elif is_response:
                event = "openai.responses.create"
            elif is_completion:
                event = "openai.completions.create"
            if event:
                try:
                    core.dispatch(f"{event}.before", (kwargs,), allow_raise=True)
                except BaseException as dispatch_err:
                    g = _traced_endpoint(patch_hook, instance, args, kwargs)
                    g.send(None)
                    try:
                        g.send((None, dispatch_err))
                    except StopIteration:
                        pass
                    raise
                _notify_untraced_request(patch_hook, instance, kwargs)
            return func(*args, **kwargs)

        g = _traced_endpoint(patch_hook, instance, args, kwargs)
        span = g.send(None)
        resp, err = None, None
        override_return = None
        event = ""
        if is_chat:
            event = "openai.chat.completions.create"
        elif is_response:
            event = "openai.responses.create"
        elif is_completion:
            event = "openai.completions.create"
        try:
            if event:
                core.dispatch(f"{event}.before", (kwargs,), allow_raise=True)
                resp = _send_request(span, instance, patch_hook, func, args, kwargs, False)
            else:
                resp = func(*args, **kwargs)
            if event and not kwargs.get("stream") and resp is not None:
                core.dispatch(f"{event}.after", (kwargs, resp), allow_raise=True)
        except BaseException as e:
            err = e
            raise
        finally:
            try:
                g.send((resp, err))
            except StopIteration as e:
                if err is None:
                    # This return takes priority over the implicit None return
                    override_return = e.value

        if override_return is not None:
            return override_return

    return patched_endpoint


def _inject_into_parse_cache(api_response, traced_value):
    """Replace the cached parse result on an AsyncAPIResponse so callers
    who call ``await api_response.parse()`` receive the traced stream wrapper
    instead of the original unwrapped stream.

    This accesses private SDK internals that may change across versions:
      - OpenAI SDK >=2.0 (``openai>=2.0.0``): ``_parsed_by_type`` dict keyed by ``_cast_to``
      - OpenAI SDK 1.x (``openai>=1.0,<2``): single ``_parsed`` attribute
    """
    try:
        if hasattr(api_response, "_parsed_by_type"):
            api_response._parsed_by_type[api_response._cast_to] = traced_value
        elif hasattr(api_response, "_parsed"):
            api_response._parsed = traced_value
    except Exception:  # nosec B110
        pass


async def _maybe_preparse_async_response(resp, err):
    """If *resp* is an async API response (has an async ``parse()``), eagerly
    await it so the sync ``_traced_endpoint`` generator receives the real
    stream object instead of an unawaited coroutine.

    Returns the parsed object on success, or the original *resp* on any
    failure (so tracing never changes application-visible behaviour).
    """
    if resp is not None and err is None and hasattr(resp, "parse"):
        try:
            parsed = resp.parse()
            if asyncio.iscoroutine(parsed):
                return await parsed
            # Sync parse() — return the parsed value directly.
            return parsed
        # CancelledError is a BaseException in Python 3.9+
        except (Exception, asyncio.CancelledError):  # nosec B110
            pass
    return resp


class _TracedAsyncPaginator:
    """Wrapper for AsyncPaginator objects to enable tracing for both await and async for usage."""

    def __init__(self, paginator, patch_hook, instance, args, kwargs):
        self._paginator = paginator
        self._patch_hook = patch_hook
        self._instance = instance
        self._args = args
        self._kwargs = kwargs

    def __aiter__(self):
        async def _traced_aiter():
            g = _traced_endpoint(self._patch_hook, self._instance, self._args, self._kwargs)
            g.send(None)
            err = None
            completed = False
            try:
                iterator = self._paginator.__aiter__()
                # Fetch first item to trigger trace completion before iteration starts.
                # This ensures the span is recorded even if iteration stops early.
                first_item = await iterator.__anext__()
                try:
                    g.send((None, None))
                    completed = True
                except StopIteration:
                    completed = True
                yield first_item
                async for item in iterator:
                    yield item
            except StopAsyncIteration:
                pass
            except BaseException as e:
                err = e
                raise
            finally:
                if not completed:
                    try:
                        g.send((None, err))
                    except StopIteration:
                        pass

        return _traced_aiter()

    def __await__(self):
        async def _trace_and_await():
            g = _traced_endpoint(self._patch_hook, self._instance, self._args, self._kwargs)
            g.send(None)
            resp, err = None, None
            try:
                resp = await self._paginator
            except BaseException as e:
                err = e
                raise
            finally:
                send_resp = await _maybe_preparse_async_response(resp, err)
                try:
                    g.send((send_resp, err))
                except StopIteration as e:
                    if err is None:
                        hook_val = e.value
                        if resp is not send_resp and hook_val is not None:
                            _inject_into_parse_cache(resp, hook_val)
                            # resp stays as the original API response; the
                            # traced stream is now in its parse cache.
                        else:
                            resp = hook_val
            return resp

        return _trace_and_await().__await__()


def _patched_endpoint_async(patch_hook):
    def patched_endpoint(func, instance, args, kwargs):
        if (
            patch_hook is _endpoint_hooks._ChatCompletionWithRawResponseHook
            or patch_hook is _endpoint_hooks._CompletionWithRawResponseHook
        ):
            kwargs[OPENAI_WITH_RAW_RESPONSE_ARG] = True
            return func(*args, **kwargs)
        is_chat = patch_hook in _CHAT_COMPLETION_HOOKS
        is_response = patch_hook in _RESPONSE_HOOKS
        is_completion = patch_hook in _COMPLETION_HOOKS
        if kwargs.pop(OPENAI_WITH_RAW_RESPONSE_ARG, False) and kwargs.get("stream", False):
            # Raw-response streaming: dispatch .before for AppSec but no LLMObs span
            # on the success path (same rationale as sync path above).
            # Dispatch is synchronous; span is created only if it raises.
            event = ""
            if is_chat:
                event = "openai.chat.completions.create"
            elif is_response:
                event = "openai.responses.create"
            elif is_completion:
                event = "openai.completions.create"
            if event:
                try:
                    core.dispatch(f"{event}.before", (kwargs,), allow_raise=True)
                except BaseException as dispatch_err:
                    g = _traced_endpoint(patch_hook, instance, args, kwargs)
                    g.send(None)
                    try:
                        g.send((None, dispatch_err))
                    except StopIteration:
                        pass
                    raise
                _notify_untraced_request(patch_hook, instance, kwargs)
            # Return immediately like the sync path: no span and no second
            # .before dispatch for raw-response streaming on the success path.
            return func(*args, **kwargs)
        event = ""
        if is_chat:
            event = "openai.chat.completions.create"
        elif is_response:
            event = "openai.responses.create"
        elif is_completion:
            event = "openai.completions.create"
        # The SDK coroutine captures kwargs when it is built, so for these endpoints it is built only when
        # the request is sent, after any product has changed it; none of them return an AsyncPaginator.
        result = None if event else func(*args, **kwargs)
        # Detect AsyncPaginator objects (have both __aiter__ and __await__).
        # These must be returned directly (not awaited) to preserve iteration behavior.
        if hasattr(result, "__aiter__") and hasattr(result, "__await__"):
            return _TracedAsyncPaginator(result, patch_hook, instance, args, kwargs)

        async def async_wrapper():
            g = _traced_endpoint(patch_hook, instance, args, kwargs)
            span = g.send(None)
            resp, err = None, None
            override_return = None
            try:
                if event:
                    # No SDK coroutine exists yet, so an AI Guard block here leaves none unawaited.
                    core.dispatch(f"{event}.before", (kwargs,), allow_raise=True)
                    resp = await _send_request(span, instance, patch_hook, func, args, kwargs, True)
                else:
                    resp = await result
                if event and not kwargs.get("stream") and resp is not None:
                    core.dispatch(f"{event}.after", (kwargs, resp), allow_raise=True)
            except BaseException as e:
                err = e
                raise
            finally:
                send_resp = await _maybe_preparse_async_response(resp, err)
                try:
                    g.send((send_resp, err))
                except StopIteration as e:
                    if err is None:
                        override_return = e.value

            if override_return is not None:
                if resp is not send_resp and override_return is not None:
                    _inject_into_parse_cache(resp, override_return)
                    return resp
                return override_return
            return resp

        return async_wrapper()

    return patched_endpoint


def traced_convert(func, instance, args, kwargs):
    """Patch convert captures header information in the openai response"""
    span = tracer.current_span()
    if not span:
        return func(*args, **kwargs)

    if OPENAI_VERSION < (1, 0, 0):
        resp = args[0]
        if not isinstance(resp, openai.openai_response.OpenAIResponse):
            return func(*args, **kwargs)
        headers = resp._headers
    else:
        resp = kwargs.get("response", {})
        headers = resp.headers
    # This function is called for each chunk in the stream.
    # To prevent needlessly setting the same tags for each chunk, short-circuit here.
    if span.get_tag("openai.organization.name") is not None:
        return func(*args, **kwargs)
    if headers.get("openai-organization"):
        org_name = headers.get("openai-organization")
        span._set_attribute("openai.organization.name", org_name)

    # Gauge total rate limit
    if headers.get("x-ratelimit-limit-requests"):
        v = headers.get("x-ratelimit-limit-requests")
        if v is not None:
            span._set_attribute("openai.organization.ratelimit.requests.limit", int(v))
    if headers.get("x-ratelimit-limit-tokens"):
        v = headers.get("x-ratelimit-limit-tokens")
        if v is not None:
            span._set_attribute("openai.organization.ratelimit.tokens.limit", int(v))
    # Gauge and set span info for remaining requests and tokens
    if headers.get("x-ratelimit-remaining-requests"):
        v = headers.get("x-ratelimit-remaining-requests")
        if v is not None:
            span._set_attribute("openai.organization.ratelimit.requests.remaining", int(v))
    if headers.get("x-ratelimit-remaining-tokens"):
        v = headers.get("x-ratelimit-remaining-tokens")
        if v is not None:
            span._set_attribute("openai.organization.ratelimit.tokens.remaining", int(v))

    return func(*args, **kwargs)
