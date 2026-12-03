from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from functools import partial
from typing import Any
from typing import Callable
from typing import Optional
from typing import Protocol
from typing import Union

from ddtrace.aiguard import AIGuardClient
from ddtrace.aiguard import new_ai_guard_client
from ddtrace.aiguard._constants import AI_GUARD
from ddtrace.aiguard._streaming import BufferedAIGuardAsyncStream
from ddtrace.aiguard._streaming import BufferedAIGuardStream
from ddtrace.aiguard._streaming import EnabledFn
from ddtrace.aiguard._streaming import ReconstructFn
from ddtrace.aiguard._streaming import _is_async_plain_stream
from ddtrace.aiguard._streaming import _is_async_traced_stream
from ddtrace.aiguard._streaming import _is_plain_stream
from ddtrace.aiguard._streaming import _is_traced_stream
from ddtrace.aiguard._streaming import _stream_analysis_enabled
from ddtrace.aiguard._streaming import _traced_stream_request_kwargs
from ddtrace.aiguard.integrations._anthropic import _anthropic_messages_create_after
from ddtrace.aiguard.integrations._anthropic import _anthropic_messages_create_before
from ddtrace.aiguard.integrations._anthropic_mcp import install_anthropic_mcp
from ddtrace.aiguard.integrations._anthropic_mcp import uninstall_anthropic_mcp
from ddtrace.aiguard.integrations._langchain import _langchain_chatmodel_generate_after
from ddtrace.aiguard.integrations._langchain import _langchain_chatmodel_generate_before
from ddtrace.aiguard.integrations._langchain import _langchain_chatmodel_stream_before
from ddtrace.aiguard.integrations._langchain import _langchain_generate_finally
from ddtrace.aiguard.integrations._langchain import _langchain_llm_generate_after
from ddtrace.aiguard.integrations._langchain import _langchain_llm_generate_before
from ddtrace.aiguard.integrations._langchain import _langchain_llm_stream_before
from ddtrace.aiguard.integrations._langchain import _langchain_patch
from ddtrace.aiguard.integrations._langchain import _langchain_stream_finally
from ddtrace.aiguard.integrations._langchain import _langchain_stream_started
from ddtrace.aiguard.integrations._langchain import _langchain_unpatch
from ddtrace.aiguard.integrations._litellm import LiteLLMCallSubscriber
from ddtrace.aiguard.integrations._openai_agents import _openai_agents_mcp_call_tool_before
from ddtrace.aiguard.integrations._openai_agents import _openai_agents_mcp_invoke_tool_before
from ddtrace.aiguard.integrations._openai_agents import _openai_agents_mcp_to_function_tool_after
from ddtrace.aiguard.integrations._openai_agents import _openai_agents_run_before
from ddtrace.aiguard.integrations._openai_agents import _openai_agents_run_finally
from ddtrace.aiguard.integrations._openai_chat import _openai_chat_completion_after
from ddtrace.aiguard.integrations._openai_chat import _openai_chat_completion_before
from ddtrace.aiguard.integrations._openai_responses import _openai_response_create_after
from ddtrace.aiguard.integrations._openai_responses import _openai_response_create_before
from ddtrace.aiguard.integrations._openai_responses import may_request_mcp_approval
from ddtrace.contrib.internal.trace_utils import _get_request_header_client_ip
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
import ddtrace.internal.logger as ddlogger
from ddtrace.internal.settings.aiguard import aiguard_config


logger = ddlogger.get_logger(__name__)

# Records the (owner_object, attr_name) pairs we actually wrapped, so uninstall
# only ever peels OUR layer -- mirrors ``_anthropic_wrapped_targets``.
_openai_wrapped_targets: list[tuple[Any, str]] = []

# Records the (owner_object, attr_name) pairs we actually wrapped, so uninstall
# only ever peels OUR layer -- never a contrib wrapper on a target we skipped or
# that failed mid-install.
_anthropic_wrapped_targets: list[tuple[Any, str]] = []


def ai_guard_listen() -> None:
    client = new_ai_guard_client()
    _langchain_listen(client)
    _litellm_listen(client)
    _openai_listen(client)
    _openai_agents_listen(client)
    _anthropic_listen(client)
    core.on("set_http_meta_for_asm", _on_set_http_meta_for_ai_guard)


def _langchain_listen(client: AIGuardClient) -> None:
    # Per-LLM kill switch (DD_AI_GUARD_LANGCHAIN_ENABLED, true by default). When set
    # to false, skip registering LangChain listeners so AI Guard never evaluates
    # LangChain calls, without affecting other providers or requiring a tracer rollback.
    if not aiguard_config._ai_guard_langchain_enabled:
        logger.debug("AI Guard LangChain auto-instrumentation disabled via DD_AI_GUARD_LANGCHAIN_ENABLED=false")
        return

    core.on("langchain.patch", partial(_langchain_patch, client))
    core.on("langchain.unpatch", _langchain_unpatch)

    core.on("langchain.chatmodel.generate.before", partial(_langchain_chatmodel_generate_before, client))
    core.on("langchain.chatmodel.agenerate.before", partial(_langchain_chatmodel_generate_before, client))
    core.on("langchain.chatmodel.stream.before", partial(_langchain_chatmodel_stream_before, client))

    core.on("langchain.llm.generate.before", partial(_langchain_llm_generate_before, client))
    core.on("langchain.llm.agenerate.before", partial(_langchain_llm_generate_before, client))
    core.on("langchain.llm.stream.before", partial(_langchain_llm_stream_before, client))

    # LangChain marks the AI Guard context active for the whole model call, which
    # makes the OpenAI / Anthropic listeners skip their own response evaluation.
    # These listeners are what replaces it -- without them a LangChain model
    # response reaches the caller unevaluated (APPSEC-70274). Streams have no after
    # event: AI Guard's stream wrapper evaluates them instead (_langchain_buffered_stream).
    core.on("langchain.chatmodel.generate.after", partial(_langchain_chatmodel_generate_after, client))
    core.on("langchain.chatmodel.agenerate.after", partial(_langchain_chatmodel_generate_after, client))
    core.on("langchain.llm.generate.after", partial(_langchain_llm_generate_after, client))
    core.on("langchain.llm.agenerate.after", partial(_langchain_llm_generate_after, client))

    # ``.stream.started`` is dispatched lazily from
    # ``BaseLangchainStreamHandler.start_stream`` (called by
    # ``TracedStream.__iter__`` / ``__aiter__`` on iteration entry), so a
    # stream created but never consumed cannot leak a claim into the
    # next call in the same task. The matching reset happens via
    # ``.stream.finally`` below (dispatched from ``finalize_stream``).
    core.on("langchain.chatmodel.stream.started", _langchain_stream_started)
    core.on("langchain.llm.stream.started", _langchain_stream_started)

    # The .finally listeners release the claim of the matching .before or .stream.started
    # listener; .finally rather than .after, so the release also runs when the call raises.
    core.on("langchain.chatmodel.generate.finally", _langchain_generate_finally)
    core.on("langchain.chatmodel.agenerate.finally", _langchain_generate_finally)
    core.on("langchain.llm.generate.finally", _langchain_generate_finally)
    core.on("langchain.llm.agenerate.finally", _langchain_generate_finally)
    core.on("langchain.chatmodel.stream.finally", _langchain_stream_finally)
    core.on("langchain.llm.stream.finally", _langchain_stream_finally)


def _litellm_listen(client: AIGuardClient) -> None:
    # Kill switch of the LiteLLM SDK hook (DD_AI_GUARD_LITELLM_ENABLED, true by default).
    # The guardrail of the LiteLLM proxy does not depend on these listeners.
    if not aiguard_config._ai_guard_litellm_enabled:
        logger.debug("AI Guard LiteLLM auto-instrumentation disabled via DD_AI_GUARD_LITELLM_ENABLED=false")
        return

    LiteLLMCallSubscriber.client = client
    LiteLLMCallSubscriber.register()


def _openai_listen(client: AIGuardClient) -> None:
    # Per-LLM kill switch (DD_AI_GUARD_OPENAI_ENABLED, true by default). When set
    # to false, skip registering OpenAI listeners so AI Guard never evaluates
    # OpenAI calls, without affecting other providers or requiring a tracer rollback.
    if not aiguard_config._ai_guard_openai_enabled:
        logger.debug("AI Guard OpenAI auto-instrumentation disabled via DD_AI_GUARD_OPENAI_ENABLED=false")
        return
    core.on("openai.chat.completions.create.before", partial(_openai_chat_completion_before, client))
    core.on("openai.chat.completions.create.after", partial(_openai_chat_completion_after, client))
    core.on("openai.responses.create.before", partial(_openai_response_create_before, client))
    core.on("openai.responses.create.after", partial(_openai_response_create_after, client))
    core.on("openai.patch", partial(_install_openai_wrappers, client))
    core.on("openai.unpatch", _uninstall_openai_wrappers)


def _openai_agents_listen(client: AIGuardClient) -> None:
    # openai-agents MCP server tools run whatever the model provider, so only DD_AI_GUARD_MCP_ENABLED
    # gates them. Without listeners the contrib dispatches nothing, so disabled MCP costs no thread hop.
    if not aiguard_config._ai_guard_mcp_enabled:
        return
    core.on("openai_agents.mcp.invoke_tool.before", partial(_openai_agents_mcp_invoke_tool_before, client))
    core.on("openai_agents.mcp.call_tool.before", partial(_openai_agents_mcp_call_tool_before, client))
    # The MCP tools of each run, so the OpenAI listeners check their calls with the model response.
    core.on("openai_agents.run.before", _openai_agents_run_before)
    core.on("openai_agents.run.finally", _openai_agents_run_finally)
    core.on("openai_agents.mcp.to_function_tool.after", _openai_agents_mcp_to_function_tool_after)


def _with_listed_tools(kwargs: dict[str, Any]) -> dict[str, Any]:
    """kwargs with an iterable tools argument turned into a list, so the SDK and every AI Guard hook
    see the same tools instead of an iterator the SDK consumes first.
    """
    tools = kwargs.get("tools")
    if tools is None or isinstance(tools, (list, tuple, str, bytes, Mapping)) or not isinstance(tools, Iterable):
        return kwargs
    return {**kwargs, "tools": list(tools)}


# An after-listener: (client, request kwargs, response), as registered on the contrib's .after event.
AfterListenerFn = Callable[[AIGuardClient, dict[str, Any], Any], None]


def _listed_tools_wrapper(func: Callable[..., Any], instance: Any, args: Any, kwargs: Any) -> Any:
    return func(*args, **_with_listed_tools(kwargs))


async def _async_listed_tools_wrapper(func: Callable[..., Any], instance: Any, args: Any, kwargs: Any) -> Any:
    return await func(*args, **_with_listed_tools(kwargs))


def _make_openai_stream_wrappers(
    client: AIGuardClient,
    reconstruct: ReconstructFn,
    evaluate_after: AfterListenerFn,
    should_buffer: Optional[Callable[[dict[str, Any]], bool]] = None,
    enabled: EnabledFn = _stream_analysis_enabled,
) -> tuple[Callable[..., Any], Callable[..., Any]]:
    """Build the (sync, async) buffer wrappers for one OpenAI surface; ``evaluate_after`` is the
    reused after-listener. Split needed: async ``create`` returns a coroutine a sync wrapper can't await.

    Both TracedStream results (OpenAI SDK >=1.6) and raw (async) generators (SDK <1.6, which never
    produce a TracedStream) are buffered; otherwise older streams would forward chunks unevaluated.
    should_buffer, when set, restricts buffering to the requests whose kwargs it accepts.
    """

    def wrap_stream(result: Any, kwargs: dict[str, Any], is_async: bool) -> Any:
        if not (_is_traced_stream(result) or _is_plain_stream(result)):
            return result
        if should_buffer is not None:
            try:
                buffer = should_buffer(kwargs)
            except Exception:
                logger.debug("AI Guard openai: stream buffering decision failed, not buffering", exc_info=True)
                buffer = False
            if not buffer:
                return result

        def evaluate(resp: Any) -> Any:
            return evaluate_after(client, kwargs, resp)

        if is_async or _is_async_traced_stream(result) or _is_async_plain_stream(result):
            return BufferedAIGuardAsyncStream(result, reconstruct=reconstruct, evaluate=evaluate, enabled=enabled)
        return BufferedAIGuardStream(result, reconstruct=reconstruct, evaluate=evaluate, enabled=enabled)

    def sync_wrapper(func: Callable[..., Any], instance: Any, args: Any, kwargs: Any) -> Any:
        kwargs = _with_listed_tools(kwargs)
        return wrap_stream(func(*args, **kwargs), kwargs, is_async=False)

    async def async_wrapper(func: Callable[..., Any], instance: Any, args: Any, kwargs: Any) -> Any:
        kwargs = _with_listed_tools(kwargs)
        return wrap_stream(await func(*args, **kwargs), kwargs, is_async=True)

    return sync_wrapper, async_wrapper


def _mcp_enabled() -> bool:
    return bool(aiguard_config._ai_guard_mcp_enabled)


def _install_openai_wrappers(client: AIGuardClient) -> None:
    """Install outermost stream buffer wrappers on create, on openai.patch: every stream with stream
    analysis on, else only Responses streams that can carry MCP approval requests (DD_AI_GUARD_MCP_ENABLED).
    """
    analyze_streams = aiguard_config._ai_guard_analyze_stream_responses_enabled
    if not analyze_streams and not aiguard_config._ai_guard_mcp_enabled:
        return

    import openai

    from ddtrace.aiguard.integrations._openai_chat_streaming import reconstruct_openai_chat
    from ddtrace.aiguard.integrations._openai_responses_streaming import reconstruct_openai_responses
    from ddtrace.contrib.internal.trace_utils import wrap
    from ddtrace.internal.utils.formats import deep_getattr

    # this wrap-target list MUST stay in sync with the contrib's own
    # wrap() calls in ddtrace/contrib/internal/openai/patch.py::patch() (the
    # ``_RESOURCES`` loop). ``parse`` is non-streaming in the inspected SDKs, so it only gets its
    # tools listed. If the contrib adds/renames a streaming target, that surface silently goes
    # unbuffered here.
    targets = []
    if analyze_streams:
        chat_sync, chat_async = _make_openai_stream_wrappers(
            client, reconstruct_openai_chat, _openai_chat_completion_after
        )
        resp_sync, resp_async = _make_openai_stream_wrappers(
            client, reconstruct_openai_responses, _openai_response_create_after
        )
        targets += [("chat.Completions", "create", chat_sync), ("chat.AsyncCompletions", "create", chat_async)]
    else:
        resp_sync, resp_async = _make_openai_stream_wrappers(
            client,
            reconstruct_openai_responses,
            partial(_openai_response_create_after, approvals_only=True),
            # A reusable prompt can configure hosted MCP tools without a tools argument; buffering it
            # only matters when a verdict can block, so monitor mode streams it untouched.
            should_buffer=lambda kwargs: (bool(kwargs.get("prompt")) and aiguard_config._ai_guard_block)
            or may_request_mcp_approval(kwargs.get("tools")),
            enabled=_mcp_enabled,
        )
    targets += [("responses.Responses", "create", resp_sync), ("responses.AsyncResponses", "create", resp_async)]
    # parse consumes tools and posts directly, bypassing create, so it needs its tools listed too.
    targets += [
        ("responses.Responses", "parse", _listed_tools_wrapper),
        ("responses.AsyncResponses", "parse", _async_listed_tools_wrapper),
    ]

    for path, attr, wrapper in targets:
        owner = deep_getattr(openai.resources, path)
        if owner is None or not hasattr(owner, attr):
            continue
        try:
            wrap(owner, attr, wrapper)
        except Exception:
            logger.debug("AI Guard openai: failed to install streaming wrapper on %s.%s", path, attr)
            continue
        _openai_wrapped_targets.append((owner, attr))

    if analyze_streams:
        _install_openai_raw_wrappers(client)


def _inject_parse_cache(api_response: Any, value: Any) -> None:
    """Cache *value* as the parse result so repeated ``.parse()`` calls reuse the buffered stream.

    Touches private SDK internals: >=2.0 uses ``_parsed_by_type``, 1.x uses ``_parsed``.
    """
    try:
        if hasattr(api_response, "_parsed_by_type"):
            api_response._parsed_by_type[api_response._cast_to] = value
        elif hasattr(api_response, "_parsed"):
            api_response._parsed = value
    except Exception:  # nosec B110
        pass


def _install_openai_raw_wrappers(client: AIGuardClient) -> None:
    """Buffer streamed ``chat.completions.with_raw_response`` results (a contrib streaming bypass).

    Wraps ``*WithRawResponse.__init__`` then the instance ``parse``. Chat Completions only;
    ``with_streaming_response`` and Responses raw helpers are unsupported (see docs/configuration.rst).
    """
    import asyncio

    import openai

    from ddtrace.aiguard.integrations._openai_chat_streaming import reconstruct_openai_chat
    from ddtrace.contrib.internal.trace_utils import wrap
    from ddtrace.internal.utils.formats import deep_getattr

    def _wrap_raw_create(api_response: Any, kwargs: dict[str, Any], is_async: bool) -> None:
        if not kwargs.get("stream") or not hasattr(api_response, "parse"):
            return

        original_parse = api_response.parse

        def evaluate(resp: Any) -> Any:
            return _openai_chat_completion_after(client, kwargs, resp)

        buffered_parse: Callable[..., Any]
        if is_async:

            async def buffered_parse_async(*pa: Any, **pk: Any) -> Any:
                stream = original_parse(*pa, **pk)
                if asyncio.iscoroutine(stream):
                    stream = await stream
                if isinstance(stream, BufferedAIGuardAsyncStream):
                    return stream
                buffered = BufferedAIGuardAsyncStream(stream, reconstruct=reconstruct_openai_chat, evaluate=evaluate)
                _inject_parse_cache(api_response, buffered)
                return buffered

            buffered_parse = buffered_parse_async
        else:

            def buffered_parse_sync(*pa: Any, **pk: Any) -> Any:
                stream = original_parse(*pa, **pk)
                if isinstance(stream, BufferedAIGuardStream):
                    return stream
                buffered = BufferedAIGuardStream(stream, reconstruct=reconstruct_openai_chat, evaluate=evaluate)
                _inject_parse_cache(api_response, buffered)
                return buffered

            buffered_parse = buffered_parse_sync

        try:
            api_response.parse = buffered_parse
        except Exception:
            logger.debug("AI Guard openai: failed to wrap raw-response parse", exc_info=True)

    def raw_init_sync(func: Callable[..., Any], instance: Any, args: Any, kwargs: Any) -> None:
        func(*args, **kwargs)  # runs the contrib __init__ wrapper (wraps instance.create)
        if not hasattr(instance, "create"):
            return

        def raw_create(
            create_func: Callable[..., Any], create_instance: Any, create_args: Any, create_kwargs: Any
        ) -> Any:
            api_response = create_func(*create_args, **create_kwargs)
            _wrap_raw_create(api_response, create_kwargs, is_async=False)
            return api_response

        wrap(instance, "create", raw_create)

    def raw_init_async(func: Callable[..., Any], instance: Any, args: Any, kwargs: Any) -> None:
        func(*args, **kwargs)
        if not hasattr(instance, "create"):
            return

        def raw_create(
            create_func: Callable[..., Any], create_instance: Any, create_args: Any, create_kwargs: Any
        ) -> Any:
            async def _await_and_wrap() -> Any:
                api_response = await create_func(*create_args, **create_kwargs)
                _wrap_raw_create(api_response, create_kwargs, is_async=True)
                return api_response

            return _await_and_wrap()

        wrap(instance, "create", raw_create)

    raw_targets = [
        ("chat.CompletionsWithRawResponse", raw_init_sync),
        ("chat.AsyncCompletionsWithRawResponse", raw_init_async),
    ]
    for path, init_wrapper in raw_targets:
        owner = deep_getattr(openai.resources, path)
        if owner is None or not hasattr(owner, "__init__"):
            continue
        try:
            wrap(owner, "__init__", init_wrapper)
        except Exception:
            logger.debug("AI Guard openai: failed to install raw-response wrapper on %s", path)
            continue
        _openai_wrapped_targets.append((owner, "__init__"))


def _uninstall_openai_wrappers() -> None:
    """Unwrap the targets recorded in ``_openai_wrapped_targets`` (no-op if none).

    Fires on ``openai.unpatch``, before the contrib's own unwrap calls.
    """
    from ddtrace.contrib.internal.trace_utils import unwrap

    while _openai_wrapped_targets:
        owner, attr = _openai_wrapped_targets.pop()
        try:
            unwrap(owner, attr)
        except Exception:
            logger.debug("AI Guard openai: failed to uninstall streaming wrapper on %s.%s", owner, attr)


def _anthropic_listen(client: AIGuardClient) -> None:
    # Per-LLM kill switch (DD_AI_GUARD_ANTHROPIC_ENABLED, true by default). When set
    # to false, skip registering Anthropic listeners so AI Guard never evaluates
    # Anthropic calls, without affecting other providers or requiring a tracer rollback.
    if not aiguard_config._ai_guard_anthropic_enabled:
        logger.debug("AI Guard Anthropic auto-instrumentation disabled via DD_AI_GUARD_ANTHROPIC_ENABLED=false")
        return

    core.on("anthropic.messages.create.before", partial(_anthropic_messages_create_before, client))
    core.on("anthropic.messages.create.after", partial(_anthropic_messages_create_after, client))
    core.on("anthropic.patch", partial(_install_anthropic_wrappers, client))
    core.on("anthropic.unpatch", _uninstall_anthropic_wrappers)
    core.on("anthropic.patch", partial(install_anthropic_mcp, client))
    core.on("anthropic.unpatch", uninstall_anthropic_mcp)


def _install_anthropic_wrappers(client: AIGuardClient) -> None:
    """Install outermost streaming buffer wrappers on all Anthropic message methods.

    Called when the Anthropic contrib fires ``anthropic.patch`` (at the end of
    its own ``patch()``), so our wrappers sit outermost in the chain.  The sync
    and async paths are separate because ``AsyncMessages.create`` is an
    ``async def`` — a sync wrapper would capture a coroutine object and never
    await the contrib's result.

    Wrappers are only installed when
    ``DD_AI_GUARD_ANALYZE_STREAM_RESPONSES_ENABLED=true`` so there is zero
    overhead on the default (flag-off) code path.
    """
    if not aiguard_config._ai_guard_analyze_stream_responses_enabled:
        return

    import anthropic

    from ddtrace.aiguard.integrations._anthropic_streaming import reconstruct_anthropic
    from ddtrace.contrib.internal.trace_utils import wrap
    from ddtrace.internal.utils.version import parse_version

    def sync_wrapper(func: Callable[..., Any], instance: Any, args: Any, kwargs: Any) -> Any:
        result = func(*args, **kwargs)
        if not _is_traced_stream(result):
            return result
        # The contrib's kwargs, which the before-hook listed; these wrapper kwargs can hold exhausted iterators.
        request_kwargs = _traced_stream_request_kwargs(result, kwargs)

        def evaluate(resp: Any) -> Any:
            return _anthropic_messages_create_after(client, request_kwargs, resp)

        if _is_async_traced_stream(result):
            return BufferedAIGuardAsyncStream(result, reconstruct=reconstruct_anthropic, evaluate=evaluate)
        return BufferedAIGuardStream(result, reconstruct=reconstruct_anthropic, evaluate=evaluate)

    async def async_wrapper(func: Callable[..., Any], instance: Any, args: Any, kwargs: Any) -> Any:
        result = await func(*args, **kwargs)
        if not _is_traced_stream(result):
            return result
        # The contrib's kwargs, which the before-hook listed; these wrapper kwargs can hold exhausted iterators.
        request_kwargs = _traced_stream_request_kwargs(result, kwargs)

        def evaluate(resp: Any) -> Any:
            return _anthropic_messages_create_after(client, request_kwargs, resp)

        return BufferedAIGuardAsyncStream(result, reconstruct=reconstruct_anthropic, evaluate=evaluate)

    # this wrap-target list MUST stay in sync with the contrib's own
    # wrap() calls in ddtrace/contrib/internal/anthropic/patch.py::patch(). If the
    # contrib adds/renames a streaming target or changes the >= (0, 37) beta gate,
    # that surface silently goes unbuffered here -- a security gap with no failing
    # test. Keep them aligned. ``_uninstall_anthropic_wrappers`` derives its unwrap
    # list from ``_anthropic_wrapped_targets`` below, so it stays correct automatically.
    msgs = anthropic.resources.messages
    targets = [
        (msgs.Messages, "create", sync_wrapper),
        (msgs.Messages, "stream", sync_wrapper),
        # AsyncMessages.stream is a sync method (returns a manager); the TracedStream it
        # produces has an AsyncStreamHandler, so sync_wrapper dispatches to BufferedAIGuardAsyncStream.
        (msgs.AsyncMessages, "stream", sync_wrapper),
        (msgs.AsyncMessages, "create", async_wrapper),
    ]
    if parse_version(getattr(anthropic, "__version__", "0")) >= (0, 37):
        beta = anthropic.resources.beta.messages.messages
        targets += [
            (beta.Messages, "create", sync_wrapper),
            (beta.Messages, "stream", sync_wrapper),
            (beta.AsyncMessages, "stream", sync_wrapper),
            (beta.AsyncMessages, "create", async_wrapper),
        ]

    for owner, attr, wrapper in targets:
        try:
            wrap(owner, attr, wrapper)
        except Exception:
            logger.debug("AI Guard anthropic: failed to install streaming wrapper on %s.%s", owner, attr)
            continue
        _anthropic_wrapped_targets.append((owner, attr))


def _uninstall_anthropic_wrappers() -> None:
    """Remove AI Guard streaming buffer wrappers from Anthropic message methods.

    Called when the Anthropic contrib fires ``anthropic.unpatch`` (at the start
    of its own ``unpatch()``, before the contrib does its own unwrap calls).
    Peeling our outermost layer first lets the contrib's own ``unwrap`` calls
    correctly reach their inner wrappers.  Only unwraps the targets we recorded
    in ``_anthropic_wrapped_targets`` -- no-ops if none were installed (e.g. the
    flag was off at patch time, or a partial install wrapped nothing).
    """
    from ddtrace.contrib.internal.trace_utils import unwrap

    while _anthropic_wrapped_targets:
        owner, attr = _anthropic_wrapped_targets.pop()
        try:
            unwrap(owner, attr)
        except Exception:
            logger.debug("AI Guard anthropic: failed to uninstall streaming wrapper on %s.%s", owner, attr)


class _SpanTypeCarrier(Protocol):
    """Structural stand-in for ddtrace._trace.span.Span"""

    span_type: Optional[str]


def _on_set_http_meta_for_ai_guard(
    span: _SpanTypeCarrier,
    request_ip: Optional[str],
    raw_uri: Optional[str],
    route: Optional[str],
    method: Optional[str],
    request_headers: Optional[Mapping[str, str]],
    request_cookies: Optional[dict[str, str]],
    parsed_query: Optional[Mapping[str, Any]],
    request_path_params: Optional[Union[Mapping[str, Any], Sequence[Any]]],
    request_body: Any,
    status_code: Optional[Union[int, str]],
    response_headers: Optional[Mapping[str, str]],
    response_cookies: Optional[Mapping[str, str]],
    peer_ip: Optional[str] = None,
    headers_are_case_sensitive: bool = False,
) -> None:
    # Stash the client and peer IPs so they can be applied to the service-entry span
    # only if an ai_guard span is actually created during the request. Restricted to
    # inbound server (WEB/SERVERLESS) spans so outbound HTTP client spans can't overwrite
    # the key with forwarded-IP headers from downstream calls.
    # https://datadoghq.atlassian.net/wiki/spaces/AIGuard/pages/6523551943
    if not aiguard_config._ai_guard_enabled:
        return
    if span.span_type not in (SpanTypes.WEB, SpanTypes.SERVERLESS):
        return
    # Later metadata calls (e.g. mounted ASGI apps) can omit the peer captured earlier.
    if not peer_ip and core.find_item(AI_GUARD.CLIENT_IP_CORE_KEY):
        return
    candidate_ip = _get_request_header_client_ip(request_headers, peer_ip, headers_are_case_sensitive) or peer_ip
    if candidate_ip:
        core.set_item(AI_GUARD.CLIENT_IP_CORE_KEY, (candidate_ip, peer_ip))
