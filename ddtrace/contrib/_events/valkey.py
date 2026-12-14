from dataclasses import dataclass

from ddtrace._trace.events import DatabaseOperationEvent
from ddtrace.ext import SpanTypes


@dataclass
class ValkeyCommandEvent(DatabaseOperationEvent):
    """A traced valkey command or pipeline."""

    span_type = SpanTypes.VALKEY
