import asyncio
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from importlib import import_module
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
import os
import sys
from threading import Event
from threading import Thread
from types import SimpleNamespace

from opentelemetry.version import __version__ as api_version_string
import pytest

from ddtrace.internal.opentelemetry.logs import API_VERSION
from ddtrace.internal.opentelemetry.logs import MINIMUM_SUPPORTED_VERSION


try:
    exporter_version = package_version("opentelemetry-exporter-otlp-proto-common")
    EXPORTER_VERSION = tuple(int(x) for x in exporter_version.split(".")[:3])
except PackageNotFoundError:
    try:
        from opentelemetry.exporter.otlp.proto.http.version import __version__ as exporter_version
    except ImportError:
        EXPORTER_VERSION = (0, 0, 0)
    else:
        EXPORTER_VERSION = tuple(int(x) for x in exporter_version.split(".")[:3])


def create_mock_grpc_server():
    """Create a mock gRPC server for testing OpenTelemetry logs exporter."""
    from grpclib.const import Cardinality
    from grpclib.const import Handler
    from grpclib.server import Server
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceResponse

    method = "/opentelemetry.proto.collector.logs.v1.LogsService/Export"

    class MockLogsService:
        def __init__(self):
            self.received_requests = []

        async def export(self, stream):
            request = await stream.recv_message()
            self.received_requests.append(request)
            await stream.send_message(ExportLogsServiceResponse())

        def __mapping__(self):
            return {
                method: Handler(
                    self.export,
                    Cardinality.UNARY_UNARY,
                    ExportLogsServiceRequest,
                    ExportLogsServiceResponse,
                )
            }

    class MockServer:
        def __init__(self, service):
            self._service = service
            self._started = Event()
            self._error = None

        def start(self):
            self._thread = Thread(target=self._run, daemon=True)
            self._thread.start()
            assert self._started.wait(5), "Timed out starting the mock OTLP gRPC server"
            if self._error is not None:
                raise self._error

        def _run(self):
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._server = Server([self._service], loop=self._loop)
            try:
                self._loop.run_until_complete(self._server.start("127.0.0.1", 4317))
            except Exception as error:
                self._error = error
                self._started.set()
                return
            self._started.set()
            self._loop.run_forever()
            self._server.close()
            self._loop.run_until_complete(self._server.wait_closed())
            self._loop.close()

        def stop(self, timeout):
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout)

    mock_service = MockLogsService()
    return mock_service, MockServer(mock_service)


def create_mock_http_server(port):
    """Create a mock HTTP server for testing OpenTelemetry logs exporter."""
    requests = []

    class MockHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            requests.append((self.path, self.rfile.read(length)))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format_string, *args):
            pass

    server = MockHTTPServer(("127.0.0.1", port), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)

    class MockServer:
        def start(self):
            thread.start()

        def stop(self, timeout):
            server.shutdown()
            server.server_close()
            thread.join(timeout)

    return requests, MockServer()


def decode_logs_request(request_body: bytes):
    """Decode protobuf request body into ExportLogsServiceRequest object."""
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest

    export_request = ExportLogsServiceRequest()
    export_request.ParseFromString(request_body)
    return export_request


def find_log_record_by_message(captured_logs, log_message: str):
    """Find a log record and its resource by matching log message content."""
    for resource_logs in captured_logs.resource_logs:
        for scope_logs in resource_logs.scope_logs:
            for record in scope_logs.log_records:
                if log_message in record.body.string_value:
                    return record, resource_logs.resource
    return None, None


def extract_resource_attributes(log_record, resource) -> dict:
    """Extract resource attributes from log record and resource."""
    attributes = {}

    for attr in resource.attributes:
        if attr.key == "service.name":
            attributes["service"] = attr.value.string_value
        elif attr.key == "deployment.environment.name":
            attributes["env"] = attr.value.string_value
        elif attr.key == "service.version":
            attributes["version"] = attr.value.string_value
        elif attr.key == "host.name":
            attributes["host_name"] = attr.value.string_value

    if log_record:
        attributes["trace_id"] = log_record.trace_id.hex()
        attributes["span_id"] = log_record.span_id.hex()

    return attributes


def extract_log_correlation_attributes(captured_logs, log_message: str) -> dict:
    """Extract log correlation attributes and trace/span IDs from captured logs."""
    log_record, resource = find_log_record_by_message(captured_logs, log_message)
    return extract_resource_attributes(log_record, resource)


@pytest.mark.skipif(API_VERSION >= (1, 15, 0), reason="OpenTelemetry API >= 1.15.0 supports logs collection")
def test_otel_api_version_not_supported(ddtrace_run_python_code_in_subprocess):
    """Test error when OpenTelemetry API version is too old."""
    env = os.environ.copy()
    env["DD_LOGS_OTEL_ENABLED"] = "true"
    stdout, stderr, status, _ = ddtrace_run_python_code_in_subprocess(code="import opentelemetry", env=env)
    assert status == 0, (stdout, stderr)
    assert (
        "OpenTelemetry API requires version 1.15.0 or higher to enable logs collection. "
        f"Found version {api_version_string}. Please upgrade the opentelemetry-api package before "
        "enabling ddtrace OpenTelemetry Logs support.\n"
    ) in stderr.decode()


@pytest.mark.skipif(API_VERSION < (1, 15, 0), reason="OpenTelemetry API >= 1.15.0 supports logs collection")
@pytest.mark.skipif(
    EXPORTER_VERSION != (0, 0, 0), reason="Test requires OpenTelemetry SDK and Exporter to not be installed"
)
def test_otel_exporter_not_installed(ddtrace_run_python_code_in_subprocess):
    """Test error when OpenTelemetry OTLP exporters are not installed."""
    env = os.environ.copy()
    env["DD_LOGS_OTEL_ENABLED"] = "true"
    stdout, stderr, status, _ = ddtrace_run_python_code_in_subprocess(code="import opentelemetry", env=env)
    assert status == 0, (stdout, stderr)

    assert ("Install ddtrace[opentelemetry] before enabling OpenTelemetry Logs support.") in stderr.decode(), (
        f"Expected error message not found in stderr: {stderr.decode()}"
    )


@pytest.mark.skipif(
    EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION,
    reason=f"OpenTelemetry exporter version {MINIMUM_SUPPORTED_VERSION} is required to export logs",
)
@pytest.mark.subprocess(
    ddtrace_run=True,
    env={
        "OTEL_RESOURCE_ATTRIBUTES": "service.name=tag_service,service.version=tag_version,"
        "deployment.environment.name=tag_env"
    },
)
def test_otel_logs_resource_remaps_semantic_tags():
    from ddtrace import config
    from ddtrace.internal.opentelemetry.logs import _build_resource

    assert config.service == "tag_service"
    assert config.version == "tag_version"
    assert config.env == "tag_env"
    assert config.tags == {"env": "tag_env"}
    resource = _build_resource()
    assert resource is not None
    assert resource.attributes["service.name"] == "tag_service"
    assert resource.attributes["service.version"] == "tag_version"
    assert resource.attributes["deployment.environment.name"] == "tag_env"
    assert not {"service", "version", "env", "deployment.environment"} & resource.attributes.keys()


@pytest.mark.skipif(
    EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION,
    reason=f"OpenTelemetry exporter version {MINIMUM_SUPPORTED_VERSION} is required to export logs",
)
@pytest.mark.subprocess(ddtrace_run=True, env={"DD_LOGS_OTEL_ENABLED": "true"})
def test_otel_logs_support_enabled():
    """Test OpenTelemetry logs exporter auto-configuration when DD_LOGS_OTEL_ENABLED is set."""
    from opentelemetry._logs import get_logger_provider

    from ddtrace.internal.opentelemetry.logs import DD_LOGS_PROVIDER_CONFIGURED

    logger_provider = get_logger_provider()
    assert DD_LOGS_PROVIDER_CONFIGURED, (
        f"OpenTelemetry logs exporter should be configured automatically. {logger_provider} configured."
    )


@pytest.mark.skipif(EXPORTER_VERSION < (1, 18, 0), reason="The lightweight gRPC exporter requires OpenTelemetry 1.18")
def test_grpc_protocol_selects_grpclib_exporter():
    from ddtrace.internal.opentelemetry.exporters import get_logs_exporter

    assert get_logs_exporter("grpc").__module__ == "ddtrace.internal.opentelemetry.exporters.grpclib_log_exporter"


@pytest.mark.skipif(EXPORTER_VERSION < (1, 18, 0), reason="The lightweight HTTP exporter requires OpenTelemetry 1.18")
def test_http_protocol_selects_lightweight_exporter():
    from ddtrace.internal.opentelemetry.exporters import get_logs_exporter

    assert get_logs_exporter("http/protobuf").__module__ == "ddtrace.internal.opentelemetry.exporters.http_log_exporter"


@pytest.mark.parametrize("protocol", ["grpc", "http/protobuf"])
def test_exporter_resolution_without_proto_package_returns_none(monkeypatch, protocol):
    from ddtrace.internal.opentelemetry import exporters

    def missing_exporter_version(protocol):
        raise ImportError("OpenTelemetry exporter is not installed")

    monkeypatch.setattr(exporters, "_exporter_version", missing_exporter_version)

    assert exporters.get_logs_exporter(protocol) is None


@pytest.mark.skipif(EXPORTER_VERSION < (1, 18), reason="Test requires the lightweight exporter selection path")
def test_grpc_compression_uses_upstream_exporter(monkeypatch):
    from ddtrace.internal.opentelemetry import exporters

    class UpstreamExporter:
        pass

    imported = []

    def import_exporter(module_name):
        imported.append(module_name)
        return SimpleNamespace(OTLPLogExporter=UpstreamExporter)

    monkeypatch.setattr(exporters.otel_config.exporter, "LOGS_COMPRESSION", "gzip")
    monkeypatch.setattr(exporters, "_exporter_version", lambda protocol: "1.41.0")
    monkeypatch.setattr(exporters, "import_module", import_exporter)

    exporter_class = exporters.get_logs_exporter("grpc")

    assert UpstreamExporter in exporter_class.__mro__
    assert imported == ["opentelemetry.exporter.otlp.proto.grpc._log_exporter"]


@pytest.mark.skipif(EXPORTER_VERSION < (1, 18), reason="Test requires the lightweight exporter selection path")
def test_grpc_proxy_uses_upstream_exporter(monkeypatch):
    from ddtrace.internal.opentelemetry import exporters

    class UpstreamExporter:
        pass

    imported = []

    def import_exporter(module_name):
        imported.append(module_name)
        return SimpleNamespace(OTLPLogExporter=UpstreamExporter)

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "https://collector.example:4317")
    monkeypatch.setattr(exporters, "getproxies", lambda: {"https": "http://proxy.example:8080"})
    monkeypatch.setattr(exporters, "proxy_bypass", lambda host: False)
    monkeypatch.setattr(exporters, "_exporter_version", lambda protocol: "1.41.0")
    monkeypatch.setattr(exporters, "import_module", import_exporter)

    exporter_class = exporters.get_logs_exporter("grpc")

    assert UpstreamExporter in exporter_class.__mro__
    assert imported == ["opentelemetry.exporter.otlp.proto.grpc._log_exporter"]


@pytest.mark.skipif(EXPORTER_VERSION < (1, 18), reason="Test requires the lightweight exporter selection path")
def test_grpc_protocol_without_grpclib_falls_back_to_upstream_exporter(monkeypatch):
    from ddtrace.internal.opentelemetry import exporters

    class UpstreamLogsExporter:
        pass

    monkeypatch.setitem(sys.modules, "ddtrace.internal.opentelemetry.exporters.grpclib_log_exporter", None)
    monkeypatch.setattr(
        exporters,
        "import_module",
        lambda name: SimpleNamespace(OTLPLogExporter=UpstreamLogsExporter),
    )

    exporter = exporters.get_logs_exporter("grpc")
    assert exporter is not None
    assert issubclass(exporter, UpstreamLogsExporter)


@pytest.mark.skipif(EXPORTER_VERSION < (1, 18), reason="Test requires the lightweight exporter selection path")
def test_grpc_protocol_without_grpclib_or_upstream_exporter_returns_none(monkeypatch):
    from ddtrace.internal.opentelemetry import exporters

    def missing_upstream_exporter(name):
        raise ImportError("OpenTelemetry gRPC exporter is not installed")

    monkeypatch.setitem(sys.modules, "ddtrace.internal.opentelemetry.exporters.grpclib_log_exporter", None)
    monkeypatch.setattr(exporters, "import_module", missing_upstream_exporter)

    assert exporters.get_logs_exporter("grpc") is None


@pytest.mark.skipif(
    not MINIMUM_SUPPORTED_VERSION <= EXPORTER_VERSION < (1, 18),
    reason="Test requires the upstream exporter fallback",
)
def test_upstream_exporter_fallback_records_telemetry(monkeypatch):
    try:
        from opentelemetry.sdk._logs.export import LogRecordExportResult as LogExportResult
    except ImportError:
        from opentelemetry.sdk._logs.export import LogExportResult

    from ddtrace.internal.opentelemetry.exporters import exporter_telemetry
    from ddtrace.internal.opentelemetry.exporters import get_logs_exporter

    telemetry = []
    monkeypatch.setattr(
        exporter_telemetry.telemetry_writer,
        "add_count_metric",
        lambda namespace, name, value, tags: telemetry.append((name, value, tags)),
    )

    exporter = get_logs_exporter("grpc")(endpoint="http://127.0.0.1:4317")
    upstream_exporter = next(
        cls for cls in type(exporter).__mro__ if cls.__module__.startswith("opentelemetry.exporter.otlp.")
    )
    monkeypatch.setattr(upstream_exporter, "export", lambda *args, **kwargs: LogExportResult.SUCCESS)
    try:
        assert exporter.export([object(), object()]) is LogExportResult.SUCCESS
    finally:
        exporter.shutdown()

    assert telemetry == [("otel.log_records", 2, (("protocol", "grpc"), ("encoding", "protobuf")))]


@pytest.mark.parametrize(
    ("module_name", "protocol"),
    [
        ("ddtrace.internal.opentelemetry.exporters.grpclib_log_exporter", "grpc"),
        ("ddtrace.internal.opentelemetry.exporters.http_log_exporter", "http"),
    ],
)
@pytest.mark.skipif(EXPORTER_VERSION < (1, 18), reason="The lightweight exporters require OpenTelemetry 1.18")
def test_lightweight_exporter_records_telemetry(monkeypatch, module_name, protocol):
    try:
        from opentelemetry.sdk._logs.export import LogRecordExportResult as LogExportResult
    except ImportError:
        from opentelemetry.sdk._logs.export import LogExportResult

    from ddtrace.internal.opentelemetry.exporters import exporter_telemetry
    from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE

    telemetry = []
    monkeypatch.setattr(
        exporter_telemetry.telemetry_writer,
        "add_count_metric",
        lambda namespace, name, value, tags: telemetry.append((namespace, name, value, tags)),
    )

    module = import_module(module_name)
    monkeypatch.setattr(module, "encode_logs", lambda batch: SimpleNamespace(SerializeToString=lambda: b"payload"))
    exporter = module.OTLPLogExporter(endpoint="http://127.0.0.1:4318")
    monkeypatch.setattr(exporter, "_export", lambda *args, **kwargs: LogExportResult.SUCCESS)
    try:
        assert exporter.export([object(), object()]) is LogExportResult.SUCCESS
    finally:
        exporter.shutdown()

    assert telemetry == [
        (
            TELEMETRY_NAMESPACE.TRACERS,
            "otel.log_records",
            2,
            (("protocol", protocol), ("encoding", "protobuf")),
        )
    ]


@pytest.mark.skipif(
    EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION,
    reason=f"OpenTelemetry exporter version {MINIMUM_SUPPORTED_VERSION} is required to export logs",
)
@pytest.mark.subprocess(
    env={"DD_LOGS_OTEL_ENABLED": "true"},
    err=b"OpenTelemetry Logs exporter was already configured by ddtrace, skipping setup.\n",
)
def test_otel_logs_exporter_configured_twice():
    """Test OpenTelemetry logs exporter handles multiple configuration calls gracefully."""
    from ddtrace.internal.opentelemetry.logs import set_otel_logs_provider

    set_otel_logs_provider()
    set_otel_logs_provider()

    from opentelemetry._logs import get_logger_provider

    from ddtrace.internal.opentelemetry.logs import DD_LOGS_PROVIDER_CONFIGURED

    logger_provider = get_logger_provider()
    assert DD_LOGS_PROVIDER_CONFIGURED, (
        f"OpenTelemetry logs exporter should be configured automatically. {logger_provider} configured."
    )


@pytest.mark.skipif(
    EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION,
    reason=f"OpenTelemetry exporter version {MINIMUM_SUPPORTED_VERSION} is required to export logs",
)
@pytest.mark.subprocess(ddtrace_run=True, parametrize={"DD_LOGS_OTEL_ENABLED": [None, "false"]})
def test_otel_logs_support_not_enabled():
    """Test OpenTelemetry logs exporter is not configured when DD_LOGS_OTEL_ENABLED is not set."""
    from opentelemetry._logs import get_logger_provider

    from ddtrace.internal.opentelemetry.logs import DD_LOGS_PROVIDER_CONFIGURED

    logger_provider = get_logger_provider()
    assert not DD_LOGS_PROVIDER_CONFIGURED, (
        f"OpenTelemetry logs exporter should not be configured automatically. {logger_provider} configured."
    )


@pytest.mark.skipif(
    EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION,
    reason=f"OpenTelemetry exporter version {MINIMUM_SUPPORTED_VERSION} is required to use the HTTP exporter",
)
@pytest.mark.subprocess(
    ddtrace_run=True,
    env={
        "DD_LOGS_OTEL_ENABLED": "true",
        "DD_SERVICE": "ddservice",
        "DD_VERSION": "ddv1",
        "DD_ENV": "ddenv",
        "OTEL_RESOURCE_ATTRIBUTES": "service.name=tag_service,service.version=tag_version,"
        "deployment.environment.name=tag_env",
        "DD_TRACE_REPORT_HOSTNAME": "true",
        "DD_HOSTNAME": "ddhost",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:14318",
    },
    parametrize={"OTEL_EXPORTER_OTLP_PROTOCOL": [None, "", "http/protobuf"]},
    err=None,
)
def test_otel_logs_exporter_auto_configured_http():
    """Test OpenTelemetry logs exporter auto-configuration for HTTP protocol."""
    from logging import getLogger

    from opentelemetry._logs import get_logger_provider

    from tests.opentelemetry.test_logs import create_mock_http_server
    from tests.opentelemetry.test_logs import decode_logs_request
    from tests.opentelemetry.test_logs import extract_log_correlation_attributes

    log = getLogger()
    requests, server = create_mock_http_server(14318)
    try:
        server.start()
        log.error("test_otel_logs_exporter_auto_configured_http")
        logger_provider = get_logger_provider()
        logger_provider.force_flush()
    finally:
        server.stop(2)

    request_body = next((body for path, body in requests if "/v1/logs" in path), None)
    assert request_body is not None, f"Expected an OpenTelemetry logs exporter request, found {requests}"

    captured_logs = decode_logs_request(request_body)
    assert len(captured_logs.resource_logs) > 0, "Expected at least one resource log in the OpenTelemetry logs request"
    assert all(
        attr.key not in {"service", "version", "env", "deployment.environment"}
        for resource_logs in captured_logs.resource_logs
        for attr in resource_logs.resource.attributes
    )

    attributes = extract_log_correlation_attributes(captured_logs, "test_otel_logs_exporter_auto_configured_http")
    assert len(attributes) == 6, f"Expected 6 log correlation attributes but found: {attributes}"
    assert attributes["service"] == "ddservice", (
        f"Expected service.name to be 'ddservice' but found: {attributes['service']}"
    )
    assert attributes["env"] == "ddenv", (
        f"Expected deployment.environment.name to be 'ddenv' but found: {attributes['env']}"
    )
    assert attributes["version"] == "ddv1", f"Expected service.version to be 'ddv1' but found: {attributes['version']}"
    assert attributes["host_name"] == "ddhost", (
        f"Expected host.name to be 'ddhost' but found: {attributes['host_name']}"
    )
    assert attributes["trace_id"] in (
        "00000000000000000000000000000000",
        "",
    ), f"Expected trace_id to be '00000000000000000000000000000000' but found: {attributes['trace_id']}"
    assert attributes["span_id"] in (
        "0000000000000000",
        "",
    ), f"Expected span_id to be '0000000000000000' but found: {attributes['span_id']}"


@pytest.mark.skipif(
    EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION,
    reason=f"OpenTelemetry exporter version {MINIMUM_SUPPORTED_VERSION} is required to use the OTLP Logs exporters",
)
@pytest.mark.subprocess(
    ddtrace_run=True,
    env={
        "DD_LOGS_OTEL_ENABLED": "true",
        "DD_LOGS_INJECTION": "false",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
    },
    err=None,
)
def test_otel_logs_exporter_otlp_protocol_unsupported():
    import opentelemetry._logs  # noqa: F401

    from ddtrace.internal.opentelemetry.logs import DD_LOGS_PROVIDER_CONFIGURED
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert DD_LOGS_PROVIDER_CONFIGURED
    assert otel_config.exporter.LOGS_PROTOCOL == "http/protobuf"


@pytest.mark.skipif(
    EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION,
    reason=f"OpenTelemetry exporter version {MINIMUM_SUPPORTED_VERSION} is required to export logs",
)
@pytest.mark.subprocess(
    ddtrace_run=True,
    env={"DD_LOGS_OTEL_ENABLED": "true", "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"},
    err=None,
)
def test_otel_logs_exporter_auto_configured_grpc():
    """Test OpenTelemetry logs exporter sends data via gRPC to mocked OTLP endpoint."""
    from logging import getLogger

    from opentelemetry._logs import get_logger_provider

    from tests.opentelemetry.test_logs import create_mock_grpc_server

    mock_service, server = create_mock_grpc_server()
    try:
        server.start()
        logger = getLogger()
        logger.error("test_otel_logs_exporter_auto_configured_grpc")

        logger_provider = get_logger_provider()
        logger_provider.force_flush()
    finally:
        server.stop(2)

    assert mock_service.received_requests, "No gRPC Export requests were received by the mock server"

    all_logs = [
        record
        for request in mock_service.received_requests
        for resource_logs in request.resource_logs
        for scope_logs in resource_logs.scope_logs
        for record in scope_logs.log_records
    ]

    assert any(b"test_otel_logs_exporter_auto_configured_grpc" in log.body.string_value.encode() for log in all_logs), (
        "Expected log message not found in exported gRPC payload"
    )


@pytest.mark.skipif(
    EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION,
    reason=f"OpenTelemetry exporter version {MINIMUM_SUPPORTED_VERSION} is required to export logs",
)
@pytest.mark.subprocess(
    ddtrace_run=True,
    env={
        "DD_LOGS_OTEL_ENABLED": "true",
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "grpc",
        "DD_SERVICE": "test_service",
        "DD_VERSION": "1.0",
        "DD_ENV": "test_env",
    },
    parametrize={"DD_LOGS_INJECTION": [None, "true"]},
)
def test_ddtrace_log_injection_otlp_enabled():
    """Test that ddtrace log injection is disabled when OpenTelemetry logs are enabled."""
    from logging import getLogger

    from opentelemetry._logs import get_logger_provider

    from ddtrace import tracer
    from ddtrace.internal.constants import LOG_ATTR_ENV
    from ddtrace.internal.constants import LOG_ATTR_SERVICE
    from ddtrace.internal.constants import LOG_ATTR_SPAN_ID
    from ddtrace.internal.constants import LOG_ATTR_TRACE_ID
    from ddtrace.internal.constants import LOG_ATTR_VERSION
    from tests.opentelemetry.test_logs import create_mock_grpc_server
    from tests.opentelemetry.test_logs import find_log_record_by_message

    log = getLogger()
    mock_service, server = create_mock_grpc_server()

    try:
        server.start()
        with tracer.trace("test_trace"):
            log.error("test_ddtrace_log_correlation")
        logger_provider = get_logger_provider()
        logger_provider.force_flush()
    finally:
        server.stop(2)

    log_record = None
    for request in mock_service.received_requests:
        log_record, _ = find_log_record_by_message(request, "test_ddtrace_log_correlation")
        if log_record:
            break
    else:
        assert False, f"No log record with message 'test_ddtrace_log_correlation' found in the request: {request}"

    ddtrace_attributes = {}
    for attr in log_record.attributes:
        if attr.key in (LOG_ATTR_ENV, LOG_ATTR_SERVICE, LOG_ATTR_VERSION, LOG_ATTR_TRACE_ID, LOG_ATTR_SPAN_ID):
            ddtrace_attributes[attr.key] = attr.value

    assert ddtrace_attributes == {}, (
        f"Log Injection attributes should not be present in the log record: {ddtrace_attributes}"
    )


@pytest.mark.skipif(
    EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION,
    reason=f"OpenTelemetry exporter version {MINIMUM_SUPPORTED_VERSION} is required to export logs",
)
@pytest.mark.subprocess(
    ddtrace_run=True,
    env={
        "DD_LOGS_OTEL_ENABLED": "true",
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "grpc",
        "DD_TRACE_OTEL_ENABLED": None,
        "DD_SERVICE": "test_service",
        "DD_VERSION": "1.0",
        "DD_ENV": "test_env",
        "DD_HOSTNAME": "test_host",
        "DD_TRACE_REPORT_HOSTNAME": "true",
        "OTEL_RESOURCE_ATTRIBUTES": "service.name=test_service2,service.version=2.0,"
        "deployment.environment=test_env2,host.name=test_host2",
    },
)
def test_ddtrace_log_correlation():
    """Test OpenTelemetry logs exporter correlates ddtrace traces with logs."""
    from logging import getLogger
    import os

    from opentelemetry._logs import get_logger_provider

    from ddtrace import tracer
    from tests.opentelemetry.test_logs import create_mock_grpc_server
    from tests.opentelemetry.test_logs import extract_log_correlation_attributes

    otel_context = os.environ.get("OTEL_PYTHON_CONTEXT")
    assert otel_context == "ddcontextvars_context", (
        f"Expected OTEL_PYTHON_CONTEXT to be set to ddcontextvars_context but found: {otel_context}"
    )

    log = getLogger()
    mock_service, server = create_mock_grpc_server()
    try:
        server.start()
        with tracer.trace("test_trace") as span:
            log.error("test_ddtrace_log_correlation")
        logger_provider = get_logger_provider()
        logger_provider.force_flush()
    finally:
        server.stop(2)

    attributes = {}
    for request in mock_service.received_requests:
        attributes = extract_log_correlation_attributes(request, "test_ddtrace_log_correlation")
        if attributes:
            break

    assert len(attributes) == 6, f"All log correlation attributes NOT found attributes: {attributes}"
    assert attributes["service"] == "test_service", (
        f"Expected service.name to be 'test_service' but found: {attributes['service']}"
    )
    assert attributes["env"] == "test_env", (
        f"Expected deployment.environment.name to be 'test_env' but found: {attributes['env']}"
    )
    assert attributes["version"] == "1.0", f"Expected service.version to be '1.0' but found: {attributes['version']}"
    assert attributes["host_name"] == "test_host2", (
        f"Expected host.name to match 'test_host2' but found: {attributes['host_name']}"
    )
    assert int(attributes["trace_id"], 16) == span.trace_id, (
        f"Expected trace_id_hex to be set to {attributes['trace_id']} but found: {span.trace_id}"
    )
    assert int(attributes["span_id"], 16) == span.span_id, (
        f"Expected span_id_hex to be set to {attributes['span_id']} but found: {span.span_id}"
    )


@pytest.mark.skipif(
    EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION,
    reason=f"OpenTelemetry exporter version {MINIMUM_SUPPORTED_VERSION} is required to export logs",
)
@pytest.mark.subprocess(
    ddtrace_run=True,
    env={
        "DD_LOGS_OTEL_ENABLED": "true",
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "grpc",
        "DD_TRACE_OTEL_ENABLED": "true",
        "OTEL_RESOURCE_ATTRIBUTES": "service.name=test_service,service.version=1.0,"
        "deployment.environment=test_env,host.name=test_host",
    },
)
def test_otel_trace_log_correlation():
    """Test OpenTelemetry logs exporter correlates OpenTelemetry traces with logs."""
    from logging import getLogger
    import os

    from opentelemetry import trace
    from opentelemetry._logs import get_logger_provider

    from tests.opentelemetry.test_logs import create_mock_grpc_server
    from tests.opentelemetry.test_logs import extract_log_correlation_attributes

    otel_context = os.environ.get("OTEL_PYTHON_CONTEXT")
    assert otel_context == "ddcontextvars_context", (
        f"Expected OTEL_PYTHON_CONTEXT to be set to ddcontextvars_context but found: {otel_context}"
    )

    log = getLogger()

    mock_service, server = create_mock_grpc_server()
    try:
        server.start()
        oteltracer = trace.get_tracer(__name__)
        with oteltracer.start_as_current_span("test-otel-distributed-trace") as ot_span:
            log.error("test_otel_trace_log_correlation")
        logger_provider = get_logger_provider()
        logger_provider.force_flush()
    finally:
        server.stop(2)

    attributes = {}
    for request in mock_service.received_requests:
        attributes = extract_log_correlation_attributes(request, "test_otel_trace_log_correlation")
        if attributes:
            break

    assert len(attributes) == 6, f"All log correlation attributes NOT found attributes: {attributes}"
    assert attributes["service"] == "test_service", (
        f"Expected service.name to be 'test_service' but found: {attributes['service']}"
    )
    assert attributes["env"] == "test_env", (
        f"Expected deployment.environment.name to be 'test_env' but found: {attributes['env']}"
    )
    assert attributes["version"] == "1.0", f"Expected service.version to be '1.0' but found: {attributes['version']}"
    assert attributes["host_name"] == "test_host", (
        f"Expected host.name to match 'test_host' but found: {attributes['host_name']}"
    )

    span_context = ot_span.get_span_context()
    assert int(attributes["trace_id"], 16) == span_context.trace_id, (
        f"Expected trace_id_hex to be set to {attributes['trace_id']} but found: {span_context.trace_id}"
    )
    assert int(attributes["span_id"], 16) == span_context.span_id, (
        f"Expected span_id_hex to be set to {attributes['span_id']} but found: {span_context.span_id}"
    )


@pytest.mark.skipif(
    EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION,
    reason=f"OpenTelemetry exporter version {MINIMUM_SUPPORTED_VERSION} is required to export logs",
)
@pytest.mark.subprocess(
    ddtrace_run=True, env={"DD_LOGS_OTEL_ENABLED": "true", "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "grpc"}, err=None
)
def test_otel_logs_exporter_excludes_self_telemetry():
    """Test that the OTLP logs handler does not capture the tracer's own telemetry.

    Records emitted by ddtrace's own loggers (``ddtrace.*``) and by the OpenTelemetry
    SDK/exporter loggers (``opentelemetry.*``) must not be captured and exported by the
    OTLP logs handler. Otherwise the exporter's own debug/warning/error log records feed
    back into the export pipeline and create a self-amplifying export loop. Application
    log records must still be captured and exported.
    """
    from logging import getLogger

    from opentelemetry._logs import get_logger_provider

    from tests.opentelemetry.test_logs import create_mock_grpc_server

    mock_service, server = create_mock_grpc_server()
    try:
        server.start()
        # Emulates the tracer's own export-pipeline debug line and the OpenTelemetry
        # exporter's export-failure warning/error logs -- both must be excluded.
        getLogger("ddtrace.internal.opentelemetry.logs").warning("ddtrace_self_telemetry_log_record")
        getLogger("opentelemetry.exporter.otlp").warning("opentelemetry_self_telemetry_log_record")
        getLogger("hpack.hpack").warning("http2_transport_log_record")
        # A normal application log record must still be captured and exported.
        getLogger("my_application_logger").warning("application_log_record")
        get_logger_provider().force_flush()
    finally:
        server.stop(2)

    exported_messages = [
        record.body.string_value
        for request in mock_service.received_requests
        for resource_logs in request.resource_logs
        for scope_logs in resource_logs.scope_logs
        for record in scope_logs.log_records
    ]

    assert any("application_log_record" in message for message in exported_messages), (
        f"Application log record should have been exported but was not found in: {exported_messages}"
    )
    assert not any("ddtrace_self_telemetry_log_record" in message for message in exported_messages), (
        f"ddtrace self-telemetry log record must not be exported but was found in: {exported_messages}"
    )
    assert not any("opentelemetry_self_telemetry_log_record" in message for message in exported_messages), (
        f"OpenTelemetry self-telemetry log record must not be exported but was found in: {exported_messages}"
    )
    assert not any("http2_transport_log_record" in message for message in exported_messages), (
        f"HTTP/2 transport log record must not be exported but was found in: {exported_messages}"
    )


@pytest.mark.skipif(
    EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION,
    reason=f"OpenTelemetry exporter version {MINIMUM_SUPPORTED_VERSION} is required to export logs",
)
@pytest.mark.subprocess(
    ddtrace_run=True, env={"DD_LOGS_OTEL_ENABLED": "true", "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "grpc"}
)
def test_otel_logs_does_not_generate_client_grpc_spans():
    """
    Test that OpenTelemetry grpc logs exporter does not generate client grpc spans.
    """
    from logging import getLogger

    from opentelemetry._logs import get_logger_provider

    from ddtrace import tracer
    from tests.opentelemetry.test_logs import create_mock_grpc_server
    from tests.utils import DummyWriter

    logger = getLogger()
    mock_service, server = create_mock_grpc_server()
    writer = DummyWriter()
    tracer._span_aggregator.writer = writer

    try:
        server.start()
        logger.error("test_otel_logs_grpc")
        get_logger_provider().force_flush()
    finally:
        server.stop(2)

    assert mock_service.received_requests, "Expected gRPC log export requests but received none"
    assert writer.pop_traces() == []


@pytest.mark.skipif(
    EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION,
    reason=f"OpenTelemetry exporter version {MINIMUM_SUPPORTED_VERSION} is required to export logs",
)
@pytest.mark.subprocess(
    ddtrace_run=True,
    env={
        "DD_LOGS_OTEL_ENABLED": "true",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:14319",
    },
)
def test_otel_logs_does_not_generate_client_http_spans():
    """Test that OpenTelemetry http logs exporter does not generate client spans."""
    from logging import getLogger

    from opentelemetry._logs import get_logger_provider

    from ddtrace import tracer
    from tests.opentelemetry.test_logs import create_mock_http_server
    from tests.utils import DummyWriter

    logger = getLogger()
    requests, server = create_mock_http_server(14319)
    writer = DummyWriter()
    tracer._span_aggregator.writer = writer
    try:
        server.start()
        logger.error("test_otel_logs_http")
        get_logger_provider().force_flush()
    finally:
        server.stop(2)

    assert any("/v1/logs" in path for path, _ in requests), f"Expected HTTP log export request, found {requests}"
    assert writer.pop_traces() == []
