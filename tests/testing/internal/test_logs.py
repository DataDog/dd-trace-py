"""Tests for ddtrace.testing.internal.logs module."""

from __future__ import annotations

import json
import logging
import sys
import threading
from typing import Any
from unittest.mock import Mock

import pytest

from ddtrace.testing.internal.logs import LogsHandler
from ddtrace.testing.internal.logs import LogsWriter
from ddtrace.testing.internal.writer import Event


class _FakeLogsWriter:
    """Minimal stand-in for LogsWriter that records put_event calls."""

    def __init__(self) -> None:
        self.events: list[Event] = []
        self.hostname = "test-host"
        self.service = "test-service"
        self.lock = threading.Lock()

    def put_event(self, event: Event) -> None:
        with self.lock:
            self.events.append(event)


class TestLogsHandlerTruncation:
    """Tests for LogsHandler._MAX_MESSAGE_BYTES truncation and timestamp."""

    def _make_handler(self) -> tuple[LogsHandler, _FakeLogsWriter]:
        writer = _FakeLogsWriter()
        # LogsHandler expects a LogsWriter but only uses .put_event / .hostname / .service,
        # which _FakeLogsWriter provides.
        handler = LogsHandler(writer)  # type: ignore[arg-type]
        return handler, writer

    def test_short_message_not_truncated(self) -> None:
        handler, writer = self._make_handler()
        # Use WARNING so the record isn't filtered by the root logger's default level.
        record = logging.LogRecord("test", logging.WARNING, "", 0, "short msg", (), None)
        handler.emit(record)

        assert len(writer.events) == 1
        assert writer.events[0]["message"] == "short msg"
        # Timestamp should be captured from the log record's creation time, not flush time.
        assert "date" in writer.events[0]
        assert isinstance(writer.events[0]["date"], int)

    def test_long_message_truncated(self) -> None:
        handler, writer = self._make_handler()
        long_msg = "A" * (LogsHandler._MAX_MESSAGE_BYTES + 100)
        record = logging.LogRecord("test", logging.WARNING, "", 0, long_msg, (), None)
        handler.emit(record)

        assert len(writer.events) == 1
        msg = writer.events[0]["message"]
        assert msg.endswith("... [truncated]")
        assert len(msg) == LogsHandler._MAX_MESSAGE_BYTES

    def test_exact_limit_not_truncated(self) -> None:
        handler, writer = self._make_handler()
        exact_msg = "B" * LogsHandler._MAX_MESSAGE_BYTES
        record = logging.LogRecord("test", logging.WARNING, "", 0, exact_msg, (), None)
        handler.emit(record)

        assert len(writer.events) == 1
        assert "truncated" not in writer.events[0]["message"]

    def test_exception_traceback_appended(self) -> None:
        handler, writer = self._make_handler()
        try:
            raise ValueError("boom")
        except ValueError:
            record = logging.LogRecord("test", logging.ERROR, "", 0, "failed", (), sys.exc_info())
        handler.emit(record)

        assert len(writer.events) == 1
        message = writer.events[0]["message"]
        assert message.startswith("failed\nTraceback")
        assert "ValueError: boom" in message


@pytest.mark.subprocess(env=dict(DD_AGENTLESS_ENABLED=None, DD_AGENTLESS_LOG_SUBMISSION_ENABLED=None))
def test_testing_log_modules_do_not_import_the_tracer_log_submission() -> None:
    """Test Optimization uses the shared logs intake code only, not the tracer's log submission wiring."""
    import sys

    import ddtrace.testing.internal.pytest.plugin  # noqa: F401
    import ddtrace.testing.logs  # noqa: F401

    assert "ddtrace.internal.log_intake" in sys.modules
    assert "ddtrace.internal.logs" not in sys.modules


class TestLogsWriterSendEvents:
    """LogsWriter builds its requests with the shared encode_batches(), within its payload size cap."""

    def _make_writer(self, *results: Any) -> tuple[LogsWriter, Mock]:
        connector = Mock()
        connector.request.side_effect = list(results) or None
        if not results:
            connector.request.return_value = Mock(error_type=None)
        setup = Mock()
        setup.get_connector_for_subdomain.return_value = connector
        return LogsWriter(setup, service="test-service"), connector

    def _sent(self, connector: Mock) -> list[list[dict[str, Any]]]:
        return [json.loads(call.kwargs["data"]) for call in connector.request.call_args_list]

    def test_splits_by_event_count(self) -> None:
        writer, connector = self._make_writer()
        assert writer._send_events([{"message": "m"} for _ in range(2500)])
        assert [len(batch) for batch in self._sent(connector)] == [1000, 1000, 500]

    def test_sends_non_ascii_as_utf8(self) -> None:
        writer, connector = self._make_writer()
        assert writer._send_events([{"message": "\u4e2d"}])
        assert connector.request.call_args.kwargs["data"] == '[{"message": "\u4e2d"}]'.encode()

    def test_drops_only_an_event_too_large_for_a_request(self) -> None:
        writer, connector = self._make_writer()
        oversized = {"message": "x" * writer.max_payload_size}
        assert writer._send_events([oversized, {"message": "kept"}])
        assert self._sent(connector) == [[{"message": "kept"}]]

    def test_stops_at_the_first_failed_request(self) -> None:
        writer, connector = self._make_writer(Mock(error_type="network", error_description="down"))
        assert not writer._send_events([{"message": "m"} for _ in range(2500)])
        assert connector.request.call_count == 1
