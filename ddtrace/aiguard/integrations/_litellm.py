"""Subscriber of the LLM call event for LiteLLM, which evaluates LiteLLM SDK calls.
The guardrail of the LiteLLM proxy is in litellm.py.
"""

from collections import deque
from collections.abc import Sequence
import sys
from types import TracebackType
from typing import Any
from typing import Callable
from typing import ClassVar
from typing import Optional

from ddtrace.aiguard._api_client import AIGuardAbortError
from ddtrace.aiguard._api_client import AIGuardClient
from ddtrace.aiguard._api_client import Message
from ddtrace.aiguard._common import _get
from ddtrace.aiguard._common import evaluate_auto
from ddtrace.aiguard._constants import AI_GUARD
from ddtrace.aiguard._context import is_aiguard_context_active
from ddtrace.aiguard._context import reset_aiguard_context_active
from ddtrace.aiguard._context import set_aiguard_context_active
from ddtrace.aiguard.integrations._openai_chat import _convert_openai_messages
from ddtrace.aiguard.integrations._openai_chat import _convert_openai_response
from ddtrace.contrib._events.llm import LlmCallEvent
from ddtrace.internal.core import ExecutionContext
from ddtrace.internal.core.subscriber import ContextSubscriber
import ddtrace.internal.logger as ddlogger
from ddtrace.internal.utils import get_argument_value


logger = ddlogger.get_logger(__name__)


_CLAIM = "ai_guard_claim"
_BLOCK = "ai_guard_block"
_ANSWER_CHECKED = "ai_guard_answer_checked_by_guardrail"
_PROXY = "ai_guard_proxy_request"
# The prompt of a proxy call with fallbacks, which the guardrail checks; its fallback attempts compare with it.
_CHECKED_PROMPT = "ai_guard_checked_prompt"
_ASYNC_OPERATIONS = frozenset(("acompletion", "atext_completion"))
_CHAT_OPERATIONS = frozenset(("completion", "acompletion"))
# Iterators of the built-in containers: litellm accepts them, and reading them cannot fail.
_CONTAINER_ITERATORS: tuple[type, ...] = (
    type(iter([])),
    type(reversed([])),
    type(iter(())),
    type(iter(deque())),
    type(reversed(deque())),
)
_GUARDRAIL_MODULE = "ddtrace.aiguard.integrations.litellm"


def _requested_guardrails(operation: str, kwargs: dict[str, Any]) -> tuple[Any, Any]:
    """Return the first Datadog AI Guard guardrail that litellm runs before the call and the first it runs after it,
    for an asynchronous call with a guardrails list. Their module needs the litellm proxy extras.
    """
    module = sys.modules.get(_GUARDRAIL_MODULE)
    litellm = sys.modules.get("litellm")
    if module is None or litellm is None or operation not in _ASYNC_OPERATIONS:
        return None, None
    if not isinstance(kwargs.get("guardrails"), list):
        return None, None
    pre = post = None
    for callback in getattr(litellm, "callbacks", None) or ():
        if isinstance(callback, module.DatadogAIGuardGuardrail):
            if pre is None and _guardrail_runs(callback, kwargs, "pre_call"):
                pre = callback
            if post is None and _guardrail_runs(callback, kwargs, "post_call"):
                post = callback
    return pre, post


def _answer_reaches(guardrail: Any) -> bool:
    """litellm stops its post-call hooks at the first callback that returns a response. Every guardrail returns it,
    so the guardrail sees the answer only when no other guardrail comes before it.
    """
    custom_guardrail = getattr(sys.modules.get("litellm.integrations.custom_guardrail"), "CustomGuardrail", None)
    litellm = sys.modules.get("litellm")
    if custom_guardrail is None or litellm is None:
        return False
    for callback in getattr(litellm, "callbacks", None) or ():
        if callback is guardrail:
            return True
        if isinstance(callback, custom_guardrail):
            return False
    return False


def _proxy_guardrail_runs(kwargs: dict[str, Any], operation: str) -> bool:
    """Return True if a Datadog AI Guard guardrail checks this proxy request with any of its hooks."""
    module = sys.modules.get(_GUARDRAIL_MODULE)
    litellm = sys.modules.get("litellm")
    if module is None or litellm is None:
        return False
    hooks: tuple[str, ...] = ("pre_call", "during_call", "post_call")
    if not module._answer_is_evaluated(kwargs, module._call_type_from_route(kwargs) or operation):
        # The post-call hooks do not evaluate this answer, for example most streamed Responses and Messages answers.
        hooks = ("pre_call", "during_call")
    return any(
        isinstance(callback, module.DatadogAIGuardGuardrail)
        and any(_guardrail_runs(callback, kwargs, hook) for hook in hooks)
        for callback in getattr(litellm, "callbacks", None) or ()
    )


def _replaces_the_checked_prompt(ctx: ExecutionContext[LlmCallEvent], kwargs: dict[str, Any]) -> bool:
    """Return True for a fallback attempt of a proxy request whose dict fallback replaced the checked prompt.
    The Router marks its attempts with fallback_depth; the litellm fallback loop runs them inside the outer call.
    """
    checked = ctx.find_item(_CHECKED_PROMPT)
    if checked is None:
        if not kwargs.get("fallback_depth"):
            return False
        body = _get(kwargs.get("proxy_server_request"), "body")
        if not isinstance(body, dict):
            return True
        checked = (body.get("messages"), body.get("prompt"))
    return bool((kwargs.get("messages"), kwargs.get("prompt")) != checked)


def _guardrail_runs(guardrail: Any, kwargs: dict[str, Any], hook: str) -> bool:
    try:
        event_type = sys.modules[_GUARDRAIL_MODULE].GuardrailEventHooks[hook]
        return bool(guardrail.should_run_guardrail(data=kwargs, event_type=event_type))
    except Exception:
        logger.debug("AI Guard litellm: failed to read the hooks of the guardrail", exc_info=True)
        return False


def _is_cache_hit(response: Any) -> bool:
    hidden_params = getattr(response, "_hidden_params", None)
    return isinstance(hidden_params, dict) and bool(hidden_params.get("cache_hit"))


def _guardrail_block(guardrail: Any, kwargs: dict[str, Any]) -> Optional[bool]:
    """Block as the guardrail would: its block option, else DD_AI_GUARD_BLOCK. A per-request block can only turn
    blocking on, never off.
    """
    try:
        return bool(guardrail._resolve_block(guardrail.get_guardrail_dynamic_request_body_params(request_data=kwargs)))
    except Exception:
        logger.debug("AI Guard litellm: failed to read the block settings of the guardrail", exc_info=True)
        return None


def _can_claim(kwargs: dict[str, Any]) -> bool:
    """Calls with fallbacks (each attempt, whose request a fallback can change, is a call) and calls under an active
    claim (of an outer call or another integration) get no claim.
    """
    return not (is_aiguard_context_active() or kwargs.get("fallbacks"))


def _claim_call(ctx: ExecutionContext[LlmCallEvent]) -> None:
    """Claim the call so the provider listeners skip it. This subscriber is the only one of the call event: a later
    one that raised in on_started would skip on_ended, and the claim would stay.
    """
    ctx.set_item(_CLAIM, set_aiguard_context_active())


def _release_claim(ctx: ExecutionContext[LlmCallEvent]) -> None:
    """Release only the claim of this call, kept on its context, so a nested litellm call never
    releases the claim of the outer one.
    """
    reset_aiguard_context_active(ctx.get_item(_CLAIM))
    ctx.set_item(_CLAIM, None)


def _evaluate(client: AIGuardClient, convert: Callable[..., list[Message]], block: Optional[bool], *args: Any) -> None:
    """Evaluate the messages that convert returns. Only the bare AIGuardAbortError propagates, because
    litellm and its Router catch, wrap or retry every Exception; other errors fail open.
    """
    try:
        messages = convert(*args)
        if messages:
            evaluate_auto(client, messages, AI_GUARD.INTEGRATION_LITELLM, block=block)
    except AIGuardAbortError:
        raise
    except Exception:
        logger.debug("AI Guard litellm: failed to evaluate the call", exc_info=True)


def _chat_prompt(args: tuple[Any, ...], kwargs: dict[str, Any]) -> list[Message]:
    messages = get_argument_value(args, kwargs, 1, "messages", optional=True)
    # Read a sequence, such as a deque, in place; on_started lists a keyword iterator of a built-in container. Other
    # iterables stay unread, so that a single-use one still reaches litellm in full.
    if isinstance(messages, Sequence) and not isinstance(messages, (str, bytes, bytearray)):
        return _convert_openai_messages(messages)
    return []


def _chat_prompt_to_evaluate(args: tuple[Any, ...], kwargs: dict[str, Any]) -> list[Message]:
    # Like the OpenAI listener, evaluate a prompt that ends with a user or tool message.
    messages = _chat_prompt(args, kwargs)
    return messages if messages and messages[-1].get("role") in ("user", "tool") else []


def _chat_conversation(args: tuple[Any, ...], kwargs: dict[str, Any], resp: Any) -> list[Message]:
    answer = _convert_openai_response(resp)
    return _chat_prompt(args, kwargs) + answer if answer else []


def _text_prompt(args: tuple[Any, ...], kwargs: dict[str, Any]) -> list[Message]:
    # Like litellm, make one user message for each prompt string. Token ID prompts have no text.
    prompt = get_argument_value(args, kwargs, 0, "prompt", optional=True)
    prompts = [prompt] if isinstance(prompt, str) else prompt if isinstance(prompt, (list, tuple)) else []
    return [Message(role="user", content=p) for p in prompts if isinstance(p, str)]


def _text_conversation(args: tuple[Any, ...], kwargs: dict[str, Any], resp: Any) -> list[Message]:
    answer = [Message(role="assistant", content=_get(choice, "text") or "") for choice in _get(resp, "choices") or []]
    return _text_prompt(args, kwargs) + answer if answer else []


_PROMPTS: dict[str, Callable[..., list[Message]]] = {
    "completion": _chat_prompt_to_evaluate,
    "acompletion": _chat_prompt_to_evaluate,
    "text_completion": _text_prompt,
    "atext_completion": _text_prompt,
}
_CONVERSATIONS: dict[str, Callable[..., list[Message]]] = {
    "completion": _chat_conversation,
    "acompletion": _chat_conversation,
    "text_completion": _text_conversation,
    "atext_completion": _text_conversation,
}


class LiteLLMCallSubscriber(ContextSubscriber[LlmCallEvent]):
    """Evaluate the prompt when a LiteLLM SDK call starts, and the prompt with the answer when it ends.
    Streams end when the stream object is returned, so only their prompt is evaluated.
    """

    event_names = (LlmCallEvent.event_name,)
    client: ClassVar[Optional[AIGuardClient]] = None

    @classmethod
    def on_started(cls, ctx: ExecutionContext[LlmCallEvent]) -> None:
        event = ctx.event
        # Other integrations can emit the call event too; this subscriber reads only the LiteLLM request format.
        if event.component != AI_GUARD.INTEGRATION_LITELLM:
            return
        convert = _PROMPTS.get(event.operation)
        if cls.client is None or convert is None:
            return
        kwargs = event.request_kwargs
        if kwargs.get("proxy_server_request"):
            if kwargs.get("fallbacks"):
                # litellm runs each attempt as a call inside this one, so the attempts claim, not this call.
                ctx.set_item(_CHECKED_PROMPT, (kwargs.get("messages"), kwargs.get("prompt")))
                return
            # The guardrail pre-call hook claims only when a post-call hook releases the claim; otherwise claim the
            # model call here, when the guardrail checks the request, so that the provider listeners skip it.
            # The guardrail did not check the replacement prompt of a fallback, so the provider listeners check it.
            if (
                not is_aiguard_context_active()
                and not _replaces_the_checked_prompt(ctx, kwargs)
                and _proxy_guardrail_runs(kwargs, event.operation)
            ):
                ctx.set_item(_PROXY, True)
                _claim_call(ctx)
            return
        if event.operation in _CHAT_OPERATIONS and isinstance(kwargs.get("messages"), _CONTAINER_ITERATORS):
            # Even for unclaimed calls: the Datadog guardrail reads them too, before litellm copies them for fallbacks.
            # Reading other iterables can fail, and the dispatcher would drop an error raised in on_started.
            kwargs["messages"] = list(kwargs["messages"])
        if not _can_claim(kwargs):
            return
        pre, post = _requested_guardrails(event.operation, kwargs)
        # The guardrail pre-call hook checks only chat prompts, and it gets only the keyword arguments.
        prompt_checked = pre is not None and event.operation == "acompletion" and "messages" in kwargs
        answer_checked = post is not None and _answer_reaches(post)
        # The guardrails check with their own settings what they cover; this subscriber checks the rest with the
        # settings of the guardrail of the same direction, or else of the other one.
        answer_guardrail = post or pre
        ctx.set_item(_BLOCK, None if answer_guardrail is None else _guardrail_block(answer_guardrail, kwargs))
        ctx.set_item(_ANSWER_CHECKED, answer_checked)
        # One check for each call: even when the guardrails check it, the provider listeners skip it.
        _claim_call(ctx)
        if prompt_checked:
            # The guardrail post-call hook does not run on a cached chat answer, so on_ended still checks that one.
            return
        prompt_guardrail = pre or post
        block = None if prompt_guardrail is None else _guardrail_block(prompt_guardrail, kwargs)
        try:
            _evaluate(cls.client, convert, block, event.request_args, kwargs)
        except BaseException:
            # on_ended does not run when on_started raises.
            _release_claim(ctx)
            raise

    @classmethod
    def on_ended(
        cls,
        ctx: ExecutionContext[LlmCallEvent],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        if ctx.event.component != AI_GUARD.INTEGRATION_LITELLM:
            return
        try:
            event = ctx.event
            convert = _CONVERSATIONS.get(event.operation)
            # litellm returns a cached chat answer before the guardrail post-call hook. Text completions are included
            # in case litellm caches them too.
            cached = event.operation in _ASYNC_OPERATIONS and _is_cache_hit(event.response)
            answer_checked = ctx.get_item(_ANSWER_CHECKED) and not cached
            if (
                cls.client
                and convert
                and ctx.get_item(_CLAIM)
                and not ctx.get_item(_PROXY)
                and not answer_checked
                and exc_info[1] is None
                and not event.stream
            ):
                _evaluate(
                    cls.client, convert, ctx.get_item(_BLOCK), event.request_args, event.request_kwargs, event.response
                )
        finally:
            _release_claim(ctx)
