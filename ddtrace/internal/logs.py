"""Agentless submission of application logs to the Datadog logs intake.

With DD_AGENTLESS_ENABLED (or DD_AGENTLESS_LOG_SUBMISSION_ENABLED) and DD_API_KEY, records that
propagate to the root logger are batched and POSTed to /api/v2/logs without going through the
Datadog Agent. Records are submitted once they pass the emitting logger's level check, as a root
handler would receive them: a logger set to DEBUG has its DEBUG records submitted even while the
root logger is at WARNING (the Test Optimization handler instead drops records below the root
level). This is the tracer's wiring; the writer and handler base live in log_intake.
"""

from __future__ import annotations

import logging
import typing as t

from ddtrace import config
from ddtrace.internal import forksafe
from ddtrace.internal import uwsgi
from ddtrace.internal.hostname import get_hostname
from ddtrace.internal.log_intake import LogsIntakeHandler
from ddtrace.internal.log_intake import LogsIntakeWriter
from ddtrace.internal.log_intake import default_intake_url
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings._agentless import config as agentless_config
from ddtrace.internal.settings._log_submission import log_submission_requested
from ddtrace.internal.utils.http import verify_url


logger = get_logger(__name__)


class AgentlessLogsHandler(LogsIntakeHandler):
    """Forwards application log records that propagate to the root logger to a LogsIntakeWriter."""

    def __init__(self, writer: LogsIntakeWriter) -> None:
        super().__init__(service="", ddtags="", hostname=get_hostname())
        self._writer = writer

    def discard(self) -> None:
        """Stop the writer, dropping the records it buffered but has not sent yet."""
        self._writer.discard()

    def emit(self, record: logging.LogRecord) -> None:
        # Submitting ddtrace's own logs could feed back into themselves (e.g. send failures).
        if record.name == "ddtrace" or record.name.startswith("ddtrace."):
            return
        super().emit(record)

    def _service_and_tags(self, record: logging.LogRecord) -> tuple[str, str]:
        # Read for every record: the application can change them after startup (e.g. through
        # `LLMObs.enable(service=...)`), and logs must keep matching the traces they correlate
        # with. Computed here rather than written to the handler in emit(): the threads that
        # log emit records concurrently, and one record could pick up another's service.
        tags = dict(config.tags)
        if config.env:
            tags["env"] = config.env
        if config.version:
            tags["version"] = config.version
        return config.service or "", ",".join("%s:%s" % (key, value) for key, value in tags.items())

    def _submit(self, event: dict[str, t.Any]) -> None:
        self._writer.enqueue(event)


_handler: t.Optional[AgentlessLogsHandler] = None
_original_call_handlers = logging.Logger.callHandlers


def _call_handlers(self: logging.Logger, record: logging.LogRecord) -> None:
    _original_call_handlers(self, record)
    handler = _handler
    if handler is None:
        return
    # Submit what a root handler would receive, without being one: a root handler would
    # suppress logging.lastResort (the stderr output of apps with no logging configuration),
    # turn a later basicConfig() into a no-op, and be removed by dictConfig()/fileConfig().
    # A Logger subclass that overrides callHandlers() without calling the base one is not captured.
    logger_ = self
    while logger_.parent is not None:
        if not logger_.propagate:
            return
        logger_ = logger_.parent
    # emit() rather than handle(): handle() holds the handler lock, and the writer logs (e.g. when its
    # buffer is full) through ddtrace's logger, which needs the logging module lock that
    # dictConfig()/fileConfig() hold while waiting for handler locks. emit() is thread-safe on its own.
    handler.emit(record)


def enable_agentless_log_submission() -> bool:
    """Start submitting log records to the logs intake; return whether submission was enabled."""
    if not log_submission_requested():
        return False
    if not agentless_config.api_key:
        logger.warning(
            "DD_AGENTLESS_LOG_SUBMISSION_ENABLED is set but DD_API_KEY is not set; logs will not be submitted."
        )
        return False

    intake_url = agentless_config.log_submission_url or default_intake_url(agentless_config.site)
    try:
        verify_url(intake_url)
    except ValueError:
        logger.warning("Invalid logs intake URL %r; logs will not be submitted.", intake_url, exc_info=True)
        return False

    if config._otel_logs_enabled:
        # Only now that the replacement is known to work: the OpenTelemetry logs provider is only set up
        # once opentelemetry is imported, after this.
        logger.warning(
            "DD_LOGS_OTEL_ENABLED is ignored because DD_AGENTLESS_LOG_SUBMISSION_ENABLED is set; "
            "logs are submitted to the Datadog logs intake instead."
        )
        config._otel_logs_enabled = False

    if uwsgi.will_fork_without_fork_hooks():
        # A uWSGI master that forks its workers without Python's fork hooks hangs a worker forked while
        # another thread holds the GIL, so start in each worker instead, as the products manager does.
        def _start_in_worker() -> None:
            forksafe.unregister(_start_in_worker)
            _start(intake_url)

        forksafe.register(_start_in_worker)
    else:
        _start(intake_url)
    return True


def _start(intake_url: str) -> None:
    global _handler
    writer = LogsIntakeWriter(api_key=t.cast(str, agentless_config.api_key), intake_url=intake_url)
    writer.start()
    _handler = AgentlessLogsHandler(writer)
    logging.Logger.callHandlers = _call_handlers  # type: ignore[method-assign]


def disable_agentless_log_submission() -> None:
    """Stop submitting log records and discard the ones not sent yet.

    The Test Optimization pytest plugin calls this so that test sessions submit logs only
    through its own handler, as they did before agentless log submission covered APM.
    """
    global _handler
    handler, _handler = _handler, None
    if handler is None:
        return
    if logging.Logger.callHandlers is _call_handlers:
        logging.Logger.callHandlers = _original_call_handlers  # type: ignore[method-assign]
    handler.discard()
