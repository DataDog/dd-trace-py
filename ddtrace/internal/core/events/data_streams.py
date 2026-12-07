from dataclasses import dataclass
from typing import Any

from ddtrace.internal.core.events import Event
from ddtrace.internal.core.events import event_field


@dataclass
class DataStreamsProcessorLookupEvent(Event):
    """Asks DSM for its processor, for the deprecated Tracer.data_streams_processor accessor.

    DSM sets processor when it has one; it stays None when DSM is inactive or not loaded.
    """

    event_name = "data_streams.processor.lookup"

    processor: Any = event_field(default=None)
