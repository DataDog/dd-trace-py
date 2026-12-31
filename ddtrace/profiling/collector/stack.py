"""Keep the legacy import path and constructor of :mod:`_datadog_profiling.collector.stack`."""

import typing

from _datadog_profiling.collector import stack as _shared

from ddtrace.internal.profiling.legacy_api import LegacyClassMeta
from ddtrace.internal.profiling.legacy_api import module_getattr
from ddtrace.internal.profiling.tracer_hooks import link_spans as _link_spans


class StackCollector(_shared.StackCollector, metaclass=LegacyClassMeta):
    """Execution stacks collector."""

    _legacy_base = _shared.StackCollector

    def __init__(
        self,
        nframes: typing.Optional[int] = None,
        tracer: typing.Any = None,
        link_spans: typing.Optional[_shared.LinkSpans] = None,
    ) -> None:
        if tracer is not None:
            if link_spans is not None:
                raise TypeError("pass tracer or link_spans, not both")
            link_spans = _link_spans(tracer)
        super().__init__(nframes, link_spans)
        self.tracer = tracer


__getattr__ = module_getattr(__name__, _shared)
