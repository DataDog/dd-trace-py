from typing import TYPE_CHECKING

from ddtrace.internal.constants import SAMPLING_DECISION_TRACE_TAG_KEY
from ddtrace.internal.constants import USER_KEEP
from ddtrace.internal.constants import SamplingMechanism
from ddtrace.internal.constants import TraceSource
from ddtrace.internal.native._native import SpanData


if TYPE_CHECKING:
    from ddtrace.internal.sampling import SpanTraceSourceProtocol


def keep_security_trace(span: "SpanTraceSourceProtocol", mechanism: int, source: int) -> None:
    """Keep the trace and tag the span with the security product's sampling decision and source."""
    from ddtrace.internal.sampling import add_trace_source

    span._override_sampling_decision(USER_KEEP, sampling_mechanism=mechanism)
    span._set_attribute(SAMPLING_DECISION_TRACE_TAG_KEY, f"-{mechanism}")
    add_trace_source(span, source)


def _asm_manual_keep(span: SpanData) -> None:
    keep_security_trace(span, SamplingMechanism.APPSEC, TraceSource.ASM)

    root = span._local_root
    if root is not span:
        from ddtrace.internal.sampling import add_trace_source

        # Export only fills missing context tags, so replace any earlier retention tags on the root.
        root._set_attribute(SAMPLING_DECISION_TRACE_TAG_KEY, span.context._meta[SAMPLING_DECISION_TRACE_TAG_KEY])
        add_trace_source(root, TraceSource.ASM)
