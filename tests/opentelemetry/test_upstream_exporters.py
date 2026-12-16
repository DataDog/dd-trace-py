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
import zlib

import pytest


pytest.importorskip("opentelemetry.sdk")
if tuple(map(int, version("opentelemetry-sdk").split(".")[:2])) < (1, 46):
    pytest.skip("The vendored exporters require OpenTelemetry SDK 1.46.1 or later", allow_module_level=True)
pytest.importorskip("grpclib")


@pytest.fixture(autouse=True)
def clean_export_environment(monkeypatch):
    for name in os.environ:
        if name.startswith(("OTEL_EXPORTER_OTLP_", "OTEL_PYTHON_EXPORTER_OTLP_")) or name.lower() in (
            "http_proxy",
            "https_proxy",
            "all_proxy",
            "grpc_proxy",
            "no_proxy",
            "no_grpc_proxy",
        ):
            monkeypatch.delenv(name)


@contextmanager
def receiver(
    protocol,
    signal,
    retry=False,
    retry_status=503,
    tls=None,
    reject=False,
    status=200,
    redirect=None,
    incomplete=False,
    disconnect=False,
    on_request=None,
):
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
                elif self.headers.get("Content-Encoding") == "deflate":
                    payload = zlib.decompress(payload)
                received.append(
                    {
                        "payload": request_type.FromString(payload),
                        "headers": {name.lower(): value for name, value in self.headers.items()},
                        "path": self.path,
                    }
                )
                if on_request is not None:
                    on_request()
                self.send_response(400 if reject else retry_status if retry and len(received) == 1 else status)
                self.send_header("Content-Length", "1" if incomplete else "0")
                if retry:
                    self.send_header("Retry-After", "0")
                if redirect:
                    self.send_header("Location", redirect)
                if incomplete:
                    self.send_header("Connection", "close")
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
            received.append({"payload": await stream.recv_message(), "headers": dict(stream.metadata), "path": route})
            if on_request is not None:
                on_request()
            if disconnect and len(received) == 1:
                stream._stream.connection.close()
                return
            if reject:
                raise GRPCError(Status.INVALID_ARGUMENT, "rejected")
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


def exporter_type(signal, protocol):
    module = "metric_exporter" if signal == "metrics" else "log_exporter"
    name = "OTLPMetricExporter" if signal == "metrics" else "OTLPLogExporter"
    return getattr(import_module(f"ddtrace.vendor.otel_exporters.{protocol}.{module}"), name)


@contextmanager
def export_payload(signal):
    from opentelemetry._logs import LogRecord
    from opentelemetry.sdk._logs import ReadableLogRecord
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.resources import Resource

    resource = Resource.create({"service.name": "exporter-test"})
    if signal == "logs":
        yield [ReadableLogRecord(LogRecord(body="vendor-test"), resource)]
    else:
        reader = InMemoryMetricReader()
        provider = MeterProvider(resource=resource, metric_readers=[reader])
        provider.get_meter("exporter-test").create_counter("requests").add(2, {"route": "/items"})
        try:
            yield reader.get_metrics_data()
        finally:
            provider.shutdown()


def assert_exported(request, signal):
    if signal == "metrics":
        resource = request["payload"].resource_metrics[0]
        metric = resource.scope_metrics[0].metrics[0]
        assert metric.name == "requests"
        assert metric.sum.data_points[0].as_int == 2
    else:
        resource = request["payload"].resource_logs[0]
        assert resource.scope_logs[0].log_records[0].body.string_value == "vendor-test"
    attributes = {item.key: item.value.string_value for item in resource.resource.attributes}
    assert attributes["service.name"] == "exporter-test"


@pytest.mark.parametrize("protocol", ["http", "grpc"])
@pytest.mark.parametrize("signal", ["metrics", "logs"])
@pytest.mark.parametrize("outcome", ["success", "retry", "reject", "disconnect"])
def test_export_payload_and_result(monkeypatch, protocol, signal, outcome):
    if outcome == "disconnect" and protocol != "grpc":
        pytest.skip("gRPC reconnects after a collector closes the connection")
    with receiver(
        protocol, signal, retry=outcome == "retry", reject=outcome == "reject", disconnect=outcome == "disconnect"
    ) as (endpoint, received):
        if protocol == "grpc":
            endpoint = endpoint.replace("127.0.0.1", "localhost")
        monkeypatch.setenv(f"OTEL_EXPORTER_OTLP_{signal.upper()}_ENDPOINT", endpoint)
        monkeypatch.setenv(f"OTEL_EXPORTER_OTLP_{signal.upper()}_HEADERS", "x-exporter-test=configured")
        with export_payload(signal) as payload:
            exporter = exporter_type(signal, protocol)(timeout=5)
            try:
                assert exporter.export(payload).name == ("FAILURE" if outcome == "reject" else "SUCCESS")
            finally:
                exporter.shutdown()
            assert exporter.export(payload).name == "FAILURE"
    assert len(received) == (2 if outcome in ("retry", "disconnect") else 1)
    assert_exported(received[-1], signal)
    assert received[-1]["headers"]["x-exporter-test"] == "configured"
    if protocol == "http":
        assert received[-1]["path"] == f"/v1/{signal}"


@pytest.mark.parametrize("signal", ["metrics", "logs"])
@pytest.mark.parametrize("max_request_size", [1, 0])
def test_http_request_size_limit(signal, max_request_size):
    with receiver("http", signal) as (endpoint, received), export_payload(signal) as payload:
        exporter = exporter_type(signal, "http")(endpoint=endpoint, max_request_size=max_request_size)
        try:
            assert exporter.export(payload).name == ("FAILURE" if max_request_size else "SUCCESS")
        finally:
            exporter.shutdown()
    assert len(received) == (0 if max_request_size else 1)
    if received:
        assert_exported(received[0], signal)


@pytest.mark.parametrize("signal", ["metrics", "logs"])
def test_http_rate_limit_retry(signal):
    with (
        receiver("http", signal, retry=True, retry_status=429) as (endpoint, received),
        export_payload(signal) as payload,
    ):
        exporter = exporter_type(signal, "http")(endpoint=endpoint, timeout=5)
        try:
            assert exporter.export(payload).name == "SUCCESS"
        finally:
            exporter.shutdown()
    assert len(received) == 2
    assert_exported(received[-1], signal)


def test_http_unlimited_timeout():
    def delay_first_response():
        if len(received) == 1:
            Event().wait(2.3)

    with (
        receiver("http", "logs", on_request=delay_first_response) as (endpoint, received),
        export_payload("logs") as payload,
    ):
        exporter = exporter_type("logs", "http")(endpoint=endpoint, timeout=float("inf"))
        try:
            assert exporter.export(payload).name == "SUCCESS"
        finally:
            exporter.shutdown()
    assert len(received) == 1
    assert_exported(received[0], "logs")


@pytest.mark.parametrize("trusted", [False, True])
def test_http_session_uses_exporter_tls_settings(tmp_path, trusted):
    import ssl

    import trustme

    from ddtrace.vendor.otel_exporters.http._transport import HTTPTransport

    ca = trustme.CA()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("127.0.0.1").configure_cert(context)
    ca.configure_trust(context)
    context.verify_mode = ssl.CERT_REQUIRED
    (ca if trusted else trustme.CA()).cert_pem.write_to_path(tmp_path / "ca.pem")
    client = ca.issue_cert("exporter-test")
    client.cert_chain_pems[0].write_to_path(tmp_path / "client.pem")
    client.private_key_pem.write_to_path(tmp_path / "client.key")
    with receiver("http", "logs", tls=context) as (endpoint, received), export_payload("logs") as payload:
        exporter = exporter_type("logs", "http")(
            endpoint=endpoint.replace("http:", "https:"),
            certificate_file=str(tmp_path / "ca.pem"),
            client_certificate_file=str(tmp_path / "client.pem"),
            client_key_file=str(tmp_path / "client.key"),
            session=HTTPTransport(verify=False),
            timeout=2 if trusted else 0.1,
        )
        try:
            assert exporter.export(payload).name == ("SUCCESS" if trusted else "FAILURE")
        finally:
            exporter.shutdown()
    assert len(received) == int(trusted)
    if received:
        assert_exported(received[0], "logs")


@pytest.mark.parametrize("protocol", ["http", "grpc"])
def test_sdk_log_provider_flush_and_shutdown(protocol):
    from opentelemetry._logs import LogRecord
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import SimpleLogRecordProcessor
    from opentelemetry.sdk.resources import Resource

    with receiver(protocol, "logs") as (endpoint, received):
        exporter = exporter_type("logs", protocol)(endpoint=endpoint, timeout=2)
        provider = LoggerProvider(resource=Resource.create({"service.name": "exporter-test"}), shutdown_on_exit=False)
        provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
        try:
            provider.get_logger("application").emit(LogRecord(body="vendor-test"))
            assert provider.force_flush()
        finally:
            provider.shutdown()
    assert len(received) == 1
    assert_exported(received[0], "logs")


@pytest.mark.parametrize("protocol", ["http", "grpc"])
def test_metric_batching_preserves_data(protocol):
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    counter = provider.get_meter("exporter-test").create_counter("requests")
    counter.add(1, {"route": "/one"})
    counter.add(2, {"route": "/two"})
    with receiver(protocol, "metrics") as (endpoint, received):
        exporter = exporter_type("metrics", protocol)(endpoint=endpoint, max_export_batch_size=1)
        try:
            assert exporter.export(reader.get_metrics_data()).name == "SUCCESS"
        finally:
            exporter.shutdown()
            provider.shutdown()
    points = [
        point
        for request in received
        for resource in request["payload"].resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        for point in metric.sum.data_points
    ]
    assert len(received) == 2
    assert sorted(point.as_int for point in points) == [1, 2]


@pytest.mark.parametrize("signal", ["metrics", "logs"])
@pytest.mark.parametrize("compression", ["gzip", "deflate"])
def test_http_compression_preserves_data(signal, compression):
    from ddtrace.vendor.otel_exporters.http import Compression

    with receiver("http", signal) as (endpoint, received), export_payload(signal) as payload:
        exporter = exporter_type(signal, "http")(endpoint=endpoint, compression=Compression(compression))
        try:
            assert exporter.export(payload).name == "SUCCESS"
        finally:
            exporter.shutdown()
    assert received[0]["headers"]["content-encoding"] == compression
    assert_exported(received[0], signal)


@pytest.mark.parametrize("protocol", ["http", "grpc"])
def test_export_with_and_without_a_running_event_loop(protocol):
    with receiver(protocol, "logs") as (endpoint, received), export_payload("logs") as payload:

        def send():
            exporter = exporter_type("logs", protocol)(endpoint=endpoint)
            try:
                assert exporter.export(payload).name == "SUCCESS"
            finally:
                exporter.shutdown()

        async def send_async():
            exporter = exporter_type("logs", protocol)(endpoint=endpoint)
            try:
                assert exporter.export(payload).name == ("FAILURE" if protocol == "grpc" else "SUCCESS")
            finally:
                exporter.shutdown()
            await asyncio.to_thread(send)

        asyncio.run(send_async())
        send()
    assert len(received) == (2 if protocol == "grpc" else 3)
    for request in received:
        assert_exported(request, "logs")


@pytest.mark.parametrize("protocol", ["http", "grpc"])
def test_export_after_fork(protocol):
    with receiver(protocol, "logs") as (endpoint, received):
        code = dedent(f"""
            import os
            from tests.opentelemetry.test_upstream_exporters import exporter_type, export_payload

            with export_payload("logs") as payload:
                exporter = exporter_type("logs", {protocol!r})(endpoint={endpoint!r}, timeout=1)
                assert exporter.export(payload).name == "SUCCESS"
                pid = os.fork()
                if pid == 0:
                    result = exporter.export(payload).name
                    exporter.shutdown()
                    os._exit(0 if result == "SUCCESS" else 1)
                _, status = os.waitpid(pid, 0)
                exporter.shutdown()
                assert os.waitstatus_to_exitcode(status) == 0
        """)
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr.decode()
    assert len(received) == 2
    for request in received:
        assert_exported(request, "logs")


@pytest.mark.parametrize("protocol", ["http", "grpc"])
@pytest.mark.parametrize("mutual_tls", [False, True])
@pytest.mark.parametrize("pem_prefix", [b"", b"\n", b"# Trusted roots\n\n"])
def test_tls_export(tmp_path, monkeypatch, protocol, mutual_tls, pem_prefix):
    import ssl

    import trustme

    ca = trustme.CA()
    server_cert = ca.issue_cert("127.0.0.1")
    client_cert = ca.issue_cert("client")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_cert.configure_cert(context)
    if protocol == "grpc":
        context.set_alpn_protocols(["h2"])
    ca.cert_pem.write_to_path(tmp_path / "ca.pem")
    (tmp_path / "ca.pem").write_bytes(pem_prefix + (tmp_path / "ca.pem").read_bytes())
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_CERTIFICATE", str(tmp_path / "ca.pem"))
    if mutual_tls:
        ca.configure_trust(context)
        context.verify_mode = ssl.CERT_REQUIRED
        client_cert.cert_chain_pems[0].write_to_path(tmp_path / "client.pem")
        client_cert.private_key_pem.write_to_path(tmp_path / "client.key")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE", str(tmp_path / "client.pem"))
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_CLIENT_KEY", str(tmp_path / "client.key"))
    with receiver(protocol, "logs", tls=context) as (endpoint, received), export_payload("logs") as payload:
        exporter = exporter_type("logs", protocol)(endpoint=endpoint.replace("http:", "https:"), timeout=2)
        try:
            assert exporter.export(payload).name == "SUCCESS"
        finally:
            exporter.shutdown()
    assert len(received) == 1
    assert_exported(received[0], "logs")


@pytest.mark.parametrize("signal", ["metrics", "logs"])
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_http_tls_redirects_fail_without_forwarding_credentials(tmp_path, monkeypatch, signal, status):
    import ssl

    import trustme

    ca = trustme.CA()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("127.0.0.1").configure_cert(context)
    ca.cert_pem.write_to_path(tmp_path / "ca.pem")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_CERTIFICATE", str(tmp_path / "ca.pem"))
    with receiver("http", signal) as (destination, forwarded):
        with receiver("http", signal, tls=context, status=status, redirect=destination) as (endpoint, received):
            with export_payload(signal) as payload:
                exporter = exporter_type(signal, "http")(
                    endpoint=endpoint.replace("http:", "https:"), headers={"Authorization": "secret"}, timeout=1
                )
                try:
                    assert exporter.export(payload).name == "FAILURE"
                finally:
                    exporter.shutdown()
    assert len(received) == 1
    assert not forwarded


@pytest.mark.parametrize("signal", ["metrics", "logs"])
def test_http_incomplete_response_returns_failure(tmp_path, monkeypatch, signal):
    import trustme

    trustme.CA().cert_pem.write_to_path(tmp_path / "ca.pem")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_CERTIFICATE", str(tmp_path / "ca.pem"))
    with receiver("http", signal, incomplete=True) as (endpoint, received), export_payload(signal) as payload:
        exporter = exporter_type(signal, "http")(endpoint=endpoint, timeout=0.01)
        try:
            assert exporter.export(payload).name == "FAILURE"
        finally:
            exporter.shutdown()
    assert received


def test_grpc_dns_timeouts_bound_work_and_recover(monkeypatch):
    from threading import Lock
    from time import monotonic

    from ddtrace.vendor.otel_exporters.grpc import exporter as transport

    resolve = transport.socket.getaddrinfo
    release = Event()
    calls = []
    lock = Lock()

    def stalled_dns(host, port, **kwargs):
        with lock:
            calls.append(host)
        release.wait(5)
        return resolve("127.0.0.1", port, **kwargs)

    with receiver("grpc", "logs") as (endpoint, received), export_payload("logs") as payload:
        endpoint = endpoint.replace("127.0.0.1", "collector.invalid")
        monkeypatch.setattr(transport.socket, "getaddrinfo", stalled_dns)
        exporter = exporter_type("logs", "grpc")(endpoint=endpoint, timeout=0.02)
        started = monotonic()
        try:
            for _ in range(12):
                assert exporter.export(payload).name == "FAILURE"
                assert monotonic() - started < 2
            assert 0 < len(calls) < 12
        finally:
            release.set()
            exporter.shutdown()
        recovered = exporter_type("logs", "grpc")(endpoint=endpoint, timeout=3)
        try:
            assert recovered.export(payload).name == "SUCCESS"
        finally:
            recovered.shutdown()
    assert len(received) == 1
    assert_exported(received[0], "logs")


def test_grpc_tls_shutdown_releases_sockets(tmp_path, monkeypatch):
    import ssl

    import trustme

    ca = trustme.CA()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("127.0.0.1").configure_cert(context)
    context.set_alpn_protocols(["h2"])
    ca.cert_pem.write_to_path(tmp_path / "ca.pem")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_CERTIFICATE", str(tmp_path / "ca.pem"))
    with receiver("grpc", "logs", tls=context) as (endpoint, received):
        code = dedent(f"""
            import asyncio
            import gc
            import os
            import stat
            from tests.opentelemetry.test_upstream_exporters import exporter_type, export_payload

            def sockets():
                count = 0
                for fd in os.listdir('/dev/fd'):
                    try:
                        count += stat.S_ISSOCK(os.fstat(int(fd)).st_mode)
                    except OSError:
                        pass
                return count

            with export_payload("logs") as payload:
                def send():
                    exporter = exporter_type("logs", "grpc")(endpoint={endpoint.replace("http:", "https:")!r})
                    try:
                        assert exporter.export(payload).name == "SUCCESS"
                    finally:
                        async def close():
                            exporter.shutdown(timeout_millis=1000)

                        asyncio.run(close())

                send()
                gc.collect()
                before = sockets()
                gc.disable()
                for _ in range(8):
                    send()
                assert sockets() <= before, (before, sockets())
        """)
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr.decode()
    assert len(received) == 9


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


@pytest.mark.parametrize(
    "grpc_exclusion, http_exclusion, direct",
    [
        ("127.0.0.1", "", True),
        ("127.0.0.0/8", "", True),
        ("other.example, 127.0.0.1", "", True),
        (None, "127.0.0.1", True),
        ("", "127.0.0.1", False),
        ("other.example", "127.0.0.1", False),
        ("{authority}", "", False),
        ("*", "", False),
        (None, "*", False),
    ],
)
def test_grpc_proxy_exclusions(monkeypatch, grpc_exclusion, http_exclusion, direct):
    monkeypatch.setenv("grpc_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("no_proxy", http_exclusion)
    with receiver("grpc", "logs") as (endpoint, received), export_payload("logs") as payload:
        if grpc_exclusion is not None:
            monkeypatch.setenv("no_grpc_proxy", grpc_exclusion.replace("{authority}", endpoint.split("://", 1)[-1]))
        if not direct:
            with pytest.raises(NotImplementedError, match="proxies"):
                exporter_type("logs", "grpc")(endpoint=endpoint)
            return
        exporter = exporter_type("logs", "grpc")(endpoint=endpoint)
        try:
            assert exporter.export(payload).name == "SUCCESS"
        finally:
            exporter.shutdown()
    assert len(received) == 1
    assert_exported(received[0], "logs")


@pytest.mark.parametrize(
    "export_in_child, tls, handshake_pending",
    [
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (True, True, False),
        (False, True, True),
    ],
)
def test_grpc_fork_disposes_inherited_connection(tmp_path, monkeypatch, export_in_child, tls, handshake_pending):
    import ssl

    import trustme

    started = tmp_path / "handshake-started"
    released = tmp_path / "handshake-released"
    context = None
    if tls:
        ca = trustme.CA()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ca.issue_cert("127.0.0.1").configure_cert(context)
        context.set_alpn_protocols(["h2"])
        if handshake_pending:

            def pause_handshake(*args):
                from time import monotonic

                started.touch()
                deadline = monotonic() + 10
                while not released.exists():
                    assert monotonic() < deadline, "Timed out waiting for fork"
                    Event().wait(0.01)

            context.sni_callback = pause_handshake
        ca.cert_pem.write_to_path(tmp_path / "ca.pem")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_CERTIFICATE", str(tmp_path / "ca.pem"))
    with receiver("grpc", "logs", tls=context) as (endpoint, received):
        if tls:
            endpoint = endpoint.replace("http:", "https:")
        code = dedent(f"""
            import gc
            import os
            import socket
            import stat
            from pathlib import Path
            from threading import Event, Thread
            from time import monotonic
            from urllib.parse import urlparse
            from tests.opentelemetry.test_upstream_exporters import exporter_type, export_payload

            endpoint = {endpoint!r}
            port = urlparse(endpoint).port

            def connections():
                count = 0
                for fd in os.listdir('/dev/fd'):
                    try:
                        if not stat.S_ISSOCK(os.fstat(int(fd)).st_mode):
                            continue
                        connection = socket.socket(fileno=int(fd))
                    except OSError:
                        continue
                    try:
                        peer = connection.getpeername()
                        count += isinstance(peer, tuple) and peer[1] == port
                    except OSError:
                        pass
                    finally:
                        connection.detach()
                return count

            with export_payload("logs") as payload:
                exporter = exporter_type("logs", "grpc")(endpoint=endpoint, timeout=2)
                results = []
                if {handshake_pending!r}:
                    worker = Thread(target=lambda: results.append(exporter.export(payload).name), daemon=True)
                    worker.start()
                    deadline = monotonic() + 5
                    while not Path({str(started)!r}).exists():
                        assert monotonic() < deadline, "TLS handshake did not start"
                        Event().wait(0.01)
                else:
                    assert exporter.export(payload).name == "SUCCESS"
                gc.disable()
                pid = os.fork()
                if pid == 0:
                    try:
                        assert connections() == 0
                        with open({str(tmp_path / "child-output")!r}, "wb") as unrelated:
                            if {export_in_child!r}:
                                assert exporter.export(payload).name == "SUCCESS"
                            exporter.shutdown()
                            assert connections() == 0
                            unrelated.write(b"still open")
                            unrelated.flush()
                    except BaseException:
                        import traceback
                        traceback.print_exc()
                        os._exit(1)
                    os._exit(0)
                if {handshake_pending!r}:
                    Path({str(released)!r}).touch()
                _, status = os.waitpid(pid, 0)
                if {handshake_pending!r}:
                    worker.join(5)
                    assert not worker.is_alive()
                    assert results == ["SUCCESS"], results
                assert os.waitstatus_to_exitcode(status) == 0
                assert exporter.export(payload).name == "SUCCESS"
                exporter.shutdown()
        """)
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr.decode()
    assert len(received) == (3 if export_in_child else 2)
    for request in received:
        assert_exported(request, "logs")


def test_grpc_metric_reader_shutdown_honors_budget():
    from time import monotonic

    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

    entered = Event()
    release = Event()

    def hold_response():
        entered.set()
        release.wait(5)

    with receiver("grpc", "metrics", on_request=hold_response) as (endpoint, received):
        exporter = exporter_type("metrics", "grpc")(endpoint=endpoint, timeout=5)
        reader = PeriodicExportingMetricReader(exporter, export_interval_millis=float("inf"))
        provider = MeterProvider(metric_readers=[reader])
        provider.get_meter("exporter-test").create_counter("requests").add(2)
        thread = Thread(target=reader.collect)
        thread.start()
        try:
            assert entered.wait(5)
            started = monotonic()
            reader.shutdown(timeout_millis=50)
            assert monotonic() - started < 1
        finally:
            release.set()
            thread.join(5)
            provider.shutdown()
        assert not thread.is_alive()
    assert len(received) == 1
    assert received[0]["payload"].resource_metrics[0].scope_metrics[0].metrics[0].sum.data_points[0].as_int == 2


def test_grpc_metric_force_flush_offloaded_from_asyncio(monkeypatch):
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE", "DELTA")
    with receiver("grpc", "metrics") as (endpoint, received):
        exporter = exporter_type("metrics", "grpc")(endpoint=endpoint)
        reader = PeriodicExportingMetricReader(exporter, export_interval_millis=float("inf"))
        provider = MeterProvider(resource=Resource.create({"service.name": "exporter-test"}), metric_readers=[reader])
        provider.get_meter("exporter-test").create_counter("requests").add(2)

        async def flush():
            try:
                assert await asyncio.to_thread(provider.force_flush)
            finally:
                await asyncio.to_thread(provider.shutdown)

        asyncio.run(flush())
    assert len(received) == 1
    assert_exported(received[0], "metrics")


@pytest.mark.parametrize(
    "settings",
    [
        {"grpc_proxy": "", "https_proxy": "http://127.0.0.1:9"},
        {"HTTP_PROXY": "http://127.0.0.1:9"},
        {"all_proxy": "http://127.0.0.1:9"},
        {"grpc_proxy": "https://127.0.0.1:9"},
    ],
)
def test_grpc_proxy_settings_ignored_by_upstream(monkeypatch, settings):
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    with receiver("grpc", "logs") as (endpoint, received), export_payload("logs") as payload:
        exporter = exporter_type("logs", "grpc")(endpoint=endpoint)
        try:
            assert exporter.export(payload).name == "SUCCESS"
        finally:
            exporter.shutdown()
    assert len(received) == 1
    assert_exported(received[0], "logs")


@pytest.mark.parametrize(
    "target, exclusion, required",
    [
        ("http://collector.example.com:4317", "collector.example.com", False),
        ("collector.example.com:4317", "example.com", False),
        ("collector.EXAMPLE.com:4317", " .EXAMPLE.COM ", False),
        ("notexample.com:4317", "example.com", True),
        ("other.invalid:4317", "example.com", True),
    ],
)
def test_grpc_proxy_hostname_exclusions(monkeypatch, target, exclusion, required):
    from ddtrace.vendor.otel_exporters.grpc import grpc_proxy_required

    monkeypatch.setenv("grpc_proxy", "http://proxy.example:8080")
    monkeypatch.setenv("no_grpc_proxy", exclusion)
    assert grpc_proxy_required(target) is required


@pytest.mark.parametrize("protocol", ["http", "grpc"])
@pytest.mark.parametrize("tls", [False, True])
@pytest.mark.parametrize("patch_first", [False, True])
def test_export_connections_are_not_instrumented(tmp_path, monkeypatch, protocol, tls, patch_first):
    import ssl

    import trustme

    context = None
    if tls:
        ca = trustme.CA()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ca.issue_cert("127.0.0.1").configure_cert(context)
        context.set_alpn_protocols(["h2"])
        ca.cert_pem.write_to_path(tmp_path / "ca.pem")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_CERTIFICATE", str(tmp_path / "ca.pem"))
    with receiver(protocol, "logs", tls=context) as (endpoint, received):
        if tls:
            endpoint = endpoint.replace("http:", "https:")
        code = dedent(f"""
            from ddtrace import patch
            from ddtrace.trace import tracer
            from ddtrace._trace.processor import TraceProcessor
            from ddtrace.internal import core
            from tests.opentelemetry.test_upstream_exporters import exporter_type, export_payload

            if {patch_first!r}:
                patch(httplib=True, asyncio=True)
            exporter = exporter_type("logs", {protocol!r})(endpoint={endpoint!r}, timeout=2)
            if not {patch_first!r}:
                patch(httplib=True, asyncio=True)
            spans = []
            tasks = []

            class Capture(TraceProcessor):
                def process_trace(self, trace):
                    spans.extend(span.name for span in trace)
                    return None

            tracer.configure(trace_processors=[Capture()])
            core.on("asyncio.create_task", lambda *args: tasks.append(True))
            with export_payload("logs") as payload:
                with tracer.trace("application"):
                    assert exporter.export(payload).name == "SUCCESS"
                exporter.shutdown()
            assert spans == ["application"], spans
            assert tasks == [], tasks

            import asyncio
            asyncio.run(asyncio.sleep(0))
            assert tasks, "Application asyncio instrumentation was disabled"
            if {protocol!r} == "http":
                import http.client
                import ssl
                from urllib.parse import urlsplit
                target = urlsplit({endpoint!r})
                if target.scheme == "https":
                    context = ssl.create_default_context(cafile={str(tmp_path / "ca.pem")!r})
                    client = http.client.HTTPSConnection(target.netloc, context=context, timeout=2)
                else:
                    client = http.client.HTTPConnection(target.netloc, timeout=2)
                client.request("GET", "/application")
                client.getresponse().read()
                client.close()
                assert spans == ["application", "http.client.request"], spans
        """)
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            timeout=20,
            env=dict(os.environ, DD_TRACE_ENABLED="true", DD_INSTRUMENTATION_TELEMETRY_ENABLED="false"),
        )
    assert result.returncode == 0, result.stderr.decode()
    assert len(received) == 1
    assert_exported(received[0], "logs")
    headers = {key.lower() for key in received[0]["headers"]}
    assert not headers.intersection({"traceparent", "tracestate", "x-datadog-trace-id", "x-datadog-parent-id"})
