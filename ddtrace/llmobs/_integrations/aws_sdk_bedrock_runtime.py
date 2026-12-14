from copy import deepcopy
from typing import Any
from typing import Callable
from typing import Optional
from typing import cast

from ddtrace.contrib._events.aws_sdk_bedrock_runtime import BedrockBidirectionalStreamEvent
from ddtrace.internal.native._native import BaseContextProvider
from ddtrace.internal.native._native import Context
from ddtrace.llmobs._constants import LLMOBS_STRUCT
from ddtrace.llmobs._constants import SUBJECT_IDENTIFIER_TAG
from ddtrace.llmobs._context import LLMObsContextProvider
from ddtrace.llmobs._integrations.aws_sdk_bedrock_runtime_utils import SonicState
from ddtrace.llmobs._integrations.base import BaseLLMIntegration
from ddtrace.llmobs._routing import get_routing_context
from ddtrace.llmobs._utils import _annotate_llmobs_span_data
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct


class AwsSdkBedrockRuntimeIntegration(BaseLLMIntegration):
    _integration_name = "aws_sdk_bedrock_runtime"

    def _set_base_span_tags(self, span: Any, **kwargs: Any) -> None:
        span._set_attribute("bedrock.request.model", kwargs.get("model", ""))
        span._set_attribute("bedrock.request.model_provider", "amazon")

    def _llmobs_set_tags(
        self,
        span: Any,
        args: list[Any],
        kwargs: dict[str, Any],
        response: Optional[Any] = None,
        operation: str = "",
    ) -> None:
        """Duplex state annotates each turn; there is no single SDK response to extract."""

    def start_span(
        self,
        name: str,
        kind: str,
        model: str,
        session_id: str,
        parent: Any,
        start_ns: int,
        *,
        metadata: Optional[dict[str, Any]] = None,
        user_id: Optional[str] = None,
    ) -> Any:
        span = self.trace(
            name, span_name=name, model=model, submit_to_llmobs=True, activate=False, parent_context=parent
        )
        span.start_ns = start_ns
        try:
            _annotate_llmobs_span_data(
                span,
                name=name,
                kind=kind,
                session_id=session_id,
                model_name=model if kind == "llm" else None,
                model_provider="amazon" if kind == "llm" else None,
                metadata=metadata,
            )
            if user_id:
                # Detached tool spans have no local APM root to read the user
                # from. Keep the captured identity in the LLMObs payload.
                data = _get_llmobs_data_metastruct(span)
                data[LLMOBS_STRUCT.USR] = {"id": user_id}
                data.setdefault(LLMOBS_STRUCT.TAGS, {}).setdefault(SUBJECT_IDENTIFIER_TAG, user_id)
                span._set_struct_tag(LLMOBS_STRUCT.KEY, cast(dict[str, Any], data))
        except Exception:
            # An unfinished child would keep its entire APM trace buffered.
            span._remove_struct_tag(LLMOBS_STRUCT.KEY)
            span.span_type = None
            span.finish()
            raise
        return span


def on_bidirectional_stream(
    event: BedrockBidirectionalStreamEvent,
    context_provider: LLMObsContextProvider,
    capture_context: Callable[[bool], Optional[Context]],
    apm_context_provider: BaseContextProvider,
) -> None:
    integration = AwsSdkBedrockRuntimeIntegration(event.integration_config)
    if integration.llmobs_enabled and event.model == "amazon.nova-2-sonic-v1:0":
        context = capture_context(True)
        if context is not None:
            # Propagated contexts can be shared with the caller; never retain mutable metadata.
            context = Context(trace_id=context.trace_id, span_id=context.span_id, meta=dict(context._meta))
        routing_context = deepcopy(get_routing_context())
        event.observer = SonicState(
            integration,
            event.model,
            event.parent,
            context_provider,
            context,
            routing_context,
            capture_context,
            apm_context_provider,
        )
