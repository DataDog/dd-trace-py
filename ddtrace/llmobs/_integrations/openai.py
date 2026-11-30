from typing import Any
from typing import Optional

from ddtrace.contrib.internal.openai._constants import BASE_URL
from ddtrace.contrib.internal.openai._constants import provider_name
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.logger import get_logger
from ddtrace.internal.utils.formats import _get_attr
from ddtrace.internal.utils.formats import format_trace_id
from ddtrace.llmobs._constants import CACHE_READ_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import CACHE_WRITE_12H_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import CACHE_WRITE_30M_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import CACHE_WRITE_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import OUTPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import PROXY_REQUEST
from ddtrace.llmobs._constants import REASONING_OUTPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import REQUEST_BASE_URL
from ddtrace.llmobs._constants import TOTAL_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import UNKNOWN_MODEL_PROVIDER
from ddtrace.llmobs._integrations.base import BaseLLMIntegration
from ddtrace.llmobs._integrations.utils import _compute_completion_tokens
from ddtrace.llmobs._integrations.utils import _compute_prompt_tokens
from ddtrace.llmobs._integrations.utils import get_openai_server_tool_usage_metrics
from ddtrace.llmobs._integrations.utils import get_openrouter_cost_metrics
from ddtrace.llmobs._integrations.utils import openai_set_meta_tags_from_chat
from ddtrace.llmobs._integrations.utils import openai_set_meta_tags_from_completion
from ddtrace.llmobs._integrations.utils import openai_set_meta_tags_from_decision
from ddtrace.llmobs._integrations.utils import openai_set_meta_tags_from_response
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs._utils import _annotate_llmobs_span_data
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from ddtrace.llmobs._utils import get_llmobs_trace_id
from ddtrace.llmobs._utils import safe_json
from ddtrace.llmobs.types import Document


log = get_logger(__name__)

OPENAI_LLM_OPERATIONS = ("completion", "chat", "response", "decision")
DECISION_PROVIDER_TAG = "decision_provider"
OPENAI_DECISION_PROVIDER = "openai"


class OpenAIIntegration(BaseLLMIntegration):
    _integration_name = "openai"

    def _llmobs_span_kind(self, operation_id: str, span: _LLMObsSpan, **kwargs: Any) -> Optional[str]:
        if operation_id == "createRealtimeTurn" and self.integration_config.get("_realtime_barge_in_enabled", False):
            return "workflow"
        return super()._llmobs_span_kind(operation_id, span, **kwargs)

    def trace(self, operation_id: str, submit_to_llmobs: bool = False, **kwargs: Any) -> _LLMObsSpan:
        """Start a span that LLMObs creates itself, such as a Realtime turn's, with the OpenAI integration's
        APM tags. The openai integration sets them on the spans of the requests it traces.
        """
        span = super().trace(operation_id, submit_to_llmobs, **kwargs)
        span._set_attribute(COMPONENT, self.integration_config.integration_name)
        span._set_attribute("openai.request.provider", provider_name(self._base_url(span) or ""))
        return span

    def _set_base_span_tags(self, span: _LLMObsSpan, **kwargs: Any) -> None:
        """Nothing to do: the openai integration sets the OpenAI APM tags."""

    def llmobs_set_tags(
        self,
        span: _LLMObsSpan,
        args: list[Any],
        kwargs: dict[str, Any],
        response: Optional[Any] = None,
        operation: str = "",
    ) -> None:
        # The openai integration also traces file, model, image and audio requests, which carry no LLMObs
        # data or APM shadow tags.
        if not operation:
            return
        super().llmobs_set_tags(span, args, kwargs, response=response, operation=operation)

    def _get_model_provider(self, span: _LLMObsSpan) -> str:
        if self._is_provider(span, "azure"):
            return "azure_openai"
        elif self._is_provider(span, "openai"):
            return "openai"
        elif self._is_provider(span, "deepseek"):
            return "deepseek"
        return UNKNOWN_MODEL_PROVIDER

    @staticmethod
    def _base_url(span: Optional[_LLMObsSpan]) -> Optional[str]:
        if span is None:
            return None
        # The openai integration records the base URL of each request it traces; spans this integration
        # starts itself record their client's in REQUEST_BASE_URL.
        base_url = span._get_ctx_item(BASE_URL) or span._get_ctx_item(REQUEST_BASE_URL)
        return str(base_url) if base_url else None

    def _is_provider(self, span: _LLMObsSpan, provider: str) -> bool:
        """Check if the traced operation is from the given provider."""
        base_url = self._base_url(span)
        if not base_url:
            return False
        return provider.lower() in base_url.lower()

    def _llmobs_set_tags(
        self,
        span: _LLMObsSpan,
        args: list[Any],
        kwargs: dict[str, Any],
        response: Optional[Any] = None,
        operation: str = "",  # oneof "completion", "chat", "embedding", "response", "decision"
    ) -> None:
        """Sets meta tags and metrics for span events to be sent to LLMObs."""
        span_kind = (
            "workflow"
            if span._get_ctx_item(PROXY_REQUEST)
            else "llm"
            if operation in OPENAI_LLM_OPERATIONS
            else operation
        )
        model_name = span.get_tag("openai.response.model") or span.get_tag("openai.request.model") or "unknown_model"

        model_provider = self._get_model_provider(span)

        metrics = self._extract_llmobs_metrics_tags(span, response, span_kind, kwargs)
        provider = span.get_tag("openai.request.provider") or "OpenAI"
        span_name = f"{provider}.{span.resource}" if span.resource else None
        # Set kind before helpers so that input/output messages are routed correctly
        _annotate_llmobs_span_data(
            span,
            name=span_name,
            kind=span_kind,
            model_name=model_name,
            model_provider=model_provider,
            metrics=metrics,
            tags={DECISION_PROVIDER_TAG: OPENAI_DECISION_PROVIDER} if operation == "decision" else None,
        )
        if operation == "completion":
            openai_set_meta_tags_from_completion(span, kwargs, response)
        elif operation == "chat":
            openai_set_meta_tags_from_chat(span, kwargs, response)
        elif operation == "embedding":
            self._llmobs_set_meta_tags_from_embedding(span, kwargs, response)
        elif operation == "response":
            openai_set_meta_tags_from_response(span, kwargs, response, self)
        elif operation == "decision":
            openai_set_meta_tags_from_decision(span, kwargs, response)
        elif operation == "tool":
            self._llmobs_set_tags_from_tool(span, kwargs, response)

    @staticmethod
    def _llmobs_set_meta_tags_from_embedding(span: _LLMObsSpan, kwargs: dict[str, Any], resp: Any) -> None:
        """Extract prompt tags from an embedding and set them as temporary "_ml_obs.meta.*" tags."""
        encoding_format = kwargs.get("encoding_format") or "float"
        metadata = {"encoding_format": encoding_format}
        if kwargs.get("dimensions"):
            metadata["dimensions"] = kwargs.get("dimensions")

        embedding_inputs = kwargs.get("input", "")
        if isinstance(embedding_inputs, str) or isinstance(embedding_inputs[0], int):
            embedding_inputs = [embedding_inputs]
        input_documents: list[Document] = []
        for doc in embedding_inputs:
            input_documents.append(Document(text=str(doc)))
        _annotate_llmobs_span_data(span, metadata=metadata, input_documents=input_documents)
        if span.error or not resp:
            return
        if encoding_format == "float":
            embedding_dim = len(resp.data[0].embedding)
            output_value = f"[{len(resp.data)} embedding(s) returned with size {embedding_dim}]"
        else:
            output_value = f"[{len(resp.data)} embedding(s) returned]"
        _annotate_llmobs_span_data(span, output_value=output_value)

    @staticmethod
    def _llmobs_set_tags_from_tool(span: _LLMObsSpan, kwargs: dict[str, Any], response: Any) -> None:
        """Extract tool name, arguments, and output from the request and response to be submitted to LLMObs."""
        tool_id = kwargs.get("tool_id", "unknown_tool_id")
        tool_name = kwargs.get("name", "unknown_tool")
        tool_arguments = kwargs.get("arguments")

        span_name = f"MCP Client Tool Call: {tool_name}"
        span.name = span_name

        _annotate_llmobs_span_data(
            span,
            kind="tool",
            name=span_name,
            input_value=safe_json(tool_arguments) if tool_arguments is not None else "",
            output_value=safe_json(response) if response is not None else "",
            metadata={"tool_id": tool_id},
        )

    def _llmobs_set_tags_from_realtime_response(
        self,
        span: _LLMObsSpan,
        model_name: Optional[str],
        input_messages: list[Any],
        output_messages: list[Any],
        metadata: Optional[dict[str, Any]],
        metrics: Optional[dict[str, Any]],
        session_id: Optional[str] = None,
        parent_span: Optional[_LLMObsSpan] = None,
    ) -> None:
        """Tag a per-turn Realtime llm span (the model's generation work) built by the state machine.

        Nested under its turn root (a workflow span) via explicit `parent_id`/`trace_id` when
        `parent_span` is given, the same way the tool span nests (the active context has moved on by
        finalize). `session_id` groups all turns of one connection into a single conversation in the
        UI. The turn's timing lives on the span boundaries (the user-speech, llm, and agent-speech
        spans), so there is no separate timing metadata to merge here.
        """
        provider = span.get_tag("openai.request.provider") or "OpenAI"
        model_provider = self._get_model_provider(span)
        parent_id = None
        trace_id = None
        if parent_span is not None:
            parent_id = str(parent_span.span_id)
            trace_id = get_llmobs_trace_id(parent_span) or format_trace_id(parent_span.trace_id)
        _annotate_llmobs_span_data(
            span,
            name=f"{provider}.{span.resource}" if span.resource else None,
            kind="llm",
            model_name=model_name or "unknown_model",
            model_provider=model_provider,
            input_messages=input_messages or None,
            output_messages=output_messages or None,
            metadata=metadata or {},
            metrics=metrics or None,
            session_id=session_id,
            parent_id=parent_id,
            trace_id=trace_id,
        )
        # Mirror the base llmobs_set_tags path: also stamp the LLMObs->APM shadow token metrics so
        # realtime spans are consistent with every other OpenAI span for APM-only users.
        try:
            self._apply_shadow_metrics(span, metrics, "llm", model_name=model_name, model_provider=model_provider)
        except Exception:
            log.debug("Error applying shadow metrics for realtime span %s", span, exc_info=True)

    def _llmobs_set_tags_from_realtime_workflow(
        self,
        span: _LLMObsSpan,
        name: str,
        session_id: Optional[str] = None,
        parent_span: Optional[_LLMObsSpan] = None,
        input_value: Any = None,
        output_value: Any = None,
        metadata: Optional[dict[str, Any]] = None,
        metrics: Optional[dict[str, Any]] = None,
        tags: Optional[dict[str, str]] = None,
    ) -> None:
        """Tag a workflow-kind span in the realtime turn tree.

        Used for the turn root (the whole perceived turn), the user-speech window, and the agent-speech
        window. Nested under `parent_span` via explicit `parent_id`/`trace_id` when a parent is
        given; the turn root has none (it is the root of the turn's trace, grouped by `session_id`).
        These are timing regions, so the audio bytes ride on the llm span, not here.
        """
        parent_id = None
        trace_id = None
        if parent_span is not None:
            parent_id = str(parent_span.span_id)
            trace_id = get_llmobs_trace_id(parent_span) or format_trace_id(parent_span.trace_id)
        if tags is not None and "model_provider" in tags:
            provider = _get_llmobs_data_metastruct(span).get("tags", {}).get("model_provider")
            if isinstance(provider, str) and provider.strip():
                # Playback may finish under a different annotation context; retain this root's override.
                tags = {**tags, "model_provider": provider}
        _annotate_llmobs_span_data(
            span,
            name=name,
            kind="workflow",
            parent_id=parent_id,
            trace_id=trace_id,
            session_id=session_id,
            # Pass raw values; _annotate_llmobs_span_data serializes them (avoid double-encoding).
            input_value=input_value if input_value is not None else "",
            output_value=output_value if output_value is not None else "",
            metadata=metadata,
            metrics=metrics,
            tags=tags,
        )

    def _realtime_attribution(self, span: _LLMObsSpan) -> dict[str, str]:
        data = _get_llmobs_data_metastruct(span)
        allowed = {"agent_name", "agent_version", "prompt_id", "prompt_version", "ml_app_version"}
        tags = {key: value for key, value in data.get("tags", {}).items() if key in allowed and isinstance(value, str)}
        prompt = data.get("meta", {}).get("input", {}).get("prompt", {})
        for field, tag in (("id", "prompt_id"), ("version", "prompt_version")):
            value = prompt.get(field)
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                tags[tag] = str(value)[:200]
        return tags

    def _set_apm_shadow_tags(
        self,
        span: _LLMObsSpan,
        args: list[Any],
        kwargs: dict[str, Any],
        response: Optional[Any] = None,
        operation: str = "",
    ) -> None:
        span_kind = (
            "workflow"
            if span._get_ctx_item(PROXY_REQUEST)
            else "llm"
            if operation in OPENAI_LLM_OPERATIONS
            else operation
        )
        metrics = self._extract_llmobs_metrics_tags(span, response, span_kind, kwargs)
        model_name = span.get_tag("openai.response.model") or span.get_tag("openai.request.model")
        model_provider = self._get_model_provider(span)
        self._apply_shadow_metrics(
            span,
            metrics,
            span_kind,
            model_name=model_name,
            model_provider=model_provider,
        )

    @staticmethod
    def _extract_llmobs_metrics_tags(
        span: _LLMObsSpan, resp: Any, span_kind: str, kwargs: dict[str, Any]
    ) -> Optional[dict[str, Any]]:
        """Extract metrics from a chat/completion and set them as a temporary "_ml_obs.metrics" tag."""
        if span_kind == "workflow":
            return None

        token_usage = None

        # in the streamed responses case, `resp` is a list with `usage` being stored in the first element
        if resp and isinstance(resp, list) and _get_attr(resp[0], "usage", None):
            token_usage = _get_attr(resp[0], "usage", {})
        elif resp and _get_attr(resp, "usage", None):
            token_usage = _get_attr(resp, "usage", {})
        if token_usage is not None:
            prompt_tokens = _get_attr(token_usage, "prompt_tokens", 0)
            completion_tokens = _get_attr(token_usage, "completion_tokens", 0)
            input_tokens = _get_attr(token_usage, "input_tokens", 0)
            output_tokens = _get_attr(token_usage, "output_tokens", 0)

            input_tokens = prompt_tokens or input_tokens
            output_tokens = completion_tokens or output_tokens

            metrics = {
                INPUT_TOKENS_METRIC_KEY: input_tokens,
                OUTPUT_TOKENS_METRIC_KEY: output_tokens,
                TOTAL_TOKENS_METRIC_KEY: input_tokens + output_tokens,
            }
            # Chat completions returns `prompt_tokens_details` while responses api returns `input_tokens_details`
            prompt_tokens_details = _get_attr(token_usage, "prompt_tokens_details", {}) or _get_attr(
                token_usage, "input_tokens_details", {}
            )
            cached_tokens = _get_attr(prompt_tokens_details, "cached_tokens", None)
            if cached_tokens is not None:
                metrics[CACHE_READ_INPUT_TOKENS_METRIC_KEY] = cached_tokens
            cache_write_tokens = _get_attr(prompt_tokens_details, "cache_write_tokens", None)
            if cache_write_tokens is not None:
                metrics[CACHE_WRITE_INPUT_TOKENS_METRIC_KEY] = cache_write_tokens
            cache_write_tokens_details = _get_attr(prompt_tokens_details, "cache_write_tokens_details", None)
            if cache_write_tokens_details:
                ttl_30m_tokens = _get_attr(cache_write_tokens_details, "ttl_30m_tokens", None)
                if ttl_30m_tokens is not None:
                    metrics[CACHE_WRITE_30M_INPUT_TOKENS_METRIC_KEY] = ttl_30m_tokens
                ttl_12h_tokens = _get_attr(cache_write_tokens_details, "ttl_12h_tokens", None)
                if ttl_12h_tokens is not None:
                    metrics[CACHE_WRITE_12H_INPUT_TOKENS_METRIC_KEY] = ttl_12h_tokens
            # Chat completion returns `completion_tokens_details` while responses api returns `output_tokens_details`
            reasoning_output_tokens_details = _get_attr(token_usage, "completion_tokens_details", {}) or _get_attr(
                token_usage, "output_tokens_details", {}
            )
            reasoning_output_tokens = _get_attr(reasoning_output_tokens_details, "reasoning_tokens", None)
            if reasoning_output_tokens is not None:
                metrics[REASONING_OUTPUT_TOKENS_METRIC_KEY] = reasoning_output_tokens
            metrics.update(get_openrouter_cost_metrics(token_usage))
            metrics.update(get_openai_server_tool_usage_metrics(resp))
            return metrics
        elif kwargs.get("stream") and isinstance(resp, list):
            # `_compute_completion_tokens` expects the chat/completion shape: a list of message
            # dicts. A Responses API `resp` is a single pydantic object, and iterating one yields
            # (field, value) tuples, so estimating from it raises and loses every tag on the span.
            # A completed Responses stream never reaches here (it carries `usage`); a truncated one
            # does, which is why this only surfaces when a stream ends early.
            prompt_tokens = _compute_prompt_tokens(kwargs.get("prompt", None), kwargs.get("messages", None))
            completion_tokens = _compute_completion_tokens(resp)
            total_tokens = prompt_tokens + completion_tokens

            return {
                INPUT_TOKENS_METRIC_KEY: prompt_tokens,
                OUTPUT_TOKENS_METRIC_KEY: completion_tokens,
                TOTAL_TOKENS_METRIC_KEY: total_tokens,
            }
        return None

    def _get_base_url(self, **kwargs: Any) -> Optional[str]:
        instance = kwargs.get("instance")
        client = getattr(instance, "_client", None)
        base_url = getattr(client, "_base_url", None) if client else None
        return str(base_url) if base_url else None
