import pytest


@pytest.mark.subprocess(
    timeout=15,
    env={
        "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false",
        "DD_REMOTE_CONFIGURATION_ENABLED": "false",
    },
    parametrize={
        "_TEST_NATIVE_SHUTDOWN": ["exporter", "runtime", "runtime_thread"],
        "_TEST_ATEXIT": ["false", "true"],
        "_TEST_BACKGROUND": ["false", "true"],
        "_TEST_FORK": ["false", "true"],
    },
)
def test_native_shutdown_gil_lifetime():
    import atexit
    import gzip
    from http.server import BaseHTTPRequestHandler
    from http.server import ThreadingHTTPServer
    import json
    import os
    import sys
    import threading
    from threading import Event
    from threading import Thread

    import pytest

    if os.environ["_TEST_FORK"] == "true":
        if not hasattr(os, "fork"):
            pytest.skip("fork is unavailable")
        child = os.fork()
        if child:
            _, status = os.waitpid(child, 0)
            assert os.waitstatus_to_exitcode(status) == 0
            raise SystemExit(0)

    from ddtrace.internal._encoding import MsgpackEncoderV04
    from ddtrace.internal.native import SharedRuntime
    from ddtrace.internal.native import TraceExporterBuilder
    from ddtrace.internal.native._native import InternalError
    from ddtrace.internal.native._native import SharedRuntimeError
    from ddtrace.trace import Span

    metrics = []
    background = os.environ["_TEST_BACKGROUND"] == "true"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/v1/metrics":
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                metrics.append(json.loads(body))
                if background:
                    return
                if os.environ["_TEST_NATIVE_SHUTDOWN"] == "exporter":
                    with pytest.raises(RuntimeError, match="borrow"):
                        exporter.debug()
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")
            self.wfile.flush()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    runtime = SharedRuntime()
    exporter = (
        TraceExporterBuilder()
        .set_url(url)
        .set_input_format("v0.4")
        .set_output_format("v0.4")
        .enable_stats(3_600_000_000_000)
        .set_otlp_metrics_endpoint(url + "/v1/metrics")
        .build(runtime)
    )
    span = Span("shutdown-span", service="shutdown-service", span_type="web")
    span.finish()
    encoder = MsgpackEncoderV04(1 << 20, 1 << 20)
    encoder.put([span])
    exporter.send(encoder.encode()[0][0])
    assert not metrics, "The stats bucket must remain buffered until shutdown"

    def native_shutdown(timeout_ms):
        mode = os.environ["_TEST_NATIVE_SHUTDOWN"]
        if mode == "exporter":
            exporter.shutdown(timeout_ms * 1_000_000)
        elif mode == "runtime":
            runtime.shutdown(timeout_ms)
        else:
            runtime.shutdown_in_thread(timeout_ms)

    def shutdown():
        try:
            mode = os.environ["_TEST_NATIVE_SHUTDOWN"]
            if background:
                # A daemon must retain the GIL through return from native shutdown.
                # Prevent a Python thread switch between that return and the assertion.
                sys.setswitchinterval(60)
                error = InternalError if mode == "exporter" else SharedRuntimeError
                with pytest.raises(error, match="Shutdown.*timed out"):
                    native_shutdown(200)
                assert not metrics, "A background shutdown released the GIL"
                return
            native_shutdown(3000)
            assert metrics, "Shutdown did not drain buffered stats"
            metric = metrics[0]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]
            assert metric["name"] == "traces.span.sdk.metrics.duration"
            assert metric["histogram"]["dataPoints"]
            if mode == "exporter":
                exporter.shutdown(3_000_000_000)
                with pytest.raises(ValueError, match="already been consumed"):
                    exporter.send(b"\x90")
            runtime.shutdown(3000)
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()

    if background:
        errors = []
        threading.excepthook = lambda args: errors.append(args.exc_value)
        begin_shutdown = Event()

        def background_shutdown():
            assert begin_shutdown.wait(10)
            shutdown()

        worker = Thread(target=background_shutdown, daemon=True)
        worker.start()

    def run_shutdown():
        if background:
            begin_shutdown.set()
            worker.join(timeout=10)
            assert not worker.is_alive()
            assert not errors, errors
        else:
            shutdown()

    if os.environ["_TEST_ATEXIT"] == "true":
        atexit.register(run_shutdown)
    else:
        run_shutdown()


@pytest.mark.subprocess(
    out="finalized\n",
    timeout=15,
    env={
        "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false",
        "DD_REMOTE_CONFIGURATION_ENABLED": "false",
    },
)
def test_native_shutdown_during_interpreter_finalization():
    import os
    import sys

    from ddtrace.internal.native import SharedRuntime
    from ddtrace.internal.native import TraceExporterBuilder

    runtime = SharedRuntime()
    exporter = TraceExporterBuilder().set_url("http://127.0.0.1:1").build(runtime)

    class Finalizer:
        def __del__(self, runtime=runtime, exporter=exporter, is_finalizing=sys.is_finalizing, write=os.write):
            assert is_finalizing()
            exporter.shutdown(3_000_000_000)
            runtime.shutdown(3000)
            runtime.shutdown_in_thread(3000)
            write(1, b"finalized\n")

    finalizer = Finalizer()
    assert finalizer is not None
