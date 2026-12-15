from copy import deepcopy
from typing import Any
from typing import Callable
from typing import Optional

from ddtrace.contrib._events.aws_sdk_bedrock_runtime import BedrockBidirectionalStreamEvent
from ddtrace.internal import core
from ddtrace.internal.core.span_lifecycle import SpanContextTagExclusion
from ddtrace.internal.native._native import BaseContextProvider
from ddtrace.internal.native._native import Context
from ddtrace.llmobs._constants import CAPTURED_USER
from ddtrace.llmobs._constants import LLMOBS_PROPAGATION_TAG_PREFIXES
from ddtrace.llmobs._constants import LLMOBS_STRUCT
from ddtrace.llmobs._context import LLMObsContextProvider
from ddtrace.llmobs._integrations.aws_sdk_bedrock_runtime_utils import SonicState
from ddtrace.llmobs._integrations.base import BaseLLMIntegration
from ddtrace.llmobs._routing import get_routing_context
from ddtrace.llmobs._utils import _annotate_llmobs_span_data


class AwsSdkBedrockRuntimeIntegration(BaseLLMIntegration):
    _integration_name = "aws_sdk_bedrock_runtime"
    initialize_tool_span: Optional[Callable[[Any, tuple[dict[str, Any], ...]], None]] = None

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
        captured_user: Optional[dict[str, str]] = None,
        strip_apm_tags: bool = False,
        defer_annotation_cleanup: bool = False,
        annotations: tuple[dict[str, Any], ...] = (),
    ) -> Any:
        initialize = self.initialize_tool_span if kind == "tool" else None
        initialization_error: Optional[Exception] = None

        def initialize_llmobs(span: Any) -> None:
            nonlocal initialization_error
            if initialize is not None:
                try:
                    initialize(span, annotations)
                except Exception as exc:
                    # Keep the span handle so cleanup follows the turn's normal finish order.
                    initialization_error = exc

        span = self.trace(
            name,
            span_name=name,
            model=model,
            submit_to_llmobs=True,
            initialize_llmobs=initialize_llmobs if initialize is not None else None,
            activate=False,
            parent_context=parent,
        )
        span.start_ns = start_ns
        try:
            if strip_apm_tags:
                # A partial APM chunk can copy shared trace tags again at export.
                core.dispatch_event(SpanContextTagExclusion(span, LLMOBS_PROPAGATION_TAG_PREFIXES))
            if initialization_error is not None:
                raise initialization_error
            _annotate_llmobs_span_data(
                span,
                name=name,
                kind=kind,
                session_id=session_id,
                model_name=model if kind == "llm" else None,
                model_provider="amazon" if kind == "llm" else None,
                metadata=metadata,
            )
            if captured_user is not None:
                span._set_ctx_item(CAPTURED_USER, captured_user)
        except Exception:
            # An unfinished child would keep its entire APM trace buffered.
            span._remove_struct_tag(LLMOBS_STRUCT.KEY)
            span.span_type = None
            if not defer_annotation_cleanup:
                span.finish()
                raise
            # The caller still needs this handle to finish the child after the
            # turn root and preserve the normal partial-flush boundary.
        return span


def on_bidirectional_stream(
    event: BedrockBidirectionalStreamEvent,
    context_provider: LLMObsContextProvider,
    capture_context: Callable[[bool], Optional[Context]],
    apm_context_provider: BaseContextProvider,
    capture_annotations: Callable[[], tuple[dict[str, Any], ...]],
    initialize_tool_span: Callable[[Any, tuple[dict[str, Any], ...]], None],
) -> None:
    integration = AwsSdkBedrockRuntimeIntegration(event.integration_config)
    if integration.llmobs_enabled and event.model == "amazon.nova-2-sonic-v1:0":
        context = capture_context(True)
        if context is not None:
            # Propagated contexts can be shared with the caller; never retain mutable metadata.
            context = Context(trace_id=context.trace_id, span_id=context.span_id, meta=dict(context._meta))
        routing_context = deepcopy(get_routing_context())
        integration.initialize_tool_span = initialize_tool_span
        event.observer = SonicState(
            integration,
            event.model,
            event.parent,
            context_provider,
            context,
            routing_context,
            capture_context,
            apm_context_provider,
            capture_annotations(),
        )
