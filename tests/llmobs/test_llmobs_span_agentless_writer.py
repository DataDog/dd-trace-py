from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
import os
import threading
import time
from unittest import mock

import pytest

from ddtrace.internal import threads as ddtrace_threads
from ddtrace.internal.utils.http import Response
from ddtrace.llmobs._constants import AGENTLESS_SPAN_BASE_URL
from ddtrace.llmobs._constants import SPAN_ENDPOINT
from ddtrace.llmobs._writer import LLMObsSpanWriter
from tests.llmobs._utils import _chat_completion_event
from tests.llmobs._utils import _completion_event
from tests.llmobs._utils import _large_event
from tests.llmobs._utils import _oversized_llm_event
from tests.llmobs._utils import _oversized_retrieval_event
from tests.llmobs._utils import _oversized_workflow_event
from tests.utils import override_global_config


DD_SITE = "datad0g.com"
DD_API_KEY = os.getenv("DD_API_KEY", default="<not-a-real-api-key>")
INTAKE_URL = f"{AGENTLESS_SPAN_BASE_URL}.{DD_SITE}{SPAN_ENDPOINT}"


def test_writer_start(mock_writer_logs):
    llmobs_span_writer = LLMObsSpanWriter(1, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    llmobs_span_writer.start()
    mock_writer_logs.debug.assert_has_calls([mock.call("started %r to %r", "LLMObsSpanWriter", INTAKE_URL)])
    llmobs_span_writer.stop()


def test_additional_headers(mock_writer_logs):
    with mock.patch.dict(os.environ, {"_DD_TRACE_WRITER_ADDITIONAL_HEADERS": "Authorization:Bearer-custom-token"}):
        llmobs_span_writer = LLMObsSpanWriter(1, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    assert llmobs_span_writer._headers["Authorization"] == "Bearer-custom-token"


@pytest.mark.parametrize(
    "additional_headers,expected_headers",
    [
        # No comma: would wrongly fall back to a whitespace split.
        (
            "Authorization:Bearer custom-token",
            {"Authorization": "Bearer custom-token"},
        ),
        # Trailing comma.
        (
            "Authorization:Bearer custom-token,",
            {"Authorization": "Bearer custom-token"},
        ),
        # Multiple real-world headers, two with spaces in their value.
        (
            'Authorization:Bearer abc123xyz,User-Agent:"Datadog Tracer",X-Request-Id:req-12345',
            {
                "Authorization": "Bearer abc123xyz",
                "User-Agent": '"Datadog Tracer"',
                "X-Request-Id": "req-12345",
            },
        ),
    ],
)
def test_additional_headers_with_spaces(mock_writer_logs, additional_headers, expected_headers):
    assert expected_headers
    with mock.patch.dict(os.environ, {"_DD_TRACE_WRITER_ADDITIONAL_HEADERS": additional_headers}):
        llmobs_span_writer = LLMObsSpanWriter(1, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    for key, value in expected_headers.items():
        assert llmobs_span_writer._headers[key] == value


def test_no_additional_headers_by_default(mock_writer_logs):
    llmobs_span_writer = LLMObsSpanWriter(1, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    assert "Authorization" not in llmobs_span_writer._headers


def test_buffer_limit(mock_writer_logs):
    llmobs_span_writer = LLMObsSpanWriter(1, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    for _ in range(1001):
        llmobs_span_writer.enqueue({})
    mock_writer_logs.warning.assert_called_with(
        "%r event buffer full (limit is %d), dropping event", "LLMObsSpanWriter", 1000
    )


@mock.patch("ddtrace.llmobs._writer.BaseLLMObsWriter._send_payload")
def test_flush_queue_when_event_cause_queue_to_exceed_payload_limit(mock_send_payload, mock_writer_logs):
    llmobs_span_writer = LLMObsSpanWriter(1, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    llmobs_span_writer.enqueue(_large_event())
    llmobs_span_writer.enqueue(_large_event())
    llmobs_span_writer.enqueue(_large_event())
    llmobs_span_writer.periodic()
    mock_writer_logs.debug.assert_has_calls(
        [
            mock.call("manually flushing buffer because queueing next event will exceed EVP payload limit"),
            mock.call("encoded %d LLMObs %s events to be sent", 2, "span"),
            mock.call("encoded %d LLMObs %s events to be sent", 1, "span"),
        ],
        any_order=True,
    )


def test_truncating_oversized_events(mock_writer_logs):
    llmobs_span_writer = LLMObsSpanWriter(1, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    llmobs_span_writer.enqueue(_oversized_llm_event())
    llmobs_span_writer.enqueue(_oversized_retrieval_event())
    llmobs_span_writer.enqueue(_oversized_workflow_event())
    mock_writer_logs.warning.assert_has_calls(
        [
            mock.call(
                "dropping event input/output because its size (%d) exceeds the event size limit (%d bytes)",
                5200729,
                5000000,
            ),
            mock.call(
                "dropping event input/output because its size (%d) exceeds the event size limit (%d bytes)",
                5200469,
                5000000,
            ),
            mock.call(
                "dropping event input/output because its size (%d) exceeds the event size limit (%d bytes)",
                5200450,
                5000000,
            ),
        ]
    )


@pytest.mark.vcr_logs
def test_send_completion_event(mock_writer_logs):
    llmobs_span_writer = LLMObsSpanWriter(1, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    llmobs_span_writer.enqueue(_completion_event())
    llmobs_span_writer.periodic()
    mock_writer_logs.debug.assert_has_calls([mock.call("encoded %d LLMObs %s events to be sent", 1, "span")])


@pytest.mark.vcr_logs
def test_send_chat_completion_event(mock_writer_logs):
    llmobs_span_writer = LLMObsSpanWriter(1, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    llmobs_span_writer.enqueue(_chat_completion_event())
    llmobs_span_writer.periodic()
    mock_writer_logs.debug.assert_has_calls([mock.call("encoded %d LLMObs %s events to be sent", 1, "span")])


@pytest.mark.parametrize("retryable_status", [408, 429, 502])
@mock.patch("ddtrace.llmobs._writer.BaseLLMObsWriter._send_payload")
def test_send_completion_retries_retryable_status(mock_send_payload, mock_writer_logs, retryable_status):
    mock_send_payload.side_effect = [Response(status=retryable_status), Response(status=200)]
    llmobs_span_writer = LLMObsSpanWriter(0, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    llmobs_span_writer.enqueue(_completion_event())

    with mock.patch("ddtrace.llmobs._writer.telemetry.record_dropped_payload") as record_dropped_payload:
        llmobs_span_writer.periodic()

    assert mock_send_payload.call_count == 2
    record_dropped_payload.assert_not_called()


@mock.patch("ddtrace.llmobs._writer.BaseLLMObsWriter._send_payload")
def test_send_completion_records_one_drop_after_server_error_retries_exhausted(mock_send_payload, mock_writer_logs):
    mock_send_payload.return_value = Response(status=502)
    llmobs_span_writer = LLMObsSpanWriter(0, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    llmobs_span_writer.enqueue(_completion_event())

    with mock.patch("ddtrace.llmobs._writer.telemetry.record_dropped_payload") as record_dropped_payload:
        llmobs_span_writer.periodic()

    assert mock_send_payload.call_count == llmobs_span_writer.RETRY_ATTEMPTS
    record_dropped_payload.assert_called_once_with(1, event_type="span", error="http_error")


@mock.patch("ddtrace.llmobs._writer.BaseLLMObsWriter._send_payload")
def test_send_completion_does_not_retry_client_error(mock_send_payload, mock_writer_logs):
    mock_send_payload.return_value = Response(status=403)
    llmobs_span_writer = LLMObsSpanWriter(0, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    llmobs_span_writer.enqueue(_completion_event())

    with mock.patch("ddtrace.llmobs._writer.telemetry.record_dropped_payload") as record_dropped_payload:
        llmobs_span_writer.periodic()

    mock_send_payload.assert_called_once()
    record_dropped_payload.assert_called_once_with(1, event_type="span", error="http_error")


@mock.patch("ddtrace.llmobs._writer.BaseLLMObsWriter._send_payload")
def test_send_completion_records_one_drop_after_connection_retries_exhausted(mock_send_payload, mock_writer_logs):
    mock_send_payload.side_effect = OSError("connection failed")
    llmobs_span_writer = LLMObsSpanWriter(0, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    llmobs_span_writer.enqueue(_completion_event())

    with mock.patch("ddtrace.llmobs._writer.telemetry.record_dropped_payload") as record_dropped_payload:
        llmobs_span_writer.periodic()

    assert mock_send_payload.call_count == llmobs_span_writer.RETRY_ATTEMPTS
    record_dropped_payload.assert_called_once_with(1, event_type="span", error="connection_error")


def test_send_completion_bad_api_key(mock_writer_logs):
    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            content_length = int(self.headers["Content-Length"])
            self.rfile.read(content_length)
            self.send_response(403)
            self.end_headers()
            self.wfile.write(b'{"errors":["Forbidden"]}')

        def log_message(self, *args):
            pass  # suppress server noise in test output

    server = HTTPServer(("localhost", 0), _Handler)
    server_thread = threading.Thread(target=server.serve_forever)
    server_thread.daemon = True
    server_thread.start()

    mock_url = f"http://localhost:{server.server_address[1]}"

    llmobs_span_writer = LLMObsSpanWriter(1, 1, is_agentless=True, _override_url=mock_url, _api_key="<bad-api-key>")
    llmobs_span_writer.enqueue(_completion_event())
    llmobs_span_writer.periodic()

    server.shutdown()
    server.server_close()

    mock_writer_logs.error.assert_called_with(
        "failed to send %d LLMObs %s events to %s, got response code %d, status: %s",
        1,
        "span",
        f"{mock_url}/api/v2/llmobs",
        403,
        b'{"errors":["Forbidden"]}',
        extra={"send_to_telemetry": False},
    )


def test_send_payload_preserves_intake_url_path_prefix(mock_writer_logs):
    """Regression: _send_payload must send to the full _intake URL, including any path prefix.

    get_connection() strips the path component from a URL, so a writer configured with
    an override URL like ``http://host/vcr/datadog`` would send to ``http://host/api/v2/llmobs``
    instead of the correct ``http://host/vcr/datadog/api/v2/llmobs``.
    """
    paths_seen = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            paths_seen.append(self.path)
            content_length = int(self.headers.get("Content-Length", 0))
            self.rfile.read(content_length)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("localhost", 0), _Handler)
    server_thread = threading.Thread(target=server.serve_forever)
    server_thread.daemon = True
    server_thread.start()

    base_path = "/vcr/datadog"
    mock_url = f"http://localhost:{server.server_address[1]}{base_path}"

    llmobs_span_writer = LLMObsSpanWriter(1, 1, is_agentless=True, _override_url=mock_url, _api_key=DD_API_KEY)
    llmobs_span_writer.enqueue(_completion_event())
    llmobs_span_writer.periodic()

    server.shutdown()
    server.server_close()

    assert len(paths_seen) == 1, f"expected 1 request, got {paths_seen}"
    assert paths_seen[0].startswith(base_path), (
        f"request path {paths_seen[0]!r} does not start with base path {base_path!r}; "
        "the base path was stripped from the intake URL"
    )


@mock.patch("ddtrace.llmobs._writer.HTTPConnection")
def test_send_payload_uses_configured_timeout(mock_http_connection, mock_writer_logs):
    """Regression: _send_payload must open the connection with the writer's configured
    timeout (self._timeout), not DEFAULT_TIMEOUT (2.0s).
    """
    mock_http_connection.return_value.getresponse.return_value.status = 200
    llmobs_span_writer = LLMObsSpanWriter(1, 5.0, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    llmobs_span_writer.enqueue(_completion_event())
    llmobs_span_writer.periodic()
    mock_http_connection.assert_called_once_with(llmobs_span_writer._intake, timeout=5.0)


def test_send_completion_no_api_key(mock_writer_logs):
    with override_global_config(dict(_dd_api_key="")):
        llmobs_span_writer = LLMObsSpanWriter(interval=1, timeout=1, is_agentless=True, _site=DD_SITE, _api_key="")
        llmobs_span_writer.enqueue(_completion_event())
        llmobs_span_writer.periodic()
    mock_writer_logs.warning.assert_called_with(
        "A Datadog API key is required for sending data to LLM Observability in agentless mode. "
        "LLM Observability data will not be sent. Ensure an API key is set either via DD_API_KEY or via "
        "`LLMObs.enable(api_key=...)` before running your application."
    )


@mock.patch("ddtrace.llmobs._writer.LLMObsSpanWriter._send_payload")
def test_send_timed_events(mock_send_payload, mock_writer_logs):
    payload_sent = threading.Event()
    mock_send_payload.side_effect = lambda *args: payload_sent.set() or Response(status=200)
    llmobs_span_writer = LLMObsSpanWriter(0.01, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    llmobs_span_writer.start()
    try:
        mock_writer_logs.reset_mock()

        llmobs_span_writer.enqueue(_completion_event())
        assert payload_sent.wait(timeout=5)
        mock_writer_logs.debug.assert_has_calls([mock.call("encoded %d LLMObs %s events to be sent", 1, "span")])
        mock_writer_logs.reset_mock()
        payload_sent.clear()

        llmobs_span_writer.enqueue(_chat_completion_event())
        assert payload_sent.wait(timeout=5)
        mock_writer_logs.debug.assert_has_calls([mock.call("encoded %d LLMObs %s events to be sent", 1, "span")])
    finally:
        llmobs_span_writer.stop()


@mock.patch("ddtrace.llmobs._writer.LLMObsSpanWriter._send_payload")
def test_periodic_waits_for_the_batch_the_writer_thread_is_sending(mock_send_payload):
    """LLMObs.flush() returns once the batch the writer's thread was sending when it was called is sent too."""
    sending = threading.Event()
    release = threading.Event()
    sent = []

    def send_payload(payload, num_events, *args):
        if not sending.is_set():
            sending.set()
            release.wait(timeout=5)
        sent.append(num_events)
        return Response(status=200)

    mock_send_payload.side_effect = send_payload
    llmobs_span_writer = LLMObsSpanWriter(0.01, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    llmobs_span_writer.start()
    try:
        llmobs_span_writer.enqueue(_completion_event())
        assert sending.wait(timeout=5)
        llmobs_span_writer.enqueue(_chat_completion_event())
        # Ends the writer thread's send once this thread's periodic() would have sent the second event and
        # returned, had it not waited.
        threading.Timer(0.5, release.set).start()
        llmobs_span_writer.periodic()
        assert sent == [1, 1]
    finally:
        release.set()
        llmobs_span_writer.stop()


@mock.patch("ddtrace.llmobs._writer.LLMObsSpanWriter._send_payload")
def test_periodic_on_a_ddtrace_thread_does_not_wait_for_a_send(mock_send_payload):
    """A ddtrace thread leaves what it cannot take to the next run, rather than wait for another thread's send."""
    sending = threading.Event()
    release = threading.Event()
    sent = []

    def send_payload(payload, num_events, *args):
        if not sending.is_set():
            sending.set()
            release.wait(timeout=10)
        sent.append(num_events)
        return Response(status=200)

    mock_send_payload.side_effect = send_payload
    llmobs_span_writer = LLMObsSpanWriter(1, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    llmobs_span_writer.enqueue(_completion_event())
    flush = threading.Thread(target=llmobs_span_writer.periodic)
    flush.start()
    try:
        assert sending.wait(timeout=5)
        llmobs_span_writer.enqueue(_chat_completion_event())
        returned = threading.Event()
        run = ddtrace_threads.Thread(target=lambda: llmobs_span_writer.periodic() or returned.set())
        run.start()
        assert returned.wait(timeout=5)
        run.join(timeout=5)
    finally:
        release.set()
        flush.join(timeout=5)
    assert sent == [1]
    llmobs_span_writer.periodic()
    assert sent == [1, 1]


@mock.patch("ddtrace.llmobs._writer.LLMObsSpanWriter._send_payload")
def test_periodic_during_the_send_of_an_enqueue_does_not_deadlock(mock_send_payload):
    """A flush that interrupts the send an enqueue makes when its event does not fit, as a signal handler can,
    returns while another thread waits to flush.
    """
    sent = []

    def send_payload(payload, num_events, *args):
        sent.append(num_events)
        if len(sent) == 1:
            other_flush.start()
            time.sleep(0.2)  # lets it wait for this send, which holds the buffer
            llmobs_span_writer.periodic()
        return Response(status=200)

    mock_send_payload.side_effect = send_payload
    with override_global_config(dict(_llmobs_payload_size_limit=100)):
        llmobs_span_writer = LLMObsSpanWriter(1, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
        other_flush = threading.Thread(target=llmobs_span_writer.periodic, daemon=True)
        llmobs_span_writer.enqueue(_completion_event())
        # Every event is over the limit, so this enqueue sends the first one before adding its own.
        enqueue = threading.Thread(target=llmobs_span_writer.enqueue, args=(_chat_completion_event(),), daemon=True)
        enqueue.start()
        enqueue.join(timeout=5)
        assert not enqueue.is_alive()
    other_flush.join(timeout=5)
    assert not other_flush.is_alive()
    assert sent == [1, 1]


@mock.patch("ddtrace.llmobs._writer.LLMObsSpanWriter._send_payload")
def test_periodic_during_a_send_of_the_writer_thread_returns(mock_send_payload):
    """A flush on the writer's own thread, from inside its send (a log handler, say), does not wait for itself."""
    flushed = threading.Event()

    def send_payload(payload, num_events, *args):
        if not flushed.is_set():
            llmobs_span_writer.periodic()
            flushed.set()
        return Response(status=200)

    mock_send_payload.side_effect = send_payload
    llmobs_span_writer = LLMObsSpanWriter(0.01, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    llmobs_span_writer.start()
    try:
        llmobs_span_writer.enqueue(_completion_event())
        assert flushed.wait(timeout=5)
    finally:
        llmobs_span_writer.stop()


@mock.patch("ddtrace.llmobs._writer.LLMObsSpanWriter._send_payload")
def test_stop_during_a_flush_sends_what_the_final_run_cannot_take(mock_send_payload):
    """The writer thread's final run skips while a flush is sending, and that flush sends the rest."""
    sending = threading.Event()
    release = threading.Event()
    sent = []

    def send_payload(payload, num_events, *args):
        if not sending.is_set():
            sending.set()
            release.wait(timeout=10)
        sent.append(num_events)
        return Response(status=200)

    mock_send_payload.side_effect = send_payload
    llmobs_span_writer = LLMObsSpanWriter(60, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    llmobs_span_writer.start()
    llmobs_span_writer.enqueue(_completion_event())
    flush = threading.Thread(target=llmobs_span_writer.periodic)
    flush.start()
    try:
        assert sending.wait(timeout=5)
        llmobs_span_writer.enqueue(_chat_completion_event())
    finally:
        llmobs_span_writer.stop()
        llmobs_span_writer.join(timeout=5)
        release.set()
        flush.join(timeout=5)
    assert not flush.is_alive()
    assert sent == [1, 1]


@pytest.mark.vcr_logs
def test_send_multiple_events(mock_writer_logs):
    llmobs_span_writer = LLMObsSpanWriter(1, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
    mock_writer_logs.reset_mock()

    llmobs_span_writer.enqueue(_completion_event())
    llmobs_span_writer.enqueue(_chat_completion_event())
    llmobs_span_writer.periodic()
    mock_writer_logs.debug.assert_has_calls([mock.call("encoded %d LLMObs %s events to be sent", 2, "span")])


def test_send_on_exit(run_python_code_in_subprocess):
    requests_received = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            content_length = int(self.headers["Content-Length"])
            requests_received.append(self.rfile.read(content_length))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass  # suppress server noise in test output

    server = HTTPServer(("localhost", 0), _Handler)
    server_thread = threading.Thread(target=server.serve_forever)
    server_thread.daemon = True
    server_thread.start()

    mock_url = f"http://localhost:{server.server_address[1]}"

    env = os.environ.copy()
    pypath = [os.path.dirname(os.path.dirname(os.path.dirname(__file__)))]
    if "PYTHONPATH" in env:
        pypath.append(env["PYTHONPATH"])
    env.update({"PYTHONPATH": ":".join(pypath), "DD_LLMOBS_OVERRIDE_ORIGIN": mock_url})

    out, err, status, pid = run_python_code_in_subprocess(
        """
from ddtrace.llmobs._writer import LLMObsSpanWriter
from tests.llmobs.test_llmobs_span_agentless_writer import _completion_event

llmobs_span_writer = LLMObsSpanWriter(1000, 1, is_agentless=True, _api_key="<not-a-real-key>")
llmobs_span_writer.start()
llmobs_span_writer.enqueue(_completion_event())
""",
        env=env,
    )

    server.shutdown()
    server.server_close()

    assert status == 0, err
    assert out == b""
    assert len(requests_received) == 1


@mock.patch("ddtrace.llmobs._writer.BaseLLMObsWriter._send_payload")
def test_configurable_payload_size_limit(mock_send_payload, mock_writer_logs):
    """DD_LLMOBS_PAYLOAD_SIZE_BYTES overrides the flush threshold."""
    with override_global_config(dict(_llmobs_payload_size_limit=100)):
        llmobs_span_writer = LLMObsSpanWriter(1, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
        llmobs_span_writer.enqueue(_completion_event())
        llmobs_span_writer.enqueue(_completion_event())
    mock_writer_logs.debug.assert_any_call(
        "manually flushing buffer because queueing next event will exceed EVP payload limit"
    )


def test_configurable_event_size_limit(mock_writer_logs):
    """DD_LLMOBS_EVENT_SIZE_BYTES overrides the truncation threshold."""
    with override_global_config(dict(_llmobs_event_size_limit=100)):
        llmobs_span_writer = LLMObsSpanWriter(1, 1, is_agentless=True, _site=DD_SITE, _api_key=DD_API_KEY)
        llmobs_span_writer.enqueue(_completion_event())
    mock_writer_logs.warning.assert_called_once_with(
        "dropping event input/output because its size (%d) exceeds the event size limit (%d bytes)",
        mock.ANY,
        100,
    )
