from contextlib import contextmanager
from importlib.util import find_spec
import os
from unittest.mock import Mock
from unittest.mock import patch

from opentelemetry.version import __version__ as api_version_string
import pytest

from ddtrace.internal.opentelemetry.logs import API_VERSION
from ddtrace.internal.opentelemetry.logs import MINIMUM_SUPPORTED_VERSION


try:
    from opentelemetry.exporter.otlp.version import __version__ as exporter_version

    EXPORTER_VERSION = tuple(int(x) for x in exporter_version.split(".")[:3])
except ImportError:
    EXPORTER_VERSION = (0, 0, 0)


@contextmanager
def mock_otlp_http_request():
    response = Mock(status=200, status_code=200, data=b"", content=b"", headers={}, reason="OK")
    mock_request = Mock(return_value=response)
    with (
        patch("requests.sessions.Session.request", new=mock_request),
        patch("urllib3.poolmanager.PoolManager.request", new=mock_request),
    ):
        yield mock_request


def get_otlp_http_request(call):
    method = call.kwargs.get("method", call.args[0] if call.args else None)
    url = call.kwargs.get("url", call.args[1] if len(call.args) > 1 else None)
    return method, url, call.kwargs.get("body", call.kwargs.get("data"))


def create_mock_grpc_server():
    """Create a mock gRPC server for testing OpenTelemetry logs exporter."""
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2_grpc import LogsServiceServicer
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2_grpc import add_LogsServiceServicer_to_server

    from tests.opentelemetry.utils import create_grpc_server

    class MockLogsService(LogsServiceServicer):
        def __init__(self):
            self.received_requests = []

        def Export(self, request, context):
            from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceResponse

            self.received_requests.append(request)
            return ExportLogsServiceResponse()

    mock_service = MockLogsService()
    server = create_grpc_server(mock_service, add_LogsServiceServicer_to_server)
    return mock_service, server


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

    assert (
        "Install opentelemetry-exporter-otlp, which includes both gRPC and HTTP exporters, before enabling "
        "OTLP logs export."
    ) in stderr.decode(), f"Expected error message not found in stderr: {stderr.decode()}"


@pytest.mark.skipif(EXPORTER_VERSION != (0, 0, 0), reason="Test requires OpenTelemetry exporters to be absent")
def test_otel_exporter_import_warning(caplog):
    from ddtrace.internal.opentelemetry.logs import _import_exporter

    assert _import_exporter("grpc") is None
    assert (
        "Install opentelemetry-exporter-otlp, which includes both gRPC and HTTP exporters, before enabling "
        "OTLP logs export."
    ) in caplog.text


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
    },
    parametrize={"OTEL_EXPORTER_OTLP_PROTOCOL": [None, "", "http/protobuf"]},
    err=None,
)
def test_otel_logs_exporter_auto_configured_http():
    """Test OpenTelemetry logs exporter auto-configuration for HTTP protocol."""
    from logging import getLogger

    from opentelemetry._logs import get_logger_provider

    from tests.opentelemetry.test_logs import decode_logs_request
    from tests.opentelemetry.test_logs import extract_log_correlation_attributes
    from tests.opentelemetry.test_logs import get_otlp_http_request
    from tests.opentelemetry.test_logs import mock_otlp_http_request

    log = getLogger()
    with mock_otlp_http_request() as mock_request:
        log.error("test_otel_logs_exporter_auto_configured_http")

        logger_provider = get_logger_provider()
        logger_provider.force_flush()

        request_body = None
        for call in mock_request.call_args_list:
            method, url, data = get_otlp_http_request(call)
            if method == "POST" and "/v1/logs" in url:
                request_body = data
                break
        assert request_body is not None, (
            "Expected a request body to be present in the "
            f"OpenTelemetry logs exporter request {mock_request.call_args_list}"
        )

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


@pytest.mark.skipif(
    EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION,
    reason=f"OpenTelemetry exporter version {MINIMUM_SUPPORTED_VERSION} is required to export logs",
)
@pytest.mark.snapshot()
@pytest.mark.subprocess(
    ddtrace_run=True, env={"DD_LOGS_OTEL_ENABLED": "true", "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "grpc"}
)
def test_otel_logs_does_not_generate_client_grpc_spans():
    """
    Test that OpenTelemetry grpc logs exporter does not generate client grpc spans.
    """
    from logging import getLogger

    from opentelemetry._logs import get_logger_provider

    from tests.opentelemetry.test_logs import create_mock_grpc_server

    logger = getLogger()
    mock_service, server = create_mock_grpc_server()

    try:
        server.start()
        logger.error("test_otel_logs_grpc")
        get_logger_provider().force_flush()
    finally:
        server.stop(2)

    assert mock_service.received_requests, "Expected gRPC log export requests but received none"


@pytest.mark.skipif(
    EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION,
    reason=f"OpenTelemetry exporter version {MINIMUM_SUPPORTED_VERSION} is required to export logs",
)
@pytest.mark.snapshot()
@pytest.mark.subprocess(
    ddtrace_run=True, env={"DD_LOGS_OTEL_ENABLED": "true", "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf"}
)
def test_otel_logs_does_not_generate_client_http_spans():
    """Test that OpenTelemetry http logs exporter does not generate client spans."""
    from logging import getLogger

    from opentelemetry._logs import get_logger_provider

    from tests.opentelemetry.test_logs import get_otlp_http_request
    from tests.opentelemetry.test_logs import mock_otlp_http_request

    logger = getLogger()
    with mock_otlp_http_request() as mock_request:
        logger.error("test_otel_logs_http")
        get_logger_provider().force_flush()

        log_request_found = any(
            method == "POST" and "/v1/logs" in url
            for method, url, _ in (get_otlp_http_request(call) for call in mock_request.call_args_list)
        )
        assert log_request_found, f"Expected HTTP log export request but found none: {mock_request.call_args_list}"


@pytest.mark.skipif(EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION, reason="Requires OTLP exporters")
@pytest.mark.subprocess(err=None)
def test_otel_logs_preserves_application_provider():
    from contextlib import redirect_stderr
    import io
    import logging
    from unittest.mock import patch

    from opentelemetry._logs import NoOpLoggerProvider
    from opentelemetry._logs import get_logger_provider
    from opentelemetry._logs import set_logger_provider

    from ddtrace import config
    from ddtrace.internal.opentelemetry import logs

    provider = NoOpLoggerProvider()
    set_logger_provider(provider)
    handlers = list(logging.getLogger().handlers)
    injection = config._logs_injection
    stderr = io.StringIO()
    provider_module = "opentelemetry.sdk.logs" if logs.API_VERSION >= (1, 46, 0) else "opentelemetry.sdk._logs"
    with redirect_stderr(stderr), patch(provider_module + ".LoggerProvider") as constructor:
        logs.set_otel_logs_provider()
    constructor.assert_not_called()
    assert "Overriding of current LoggerProvider is not allowed" not in stderr.getvalue()
    assert get_logger_provider() is provider
    assert logging.getLogger().handlers == handlers
    assert config._logs_injection == injection
    assert not logs.DD_LOGS_PROVIDER_CONFIGURED


@pytest.mark.skipif(EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION, reason="Requires OTLP exporters")
@pytest.mark.subprocess(
    env={"DD_LOGS_OTEL_ENABLED": "true", "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/protobuf"},
    parametrize={"FORCE_LOGGING_CONFIG": ["false", "true"]},
    err=None,
)
def test_otel_logs_after_basic_config():
    import io
    import logging
    from logging import basicConfig
    import os
    import sys
    from unittest.mock import patch

    from opentelemetry._logs import get_logger_provider

    from ddtrace.internal.opentelemetry import logs
    from tests.opentelemetry.test_logs import decode_logs_request
    from tests.opentelemetry.test_logs import get_otlp_http_request
    from tests.opentelemetry.test_logs import mock_otlp_http_request

    with patch.dict(sys.modules, {"opentelemetry.sdk._configuration": None}):
        logs.set_otel_logs_provider()
        assert logs.DD_LOGS_PROVIDER_CONFIGURED

        stream = io.StringIO()
        basicConfig(stream=stream, level=logging.INFO, force=os.environ["FORCE_LOGGING_CONFIG"] == "true")
        with mock_otlp_http_request() as request:
            logging.getLogger("application").warning("after basicConfig")
            logging.getLogger("ddtrace.test").warning("excluded ddtrace record")
            get_logger_provider().force_flush()
        records = [
            record.body.string_value
            for call in request.call_args_list
            for method, url, body in [get_otlp_http_request(call)]
            if method == "POST" and "/v1/logs" in url
            for resource_logs in decode_logs_request(body).resource_logs
            for scope_logs in resource_logs.scope_logs
            for record in scope_logs.log_records
        ]
        assert records.count("after basicConfig") == 1
        assert "excluded ddtrace record" not in records
        assert "after basicConfig" in stream.getvalue()


@pytest.mark.skipif(EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION, reason="Requires OTLP exporters")
@pytest.mark.subprocess(
    env={"OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/protobuf"},
    parametrize={"LOGGING_CONFIG": ["dict", "file", "invalid_dict", "invalid_file"]},
    err=None,
)
def test_otel_logs_after_logging_config():
    import io
    import logging
    from logging.config import dictConfig
    from logging.config import fileConfig
    import os

    from opentelemetry._logs import get_logger_provider
    import pytest

    from ddtrace.internal.opentelemetry import logs
    from tests.opentelemetry.test_logs import decode_logs_request
    from tests.opentelemetry.test_logs import get_otlp_http_request
    from tests.opentelemetry.test_logs import mock_otlp_http_request

    logs.set_otel_logs_provider()
    assert logs.DD_LOGS_PROVIDER_CONFIGURED
    kind = os.environ["LOGGING_CONFIG"]
    if kind == "dict":
        dictConfig({"version": 1, "disable_existing_loggers": False, "root": {"level": "INFO", "handlers": []}})
    elif kind == "file":
        fileConfig(
            io.StringIO(
                "[loggers]\nkeys=root\n[handlers]\nkeys=\n[formatters]\nkeys=\n[logger_root]\nlevel=INFO\nhandlers=\n"
            ),
            disable_existing_loggers=False,
        )
    elif kind == "invalid_dict":
        with pytest.raises(ValueError):
            dictConfig({"version": 1, "handlers": {"broken": {"class": "missing.Handler"}}})
    else:
        with pytest.raises(KeyError):
            fileConfig(io.StringIO("[loggers]\nkeys=root\n"))
    with mock_otlp_http_request() as request:
        logging.getLogger("application").warning("after logging configuration")
        logging.getLogger("ddtrace.test").warning("excluded ddtrace record")
        logging.getLogger("opentelemetry.test").warning("excluded OpenTelemetry record")
        get_logger_provider().force_flush()
    records = [
        record.body.string_value
        for call in request.call_args_list
        for method, url, body in [get_otlp_http_request(call)]
        if method == "POST" and "/v1/logs" in url
        for resource_logs in decode_logs_request(body).resource_logs
        for scope_logs in resource_logs.scope_logs
        for record in scope_logs.log_records
    ]
    assert records.count("after logging configuration") == 1
    assert "excluded ddtrace record" not in records
    assert "excluded OpenTelemetry record" not in records


@pytest.mark.skipif(EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION, reason="Requires OTLP exporters")
@pytest.mark.subprocess(env={"OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/protobuf"}, err=None)
def test_otel_logs_concurrent_basic_config():
    import io
    import logging
    from threading import Event
    from threading import Thread
    from threading import current_thread
    from unittest.mock import patch

    from ddtrace.internal.opentelemetry import logs

    entered = Event()
    release = Event()
    second_started = Event()
    second_entered = Event()
    errors = []
    original = logging.basicConfig

    def gated_config(*args, **kwargs):
        if current_thread() is first:
            entered.set()
            assert release.wait(5)
        else:
            second_entered.set()
        return original(*args, **kwargs)

    def configure(is_first):
        try:
            if not is_first:
                second_started.set()
            logging.basicConfig(force=True, stream=io.StringIO())
        except Exception as error:
            errors.append(error)

    first = Thread(target=configure, args=(True,))
    second = Thread(target=configure, args=(False,))
    root = logging.getLogger()
    previous = set(root.handlers)
    with patch.object(logging, "basicConfig", gated_config):
        logs.set_otel_logs_provider()
        assert logs.DD_LOGS_PROVIDER_CONFIGURED
        handler = next(h for h in root.handlers if h not in previous)
        first.start()
        try:
            assert entered.wait(5)
            second.start()
            assert second_started.wait(5)
            assert not second_entered.wait(1)
        finally:
            release.set()
            first.join(5)
            if second.ident is not None:
                second.join(5)
        assert not first.is_alive() and not second.is_alive()
        assert not errors
        assert second_entered.is_set()
        assert handler in root.handlers


@pytest.mark.skipif(EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION, reason="Requires OTLP exporters")
@pytest.mark.skipif(find_spec("opentelemetry._events") is None, reason="Requires the legacy events API")
@pytest.mark.subprocess(
    ddtrace_run=True,
    env={"DD_LOGS_OTEL_ENABLED": "true", "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/protobuf"},
    err=None,
)
def test_otel_logs_exports_legacy_events():
    from opentelemetry._events import Event
    from opentelemetry._events import get_event_logger
    from opentelemetry._logs import get_logger_provider

    from tests.opentelemetry.test_logs import decode_logs_request
    from tests.opentelemetry.test_logs import get_otlp_http_request
    from tests.opentelemetry.test_logs import mock_otlp_http_request

    with mock_otlp_http_request() as request:
        get_event_logger("application").emit(Event("application.event", body="legacy event"))
        get_logger_provider().force_flush()
    assert any(
        record.body.string_value == "legacy event"
        for call in request.call_args_list
        for method, url, body in [get_otlp_http_request(call)]
        if method == "POST" and "/v1/logs" in url
        for resource_logs in decode_logs_request(body).resource_logs
        for scope_logs in resource_logs.scope_logs
        for record in scope_logs.log_records
    )


@pytest.mark.skipif(API_VERSION < (1, 46, 0), reason="Requires the separate logging handler")
@pytest.mark.skipif(EXPORTER_VERSION < MINIMUM_SUPPORTED_VERSION, reason="Requires OTLP exporters")
@pytest.mark.subprocess(err=None)
def test_otel_logs_missing_logging_instrumentation():
    import logging
    import sys
    from unittest.mock import patch

    from opentelemetry.logs import get_logger_provider

    from ddtrace.internal.opentelemetry import logs

    provider = get_logger_provider()
    handlers = list(logging.getLogger().handlers)
    with patch.dict(sys.modules, {"opentelemetry.instrumentation.logging.handler": None}):
        logs.set_otel_logs_provider()
    assert get_logger_provider() is provider
    assert logging.getLogger().handlers == handlers
    assert not logs.DD_LOGS_PROVIDER_CONFIGURED
