from typing import TYPE_CHECKING

from ddtrace.internal.constants import SamplingMechanism
from ddtrace.internal.constants import TraceSource
from ddtrace.internal.security._trace_utils import keep_security_trace


if TYPE_CHECKING:
    from ddtrace.internal.sampling import SpanTraceSourceProtocol


def _aiguard_manual_keep(span: "SpanTraceSourceProtocol") -> None:
    keep_security_trace(span, SamplingMechanism.AI_GUARD, TraceSource.AI_GUARD)
