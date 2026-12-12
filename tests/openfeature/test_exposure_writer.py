"""
Tests for the ExposureWriter class.
"""

import json
import threading
from unittest import mock

import pytest

from ddtrace.internal.native import ConnectionFailedError
from ddtrace.internal.native import HttpIoError
from ddtrace.internal.native import TimedOutError
from ddtrace.internal.openfeature._evp_transport import EVP_ORIGIN_HEADERS
from ddtrace.internal.openfeature._evp_transport import FeatureFlagEVPRouteSelector
from ddtrace.internal.openfeature.writer import ExposureEvent
from ddtrace.internal.openfeature.writer import ExposureWriter
from ddtrace.internal.service import ServiceStatus
from ddtrace.internal.settings.openfeature import AGENTLESS
from ddtrace.internal.settings.openfeature import REMOTE_CONFIG
from tests.utils import override_global_config


def _route_selector(source=REMOTE_CONFIG, endpoints=("/evp_proxy/v2/",), api_key=None):
    return FeatureFlagEVPRouteSelector(
        configuration_source=source,
        agent_url="http://agent:8126",
        api_key=api_key,
        site="datadoghq.com",
        info_provider=lambda _: {
            "endpoints": endpoints,
            "evp_proxy_allowed_headers": tuple(EVP_ORIGIN_HEADERS),
        },
    )


@pytest.fixture
def writer():
    """Create an ExposureWriter instance for testing."""
    w = ExposureWriter(interval=0.1, timeout=2.0, route_selector=_route_selector())
    w.start()
    yield w
    w.stop()
    # Finish the shutdown flush before another test patches the retry helper.
    w.join()


@pytest.fixture
def sample_exposure_event() -> ExposureEvent:
    """Create a sample exposure event for testing."""
    return {
        "timestamp": 1234567890000,
        "allocation": {"key": "allocation-1"},
        "flag": {"key": "test-flag"},
        "variant": {"key": "variant-a"},
        "subject": {"id": "user-123", "type": "user", "attributes": {"tier": "premium"}},
    }


@pytest.fixture
def remote_config_transport():
    info_provider = mock.Mock()
    connection_factory = mock.Mock()
    selector = FeatureFlagEVPRouteSelector(
        configuration_source=REMOTE_CONFIG,
        agent_url="http://agent:8126/datadog/",
        api_key="must-not-be-used",
        site="datadoghq.com",
        info_provider=info_provider,
    )
    sleep_intervals = []
    writer = ExposureWriter(
        interval=0.1,
        route_selector=selector,
        connection_factory=connection_factory,
        retry_wait=sleep_intervals.append,
    )
    yield writer, connection_factory, info_provider, sleep_intervals


class TestExposureWriter:
    """Test ExposureWriter functionality."""

    def test_writer_initialization(self):
        """Test writer initializes with correct configuration."""
        writer = ExposureWriter(interval=1.0, timeout=2.0, route_selector=_route_selector())

        assert writer._timeout == 2.0
        assert writer._endpoint == "/evp_proxy/v2/api/v2/exposures"
        assert writer._headers["Content-Type"] == "application/json"
        assert "X-Datadog-EVP-Subdomain" in writer._headers

    def test_enqueue_event(self, writer, sample_exposure_event):
        """Test enqueueing an exposure event."""
        writer.enqueue(sample_exposure_event)

        assert len(writer._buffer) == 1
        assert writer._buffer[0] == sample_exposure_event

    def test_encode_events(self, writer, sample_exposure_event):
        """Test encoding events to JSON."""
        events = [sample_exposure_event]
        encoded = writer._encode(events)

        assert encoded is not None
        assert len(encoded) > 0

        # Verify it's valid JSON with batch structure
        decoded = json.loads(encoded)
        assert "exposures" in decoded
        assert len(decoded["exposures"]) == 1
        assert decoded["exposures"][0]["flag"]["key"] == "test-flag"

    def test_buffer_limit(self, writer, sample_exposure_event):
        """Test that buffer respects the limit."""
        # Enqueue more than buffer limit
        for i in range(1010):
            event = sample_exposure_event.copy()
            event["timestamp"] = 1234567890000 + i
            writer.enqueue(event)

        # Should not exceed buffer limit
        assert len(writer._buffer) <= 1000

    @mock.patch("ddtrace.internal.openfeature.writer.get_connection")
    def test_send_payload(self, mock_get_connection, writer, sample_exposure_event):
        """Test sending payload to EVP proxy."""
        # Setup mock connection
        mock_conn = mock.Mock()
        mock_resp = mock.Mock()
        mock_resp.status = 200
        mock_resp.read.return_value = b"OK"
        mock_conn.getresponse.return_value = mock_resp
        mock_get_connection.return_value = mock_conn

        # Enqueue and flush
        writer.enqueue(sample_exposure_event)
        writer.periodic()

        # Verify connection was made
        mock_get_connection.assert_called()
        mock_conn.request.assert_called()

        # Verify request details
        call_args = mock_conn.request.call_args
        assert call_args[0][0] == "POST"
        assert "/evp_proxy/v2/api/v2/exposures" in call_args[0][1]
        assert call_args[0][3]["Content-Type"] == "application/json"
        assert call_args[0][3]["X-Datadog-EVP-Subdomain"] == "event-platform-intake"
        assert call_args[0][3]["DD-EVP-ORIGIN"] == "dd-trace-py"
        assert call_args[0][3]["DD-EVP-ORIGIN-VERSION"]
        assert "DD-API-KEY" not in call_args[0][3]

    def test_periodic_flushes_buffer(self, writer, sample_exposure_event):
        """Test that periodic() flushes the buffer."""
        writer.enqueue(sample_exposure_event)
        assert len(writer._buffer) == 1

        with mock.patch.object(writer, "_send_payload"):
            writer.periodic()

        # Buffer should be cleared
        assert len(writer._buffer) == 0

    def test_empty_buffer_no_send(self, writer):
        """Test that periodic() doesn't send when buffer is empty."""
        with mock.patch.object(writer, "_send_payload") as mock_send:
            writer.periodic()
            mock_send.assert_not_called()

    def test_writer_disabled_via_config(self):
        """Test that writer can be disabled via configuration."""
        with override_global_config({"exposures_datadog_logging_enabled": False}):
            writer = ExposureWriter()
            assert writer._enabled is False

            # Start should not actually start the service
            writer.start()
            assert writer._enabled is False
            assert writer.status != ServiceStatus.RUNNING

    def test_writer_custom_interval_via_config(self):
        """Test that interval can be configured via configuration."""
        with override_global_config({"ffe_intake_heartbeat_interval": 5.0}):
            writer = ExposureWriter()
            assert writer._interval == 5.0

    def test_transport_failure_is_attempted_once(self, sample_exposure_event):
        mock_get_connection = mock.Mock()
        mock_conn = mock.Mock()
        mock_conn.getresponse.side_effect = TimeoutError("ambiguous")
        mock_get_connection.return_value = mock_conn
        writer = ExposureWriter(
            interval=0.001,
            route_selector=_route_selector(),
            connection_factory=mock_get_connection,
        )
        writer.enqueue(sample_exposure_event)

        writer.periodic()

        mock_get_connection.assert_called_once_with("http://agent:8126", timeout=2.0)
        mock_conn.request.assert_called_once()

    @pytest.mark.parametrize("failure", [ConnectionRefusedError, ConnectionFailedError])
    @pytest.mark.parametrize("flush_method", ["periodic", "on_shutdown"])
    @pytest.mark.parametrize("failure_stage", ["request", "getresponse"])
    def test_remote_config_retries_refusal_then_success(
        self, remote_config_transport, sample_exposure_event, failure, flush_method, failure_stage
    ):
        writer, connection_factory, info_provider, sleep_intervals = remote_config_transport
        refused = mock.Mock()
        getattr(refused, failure_stage).side_effect = failure("connection refused")
        accepted = mock.Mock()
        accepted.getresponse.return_value.status = 202
        connection_factory.side_effect = [refused, accepted]
        writer.enqueue(sample_exposure_event)

        getattr(writer, flush_method)()

        assert connection_factory.call_args_list == [mock.call("http://agent:8126/datadog/", timeout=2.0)] * 2
        refused.request.assert_called_once()
        accepted.request.assert_called_once()
        assert refused.request.call_args == accepted.request.call_args
        method, endpoint, payload, headers = accepted.request.call_args.args
        assert method == "POST"
        assert endpoint == "/datadog/evp_proxy/v2/api/v2/exposures"
        assert payload is refused.request.call_args.args[2]
        assert json.loads(payload)["exposures"] == [sample_exposure_event]
        assert headers == {
            "Content-Type": "application/json",
            "X-Datadog-EVP-Subdomain": "event-platform-intake",
            **EVP_ORIGIN_HEADERS,
        }
        assert refused.getresponse.call_count == int(failure_stage == "getresponse")
        accepted.getresponse.assert_called_once()
        refused.close.assert_called_once()
        accepted.close.assert_called_once()
        info_provider.assert_not_called()
        assert writer._buffer == []
        assert writer._buffer_size == 0
        assert len(sleep_intervals) == 2  # Initial zero wait, then one bounded backoff.
        assert 0 <= sum(sleep_intervals) <= writer._interval
        writer.periodic()
        assert connection_factory.call_count == 2

    def test_remote_config_stops_after_three_refusals(self, remote_config_transport, sample_exposure_event):
        writer, connection_factory, info_provider, sleep_intervals = remote_config_transport
        connections = [mock.Mock() for _ in range(3)]
        for connection in connections:
            connection.getresponse.side_effect = ConnectionFailedError("connection refused")
        connection_factory.side_effect = connections
        writer.enqueue(sample_exposure_event)

        writer.periodic()

        assert connection_factory.call_args_list == [mock.call("http://agent:8126/datadog/", timeout=2.0)] * 3
        for connection in connections:
            connection.request.assert_called_once()
            assert connection.request.call_args == connections[0].request.call_args
            connection.getresponse.assert_called_once()
            connection.close.assert_called_once()
        assert len(sleep_intervals) == 3  # No sleep after the final attempt.
        assert 0 <= sum(sleep_intervals) <= writer._interval
        info_provider.assert_not_called()
        assert writer._buffer == []

    @pytest.mark.parametrize(
        "failure", [TimeoutError, ConnectionResetError, BrokenPipeError, TimedOutError, HttpIoError, RuntimeError]
    )
    @pytest.mark.parametrize("refusal_first", [False, True])
    def test_remote_config_never_retries_ambiguous_or_unknown_failure(
        self, remote_config_transport, sample_exposure_event, failure, refusal_first
    ):
        writer, connection_factory, info_provider, sleep_intervals = remote_config_transport
        refused = mock.Mock()
        refused.request.side_effect = ConnectionFailedError("connection refused")
        ambiguous = mock.Mock()
        ambiguous.getresponse.side_effect = failure("delivery outcome unknown")
        connections = [refused, ambiguous] if refusal_first else [ambiguous]
        connection_factory.side_effect = connections
        writer.enqueue(sample_exposure_event)

        writer.periodic()

        assert connection_factory.call_count == len(connections)
        for connection in connections:
            connection.request.assert_called_once()
            connection.close.assert_called_once()
        assert len(sleep_intervals) == len(connections)
        info_provider.assert_not_called()
        assert writer._buffer == []

    @pytest.mark.parametrize("status", [302, 403, 404, 405, 429, 500, 503])
    @pytest.mark.parametrize("refusal_first", [False, True])
    def test_remote_config_never_retries_http_response(
        self, remote_config_transport, sample_exposure_event, status, refusal_first
    ):
        writer, connection_factory, info_provider, sleep_intervals = remote_config_transport
        refused = mock.Mock()
        refused.request.side_effect = ConnectionFailedError("connection refused")
        responded = mock.Mock()
        responded.getresponse.return_value.status = status
        connections = [refused, responded] if refusal_first else [responded]
        connection_factory.side_effect = connections
        writer.enqueue(sample_exposure_event)

        writer.periodic()

        assert connection_factory.call_count == len(connections)
        for connection in connections:
            connection.request.assert_called_once()
            connection.close.assert_called_once()
            assert "DD-API-KEY" not in connection.request.call_args.args[3]
        assert len(sleep_intervals) == len(connections)
        info_provider.assert_not_called()
        assert writer._route_selector.select().direct is False

    @pytest.mark.parametrize(
        ("endpoints", "api_key", "expected_attempts"),
        [((), "secret", 1), (("/evp_proxy/v2/",), None, 1), (("/evp_proxy/v2/",), "secret", 2)],
    )
    def test_agentless_refusals_do_not_gain_remote_config_retries(
        self, sample_exposure_event, endpoints, api_key, expected_attempts
    ):
        connections = [mock.Mock() for _ in range(expected_attempts)]
        for connection in connections:
            connection.request.side_effect = ConnectionFailedError("connection refused")
        connection_factory = mock.Mock(side_effect=connections)
        sleep_intervals = []
        writer = ExposureWriter(
            route_selector=_route_selector(source=AGENTLESS, endpoints=endpoints, api_key=api_key),
            connection_factory=connection_factory,
            retry_wait=sleep_intervals.append,
        )
        writer.enqueue(sample_exposure_event)

        writer.periodic()

        assert connection_factory.call_count == expected_attempts
        for connection in connections:
            connection.request.assert_called_once()
            connection.close.assert_called_once()
        assert sleep_intervals == []

    def test_agentless_direct_route_has_authentication_and_no_local_header(self, sample_exposure_event):
        mock_get_connection = mock.Mock()
        mock_conn = mock.Mock()
        mock_resp = mock.Mock(status=202)
        mock_resp.read.return_value = b"OK"
        mock_conn.getresponse.return_value = mock_resp
        mock_get_connection.return_value = mock_conn
        writer = ExposureWriter(
            interval=0.1,
            route_selector=_route_selector(source=AGENTLESS, endpoints=(), api_key="secret"),
            connection_factory=mock_get_connection,
        )
        writer.enqueue(sample_exposure_event)

        writer.periodic()

        mock_get_connection.assert_called_once_with(
            "https://event-platform-intake.datadoghq.com",
            timeout=2.0,
        )
        _, endpoint, _, headers = mock_conn.request.call_args[0]
        assert endpoint == "/api/v2/exposures"
        assert headers["DD-API-KEY"] == "secret"
        assert headers["DD-EVP-ORIGIN"] == "dd-trace-py"
        assert headers["DD-EVP-ORIGIN-VERSION"]
        assert "X-Datadog-EVP-Subdomain" not in headers

    @pytest.mark.parametrize("flush_method", ["periodic", "on_shutdown"])
    @pytest.mark.parametrize("status", [202, 302, 400, 429, 503])
    def test_direct_exposure_flush_does_not_read_response_body(self, sample_exposure_event, flush_method, status):
        response = mock.Mock(status=status)
        connection = mock.Mock()
        connection.getresponse.return_value = response
        selector = _route_selector(source=AGENTLESS, endpoints=(), api_key="secret")
        writer = ExposureWriter(
            route_selector=selector,
            connection_factory=mock.Mock(return_value=connection),
        )
        writer.enqueue(sample_exposure_event)

        getattr(writer, flush_method)()

        # The response body is irrelevant to delivery. In particular, shutdown
        # must not wait for it even after the intake has already accepted a batch.
        response.read.assert_not_called()
        connection.request.assert_called_once()
        connection.close.assert_called_once()
        assert writer._buffer == []
        assert selector.select().direct is True

    def test_agentless_definitive_local_rejection_replays_direct(self, sample_exposure_event):
        mock_get_connection = mock.Mock()
        local_conn = mock.Mock()
        local_resp = mock.Mock(status=404)
        local_resp.read.return_value = b"not found"
        local_conn.getresponse.return_value = local_resp
        direct_conn = mock.Mock()
        direct_resp = mock.Mock(status=202)
        direct_resp.read.return_value = b"OK"
        direct_conn.getresponse.return_value = direct_resp
        mock_get_connection.side_effect = [local_conn, direct_conn]
        selector = _route_selector(source=AGENTLESS, api_key="secret")
        writer = ExposureWriter(interval=0.1, route_selector=selector, connection_factory=mock_get_connection)
        writer.enqueue(sample_exposure_event)

        writer.periodic()

        assert mock_get_connection.call_args_list == [
            mock.call("http://agent:8126", timeout=2.0),
            mock.call("https://event-platform-intake.datadoghq.com", timeout=2.0),
        ]
        assert local_conn.request.call_args[0][1] == "/evp_proxy/v2/api/v2/exposures"
        assert direct_conn.request.call_args[0][1] == "/api/v2/exposures"
        assert selector.select().direct is True

    def test_agentless_ambiguous_local_failure_never_replays_current_batch_direct(self, sample_exposure_event):
        mock_get_connection = mock.Mock()
        local_conn = mock.Mock()
        local_conn.getresponse.side_effect = BrokenPipeError("ambiguous")
        direct_conn = mock.Mock()
        direct_resp = mock.Mock(status=202)
        direct_resp.read.return_value = b"OK"
        direct_conn.getresponse.return_value = direct_resp
        mock_get_connection.side_effect = [local_conn, direct_conn]
        selector = _route_selector(source=AGENTLESS, api_key="secret")
        writer = ExposureWriter(
            interval=0.001,
            route_selector=selector,
            connection_factory=mock_get_connection,
        )
        writer.enqueue(sample_exposure_event)

        writer.periodic()

        assert mock_get_connection.call_args_list == [mock.call("http://agent:8126", timeout=2.0)]
        writer.enqueue(sample_exposure_event)
        writer.periodic()
        assert mock_get_connection.call_args_list[-1] == mock.call(
            "https://event-platform-intake.datadoghq.com",
            timeout=2.0,
        )

    def test_agentless_server_error_switches_only_future_batches_direct(self, sample_exposure_event):
        mock_get_connection = mock.Mock()
        local_conn = mock.Mock()
        local_resp = mock.Mock(status=503)
        local_resp.read.return_value = b"unavailable"
        local_conn.getresponse.return_value = local_resp
        direct_conn = mock.Mock()
        direct_resp = mock.Mock(status=202)
        direct_resp.read.return_value = b"accepted"
        direct_conn.getresponse.return_value = direct_resp
        mock_get_connection.side_effect = [local_conn, direct_conn]
        selector = _route_selector(source=AGENTLESS, api_key="secret")
        writer = ExposureWriter(interval=0.1, route_selector=selector, connection_factory=mock_get_connection)
        writer.enqueue(sample_exposure_event)

        writer.periodic()

        mock_get_connection.assert_called_once_with("http://agent:8126", timeout=2.0)
        writer.enqueue(sample_exposure_event)
        writer.periodic()
        assert mock_get_connection.call_args_list[-1] == mock.call(
            "https://event-platform-intake.datadoghq.com",
            timeout=2.0,
        )


WRITER_LOGGER = "ddtrace.internal.openfeature.writer"


def _writer_messages(caplog):
    return [r.getMessage() for r in caplog.records if r.name == WRITER_LOGGER]


def test_debug_logs_shutdown_flush(caplog, sample_exposure_event):
    writer = ExposureWriter(interval=60.0, route_selector=_route_selector())
    writer._enabled = True
    writer._buffer = [sample_exposure_event]
    with (
        caplog.at_level("DEBUG", logger=WRITER_LOGGER),
        mock.patch.object(writer, "_send_payload_with_retry", return_value=mock.Mock(status=200)),
    ):
        writer.on_shutdown()

    messages = _writer_messages(caplog)
    assert messages[0] == "Feature Flags: flushing 1 pending exposure event(s) before shutdown"
    assert (
        messages[-1]
        == "Feature Flags: exposure writer shutdown flush outcome: 1 event(s) accepted by the selected route (HTTP 200)"
    )


def test_debug_logs_empty_shutdown_flush(caplog):
    writer = ExposureWriter(interval=60.0, route_selector=_route_selector())
    with caplog.at_level("DEBUG", logger=WRITER_LOGGER):
        writer.on_shutdown()

    assert (
        _writer_messages(caplog)[-1]
        == "Feature Flags: exposure writer shutdown flush outcome: 0 event(s) had no pending work"
    )


def test_debug_logs_shutdown_delivery_failure(caplog, sample_exposure_event):
    writer = ExposureWriter(interval=60.0, route_selector=_route_selector())
    writer._buffer = [sample_exposure_event]
    with (
        caplog.at_level("DEBUG", logger=WRITER_LOGGER),
        mock.patch.object(writer, "_send_payload_with_retry", return_value=mock.Mock(status=503)),
    ):
        writer.on_shutdown()

    assert (
        _writer_messages(caplog)[-1]
        == "Feature Flags: exposure writer shutdown flush outcome: 1 event(s) dropped after HTTP 503"
    )


def test_debug_logs_drop_without_delivery_route(caplog, sample_exposure_event):
    selector = mock.Mock()
    selector.select.return_value = None
    writer = ExposureWriter(interval=60.0, route_selector=selector)
    writer._buffer = [sample_exposure_event]
    with caplog.at_level("DEBUG", logger=WRITER_LOGGER):
        writer.periodic()

    assert "Feature Flags: dropping 1 exposure event(s): no event delivery route is available" in _writer_messages(
        caplog
    )


def test_debug_logs_drop_after_rejected_delivery(caplog, sample_exposure_event):
    writer = ExposureWriter(interval=60.0, route_selector=_route_selector())
    writer._buffer = [sample_exposure_event]
    with (
        caplog.at_level("DEBUG", logger=WRITER_LOGGER),
        mock.patch.object(writer, "_send_payload_with_retry", return_value=mock.Mock(status=400)),
    ):
        writer.periodic()

    assert "Feature Flags: 1 exposure event(s) not delivered (HTTP 400); dropping them" in _writer_messages(caplog)


@pytest.mark.parametrize("other_writer_shutdown", [False, True])
def test_shutdown_does_not_wait_for_in_flight_delivery(caplog, sample_exposure_event, other_writer_shutdown):
    sending = threading.Event()
    release = threading.Event()
    delivery_thread = []

    def send(*args):
        delivery_thread.append(threading.get_ident())
        sending.set()
        assert release.wait(5)
        return mock.Mock(status=200)

    def shutdown_messages():
        return [
            record.getMessage()
            for record in caplog.records
            if record.thread == delivery_thread[0] and "exposure writer shutdown flush outcome" in record.getMessage()
        ]

    writer = ExposureWriter(interval=0.01, enabled=True, route_selector=_route_selector())
    with (
        caplog.at_level("DEBUG", logger=WRITER_LOGGER),
        mock.patch.object(writer, "_send_payload_with_retry", send),
        mock.patch.object(writer, "join", wraps=writer.join) as join,
        mock.patch.object(writer, "on_shutdown", wraps=writer.on_shutdown) as shutdown,
    ):
        writer.enqueue(sample_exposure_event)
        writer.start()
        try:
            assert sending.wait(5)
            if other_writer_shutdown:
                ExposureWriter(interval=60.0, route_selector=_route_selector()).on_shutdown()
            writer.stop()
            join.assert_not_called()
            shutdown.assert_not_called()
            assert shutdown_messages() == []
        finally:
            release.set()
            writer.join(timeout=5)
    shutdown.assert_called_once_with()
    assert len(shutdown_messages()) == 1


def test_shutdown_logs_pending_exposure_outcome_in_background(caplog, sample_exposure_event):
    writer = ExposureWriter(interval=60, enabled=True, route_selector=_route_selector())
    with (
        caplog.at_level("DEBUG", logger=WRITER_LOGGER),
        mock.patch.object(writer, "_send_payload_with_retry", return_value=mock.Mock(status=200)),
    ):
        writer.start()
        writer.enqueue(sample_exposure_event)
        writer.stop()
        writer.join(timeout=5)
    assert "1 event(s) accepted by the selected route (HTTP 200)" in caplog.text
