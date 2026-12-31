from __future__ import annotations

from collections import OrderedDict
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import is_dataclass
import functools
import json
import re
from types import ModuleType
from types import TracebackType
from typing import TYPE_CHECKING
from typing import Any
from typing import Optional
from typing import TypeVar
from typing import Union
from typing import cast

from ddtrace import config
from ddtrace.ext import SpanTypes
from ddtrace.ext import git as _git
from ddtrace.ext.ci import _filter_sensitive_info
from ddtrace.internal import forksafe
from ddtrace.internal import gitmetadata
from ddtrace.internal._tagset import TagsetEncodeError
from ddtrace.internal._tagset import encode_tagset_values
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native._native import Context
from ddtrace.internal.native._native import SpanData
from ddtrace.internal.utils.formats import format_trace_id
from ddtrace.internal.utils.formats import safe_json as safe_json
from ddtrace.llmobs._constants import AGENT_VERSION
from ddtrace.llmobs._constants import CACHE_READ_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import CACHE_WRITE_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import CACHED_LLMOBS_TRACE_ID_CTX_KEY
from ddtrace.llmobs._constants import DEFAULT_PROMPT_NAME
from ddtrace.llmobs._constants import GEN_AI_APPLICATION_NAME_TAG_KEY
from ddtrace.llmobs._constants import GEN_AI_CONVERSATION_ID_TAG_KEY
from ddtrace.llmobs._constants import GEN_AI_OPERATION_NAME_TAG_KEY
from ddtrace.llmobs._constants import GEN_AI_PROVIDER_NAME_TAG_KEY
from ddtrace.llmobs._constants import GEN_AI_REQUEST_MODEL_TAG_KEY
from ddtrace.llmobs._constants import GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import GEN_AI_USAGE_CACHE_WRITE_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import GEN_AI_USAGE_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import GEN_AI_USAGE_OUTPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import GEN_AI_USAGE_REASONING_OUTPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import GEN_AI_USAGE_TOTAL_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import GUARDRAIL_SPAN_CTX_KEY
from ddtrace.llmobs._constants import INPUT_PROMPT
from ddtrace.llmobs._constants import INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import INTERNAL_CONTEXT_VARIABLE_KEYS
from ddtrace.llmobs._constants import INTERNAL_QUERY_VARIABLE_KEYS
from ddtrace.llmobs._constants import LLMOBS_ARTIFICIAL_GEN_AI_TAGS_KEY
from ddtrace.llmobs._constants import LLMOBS_STRUCT
from ddtrace.llmobs._constants import ML_APP
from ddtrace.llmobs._constants import ML_APP_DEFAULT
from ddtrace.llmobs._constants import OUTPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import PARENT_AGENT_VERSION
from ddtrace.llmobs._constants import PROPAGATED_PARENT_AGENT_ID_KEY
from ddtrace.llmobs._constants import PROPAGATED_PARENT_AGENT_NAME_KEY
from ddtrace.llmobs._constants import REASONING_OUTPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import SESSION_ID
from ddtrace.llmobs._constants import TOTAL_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import UNKNOWN_MODEL_NAME
from ddtrace.llmobs._constants import UNKNOWN_MODEL_PROVIDER
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs.types import ChatMessage
from ddtrace.llmobs.types import ChatTemplateItem
from ddtrace.llmobs.types import Document
from ddtrace.llmobs.types import Message
from ddtrace.llmobs.types import MessagePlaceholder
from ddtrace.llmobs.types import Prompt
from ddtrace.llmobs.types import ToolDefinition
from ddtrace.llmobs.types import _Meta
from ddtrace.llmobs.types import _MetaIO
from ddtrace.llmobs.types import _SpanField
from ddtrace.llmobs.types import _SpanLink
from ddtrace.llmobs.types import _ToolField


if TYPE_CHECKING:
    from ddtrace.llmobs._event_types import LLMObsSpanData


log = get_logger(__name__)

_T = TypeVar("_T")

ValidatedPromptDict = dict[
    str, Union[str, dict[str, Any], list[str], list[dict[str, str]], list[Message], list[ChatTemplateItem]]
]


def resolve_llmobs_git_metadata() -> tuple[str, str]:
    """Return ``(repository_url, commit_sha)`` from ``DD_GIT_*`` env vars or
    package ``Project-URL``, falling back to ``git`` against the current
    working directory. Honors ``DD_TRACE_GIT_METADATA_ENABLED``.
    """
    if not gitmetadata.config.enabled:
        return "", ""
    repository_url, commit_sha, _ = gitmetadata.get_git_tags()
    if repository_url and commit_sha:
        return repository_url, commit_sha
    if not commit_sha:
        try:
            commit_sha = _git.extract_commit_sha()
        except Exception:
            log.debug("git fallback: extract_commit_sha failed", exc_info=True)
    if not repository_url:
        try:
            repository_url = _filter_sensitive_info(_git.extract_repository_url()) or ""
        except Exception:
            log.debug("git fallback: extract_repository_url failed", exc_info=True)
    return repository_url, commit_sha


# True while offline experiment evaluators run: they run after the experiment span has closed.
IN_OFFLINE_EXPERIMENT_EVALUATION: ContextVar[bool] = ContextVar("llmobs_offline_experiment_evaluation", default=False)

_R = TypeVar("_R")


def offline_experiment_evaluation(fn: Callable[..., Awaitable[_R]]) -> Callable[..., Awaitable[_R]]:
    """Mark everything ``fn`` runs, including its tasks and threads, as part of an offline experiment."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> _R:
        token = IN_OFFLINE_EXPERIMENT_EVALUATION.set(True)
        try:
            return await fn(*args, **kwargs)
        finally:
            IN_OFFLINE_EXPERIMENT_EVALUATION.reset(token)

    return wrapper


def get_asyncio() -> ModuleType:
    # asyncio must NOT be imported at module level — this module is
    # loaded at ddtrace.auto startup and an early asyncio import corrupts the
    # event loop on some platforms.  See test_lazyimport.py.
    import asyncio

    return asyncio


def _validate_prompt(prompt: Union[dict[str, Any], Prompt], strict_validation: bool) -> ValidatedPromptDict:
    if not isinstance(prompt, dict):
        raise TypeError(f"Prompt must be a dictionary, received {type(prompt).__name__}.")

    ml_app = resolve_ml_app()
    prompt_id = prompt.get("id")
    version = prompt.get("version")
    label = prompt.get("label")
    tags = prompt.get("tags")
    variables = prompt.get("variables")
    template = prompt.get("template")
    chat_template = prompt.get("chat_template")
    ctx_variable_keys = prompt.get("rag_context_variables")
    query_variable_keys = prompt.get("rag_query_variables")
    prompt_uuid = prompt.get("prompt_uuid")
    version_uuid = prompt.get("prompt_version_uuid")

    if strict_validation:
        if prompt_id is None:
            raise ValueError("'id' must be provided")
        if template is None and chat_template is None:
            raise ValueError("One of 'template' or 'chat_template' must be provided to annotate a prompt.")

    if template and chat_template:
        raise ValueError("Only one of 'template' or 'chat_template' can be provided, not both.")

    final_prompt_id = prompt_id or f"{ml_app}_{DEFAULT_PROMPT_NAME}"
    final_ctx_variable_keys = ctx_variable_keys or ["context"]
    final_query_variable_keys = query_variable_keys or ["question"]

    if not isinstance(final_prompt_id, str):
        raise TypeError(f"prompt_id {final_prompt_id} must be a string, received {type(final_prompt_id).__name__}")

    if not (isinstance(final_ctx_variable_keys, list) and all(isinstance(i, str) for i in final_ctx_variable_keys)):
        raise TypeError(f"ctx_variables must be a list of strings, received {type(final_ctx_variable_keys).__name__}")

    if not (isinstance(final_query_variable_keys, list) and all(isinstance(i, str) for i in final_query_variable_keys)):
        raise TypeError(
            f"query_variables must be a list of strings, received {type(final_query_variable_keys).__name__}"
        )

    if version and not isinstance(version, str):
        raise TypeError(f"version: {version} must be a string, received {type(version).__name__}")
    if label and not isinstance(label, str):
        raise TypeError(f"label: {label} must be a string, received {type(label).__name__}")

    if tags:
        if not isinstance(tags, dict):
            raise TypeError(
                f"tags: {tags} must be a dictionary of string key-value pairs, received {type(tags).__name__}"
            )
        if not all(isinstance(k, str) for k in tags):
            raise TypeError("Keys of 'tags' must all be strings.")
        if not all(isinstance(k, str) for k in tags.values()):
            raise TypeError("Values of 'tags' must all be strings.")

    if template and not isinstance(template, str):
        raise TypeError(f"template: {template} must be a string, received {type(template).__name__}")

    if chat_template:
        if not isinstance(chat_template, list):
            raise TypeError("chat_template must be a list of message or placeholder dictionaries.")
        for ct in chat_template:
            if not isinstance(ct, dict):
                raise TypeError("Each 'chat_template' entry must be a message or placeholder dictionary.")
            item = cast(dict[str, Any], ct)
            if item.get("type") == "placeholder":
                if not isinstance(item.get("name"), str) or not item["name"]:
                    raise TypeError("Each message placeholder must have a non-empty string name.")
            elif not all(k in item for k in ("role", "content")):
                raise TypeError("Each 'chat_template' message must have role and content keys.")

    if variables:
        if not isinstance(variables, dict):
            raise TypeError(
                f"variables: {variables} must be a dictionary with string keys, received {type(variables).__name__}"
            )
        if not all(isinstance(k, str) for k in variables):
            raise TypeError("Keys of 'variables' must all be strings.")

    final_chat_template: list[ChatTemplateItem] = []
    if chat_template:
        for msg in chat_template:
            item = cast(dict[str, Any], msg)
            if item.get("type") == "placeholder":
                final_chat_template.append(MessagePlaceholder(type="placeholder", name=item["name"]))
            else:
                final_chat_template.append(ChatMessage(role=item["role"], content=item["content"]))

    if prompt_uuid and not isinstance(prompt_uuid, str):
        raise TypeError(f"prompt_uuid: {prompt_uuid} must be a string, received {type(prompt_uuid).__name__}")
    if version_uuid and not isinstance(version_uuid, str):
        raise TypeError(f"version_uuid: {version_uuid} must be a string, received {type(version_uuid).__name__}")

    validated_prompt: ValidatedPromptDict = {}
    if final_prompt_id:
        validated_prompt["id"] = final_prompt_id
    if ml_app:
        validated_prompt["ml_app"] = ml_app
    if version:
        validated_prompt["version"] = version
    if label:
        validated_prompt["label"] = label
    if variables:
        validated_prompt["variables"] = variables
    if template:
        validated_prompt["template"] = template
    if final_chat_template:
        validated_prompt["chat_template"] = final_chat_template
    if tags:
        validated_prompt["tags"] = tags
    if final_ctx_variable_keys:
        validated_prompt[INTERNAL_CONTEXT_VARIABLE_KEYS] = final_ctx_variable_keys
    if final_query_variable_keys:
        validated_prompt[INTERNAL_QUERY_VARIABLE_KEYS] = final_query_variable_keys
    if prompt_uuid:
        validated_prompt["prompt_uuid"] = prompt_uuid
    if version_uuid:
        validated_prompt["prompt_version_uuid"] = version_uuid

    return validated_prompt


class AnnotationContext:
    def __init__(self, _register_annotator: Callable[[], object], _deregister_annotator: Callable[[], object]) -> None:
        self._register_annotator = _register_annotator
        self._deregister_annotator = _deregister_annotator

    def __enter__(self) -> None:
        self._register_annotator()

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> None:
        self._deregister_annotator()

    async def __aenter__(self) -> None:
        self._register_annotator()

    async def __aexit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> None:
        self._deregister_annotator()


def _get_nearest_llmobs_ancestor(span: _LLMObsSpan) -> Optional[_LLMObsSpan]:
    """Return the nearest LLMObs-type ancestor span of a given span."""
    parent = span._parent
    while parent:
        if parent.span_type == SpanTypes.LLM:
            return parent
        parent = parent._parent
    return None


def _is_inside_guardrail(span: _LLMObsSpan) -> bool:
    """Whether a span runs inside a guardrail span, as the model call of a guardrail that validates with a model."""
    ancestor = _get_nearest_llmobs_ancestor(span)
    while ancestor is not None:
        if ancestor._get_ctx_item(GUARDRAIL_SPAN_CTX_KEY):
            return True
        ancestor = _get_nearest_llmobs_ancestor(ancestor)
    return False


def _guardrail_covers_llm_span(guardrail_span: _LLMObsSpan, llm_span: _LLMObsSpan) -> bool:
    """Whether a guardrail checks the input or output of an LLM span outside any guardrail.

    The guardrail's parent must be the LLM span's parent or one of its ancestors, so a guardrail run at the agent
    level still covers model calls nested in that agent's turns.
    """
    guardrail_scope = _get_nearest_llmobs_ancestor(guardrail_span)
    ancestor = _get_nearest_llmobs_ancestor(llm_span)
    while ancestor is not None:
        if ancestor is guardrail_scope:
            return True
        ancestor = _get_nearest_llmobs_ancestor(ancestor)
    return guardrail_scope is None


_MAX_NESTED_META_DEPTH = 12


def _sanitize_span_event_data(obj: Any) -> Any:
    """Return a copy of obj that is safe to encode into a span event.

    Three guarantees, applied to every node: any container that exceeds _MAX_NESTED_META_DEPTH
    levels from the root is replaced by its JSON string representation, every mapping key is
    stringified, and every leaf value is made JSON-serializable. The original structure is never
    mutated. A debug log is emitted for each stringified over-depth field, including its dotted path.

    This is the last line of defense before the agentless APM exporter, which drops the whole trace
    payload on a single unserializable object. It runs after the user span processor for that reason.
    """

    def _walk(node: Any, depth: int, path: str) -> Any:
        if not isinstance(node, (dict, list)):
            return _sanitize_leaf(node, depth, path)
        if depth >= _MAX_NESTED_META_DEPTH:
            log.debug(
                "LLMObs: span event field %r exceeds the maximum nested depth of %d and will be "
                "stringified to avoid backend parsing errors.",
                path,
                _MAX_NESTED_META_DEPTH,
            )
            return safe_json(node)
        if isinstance(node, dict):
            return {str(k): _walk(v, depth + 1, f"{path}.{k}" if path else str(k)) for k, v in node.items()}
        return [_walk(v, depth + 1, f"{path}[{i}]" if path else str(i)) for i, v in enumerate(node)]

    def _sanitize_leaf(node: Any, depth: int, path: str) -> Any:
        if node is None or isinstance(node, (str, int, float, bool)):
            return node
        # load_data_value keeps structure where it can (models become dicts) instead of flattening
        # to a string, so nested objects stay queryable. Re-walk it to apply the depth limit.
        try:
            loaded = load_data_value(node)
        except Exception:
            log.debug("LLMObs: span event field %r could not be converted; falling back to str.", path)
            try:
                return str(node)
            except Exception:
                return f"[Unserializable object of type {type(node).__name__}]"
        return _walk(loaded, depth, path) if isinstance(loaded, (dict, list)) else loaded

    return _walk(obj, 0, "")


def load_data_value(value: Any) -> Any:
    if isinstance(value, (list, tuple, set)):
        return [load_data_value(item) for item in value]
    elif isinstance(value, dict):
        return {str(k): load_data_value(v) for k, v in value.items()}
    elif isinstance(value, type):
        return value.__name__
    elif hasattr(value, "model_dump"):
        # model_dump() can leave non-primitive field values (datetime, Enum, ...) unconverted.
        return load_data_value(value.model_dump(exclude_none=True))
    elif is_dataclass(value) and not isinstance(value, type):
        # Dataclass types were already handled above; the isinstance check only narrows for asdict().
        # asdict() deep-copies non-dataclass field types as-is, leaving them unconverted.
        return load_data_value(asdict(value))
    elif isinstance(value, (int, float, str, bool)) or value is None:
        return value
    else:
        value_str = safe_json(value)
        if value_str is None:  # safe_json swallows its failure and returns None
            return str(value)
        try:
            return json.loads(value_str)
        except json.JSONDecodeError:
            return value_str


def format_tool_call_arguments(tool_args: str) -> str:
    """
    Format tool call arguments as a JSON string with no unnecessary whitespace.

    This is used to ensure that tool call arguments are properly formatted for span linking purposes.
    """
    formatted_tool_args = str(tool_args)
    try:
        formatted_tool_args = json.dumps(json.loads(tool_args), separators=(",", ":"))
    except (json.JSONDecodeError, TypeError):
        pass
    return formatted_tool_args


def add_span_link(span: _LLMObsSpan, span_id: str, trace_id: str, from_io: str, to_io: str) -> None:
    current_span_links: list[_SpanLink] = get_llmobs_span_links(span) or []
    current_span_links.append(
        _SpanLink(
            span_id=span_id,
            trace_id=trace_id,
            attributes={"from": from_io, "to": to_io},
        )
    )
    _annotate_llmobs_span_data(span, span_links=current_span_links)


def _get_parent_prompt(span: _LLMObsSpan) -> Optional[Prompt]:
    """Check the nearest LLMObs ancestor's _store for a prompt to inherit.
    We check span._store instead of meta_struct because span._store is guaranteed to exist on the parent,
    while meta_struct is scrubbed at span finish time.
    """
    parent_span = _get_nearest_llmobs_ancestor(span)
    if parent_span is None:
        return None
    return parent_span._get_ctx_item(INPUT_PROMPT)


def _get_llmobs_data_metastruct(span: _LLMObsSpan) -> LLMObsSpanData:
    """Get the llmobs data from span._meta_struct or return empty dict."""
    return cast("LLMObsSpanData", span._get_struct_tag(LLMOBS_STRUCT.KEY) or {})


class _TrackedPromptStr(str):
    dd_prompt: Prompt


class _TrackedPromptList(list[Message]):
    dd_prompt: Prompt


def attach_prompt(rendered_value: Union[str, list[Message]], prompt: Prompt) -> Union[str, list[Message]]:
    """Wrap a ManagedPrompt.format() render so it carries its prompt metadata into the LLM call."""
    if not config._llmobs_enabled:
        return rendered_value
    tracked: Union[_TrackedPromptStr, _TrackedPromptList]
    if isinstance(rendered_value, str):
        tracked = _TrackedPromptStr(rendered_value)
    else:
        tracked = _TrackedPromptList(rendered_value)
    tracked.dd_prompt = prompt
    return tracked


def get_tracked_prompt(args: list[Any], kwargs: dict[str, Any]) -> Optional[Prompt]:
    """Return the managed-prompt metadata carried by any value passed into this LLM call, if any."""
    for value in (*args, *kwargs.values()):
        if isinstance(value, (_TrackedPromptStr, _TrackedPromptList)):
            return value.dd_prompt
    return None


def get_llmobs_span_name(span: _LLMObsSpan) -> Optional[str]:
    """Return the span name stored on a span's meta_struct."""
    return _get_llmobs_data_metastruct(span).get(LLMOBS_STRUCT.NAME)


def resolve_ml_app(ml_app: Optional[str] = None) -> str:
    """Resolve ML app name, falling back to global config, service name, then default."""
    return ml_app or config._llmobs_ml_app or config.service or ML_APP_DEFAULT


def get_llmobs_ml_app(span: _LLMObsSpan) -> Optional[str]:
    """Return the ML app name stored on a span's meta_struct."""
    return _get_llmobs_data_metastruct(span).get(LLMOBS_STRUCT.ML_APP)


def get_llmobs_session_id(span: _LLMObsSpan) -> Optional[str]:
    """Return the session ID stored directly on this span."""
    return _get_llmobs_data_metastruct(span).get(LLMOBS_STRUCT.SESSION_ID)


def get_llmobs_span_kind(span: _LLMObsSpan) -> Optional[str]:
    llmobs_data = _get_llmobs_data_metastruct(span)
    llmobs_meta = llmobs_data.get(LLMOBS_STRUCT.META, {})
    kind = llmobs_meta.get(LLMOBS_STRUCT.SPAN, {}).get(LLMOBS_STRUCT.KIND)
    return kind


def _resolve_parent_agent(
    active: Optional[Union[SpanData, Context]],
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Resolve (parent_agent_name, parent_agent_span_id, parent_agent_version) from the active LLMObs parent.

    active is the result of _llmobs_context_provider.active():
      - a Span whose kind is "agent": the parent IS the agent, so attribute to it.
      - any other Span: it already resolved its own attribution when it activated, so
        inherit its stored PARENT_AGENT_* values (one level of lookup, no walk).
      - a Context (distributed parent): read the propagated _dd.p.* keys off
        context._meta. The name may be absent if an upstream hop ran an older SDK. The
        version is only present on in-process contexts handed to asyncio tasks and threads.
      - None: no parent, so there is no agent to attribute to.

    An agent span never attributes itself: resolution always looks at the parent. An agent without
    its own version passes on the one it inherited.
    """
    if active is None:
        return None, None, None

    if isinstance(active, SpanData):
        # Span is the only SpanData type, so this is an LLMObs span; a Protocol cannot be checked at runtime.
        span = cast(_LLMObsSpan, active)
        # Read the meta_struct once: this runs on every span activation (hot path).
        data = _get_llmobs_data_metastruct(span)
        kind = data.get(LLMOBS_STRUCT.META, {}).get(LLMOBS_STRUCT.SPAN, {}).get(LLMOBS_STRUCT.KIND)
        if kind == "agent":
            version = span._get_ctx_item(AGENT_VERSION) or span._get_ctx_item(PARENT_AGENT_VERSION)
            return (
                data.get(LLMOBS_STRUCT.NAME) or span.name,
                str(span.span_id),
                str(version) if version else None,
            )
        return (
            data.get(LLMOBS_STRUCT.PARENT_AGENT_NAME),
            data.get(LLMOBS_STRUCT.PARENT_AGENT_SPAN_ID),
            span._get_ctx_item(PARENT_AGENT_VERSION),
        )

    # Context parent (distributed). Keys land on context._meta via _dd.p.* propagation.
    ctx = active
    return (
        ctx._meta.get(PROPAGATED_PARENT_AGENT_NAME_KEY),
        ctx._meta.get(PROPAGATED_PARENT_AGENT_ID_KEY),
        ctx._meta.get(PARENT_AGENT_VERSION),
    )


# Budget for the entire _dd.p.* tagset when stamping agent attribution.
# `_dd.p.tid=<16-hex>` (27 chars including the comma separator) is added by HTTPPropagator
# at inject time, after this check runs, so we leave that headroom here.
_AGENT_ATTRIBUTION_TAGSET_BUDGET = 485


def _is_propagation_tags_within_budget(meta: dict[str, str]) -> bool:
    """Return True if the ``_dd.p.*`` propagation tags in ``meta`` encode within budget.

    Mirrors the propagator's own key filter (``key.startswith("_dd.p.")``) and encoder, so the
    check matches what ``HTTPPropagator.inject()`` will later attempt. ``encode_tagset_values``
    raises ``TagsetMaxSizeEncodeError`` past the budget and ``TagsetEncodeError`` on commas or
    bytes outside 0x20-0x7E; both mean "does not fit" here.
    """
    tags = {k: v for k, v in meta.items() if k.startswith("_dd.p.")}
    try:
        encode_tagset_values(tags, max_size=_AGENT_ATTRIBUTION_TAGSET_BUDGET)
        return True
    except TagsetEncodeError:
        return False


def _stamp_agent_attribution(meta: dict[str, str], agent_name: Optional[str], agent_span_id: Optional[str]) -> None:
    """Write the agent id/name ``_dd.p.*`` tags onto ``meta`` without overflowing x-datadog-tags.

    A ``TagsetMaxSizeEncodeError`` at inject time drops the ENTIRE header (taking ml_app,
    llmobs_trace_id, parent_id with it), so attribution degrades gracefully instead:
      1. both id and name when they fit within the budget;
      2. id + truncated name when the full name exceeds the budget;
      3. id only when even a truncated name cannot fit (e.g. the name is entirely invalid chars);
      4. neither when even the id would exceed the budget.

    ``meta`` must already carry the other ``_dd.p.*`` tags so the budget check sees the full tagset.

    Both keys describe the span being injected, but meta is trace-scoped and shared by every
    span in the trace, so a value written by an earlier span outlives it. Whatever does not apply
    to this span is cleared, or it would be propagated as if it did.
    """
    if agent_name is None:
        meta.pop(PROPAGATED_PARENT_AGENT_NAME_KEY, None)
    if agent_span_id is None:
        meta.pop(PROPAGATED_PARENT_AGENT_ID_KEY, None)
        return
    meta[PROPAGATED_PARENT_AGENT_ID_KEY] = agent_span_id
    if agent_name is not None:
        meta[PROPAGATED_PARENT_AGENT_NAME_KEY] = agent_name
        if _is_propagation_tags_within_budget(meta):
            return
        # Full name doesn't fit (too long or invalid chars); try truncation.
        del meta[PROPAGATED_PARENT_AGENT_NAME_KEY]
        tags_id_only = {k: v for k, v in meta.items() if k.startswith("_dd.p.")}
        try:
            encoded_id_only = encode_tagset_values(tags_id_only, max_size=_AGENT_ATTRIBUTION_TAGSET_BUDGET)
        except TagsetEncodeError:
            pass  # Id-only also overflows; fall through to the drop-id path below.
        else:
            # Overhead for `,name_key=` (comma is safe: other tags are already encoded before us).
            name_entry_overhead = 1 + len(PROPAGATED_PARENT_AGENT_NAME_KEY) + 1
            available_for_value = _AGENT_ATTRIBUTION_TAGSET_BUDGET - len(encoded_id_only) - name_entry_overhead
            if available_for_value > 0:
                meta[PROPAGATED_PARENT_AGENT_NAME_KEY] = agent_name[:available_for_value]
                if not _is_propagation_tags_within_budget(meta):
                    # Truncated name is still invalid (e.g. contains commas): drop name.
                    del meta[PROPAGATED_PARENT_AGENT_NAME_KEY]
    if not _is_propagation_tags_within_budget(meta):
        # Even id-only overflows: drop attribution entirely rather than risk the whole header.
        meta.pop(PROPAGATED_PARENT_AGENT_ID_KEY, None)
        log.debug(
            "LLMObs: agent attribution dropped — x-datadog-tags budget exhausted. agent_name=%r agent_span_id=%r",
            agent_name,
            agent_span_id,
        )


def get_llmobs_parent_id(span: _LLMObsSpan) -> Optional[str]:
    llmobs_data = _get_llmobs_data_metastruct(span)
    parent_id = llmobs_data.get(LLMOBS_STRUCT.PARENT_ID)
    return parent_id


def get_llmobs_trace_id(span: _LLMObsSpan) -> Optional[str]:
    llmobs_data = _get_llmobs_data_metastruct(span)
    trace_id = llmobs_data.get(LLMOBS_STRUCT.TRACE_ID)
    if trace_id is None:
        # A routed span loses its meta_struct when it finishes.
        trace_id = span._get_ctx_item(CACHED_LLMOBS_TRACE_ID_CTX_KEY)
    return trace_id


def get_llmobs_sample_rate(span: _LLMObsSpan) -> Optional[str]:
    """Return the LLMObs sample rate stored on a span's meta_struct _dd dict."""
    return _get_llmobs_data_metastruct(span).get(LLMOBS_STRUCT.DD, {}).get(LLMOBS_STRUCT.SAMPLE_RATE)


def get_llmobs_sampling_decision(span: _LLMObsSpan) -> Optional[str]:
    """Return the LLMObs sampling decision stored on a span's meta_struct _dd dict."""
    return _get_llmobs_data_metastruct(span).get(LLMOBS_STRUCT.DD, {}).get(LLMOBS_STRUCT.SAMPLING_DECISION)


_HEX_TRACE_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _normalize_wire_trace_id_to_hex(value: Optional[str]) -> Optional[str]:
    """Normalize a wire-format trace_id to hexadecimal string.

    A 32-char all-digit value is ambiguous between hex and a decimal serialization
    of a 128-bit int. Leading ``"0"`` or any ``a-f`` marks it as unambiguous hex;
    otherwise interpret as decimal (as per the wire contract). Non-numeric custom IDs pass through unmodified.

    Note: In the case of trace IDs being submitted on request headers as hex strings, some rare values (~ 1/3.78 M)
    with 32-char all-[0-9] chars and no leading zero will be incorrectly interpreted as decimal. This is only a risk
    for hand-crafted/forwarded headers.

    """
    if value is None or value == "":
        return None
    if _HEX_TRACE_ID_RE.match(value.lower()) and (value[0] == "0" or not value.isdigit()):
        return value
    if value.isdigit():
        try:
            return format_trace_id(int(value))
        except (ValueError, TypeError):
            pass
    log.debug("LLMObs trace_id %r is not canonical hex or a decimal integer; storing as-is.", value)
    return value


def _trace_id_to_wire(value: Optional[str]) -> Optional[str]:
    """Convert stored hex trace_id to decimal for the distributed header.

    Older dd-trace-py versions parse this header with ``int(x)`` (no base arg),
    which rejects ``a-f``, so the wire must stay decimal.
    """
    if not value:
        return None
    if _HEX_TRACE_ID_RE.match(value.lower()):
        try:
            return str(int(value, 16))
        except ValueError:
            log.debug("Failed to convert hex LLMObs trace_id %r to decimal; sending as-is.", value)
            return value
    return value


def get_llmobs_tags(span: _LLMObsSpan) -> Optional[dict[str, str]]:
    return _get_llmobs_data_metastruct(span).get(LLMOBS_STRUCT.TAGS)


def get_llmobs_cost_tags(span: _LLMObsSpan) -> Optional[list[str]]:
    metadata = _get_llmobs_data_metastruct(span).get(LLMOBS_STRUCT.META, {}).get(LLMOBS_STRUCT.METADATA, {})
    metadata_dd = metadata.get(LLMOBS_STRUCT.METADATA_DD, {})
    if not isinstance(metadata_dd, dict):
        return None
    return metadata_dd.get(LLMOBS_STRUCT.COST_TAGS)


def get_llmobs_metrics(span: _LLMObsSpan) -> Optional[dict[str, Any]]:
    return _get_llmobs_data_metastruct(span).get(LLMOBS_STRUCT.METRICS)


def get_llmobs_span_links(span: _LLMObsSpan) -> Optional[list[Any]]:
    return _get_llmobs_data_metastruct(span).get(LLMOBS_STRUCT.SPAN_LINKS)


def get_llmobs_input(span: _LLMObsSpan) -> _MetaIO:
    return _get_llmobs_data_metastruct(span).get(LLMOBS_STRUCT.META, {}).get(LLMOBS_STRUCT.INPUT, {})


def get_llmobs_input_value(span: _LLMObsSpan) -> Optional[str]:
    return get_llmobs_input(span).get(LLMOBS_STRUCT.VALUE)


def get_llmobs_input_messages(span: _LLMObsSpan) -> Optional[list[Any]]:
    return get_llmobs_input(span).get(LLMOBS_STRUCT.MESSAGES)


def get_llmobs_input_documents(span: _LLMObsSpan) -> Optional[list[Any]]:
    return get_llmobs_input(span).get(LLMOBS_STRUCT.DOCUMENTS)


def get_llmobs_input_prompt(span: _LLMObsSpan) -> Optional[Any]:
    return get_llmobs_input(span).get(LLMOBS_STRUCT.PROMPT)


def get_llmobs_output(span: _LLMObsSpan) -> _MetaIO:
    return _get_llmobs_data_metastruct(span).get(LLMOBS_STRUCT.META, {}).get(LLMOBS_STRUCT.OUTPUT, {})


def get_llmobs_output_value(span: _LLMObsSpan) -> Optional[str]:
    # Typed as object because the meta_struct output may hold a non-dict value at runtime.
    output_data: object = get_llmobs_output(span)
    if not isinstance(output_data, dict):
        return None
    value: Optional[str] = output_data.get(LLMOBS_STRUCT.VALUE)
    return value


def get_llmobs_output_messages(span: _LLMObsSpan) -> Optional[list[Any]]:
    return get_llmobs_output(span).get(LLMOBS_STRUCT.MESSAGES)


def get_llmobs_output_documents(span: _LLMObsSpan) -> Optional[list[Any]]:
    return get_llmobs_output(span).get(LLMOBS_STRUCT.DOCUMENTS)


def get_llmobs_model_name(span: _LLMObsSpan) -> Optional[str]:
    return _get_llmobs_data_metastruct(span).get(LLMOBS_STRUCT.META, {}).get(LLMOBS_STRUCT.MODEL_NAME)


def get_llmobs_model_provider(span: _LLMObsSpan) -> Optional[str]:
    return _get_llmobs_data_metastruct(span).get(LLMOBS_STRUCT.META, {}).get(LLMOBS_STRUCT.MODEL_PROVIDER)


def get_llmobs_metadata(span: _LLMObsSpan) -> Optional[dict[str, Any]]:
    return _get_llmobs_data_metastruct(span).get(LLMOBS_STRUCT.META, {}).get(LLMOBS_STRUCT.METADATA)


def get_llmobs_tool_definitions(span: _LLMObsSpan) -> Optional[list[ToolDefinition]]:
    return _get_llmobs_data_metastruct(span).get(LLMOBS_STRUCT.META, {}).get(LLMOBS_STRUCT.TOOL_DEFINITIONS)


def get_tool_version_from_llm_span(llm_span: _LLMObsSpan, tool_name: str) -> Optional[str]:
    """Return the version of the named tool from the LLM span's tool_definitions, if any."""
    if not tool_name:
        return None
    tool_definitions = get_llmobs_tool_definitions(llm_span) or []
    for tool_def in tool_definitions:
        if tool_def.get("name") == tool_name:
            return tool_def.get("version")
    return None


def _sanitize_metric_key(key: object) -> str:
    """Replace dots in a metric key with underscores.

    LLMObs ingestion interprets dots in a metric key as nested-path separators, which breaks
    decoding of the flat numeric metrics map and causes the enclosing span batch to be dropped.
    Non-string keys are stringified first, since a metric key is serialized as a string either way
    and the encoder has no representation for other key types -- and stringifying can itself
    introduce a dot (1.5 -> "1.5"). (Value validation happens upstream in annotate.)
    """
    if not isinstance(key, str):
        key = str(key)
    if "." not in key:
        return key
    sanitized = key.replace(".", "_")
    log.warning(
        "LLMObs metric key %r contains '.', which is not supported and would prevent the span from "
        "being ingested; replacing with %r.",
        key,
        sanitized,
    )
    return sanitized


def _annotate_llmobs_span_data(
    span: _LLMObsSpan,
    name: Optional[str] = None,
    kind: Optional[str] = None,
    ml_app: Optional[str] = None,
    model_name: Optional[str] = None,
    model_provider: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
    metrics: Optional[dict[str, Any]] = None,
    tags: Optional[dict[str, str]] = None,
    cost_tags: Optional[list[str]] = None,
    input_messages: Optional[list[Message]] = None,
    input_value: Optional[Any] = None,
    input_documents: Optional[list[Document]] = None,
    prompt: Optional[Union[Prompt, ValidatedPromptDict]] = None,
    output_messages: Optional[list[Message]] = None,
    output_value: Optional[Any] = None,
    output_documents: Optional[list[Document]] = None,
    tool_definitions: Optional[list[ToolDefinition]] = None,
    tool_version: Optional[str] = None,
    session_id: Optional[str] = None,
    span_links: Optional[list[_SpanLink]] = None,
    agent_manifest: Optional[dict[str, Any]] = None,
    gateway: Optional[str] = None,
    config: Optional[dict[str, Any]] = None,
    expected_output: Optional[Any] = None,
    experiment_input: Optional[str] = None,
    experiment_output: Optional[str] = None,
    intent: Optional[str] = None,
    parent_id: Optional[str] = None,
    parent_agent_name: Optional[str] = None,
    parent_agent_span_id: Optional[str] = None,
    trace_id: Optional[str] = None,
    dd_scope: Optional[str] = None,
    dd_sample_rate: Optional[str] = None,
    dd_sampling_decision: Optional[str] = None,
    dd_ab_base_model: Optional[str] = None,
    dd_ab_error: Optional[str] = None,
    dd_ab_experiment_id: Optional[str] = None,
) -> None:
    """Annotate llmobs data on span meta_struct field.

    metadata, metrics, and tags are updated on any existing metadata/metrics/tags
    instead of being overwritten.
    cost_tags must be pre-validated by the caller before being passed here.
    ml_app, session_id, and input_prompt involve being propagated to children spans
    so are additionally stored on span._store to ensure they are available at span finish time.
    """
    llmobs_span_data = _get_llmobs_data_metastruct(span)
    try:
        # Initialize nested dict structure upfront
        meta = llmobs_span_data.setdefault(LLMOBS_STRUCT.META, _Meta())
        meta.setdefault(LLMOBS_STRUCT.INPUT, _MetaIO())
        meta.setdefault(LLMOBS_STRUCT.OUTPUT, _MetaIO())
        meta.setdefault(LLMOBS_STRUCT.SPAN, _SpanField(kind=kind or ""))
        meta.setdefault(LLMOBS_STRUCT.METADATA, {})
        llmobs_span_data.setdefault(LLMOBS_STRUCT.TAGS, {})
        llmobs_span_data.setdefault(LLMOBS_STRUCT.METRICS, {})
        llmobs_span_data.setdefault(LLMOBS_STRUCT.DD, {})

        if name is not None:
            llmobs_span_data[LLMOBS_STRUCT.NAME] = name
        if ml_app is not None:
            llmobs_span_data[LLMOBS_STRUCT.ML_APP] = ml_app
            llmobs_span_data[LLMOBS_STRUCT.TAGS]["ml_app"] = ml_app
            llmobs_span_data[LLMOBS_STRUCT.TAGS]["agent_service"] = ml_app
            span._set_ctx_item(ML_APP, ml_app)
        if parent_id is not None:
            llmobs_span_data[LLMOBS_STRUCT.PARENT_ID] = parent_id
        if parent_agent_name is not None:
            llmobs_span_data[LLMOBS_STRUCT.PARENT_AGENT_NAME] = parent_agent_name
        if parent_agent_span_id is not None:
            llmobs_span_data[LLMOBS_STRUCT.PARENT_AGENT_SPAN_ID] = parent_agent_span_id
        if trace_id is not None:
            llmobs_span_data[LLMOBS_STRUCT.TRACE_ID] = trace_id
        if kind is not None:
            meta[LLMOBS_STRUCT.SPAN][LLMOBS_STRUCT.KIND] = kind
        if model_name is not None:
            meta[LLMOBS_STRUCT.MODEL_NAME] = model_name
        if model_provider is not None:
            meta[LLMOBS_STRUCT.MODEL_PROVIDER] = model_provider
        if metadata is not None:
            # Metadata keys are serialized as strings, so coerce non-string keys here. Values are
            # left as-is for in-process consumers; _sanitize_span_event_data handles them at finish.
            meta[LLMOBS_STRUCT.METADATA].update({str(k): v for k, v in metadata.items()})
        if agent_manifest is not None or cost_tags is not None or gateway is not None:
            # Initialize metadata_dd here to avoid unnecessary empty dict allocations in the top-level metadata dict.
            existing_dd = meta[LLMOBS_STRUCT.METADATA].get(LLMOBS_STRUCT.METADATA_DD)
            # Copy: metadata keeps the caller's _dd by reference, and other spans can share it. A value that is not
            # a dict is replaced, because _dd is reserved.
            metadata_dd = dict(existing_dd) if isinstance(existing_dd, dict) else {}
            meta[LLMOBS_STRUCT.METADATA][LLMOBS_STRUCT.METADATA_DD] = metadata_dd
            if agent_manifest is not None:
                metadata_dd[LLMOBS_STRUCT.AGENT_MANIFEST] = agent_manifest
            if cost_tags is not None:
                existing_cost_tags = list(metadata_dd.get(LLMOBS_STRUCT.COST_TAGS) or [])
                for cost_tag in cost_tags:
                    if cost_tag not in existing_cost_tags:
                        existing_cost_tags.append(cost_tag)
                metadata_dd[LLMOBS_STRUCT.COST_TAGS] = existing_cost_tags
            if gateway is not None:
                metadata_dd[LLMOBS_STRUCT.GATEWAY] = gateway
        if metrics is not None:
            llmobs_span_data[LLMOBS_STRUCT.METRICS].update({_sanitize_metric_key(k): v for k, v in metrics.items()})
        if tags is not None:
            # Tag keys and values are both serialized as strings, so coerce non-string ones here.
            llmobs_span_data[LLMOBS_STRUCT.TAGS].update({str(k): str(v) for k, v in tags.items()})
        if session_id is not None:
            llmobs_span_data[LLMOBS_STRUCT.SESSION_ID] = session_id
            llmobs_span_data[LLMOBS_STRUCT.TAGS]["session_id"] = str(session_id)
            span._set_ctx_item(SESSION_ID, session_id)
        if span_links is not None:
            llmobs_span_data[LLMOBS_STRUCT.SPAN_LINKS] = span_links
        if config is not None:
            llmobs_span_data[LLMOBS_STRUCT.CONFIG] = config
        # Add I/O messages to messages field only for LLM spans, otherwise add to value field
        is_llm = meta[LLMOBS_STRUCT.SPAN].get(LLMOBS_STRUCT.KIND) == "llm"
        if input_messages is not None:
            if is_llm:
                meta[LLMOBS_STRUCT.INPUT][LLMOBS_STRUCT.MESSAGES] = input_messages
            else:
                meta[LLMOBS_STRUCT.INPUT][LLMOBS_STRUCT.VALUE] = safe_json(input_messages, ensure_ascii=False) or ""
        if input_value is not None:
            meta[LLMOBS_STRUCT.INPUT][LLMOBS_STRUCT.VALUE] = safe_json(input_value, ensure_ascii=False) or ""
        if input_documents is not None:
            meta[LLMOBS_STRUCT.INPUT][LLMOBS_STRUCT.DOCUMENTS] = input_documents
        if prompt is not None:
            existing_prompt = meta[LLMOBS_STRUCT.INPUT].setdefault(LLMOBS_STRUCT.PROMPT, cast(Prompt, {}))
            existing_prompt.update(cast(Prompt, prompt))
            span._set_ctx_item(INPUT_PROMPT, existing_prompt)
        if output_messages is not None:
            if is_llm:
                meta[LLMOBS_STRUCT.OUTPUT][LLMOBS_STRUCT.MESSAGES] = output_messages
            else:
                meta[LLMOBS_STRUCT.OUTPUT][LLMOBS_STRUCT.VALUE] = safe_json(output_messages, ensure_ascii=False) or ""
        if output_value is not None:
            meta[LLMOBS_STRUCT.OUTPUT][LLMOBS_STRUCT.VALUE] = safe_json(output_value, ensure_ascii=False) or ""
        if output_documents is not None:
            meta[LLMOBS_STRUCT.OUTPUT][LLMOBS_STRUCT.DOCUMENTS] = output_documents
        if tool_definitions is not None:
            meta[LLMOBS_STRUCT.TOOL_DEFINITIONS] = tool_definitions
        if tool_version is not None:
            tool_field = meta.setdefault(LLMOBS_STRUCT.TOOL, _ToolField())
            tool_field[LLMOBS_STRUCT.VERSION] = tool_version
        if expected_output is not None:
            meta[LLMOBS_STRUCT.EXPECTED_OUTPUT] = expected_output
        if experiment_input is not None:
            meta[LLMOBS_STRUCT.INPUT] = experiment_input  # type: ignore[typeddict-item]
        if experiment_output is not None:
            meta[LLMOBS_STRUCT.OUTPUT] = experiment_output  # type: ignore[typeddict-item]
        if intent is not None:
            meta[LLMOBS_STRUCT.INTENT] = intent
        if dd_scope is not None:
            llmobs_span_data[LLMOBS_STRUCT.DD][LLMOBS_STRUCT.SCOPE] = dd_scope
        if dd_sample_rate is not None:
            llmobs_span_data[LLMOBS_STRUCT.DD][LLMOBS_STRUCT.SAMPLE_RATE] = dd_sample_rate
        if dd_sampling_decision is not None:
            llmobs_span_data[LLMOBS_STRUCT.DD][LLMOBS_STRUCT.SAMPLING_DECISION] = dd_sampling_decision
        if dd_ab_base_model is not None:
            # Preserve the request's model string even if its type overrides __str__.
            llmobs_span_data[LLMOBS_STRUCT.DD][LLMOBS_STRUCT.AB_BASE_MODEL] = str.__str__(dd_ab_base_model)
        if dd_ab_error is not None:
            llmobs_span_data[LLMOBS_STRUCT.DD][LLMOBS_STRUCT.AB_ERROR] = str(dd_ab_error)
        if dd_ab_experiment_id is not None:
            llmobs_span_data[LLMOBS_STRUCT.DD][LLMOBS_STRUCT.AB_EXPERIMENT_ID] = dd_ab_experiment_id
    except Exception as e:
        log.warning("Error auto-annotating llmobs data: %s", e)
    finally:
        span._set_struct_tag(LLMOBS_STRUCT.KEY, cast(dict[str, Any], llmobs_span_data))


def enforce_message_role(messages: list[Message]) -> list[Message]:
    """Enforce that each message includes a role (empty "" by default) field."""
    for message in messages:
        message.setdefault("role", "")
    return messages


def validate_tags_list(tags: list[str]) -> None:
    if not isinstance(tags, list):
        raise TypeError("Tags must be a list of strings")
    for tag in tags:
        if not isinstance(tag, str):
            raise TypeError("Each tag must be a string")
        if ":" not in tag:
            raise ValueError(f"Tag '{tag}' is malformed. Tags must be in 'key:value' format (e.g., 'env:prod').")


def convert_tags_dict_to_list(tags: dict[str, str]) -> list[str]:
    if not tags:
        return []
    return [f"{key}:{value}" for key, value in tags.items()]


def _batched(iterable: Sequence[_T], n: int) -> Iterator[Sequence[_T]]:
    for i in range(0, len(iterable), n):
        yield iterable[i : i + n]


@dataclass
class TrackedToolCall:
    """
    Holds information about a tool call and its associated LLM/Tool spans
    for span linking purposes.
    """

    tool_id: str
    tool_name: str
    arguments: str
    llm_span_context: dict[str, str]  # span/trace id of the LLM span that initiated this tool call
    tool_span_context: Optional[dict[str, str]] = None  # span/trace id of the tool span that executed this call
    tool_kind: str = "function"  # one of "function", "handoff"
    tool_version: Optional[str] = None  # resolved version from the LLM span's tool_definitions


# Upper bound on tool calls kept for span linking. Tool calls that are never executed or never fed back
# to an LLM (forced tool use, structured extraction, last step of an agent run) are otherwise never removed.
_MAX_TRACKED_TOOL_CALLS = 1000


class LinkTracker:
    """
    This class is used to create span links across integrations.

    The primary use cases are:
    - Linking LLM spans to their associated tool spans and vice versa
    - Linking LLM spans to their associated guardrail spans and vice versa
    """

    def __init__(self) -> None:
        # Bounded by _MAX_TRACKED_TOOL_CALLS, oldest entries are evicted first.
        self._tool_calls: OrderedDict[str, TrackedToolCall] = OrderedDict()  # maps tool id's to tool call data
        self._lookup_tool_id: dict[tuple[str, str], str] = {}  # maps (tool_name, arguments) to tool id's
        # Keeps both tool call maps consistent across registration, eviction and removal.
        # Reset after fork, since the tracker survives into the child.
        self._lock = forksafe.Lock()
        self._active_guardrail_spans: set[_LLMObsSpan] = set()
        self._last_llm_span: Optional[_LLMObsSpan] = None

    def on_llm_tool_choice(
        self,
        tool_id: str,
        tool_name: str,
        arguments: str,
        llm_span_context: dict[str, str],
        tool_version: Optional[str] = None,
    ) -> None:
        """
        Called when an llm span finishes. This is used to save the tool choice information generated by an LLM
        for future span linking purposes.

        We make the assumption that there is only one ongoing tool call per (tool_name, arguments) pair possible.
        This is to avoid some issues with parsing tool calls from ReAct agents which format tool calls as plain text.
        """
        formatted_arguments = format_tool_call_arguments(arguments)
        tool_call = TrackedToolCall(
            tool_id=tool_id,
            tool_name=tool_name,
            arguments=formatted_arguments,
            llm_span_context=llm_span_context,
            tool_version=tool_version,
        )
        with self._lock:
            if self._lookup_tool_id.get((tool_name, formatted_arguments)):
                return
            # A re-registered tool id replaces the previous call and moves to the newest position.
            previous = self._tool_calls.pop(tool_id, None)
            if previous is not None:
                self._forget_lookup(previous)
            self._tool_calls[tool_id] = tool_call
            self._lookup_tool_id[(tool_name, formatted_arguments)] = tool_id
            # Every lookup entry points at a tracked call, so bounding the calls also bounds the lookup.
            while len(self._tool_calls) > _MAX_TRACKED_TOOL_CALLS:
                _, evicted = self._tool_calls.popitem(last=False)
                self._forget_lookup(evicted)

    def _forget_lookup(self, tool_call: TrackedToolCall) -> None:
        key = (tool_call.tool_name, tool_call.arguments)
        if self._lookup_tool_id.get(key) == tool_call.tool_id:
            self._lookup_tool_id.pop(key, None)

    def on_tool_call(
        self, tool_name: str, tool_arg: str, tool_kind: str, tool_span: _LLMObsSpan, tool_id: Optional[str] = None
    ) -> None:
        """
        Called when a tool span finishes. This is used to link the input of the tool span to the output
        of the LLM span responsible for generating its input. We also save the span/trace id of the tool call
        so that we can link to the input of an LLM span if its output is used in an LLM call.

        If possible, we use the tool_id provided to lookup the tool call; otherwise, we perform a best effort
        lookup based on the tool_name and tool_arg.
        """
        formatted_tool_arg = format_tool_call_arguments(tool_arg)
        with self._lock:
            # Resolved together, so an eviction in between can't hand back a newer call under the same id.
            tool_id = tool_id or self._lookup_tool_id.get((tool_name, formatted_tool_arg))
            tool_call = self._tool_calls.get(tool_id) if tool_id else None
        if not tool_call:
            return
        add_span_link(
            tool_span,
            tool_call.llm_span_context["span_id"],
            tool_call.llm_span_context["trace_id"],
            "output",
            "input",
        )
        if tool_call.tool_version is not None:
            _annotate_llmobs_span_data(tool_span, tool_version=tool_call.tool_version)
        tool_call.tool_span_context = {
            "span_id": str(tool_span.span_id),
            "trace_id": format_trace_id(tool_span.trace_id),
        }
        tool_call.tool_kind = tool_kind
        with self._lock:
            # The call may have been evicted meanwhile and a newer call registered under the same key,
            # possibly with the same tool id (ReAct derives ids from the tool name and input).
            lookup_key = (tool_name, formatted_tool_arg)
            tracked_id = tool_call.tool_id
            if self._tool_calls.get(tracked_id) is tool_call and self._lookup_tool_id.get(lookup_key) == tracked_id:
                self._lookup_tool_id.pop(lookup_key, None)

    def on_tool_call_output_used(self, tool_id: str, llm_span: _LLMObsSpan) -> None:
        """
        Called when an LLM span finishes. This is used to link the output of a tool call to the input of an
        LLM span.

        The tool call is removed from the tracker since we only want to link the output of a tool call to the FIRST
        LLM call that has that tool call as an input to reduce noisy links.
        """
        with self._lock:
            tool_call = self._tool_calls.pop(tool_id, None)
            if tool_call is not None:
                self._forget_lookup(tool_call)
        if not tool_call or not tool_call.tool_span_context:
            return

        add_span_link(
            llm_span,
            tool_call.tool_span_context["span_id"],
            tool_call.tool_span_context["trace_id"],
            "output",
            "input",
        )

    def on_llm_span_finish(self, span: _LLMObsSpan) -> None:
        """
        Called when an LLM span event is created. If the LLM span is the first LLM span,
        it will consume all active guardrail links.
        """
        # A guardrail may call a model to validate; that call is neither checked by a guardrail nor the agent's output.
        if _is_inside_guardrail(span):
            return
        self._last_llm_span = span
        spans_to_remove = set()
        for guardrail_span in self._active_guardrail_spans:
            if _guardrail_covers_llm_span(guardrail_span, span):
                add_span_link(
                    span,
                    str(guardrail_span.span_id),
                    format_trace_id(guardrail_span.trace_id),
                    "output",
                    "input",
                )
                spans_to_remove.add(guardrail_span)
        self._active_guardrail_spans -= spans_to_remove

    def on_guardrail_span_start(self, span: _LLMObsSpan) -> None:
        """
        Called when a guardrail span starts. This is used to track the active guardrail
        spans and link the output of the last LLM span to the input of the guardrail span.
        """
        span._set_ctx_item(GUARDRAIL_SPAN_CTX_KEY, True)
        self._active_guardrail_spans.add(span)
        if self._last_llm_span is not None and _guardrail_covers_llm_span(span, self._last_llm_span):
            add_span_link(
                span,
                str(self._last_llm_span.span_id),
                format_trace_id(self._last_llm_span.trace_id),
                "output",
                "input",
            )

    def on_openai_agent_span_finish(self) -> None:
        """
        Called when an OpenAI agent span finishes. This is used to reset the last LLM span
        since output guardrails are only linked to the last LLM span for a particular agent.
        """
        self._last_llm_span = None


# Other kinds carry unrelated metrics that would be misleading under a gen_ai.usage.* key.
_TOKEN_METRIC_SPAN_KINDS = ("llm", "embedding")

_TOKEN_METRIC_KEYS = (
    (INPUT_TOKENS_METRIC_KEY, GEN_AI_USAGE_INPUT_TOKENS_METRIC_KEY),
    (OUTPUT_TOKENS_METRIC_KEY, GEN_AI_USAGE_OUTPUT_TOKENS_METRIC_KEY),
    (TOTAL_TOKENS_METRIC_KEY, GEN_AI_USAGE_TOTAL_TOKENS_METRIC_KEY),
    (CACHE_READ_INPUT_TOKENS_METRIC_KEY, GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS_METRIC_KEY),
    (CACHE_WRITE_INPUT_TOKENS_METRIC_KEY, GEN_AI_USAGE_CACHE_WRITE_INPUT_TOKENS_METRIC_KEY),
    (REASONING_OUTPUT_TOKENS_METRIC_KEY, GEN_AI_USAGE_REASONING_OUTPUT_TOKENS_METRIC_KEY),
)


def set_gen_ai_apm_tags(span: _LLMObsSpan, llmobs_data: Mapping[str, Any], span_kind: Optional[str]) -> None:
    """Write the scalar gen_ai.* attributes onto the APM span from its LLMObs meta_struct.

    Must run before _normalize_llmobs_meta, which pops model_name and model_provider for every
    kind other than llm/embedding. span_kind is passed in because normalization is also what
    writes meta.span.kind.
    """
    llmobs_meta = llmobs_data.get(LLMOBS_STRUCT.META) or {}
    model_name = llmobs_meta.get(LLMOBS_STRUCT.MODEL_NAME)
    model_provider = llmobs_meta.get(LLMOBS_STRUCT.MODEL_PROVIDER)
    metrics = llmobs_data.get(LLMOBS_STRUCT.METRICS)
    ml_app = llmobs_data.get(LLMOBS_STRUCT.ML_APP)
    session_id = llmobs_data.get(LLMOBS_STRUCT.SESSION_ID)

    if span_kind:
        span.set_tag(GEN_AI_OPERATION_NAME_TAG_KEY, span_kind)
    if span_kind in _TOKEN_METRIC_SPAN_KINDS:
        # Mirrors _normalize_llmobs_meta: model-backed spans always report a model and provider.
        span.set_tag(GEN_AI_REQUEST_MODEL_TAG_KEY, model_name or UNKNOWN_MODEL_NAME)
        span.set_tag(GEN_AI_PROVIDER_NAME_TAG_KEY, (model_provider or UNKNOWN_MODEL_PROVIDER).lower())
    else:
        if model_name:
            span.set_tag(GEN_AI_REQUEST_MODEL_TAG_KEY, model_name)
        if model_provider:
            span.set_tag(GEN_AI_PROVIDER_NAME_TAG_KEY, model_provider.lower())
    if ml_app:
        span.set_tag(GEN_AI_APPLICATION_NAME_TAG_KEY, ml_app)
    if session_id:
        span.set_tag(GEN_AI_CONVERSATION_ID_TAG_KEY, session_id)
    if span_kind in _TOKEN_METRIC_SPAN_KINDS and metrics:
        for llmobs_key, gen_ai_key in _TOKEN_METRIC_KEYS:
            value = metrics.get(llmobs_key)
            if value is not None:
                span._set_attribute(gen_ai_key, value)
    # Without this tag, the backend processor identifies gen_ai tags on the APM span and creates
    # a duplicate LLMObs span.
    span.set_tag(LLMOBS_ARTIFICIAL_GEN_AI_TAGS_KEY, "true")
