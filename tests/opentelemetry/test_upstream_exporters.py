import asyncio
from contextlib import contextmanager
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from importlib import import_module
from importlib.metadata import version
import json
import os
from pathlib import Path
from threading import Event
from threading import Thread

import pytest


pytest.importorskip("opentelemetry.sdk")
MANIFEST_PATH = Path(__file__).resolve().parents[2] / "ddtrace/internal/opentelemetry/exporters/upstream.manifest.json"
VENDOR_VERSION = json.loads(MANIFEST_PATH.read_text())["version"]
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
    transport = "grpclib" if protocol == "grpc" else "http"
    module = import_module(f"ddtrace.internal.opentelemetry.exporters.{transport}_{signal[:-1]}_exporter")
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
        monkeypatch.setattr(event, "wait", lambda timeout: False)
        try:
            assert exporter.export(payload).value == 0
        finally:
            exporter.shutdown()
            provider.shutdown()
    assert len(received) == (2 if retry else 1)
    if signal == "metrics":
        metric = received[-1].resource_metrics[0].scope_metrics[0].metrics[0]
        assert metric.name == "requests"
        assert metric.sum.data_points[0].as_int == 2
    else:
        assert received[-1].resource_logs[0].scope_logs[0].log_records[0].body.string_value == "vendor-test"


def test_upstream_exporters_provenance():
    from ddtrace.vendor.otel_exporters.grpc.version import __version__ as grpc_version
    from ddtrace.vendor.otel_exporters.http.version import __version__ as http_version

    root = Path(__file__).resolve().parents[2] / "ddtrace/internal/opentelemetry/exporters"
    manifest = json.loads((root / "upstream.manifest.json").read_text())
    assert http_version == grpc_version == manifest["version"]
    assert len(manifest["commit"]) == 40
    for item in manifest["files"]:
        assert (
            hashlib.sha256(
                (root.parents[2] / "vendor" / "otel_exporters" / item["local_path"]).read_bytes()
            ).hexdigest()
            == item["local_sha256"]
        )


def test_upstream_exporters_explicit_transport_limits():
    from ddtrace.internal.opentelemetry.exporters._adapters.grpc import Compression
    from ddtrace.internal.opentelemetry.exporters._adapters.grpc import insecure_channel

    assert bool(Compression.NoCompression)
    with pytest.raises(NotImplementedError, match="compression"):
        insecure_channel("localhost:4317", compression=Compression.Gzip)
    with pytest.raises(NotImplementedError, match="channel option"):
        insecure_channel("localhost:4317", options=(("grpc.keepalive_time_ms", 1000),))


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

    transport = "grpclib" if protocol == "grpc" else protocol
    module = import_module(f"ddtrace.internal.opentelemetry.exporters.{transport}_log_exporter")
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
    from ddtrace.internal.opentelemetry.exporters._adapters.http import Session

    session = Session()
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


def test_http_failure_is_requests_compatible():
    from ddtrace.internal.opentelemetry.exporters._adapters.http import Session
    from ddtrace.internal.opentelemetry.exporters._adapters.http import exceptions

    session = Session()
    session.close()
    with pytest.raises(exceptions.RequestException):
        session.post("http://localhost:4318", b"")


def test_grpc_shutdown_respects_deadline():
    import time

    from ddtrace.internal.opentelemetry.exporters._adapters.grpc import insecure_channel

    channel = insecure_channel("localhost:4317")
    channel._lock.acquire()
    try:
        start = time.monotonic()
        channel.close(timeout=0.01)
        assert time.monotonic() - start < 0.5
    finally:
        channel._lock.release()
        channel._close_transport()


@pytest.mark.parametrize("mutual_tls", [False, True])
def test_http_custom_trust_and_client_certificate(tmp_path, mutual_tls):
    import ssl

    import trustme

    from ddtrace.internal.opentelemetry.exporters._adapters.http import Session

    ca = trustme.CA()
    server_cert = ca.issue_cert("localhost", "127.0.0.1")
    client_cert = ca.issue_cert("client")
    ca.cert_pem.write_to_path(tmp_path / "ca.pem")
    client_cert.private_key_and_cert_chain_pem.write_to_path(tmp_path / "client.pem")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_cert.configure_cert(context)
    if mutual_tls:
        ca.configure_trust(context)
        context.verify_mode = ssl.CERT_REQUIRED

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    session = Session()
    try:
        response = session.post(
            f"https://localhost:{server.server_port}",
            b"payload",
            timeout=1,
            verify=str(tmp_path / "ca.pem"),
            cert=str(tmp_path / "client.pem") if mutual_tls else None,
        )
        assert response.status_code == 200
    finally:
        session.close()
        server.shutdown()
        thread.join(5)
        server.server_close()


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


@pytest.mark.parametrize("mutual_tls", [False, True])
def test_grpc_custom_trust_and_client_certificate(mutual_tls):
    import ssl

    from opentelemetry._logs import LogRecord
    from opentelemetry.sdk._logs import ReadableLogRecord
    from opentelemetry.sdk.resources import Resource
    import trustme

    from ddtrace.internal.opentelemetry.exporters._adapters.grpc import ssl_channel_credentials
    from ddtrace.internal.opentelemetry.exporters.grpclib_log_exporter import OTLPLogExporter

    ca = trustme.CA()
    server_cert = ca.issue_cert("127.0.0.1")
    client_cert = ca.issue_cert("client")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.set_alpn_protocols(["h2"])
    server_cert.configure_cert(context)
    if mutual_tls:
        ca.configure_trust(context)
        context.verify_mode = ssl.CERT_REQUIRED
    credentials = ssl_channel_credentials(
        ca.cert_pem.bytes(),
        client_cert.private_key_pem.bytes() if mutual_tls else None,
        client_cert.cert_chain_pems[0].bytes() if mutual_tls else None,
    )
    with receiver("grpc", "logs", False, tls=context) as (endpoint, received):
        exporter = OTLPLogExporter(endpoint=endpoint.replace("http:", "https:"), credentials=credentials, timeout=1)
        try:
            assert exporter.export([ReadableLogRecord(LogRecord(body="tls"), Resource.create({}))]).value == 0
        finally:
            exporter.shutdown()
    assert len(received) == 1


@pytest.mark.parametrize("protocol", ["http", "grpc"])
def test_export_after_fork(protocol):
    import subprocess
    import sys
    import textwrap

    transport = "grpclib" if protocol == "grpc" else protocol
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
            from ddtrace.internal.opentelemetry.exporters.{transport}_log_exporter import OTLPLogExporter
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
