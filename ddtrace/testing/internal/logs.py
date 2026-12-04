"""Agentless log submission for test sessions.

When DD_AGENTLESS_LOG_SUBMISSION_ENABLED=true (alongside DD_CIVISIBILITY_AGENTLESS_ENABLED=true),
log records emitted during tests are forwarded directly to the Datadog logs intake at
https://http-intake.logs.<DD_SITE>/api/v2/logs.

Each submitted record is enriched with dd.trace_id/dd.span_id (injected by the logging patch)
so logs appear correlated on the Test Run page in Test Optimization.
"""

from __future__ import annotations

import contextlib
import json
import logging
import socket

from ddtrace.internal.log_intake import MAX_BUFFER_EVENTS
from ddtrace.internal.log_intake import LogsIntakeHandler
from ddtrace.internal.log_intake import encode_batches
from ddtrace.testing.internal.http import BackendConnectorSetup
from ddtrace.testing.internal.http import Subdomain
from ddtrace.testing.internal.writer import BaseWriter
from ddtrace.testing.internal.writer import Event


_log = logging.getLogger(__name__)


class LogsWriter(BaseWriter):
    """Sends batches of log events to the Datadog logs intake as JSON."""

    # Flush more aggressively than the default 60 s so that the buffer drains continuously
    # during long-running tests and the teardown flush has less work to do.
    _FLUSH_INTERVAL_SECONDS = 5

    def __init__(self, connector_setup: BackendConnectorSetup, service: str) -> None:
        super().__init__(max_buffer_events=MAX_BUFFER_EVENTS)
        self.flush_interval_seconds = self._FLUSH_INTERVAL_SECONDS
        self.connector = connector_setup.get_connector_for_subdomain(Subdomain.LOGS)
        self._connectors = [self.connector]
        self.service = service
        self.hostname = socket.gethostname()

    def _encode_events(self, events: list[Event]) -> bytes:
        # Required by BaseWriter; requests are built by encode_batches(), as for the other logs writers.
        return json.dumps(events).encode("utf-8")

    def _send_events(self, events: list[Event]) -> bool:
        with contextlib.closing(encode_batches(events, max_bytes=self.max_payload_size)) as batches:
            for batch, count in batches:
                result = self.connector.request(
                    "POST",
                    "/api/v2/logs",
                    data=batch,
                    headers={"Content-Type": "application/json"},
                    send_gzip=True,
                )
                if result.error_type:
                    _log.warning("Failed to submit logs to Datadog logs intake: %s", result.error_description)
                    return False
                _log.debug("Submitted %d log event(s) to Datadog logs intake", count)
        return True


class LogsHandler(LogsIntakeHandler):
    """Logging handler that forwards records to the Datadog logs intake.

    Records are enriched with dd.trace_id/dd.span_id (present when the logging patch
    has been applied and a test span is active), then buffered in the LogsWriter for
    async delivery.
    """

    def __init__(self, writer: LogsWriter) -> None:
        super().__init__(service=writer.service, ddtags="datadog.product:citest", hostname=writer.hostname)
        self._writer = writer

    def emit(self, record: logging.LogRecord) -> None:
        # Respect the root logger's current level so that records from child loggers with a lower explicit
        # level don't bypass the level the user has configured globally.  Python's propagation skips the
        # parent logger's level check, so we have to enforce it here ourselves.
        root_level = logging.getLogger().level
        if root_level != logging.NOTSET and record.levelno < root_level:
            return
        super().emit(record)

    def _submit(self, event: Event) -> None:
        self._writer.put_event(event)
