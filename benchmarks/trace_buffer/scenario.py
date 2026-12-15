import atexit
from functools import cache
import gc
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
import os
import threading
import time
from typing import TYPE_CHECKING
from typing import Any

import bm


if TYPE_CHECKING:
    from ddtrace.trace import Span
    from ddtrace.trace import Tracer


class _OkHandler(BaseHTTPRequestHandler):
    """Consume and acknowledge trace exports without a live agent."""

    timeout = 10.0

    def _ok(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def do_PUT(self) -> None:
        self._ok()

    def do_POST(self) -> None:
        self._ok()

    def log_message(self, msg_format: str, *args: Any) -> None:
        # Request logging on stderr would add noise while the trace buffer drains.
        pass


@cache
def _benchmark_tracer(v1: bool) -> "Tracer":
    # Keep the global tracer and its intake alive across pyperf samples in this process.
    server = HTTPServer(("127.0.0.1", 0), _OkHandler)
    os.environ.update(
        DD_TRACE_AGENT_URL="http://127.0.0.1:%d" % server.server_address[1],
        # Older releases ignore these two flags and use their default trace writer, so the v1
        # variants compare the candidate's v1 projection against the baseline's v0.4 path.
        _DD_TRACE_NATIVE_BUFFER_ENABLED="true",
        _DD_TRACE_NATIVE_BUFFER_V1_SPANS="true" if v1 else "false",
        # v0.5 drops meta_struct; both sides should export the structured fields.
        DD_TRACE_API_VERSION="v0.4",
        DD_INSTRUMENTATION_TELEMETRY_ENABLED="false",
        DD_TRACE_STATS_COMPUTATION_ENABLED="false",
        DD_TRACE_PARTIAL_FLUSH_ENABLED="false",
        # Leave the normal background flush interval, but keep the bound above a sample's burst so
        # timing doesn't include dropping traces and logging buffer-full warnings.
        DD_TRACE_WRITER_BUFFER_SIZE_BYTES=str(512 << 20),
        DD_TRACE_WRITER_MAX_PAYLOAD_SIZE_BYTES=str(512 << 20),
    )
    # The public tracer configures its writer on import, including the agent URL.
    from ddtrace.trace import tracer

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    @atexit.register
    def _stop() -> None:
        try:
            tracer.shutdown(timeout=10.0)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    return tracer


class TraceBuffer(bm.Scenario):  # type: ignore[misc]
    nspans: int
    nmetastructs: int
    lmetastructs: int
    v1: bool = False

    def _prepare_trace(self, tracer: "Tracer", struct_value: dict[str, Any]) -> "Span":
        root = tracer.start_span("trace-buffer.span.0", service="bench", resource="GET /resource/0", span_type="web")
        root._set_attribute("metric.0", 0.0)
        if struct_value:
            root._set_struct_tag("meta_struct", struct_value)
        for i in range(1, self.nspans):
            child = tracer.start_span(
                "trace-buffer.span.%d" % i,
                child_of=root,
                service="bench",
                resource="GET /resource/%d" % i,
                span_type="web",
            )
            child._set_attribute("metric.0", float(i))
            if struct_value:
                child._set_struct_tag("meta_struct", struct_value)
            child.finish()
        return root

    def _pyperf(self, loops: int) -> float:
        tracer = _benchmark_tracer(self.v1)
        struct_value = {
            "item-%d" % i: {"v": "v" * self.lmetastructs, "seq": ["a", str(i)]} for i in range(self.nmetastructs)
        }
        elapsed = 0.0
        # Prepare fresh traces in batches to bound the number of unfinished spans and amortize
        # clock reads. Per loop, time only the last span finish: it processes and enqueues one
        # complete trace. Span creation, tagging, child finishes and the final drain are untimed.
        batch_size = 256
        for offset in range(0, loops, batch_size):
            roots = [self._prepare_trace(tracer, struct_value) for _ in range(min(batch_size, loops - offset))]
            # Collect and freeze the GC so a collection cannot land inside the timed finishes.
            gc.collect()
            gc.freeze()
            try:
                start = time.perf_counter()
                for root in roots:
                    root.finish()
                elapsed += time.perf_counter() - start
            finally:
                gc.unfreeze()
        tracer.flush()  # type: ignore[no-untyped-call]
        return elapsed
