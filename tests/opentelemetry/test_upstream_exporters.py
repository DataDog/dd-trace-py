import asyncio
from contextlib import contextmanager
import gzip
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from importlib import import_module
from importlib.metadata import version
import os
import subprocess
import sys
from textwrap import dedent
from threading import Event
from threading import Thread

import pytest


pytest.importorskip("opentelemetry.sdk")
if tuple(map(int, version("opentelemetry-sdk").split(".")[:2])) < (1, 41):
    pytest.skip("The vendored exporters require OpenTelemetry SDK 1.41.1 or later", allow_module_level=True)
pytest.importorskip("grpclib")


@pytest.fixture(autouse=True)
def clean_export_environment(monkeypatch):
    for name in os.environ:
        if name.startswith("OTEL_EXPORTER_OTLP_") or name.lower() in ("http_proxy", "https_proxy", "all_proxy"):
            monkeypatch.delenv(name)


@contextmanager
def receiver(protocol, signal, retry, tls=None):
    module = import_module(f"opentelemetry.proto.collector.{signal}.v1.{signal}_service_pb2")
    title = signal.title()
    request_type = getattr(module, f"Export{title}ServiceRequest")
    response_type = getattr(module, f"Export{title}ServiceResponse")
    received = []
    if protocol == "http":

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if self.headers.get("Content-Encoding") == "gzip":
                    payload = gzip.decompress(payload)
                received.append(request_type.FromString(payload))
                self.send_response(503 if retry and len(received) == 1 else 200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if tls is not None:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1/{signal}", received
        finally:
            server.shutdown()
            thread.join(5)
            server.server_close()
        return
    from google.rpc.error_details_pb2 import RetryInfo
    from grpclib.const import Cardinality
    from grpclib.const import Handler
    from grpclib.const import Status
    from grpclib.exceptions import GRPCError
    from grpclib.server import Server

    route = f"/opentelemetry.proto.collector.{signal}.v1.{title}Service/Export"

    class Service:
        async def export(self, stream):
            received.append(await stream.recv_message())
            if retry and len(received) == 1:
                raise GRPCError(Status.UNAVAILABLE, "retry", details=[RetryInfo()])
            await stream.send_message(response_type())

        def __mapping__(self):
            return {route: Handler(self.export, Cardinality.UNARY_UNARY, request_type, response_type)}

    state = {}
    started = Event()

    def serve():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        server = Server([Service()], loop=loop)
        loop.run_until_complete(server.start("127.0.0.1", 0, ssl=tls))
        state.update(loop=loop, server=server, port=server._server.sockets[0].getsockname()[1])
        started.set()
        loop.run_forever()
        server.close()
        loop.run_until_complete(server.wait_closed())
        loop.close()

    thread = Thread(target=serve, daemon=True)
    thread.start()
    assert started.wait(5)
    try:
        yield f"http://127.0.0.1:{state['port']}", received
    finally:
        state["loop"].call_soon_threadsafe(state["loop"].stop)
        thread.join(5)
        assert not thread.is_alive()


@pytest.mark.parametrize("protocol", ["http", "grpc"])
@pytest.mark.parametrize("signal", ["metrics", "logs"])
@pytest.mark.parametrize("retry", [False, True])
def test_upstream_exporters_send_and_retry(monkeypatch, protocol, signal, retry):
    from opentelemetry._logs import LogRecord
    from opentelemetry.sdk._logs import ReadableLogRecord
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.resources import Resource

    monkeypatch.setitem(__import__("sys").modules, "requests", None)
    monkeypatch.setitem(__import__("sys").modules, "grpc", None)
    module_name = "metric_exporter" if signal == "metrics" else "_log_exporter"
    module = import_module(f"ddtrace.vendor.otel_exporters.{protocol}.{module_name}")
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    provider.get_meter("vendor-test").create_counter("requests").add(2, {"route": "/items"})
    payload = (
        reader.get_metrics_data()
        if signal == "metrics"
        else [ReadableLogRecord(LogRecord(body="vendor-test"), Resource.create({"service.name": "test"}))]
    )
    with receiver(protocol, signal, retry) as (endpoint, received):
        exporter_class = module.OTLPMetricExporter if signal == "metrics" else module.OTLPLogExporter
        exporter = exporter_class(endpoint=endpoint, timeout=2)
        event = (
            exporter._shutdown_is_occuring if (protocol, signal) == ("http", "logs") else exporter._shutdown_in_progress
        )
        waits = []
        monkeypatch.setattr(event, "wait", lambda timeout: waits.append(timeout) or False)
        try:
            assert exporter.export(payload).value == 0
        finally:
            exporter.shutdown()
            provider.shutdown()
    assert len(received) == (2 if retry else 1)
    if protocol == "grpc" and retry:
        assert waits == [0]
    if signal == "metrics":
        metric = received[-1].resource_metrics[0].scope_metrics[0].metrics[0]
        assert metric.name == "requests"
        assert metric.sum.data_points[0].as_int == 2
    else:
        assert received[-1].resource_logs[0].scope_logs[0].log_records[0].body.string_value == "vendor-test"


def test_upstream_exporters_explicit_transport_limits():
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceResponse

    from ddtrace.vendor.otel_exporters.grpc.exporter import Compression
    from ddtrace.vendor.otel_exporters.grpc.exporter import _GRPCClient

    assert bool(Compression.NoCompression)
    with pytest.raises(NotImplementedError, match="compression"):
        _GRPCClient("localhost:4317", ExportLogsServiceResponse, compression=Compression.Gzip)
    with pytest.raises(NotImplementedError, match="channel option"):
        _GRPCClient("localhost:4317", ExportLogsServiceResponse, options=(("grpc.keepalive_time_ms", 1000),))


@pytest.mark.parametrize("protocol", ["http", "grpc"])
def test_upstream_exporters_preserve_batch_splitting(protocol):
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    counter = provider.get_meter("vendor-test").create_counter("requests")
    counter.add(1, {"route": "/one"})
    counter.add(2, {"route": "/two"})
    module = import_module(f"ddtrace.vendor.otel_exporters.{protocol}.metric_exporter")
    with receiver(protocol, "metrics", False) as (endpoint, received):
        exporter = module.OTLPMetricExporter(endpoint=endpoint, max_export_batch_size=1)
        try:
            assert exporter.export(reader.get_metrics_data()).value == 0
        finally:
            exporter.shutdown()
            provider.shutdown()
    assert len(received) == 2
    assert (
        sum(
            len(metric.sum.data_points)
            for request in received
            for resource in request.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
        )
        == 2
    )


def test_upstream_exporters_http_gzip():
    from opentelemetry._logs import LogRecord
    from opentelemetry.sdk._logs import ReadableLogRecord
    from opentelemetry.sdk.resources import Resource

    from ddtrace.vendor.otel_exporters.http import Compression
    from ddtrace.vendor.otel_exporters.http._log_exporter import OTLPLogExporter

    with receiver("http", "logs", False) as (endpoint, received):
        exporter = OTLPLogExporter(endpoint=endpoint, compression=Compression.Gzip)
        try:
            assert exporter.export([ReadableLogRecord(LogRecord(body="compressed"), Resource.create({}))]).value == 0
        finally:
            exporter.shutdown()
    assert received[0].resource_logs[0].scope_logs[0].log_records[0].body.string_value == "compressed"


@pytest.mark.parametrize("protocol", ["http", "grpc"])
def test_exporters_work_inside_asyncio_loop(protocol):
    from opentelemetry._logs import LogRecord
    from opentelemetry.sdk._logs import ReadableLogRecord
    from opentelemetry.sdk.resources import Resource

    module = import_module(f"ddtrace.vendor.otel_exporters.{protocol}._log_exporter")
    with receiver(protocol, "logs", False) as (endpoint, received):

        async def export():
            exporter = module.OTLPLogExporter(endpoint=endpoint)
            try:
                assert exporter.export([ReadableLogRecord(LogRecord(body="async"), Resource.create({}))]).value == 0
            finally:
                exporter.shutdown()

        asyncio.run(export())
    assert len(received) == 1


def test_http_session_pool_and_header_overrides():
    from ddtrace.vendor.otel_exporters.http._common import HTTPTransport

    session = HTTPTransport()
    session.headers.update({"Content-Type": "original"})
    session.headers.update({"content-type": "application/x-protobuf"})
    assert len(session.headers) == 1
    assert session.headers["Content-Type"] == "application/x-protobuf"
    with receiver("http", "logs", False) as (endpoint, received):
        assert session.post(endpoint, b"", timeout=1).ok
        client = next(iter(session._clients.values()))
        assert session.post(endpoint, b"", timeout=1).ok
        assert next(iter(session._clients.values())) is client
    session.close()
    assert not session._clients
    assert len(received) == 2


def test_http_transport_rejects_requests_after_shutdown():
    from ddtrace.vendor.otel_exporters.http._common import HTTPTransport
    from ddtrace.vendor.otel_exporters.http._common import RequestException

    session = HTTPTransport()
    session.close()
    with pytest.raises(RequestException):
        session.post("http://localhost:4318", b"")


def test_grpc_shutdown_respects_deadline():
    import time

    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceResponse

    from ddtrace.vendor.otel_exporters.grpc.exporter import _GRPCClient

    channel = _GRPCClient("localhost:4317", ExportLogsServiceResponse)
    channel._lock.acquire()
    try:
        start = time.monotonic()
        channel.close(timeout=0.01)
        assert time.monotonic() - start < 0.5
    finally:
        channel._lock.release()
        channel._close_transport()


def test_exporters_do_not_require_external_transports():
    from importlib.metadata import PackageNotFoundError
    from importlib.util import find_spec

    if os.environ.get("TEST_SUITE") != "opentelemetry_exporters":
        pytest.skip("The dedicated suite enforces a dependency-free transport environment")
    for distribution, module in (
        ("requests", "requests"),
        ("grpcio", "grpc"),
        ("opentelemetry-exporter-otlp-proto-http", None),
        ("opentelemetry-exporter-otlp-proto-grpc", None),
    ):
        with pytest.raises(PackageNotFoundError):
            version(distribution)
        if module:
            assert find_spec(module) is None


@pytest.mark.parametrize("protocol", ["http", "grpc"])
def test_export_after_fork(protocol):
    import subprocess
    import sys
    import textwrap

    with receiver(protocol, "logs", False) as (endpoint, received):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                textwrap.dedent(f"""
            import os
            from opentelemetry._logs import LogRecord
            from opentelemetry.sdk._logs import ReadableLogRecord
            from opentelemetry.sdk.resources import Resource
            from ddtrace.vendor.otel_exporters.{protocol}._log_exporter import OTLPLogExporter
            exporter = OTLPLogExporter(endpoint={endpoint!r}, timeout=1)
            payload = [ReadableLogRecord(LogRecord(body="fork"), Resource.create({{}}))]
            assert exporter.export(payload).value == 0
            pid = os.fork()
            if pid == 0:
                result = exporter.export(payload).value
                exporter.shutdown()
                os._exit(result)
            _, status = os.waitpid(pid, 0)
            exporter.shutdown()
            assert os.waitstatus_to_exitcode(status) == 0
        """),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
    assert result.returncode == 0, result.stderr
    assert len(received) == 2


@pytest.mark.parametrize("protocol", ["http", "grpc"])
@pytest.mark.parametrize("mutual_tls", [False, True])
def test_exporter_tls(tmp_path, protocol, mutual_tls):
    import ssl

    from opentelemetry._logs import LogRecord
    from opentelemetry.sdk._logs import ReadableLogRecord
    from opentelemetry.sdk.resources import Resource
    import trustme

    from ddtrace.vendor.otel_exporters.grpc.exporter import ssl_channel_credentials

    ca = trustme.CA()
    server_cert = ca.issue_cert("127.0.0.1")
    client_cert = ca.issue_cert("client")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_cert.configure_cert(context)
    if protocol == "grpc":
        context.set_alpn_protocols(["h2"])
    if mutual_tls:
        ca.configure_trust(context)
        context.verify_mode = ssl.CERT_REQUIRED
    if protocol == "http":
        ca.cert_pem.write_to_path(tmp_path / "ca.pem")
        client_cert.private_key_and_cert_chain_pem.write_to_path(tmp_path / "client.pem")
        options = {"certificate_file": str(tmp_path / "ca.pem")}
        if mutual_tls:
            options["client_certificate_file"] = str(tmp_path / "client.pem")
    else:
        options = {
            "credentials": ssl_channel_credentials(
                ca.cert_pem.bytes(),
                client_cert.private_key_pem.bytes() if mutual_tls else None,
                client_cert.cert_chain_pems[0].bytes() if mutual_tls else None,
            )
        }
    module = import_module(f"ddtrace.vendor.otel_exporters.{protocol}._log_exporter")
    with receiver(protocol, "logs", False, tls=context) as (endpoint, received):
        exporter = module.OTLPLogExporter(endpoint=endpoint.replace("http:", "https:"), timeout=1, **options)
        try:
            assert exporter.export([ReadableLogRecord(LogRecord(body="tls"), Resource.create({}))]).value == 0
        finally:
            exporter.shutdown()
    assert len(received) == 1


@pytest.mark.parametrize("signal", ["metric", "log"])
def test_http_configuration_and_shutdown(monkeypatch, signal):
    for name in os.environ:
        if name.startswith("OTEL_EXPORTER_OTLP_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector.example:4318/base/")
    monkeypatch.setenv(f"OTEL_EXPORTER_OTLP_{signal.upper()}S_HEADERS", "api-key=test")
    module_name = "metric_exporter" if signal == "metric" else "_log_exporter"
    module = import_module(f"ddtrace.vendor.otel_exporters.http.{module_name}")
    exporter = getattr(module, f"OTLP{signal.title()}Exporter")()
    try:
        assert exporter._endpoint == f"http://collector.example:4318/base/v1/{signal}s"
        assert exporter._session.headers["api-key"] == "test"
        assert exporter.force_flush() is True
    finally:
        exporter.shutdown()
    assert exporter._session._closed


def test_grpc_channel_initializes_on_its_loop(monkeypatch):
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceResponse

    from ddtrace.vendor.otel_exporters.grpc import exporter as grpc

    original = grpc._Channel

    def create_channel(*args, **kwargs):
        assert asyncio.get_running_loop() is kwargs["loop"]
        return original(*args, **kwargs)

    monkeypatch.setattr(grpc, "_Channel", create_channel)
    channel = grpc._GRPCClient("localhost:4317", ExportLogsServiceResponse)
    channel.close()


@pytest.mark.parametrize(
    "code",
    [
        "import ddtrace",
        "import ddtrace.internal.opentelemetry.exporters",
        "import ddtrace.vendor.otel_exporters.http; import ddtrace.vendor.otel_exporters.grpc",
        "from ddtrace.internal.opentelemetry.logs import set_otel_logs_provider; set_otel_logs_provider()",
        "from ddtrace.internal.opentelemetry.metrics import set_otel_meter_provider; set_otel_meter_provider()",
    ],
)
def test_imports_without_optional_sdk(code):
    script = dedent("""
        import importlib.abc
        import sys

        optional = ("opentelemetry.sdk", "opentelemetry.exporter", "opentelemetry.proto", "grpclib", "grpc", "requests")

        class MissingDependencies(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if any(fullname == name or fullname.startswith(name + ".") for name in optional):
                    raise ModuleNotFoundError(fullname, name=fullname)

        sys.meta_path.insert(0, MissingDependencies())
    """)
    script += code + "\nassert 'opentelemetry.sdk' not in sys.modules\n"
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr.decode()
