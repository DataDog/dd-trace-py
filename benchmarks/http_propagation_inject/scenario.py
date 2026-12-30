import json

import bm

from ddtrace._trace.context import Context
from ddtrace.propagation import http


class HTTPPropagationInject(bm.Scenario):
    sampling_priority: str
    dd_origin: str
    meta: str
    baggage_items: int
    baggage_unsafe_values: int

    def run(self):
        sampling_priority = None
        if self.sampling_priority != "":
            sampling_priority = int(self.sampling_priority)
        dd_origin = self.dd_origin or None

        meta = None
        if self.meta:
            meta = json.loads(self.meta)

        # Safe keys with a mix of safe and unsafe values. The unsafe ones (space, comma, non-ASCII)
        # exercise the percent-encoding fallback in baggage encoding.
        baggage = {
            f"user.key{i}": f"Acme Corp, Inc; \u00e9{i}" if i < self.baggage_unsafe_values else f"value-{i}-3_abc"
            for i in range(self.baggage_items)
        }

        ctx = Context(
            trace_id=8336172473188639332,
            span_id=6804240797025004118,
            sampling_priority=sampling_priority,
            dd_origin=dd_origin,
            meta=meta,
            baggage=baggage,
        )

        def _(loops):
            for _ in range(loops):
                # Just pass in a new/empty dict, we don't care about the result
                http.HTTPPropagator.inject(ctx, {})

        yield _
