from collections.abc import Callable
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
import os
import threading
from typing import Any


# The buffer reports trace_api.* health metrics through the telemetry worker when telemetry is on,
# and enabling it would add agent I/O to the benchmark process. Nothing here needs it.
os.environ["DD_INSTRUMENTATION_TELEMETRY_ENABLED"] = "false"
# With the default 20 MiB cap and flush threshold, one pyperf sample enqueues faster than the HTTP
# sink can drain, so writes return BatchFull and every drop logs a warning — the timed region would
# mix successful enqueues with drop-and-log. Both limits sit above what one sample can enqueue; the
# 1 s flush interval keeps draining in the background and writer.stop() drains the rest after the
# timed region.
os.environ["DD_TRACE_WRITER_BUFFER_SIZE_BYTES"] = str(512 << 20)
os.environ["DD_TRACE_WRITER_MAX_PAYLOAD_SIZE_BYTES"] = str(512 << 20)

try:
    from ddtrace._trace.span import Span
    from ddtrace.internal.writer import NativeTraceBuffer
except ImportError:
    # The baseline of a main or release-branch pipeline is the last released ddtrace, which
    # predates the opt-in native trace buffer and has no equivalent to measure in its place.
    # This side of the comparison then contributes no results: leave a SKIPPED marker beside
    # the pyperf output and exit cleanly. combine-results.sh treats the marker as a deliberate
    # skip; without it an empty results directory still fails the job, so a genuinely crashed
    # run stays loud.
    from pathlib import Path
    import sys

    for _i, _arg in enumerate(sys.argv):
        if _arg == "--output" and _i + 1 < len(sys.argv):
            _skip_dir = Path(sys.argv[_i + 1]).parent
            _skip_dir.mkdir(parents=True, exist_ok=True)
            (_skip_dir / "SKIPPED").write_text(
                "NativeTraceBuffer is not available in this ddtrace\n",
            )
            break
    print("trace_buffer: NativeTraceBuffer is not available in this ddtrace, skipping", flush=True)
    raise SystemExit(0)

import bm


class _OkHandler(BaseHTTPRequestHandler):
    """Acknowledge every export so libdatadog's worker never retries or queues a retry."""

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
        # The worker exports from its own thread; request logging on stderr would add noise.
        pass


class TraceBuffer(bm.Scenario):  # type: ignore[misc]
    nspans: int
    nmetastructs: int
    lmetastructs: int

    def _trace(self) -> list[Span]:
        struct_value = {
            "item-%d" % i: {"v": "v" * self.lmetastructs, "seq": ["a", str(i)]} for i in range(self.nmetastructs)
        }
        trace: list[Span] = []
        for i in range(self.nspans):
            span = Span(
                "trace-buffer.span.%d" % i,
                service="bench",
                resource="GET /resource/%d" % i,
                span_type="web",
                parent_id=trace[0].span_id if trace else None,
            )
            span._set_attribute("metric.0", float(i))
            if self.nmetastructs:
                span._set_struct_tag("meta_struct", struct_value)
            span.finish()
            trace.append(span)
        return trace

    def run(self) -> Generator[Callable[[int], None], None, None]:
        # A local sink keeps the write path realistic — the buffer really exports and frees its
        # bytes — without depending on an external agent.
        server = HTTPServer(("127.0.0.1", 0), _OkHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        writer = NativeTraceBuffer("http://127.0.0.1:%d" % server.server_address[1])
        try:
            trace = self._trace()

            def _(loops: int) -> None:
                for _ in range(loops):
                    writer.write(trace)

            yield _
        finally:
            # The drain waits for the export of everything the samples buffered behind the raised
            # limits, which can outlast the default shutdown bound.
            writer.stop(10.0)
            server.shutdown()
            thread.join()
