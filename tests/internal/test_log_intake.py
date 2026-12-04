"""Tests for the logs intake writer and handler shared by the products that submit logs."""

from __future__ import annotations

import contextlib
import functools
import io
import json
import logging
import os
import socket
import sys
import time
from typing import Any
from unittest import mock
import uuid

import pytest

from ddtrace.internal import log_intake
from ddtrace.internal.constants import LOG_ATTR_SPAN_ID
from ddtrace.internal.constants import LOG_ATTR_TRACE_ID
from ddtrace.internal.log_intake import LogsIntakeHandler
from ddtrace.internal.log_intake import LogsIntakeWriter
from tests.utils import logs_intake_receiver


# An unreachable local URL, used wherever a writer must not reach the network.
_UNREACHABLE_URL = "http://127.0.0.1:9"


@pytest.fixture(autouse=True)
def restore_root_logger():
    root = logging.getLogger()
    handlers = list(root.handlers)
    level = root.level
    yield
    root.handlers = handlers
    root.setLevel(level)


@contextlib.contextmanager
def unresponsive_intake():
    """An intake that accepts connections, through the listen backlog, and never responds."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    try:
        yield "http://127.0.0.1:%d" % server.getsockname()[1]
    finally:
        server.close()


@pytest.fixture
def log_intake_receiver():
    with logs_intake_receiver() as receiver:
        yield receiver


def _make_writer(**kwargs: Any) -> LogsIntakeWriter:
    kwargs.setdefault("api_key", "test-api-key")
    kwargs.setdefault("interval", 1000.0)
    kwargs.setdefault("timeout", 1)
    kwargs.setdefault("intake_url", _UNREACHABLE_URL)
    return LogsIntakeWriter(**kwargs)


def test_default_intake_url():
    assert log_intake.default_intake_url("datadoghq.eu") == "https://http-intake.logs.datadoghq.eu"


class TestLogsIntakeWriter:
    def test_intake_url(self):
        writer = _make_writer(intake_url="https://http-intake.logs.datadoghq.com")
        assert writer._url == "https://http-intake.logs.datadoghq.com/api/v2/logs"
        assert writer._endpoint == "/api/v2/logs"

        writer = _make_writer(intake_url="https://logs.example.com/base/path/")
        assert writer._url == "https://logs.example.com/base/path/api/v2/logs"
        assert writer._endpoint == "/base/path/api/v2/logs"

    def test_buffer_limit_drops_and_warns(self):
        writer = _make_writer()
        with mock.patch("ddtrace.internal.log_intake.logger") as mock_logger:
            for _ in range(writer._MAX_BUFFER_EVENTS + 1):
                writer.enqueue({"message": "too many"})
        mock_logger.warning.assert_called_with("log buffer full (limit is %d), dropping log", writer._MAX_BUFFER_EVENTS)
        assert len(writer._buffer) == writer._MAX_BUFFER_EVENTS

    def test_packs_split_by_event_count(self):
        writer = _make_writer()
        packs = list(writer._encode_packs([{"message": "m"} for _ in range(2500)]))
        assert [num for _, num in packs] == [1000, 1000, 500]

    def test_packs_split_by_request_size(self):
        writer = _make_writer()
        # Each entry is ~800KB, so seven of them exceed the 5MB request limit.
        big = {"message": "x" * (800 * 1024)}
        packs = list(writer._encode_packs([dict(big) for _ in range(8)]))
        assert len(packs) == 2
        assert sum(num for _, num in packs) == 8
        for pack, num in packs:
            assert len(pack) <= writer._MAX_REQUEST_BYTES
            assert num <= writer._MAX_EVENTS_PER_REQUEST

    def test_packs_encode_non_ascii_as_utf8(self):
        writer = _make_writer()
        # Escaped as \uXXXX, these would take 6 bytes each and exceed the 5MB request limit.
        message = "\u4e2d" * (1024 * 1024)
        ((pack, num),) = list(writer._encode_packs([{"message": message}]))
        assert num == 1
        assert len(pack) <= writer._MAX_REQUEST_BYTES
        assert json.loads(pack) == [{"message": message}]

    def test_packs_drop_event_larger_than_request(self):
        writer = _make_writer()
        # Control characters still expand to 6 bytes each once JSON-escaped.
        oversized = {"message": "\x00" * (1024 * 1024)}
        with mock.patch("ddtrace.internal.log_intake.logger") as mock_logger:
            packs = list(writer._encode_packs([oversized, {"message": "kept"}]))
        assert packs == [(b'[{"message": "kept"}]', 1)]
        mock_logger.warning.assert_called_once()

    def test_packs_drop_event_that_cannot_be_serialized(self):
        writer = _make_writer()
        with mock.patch("ddtrace.internal.log_intake.logger") as mock_logger:
            packs = list(writer._encode_packs([{"message": object()}, {"message": "kept"}]))
        assert packs == [(b'[{"message": "kept"}]', 1)]
        mock_logger.warning.assert_called_once()

    def test_flush_and_stop_waits_for_send_in_progress_within_deadline(self):
        writer = _make_writer()
        calls = mock.Mock()
        with (
            mock.patch.object(writer, "stop", calls.stop),
            mock.patch.object(writer, "join", calls.join),
            mock.patch.object(writer, "_flush", calls.flush),
        ):
            before = time.monotonic()
            writer.flush_and_stop()
        assert [call[0] for call in calls.mock_calls] == ["stop", "join", "flush"]
        assert calls.join.call_args == mock.call(writer._EXIT_FLUSH_SECONDS)
        (deadline,) = calls.flush.call_args.args
        assert before + writer._EXIT_FLUSH_SECONDS <= deadline <= time.monotonic() + writer._EXIT_FLUSH_SECONDS

    def test_flush_and_stop_gives_up_on_unresponsive_intake(self):
        with unresponsive_intake() as url:
            writer = _make_writer(intake_url=url)
            # Three requests' worth, each of which would otherwise wait for the 10s request timeout.
            for _ in range(2500):
                writer.enqueue({"message": "m"})
            with mock.patch("ddtrace.internal.log_intake.logger") as mock_logger:
                start = time.monotonic()
                writer.flush_and_stop()
                elapsed = time.monotonic() - start
        assert elapsed < writer._EXIT_FLUSH_SECONDS + 0.5, elapsed
        assert writer._buffer == []
        mock_logger.warning.assert_called_once_with(
            "dropped %d log(s) not sent before the process exit deadline", mock.ANY
        )

    def test_flush_checks_the_deadline_before_encoding(self):
        writer = _make_writer()
        for _ in range(2500):
            writer.enqueue({"message": "m"})
        with (
            mock.patch("ddtrace.internal.log_intake.json") as json_module,
            mock.patch.object(writer, "_post") as post,
            mock.patch("ddtrace.internal.log_intake.logger") as mock_logger,
        ):
            writer._flush(time.monotonic() - 1)
        json_module.dumps.assert_not_called()
        post.assert_not_called()
        mock_logger.warning.assert_called_once_with("dropped %d log(s) not sent before the process exit deadline", 2500)
        assert writer._buffer == []

    def test_flush_checks_the_deadline_between_rejected_events(self):
        writer = _make_writer()
        for _ in range(3):
            writer.enqueue({"message": "m"})
        now = [0.0]

        def dumps(*args: Any, **kwargs: Any) -> Any:
            # Encoding an event too large for a request takes until the deadline, and yields no pack.
            now[0] = 100.0
            return "x" * writer._MAX_REQUEST_BYTES

        with (
            mock.patch("ddtrace.internal.log_intake.json") as json_module,
            mock.patch("ddtrace.internal.log_intake.time") as mock_time,
            mock.patch.object(writer, "_post") as post,
            mock.patch("ddtrace.internal.log_intake.logger"),
        ):
            json_module.dumps.side_effect = dumps
            mock_time.monotonic.side_effect = lambda: now[0]
            writer._flush(50.0)
        assert json_module.dumps.call_count == 1
        post.assert_not_called()

    def test_flush_stops_building_packs_once_the_deadline_passes(self):
        writer = _make_writer()
        for _ in range(2500):
            writer.enqueue({"message": "m"})
        now = [0.0]

        def post(*args: Any) -> None:
            # Sending the first batch takes until the deadline.
            now[0] = 100.0

        with (
            mock.patch.object(writer, "_post", side_effect=post) as mock_post,
            mock.patch("ddtrace.internal.log_intake.time") as mock_time,
            mock.patch("ddtrace.internal.log_intake.logger") as mock_logger,
        ):
            mock_time.monotonic.side_effect = lambda: now[0]
            writer._flush(50.0)
        mock_post.assert_called_once()
        mock_logger.warning.assert_called_once_with("dropped %d log(s) not sent before the process exit deadline", 1500)

    def test_periodic_posts_gzipped_batches(self, log_intake_receiver):
        writer = _make_writer(intake_url=log_intake_receiver.url)
        writer.enqueue({"message": "hello", "status": "info"})
        writer.enqueue({"message": "world", "status": "error"})
        writer.periodic()

        assert len(log_intake_receiver.requests) == 1
        request = log_intake_receiver.requests[0]
        assert request.path == "/api/v2/logs"
        assert request.headers["dd-api-key"] == "test-api-key"
        assert request.headers["content-type"] == "application/json"
        assert [event["message"] for event in log_intake_receiver.events()] == ["hello", "world"]

    def test_periodic_drops_events_on_connection_error(self):
        writer = _make_writer(intake_url=_UNREACHABLE_URL)
        writer.enqueue({"message": "hello"})
        with mock.patch("ddtrace.internal.log_intake.logger") as mock_logger:
            writer.periodic()
        mock_logger.error.assert_called_once()
        # The batch was taken out of the buffer and dropped, not re-queued forever.
        assert writer._buffer == []

    def test_periodic_logs_error_response(self):
        writer = _make_writer()
        response = mock.Mock()
        response.status = 403
        response.read.return_value = b'{"errors": []}'
        connection = mock.Mock()
        connection.getresponse.return_value = response

        writer.enqueue({"message": "hello"})
        with (
            mock.patch("ddtrace.internal.log_intake.get_connection", return_value=connection),
            mock.patch("ddtrace.internal.log_intake.logger") as mock_logger,
        ):
            writer.periodic()

        mock_logger.error.assert_called_once_with(
            "failed to send %d logs to %r, got response code %r, status: %r",
            1,
            writer._url,
            403,
            b'{"errors": []}',
            extra={"send_to_telemetry": False},
        )
        connection.close.assert_called_once()
        assert writer._buffer == []


class _CollectingHandler(LogsIntakeHandler):
    def __init__(self, submitted: mock.Mock) -> None:
        super().__init__(service="test-service", ddtags="team:apm", hostname="test-host")
        self.submitted = submitted

    def _submit(self, event: dict[str, Any]) -> None:
        self.submitted(event)


class TestLogsIntakeHandler:
    @pytest.fixture
    def submitted(self):
        return mock.Mock()

    @pytest.fixture
    def handler(self, submitted):
        handler = _CollectingHandler(submitted)
        logging.getLogger().addHandler(handler)
        try:
            yield handler
        finally:
            logging.getLogger().removeHandler(handler)

    def _log(self, logger_name="test.app", level="warning", message="a message"):
        logger = logging.getLogger(logger_name)
        logger.setLevel(logging.DEBUG)
        getattr(logger, level)(message)

    def test_payload_shape(self, handler, submitted):
        self._log()
        (event,) = submitted.call_args[0]
        assert event["message"] == "a message"
        assert event["ddsource"] == "python"
        assert event["service"] == "test-service"
        assert event["hostname"] == "test-host"
        assert event["status"] == "warning"
        assert event["ddtags"] == "team:apm"
        assert isinstance(event["date"], int)
        assert event["dd.trace_id"] == "0"
        assert event["dd.span_id"] == "0"

    def test_payload_includes_traceback(self, handler, submitted):
        try:
            raise ValueError("boom")
        except ValueError:
            self._log(level="exception")
        (event,) = submitted.call_args[0]
        assert event["message"].startswith("a message\nTraceback")
        assert "ValueError: boom" in event["message"]

    def test_does_not_leak_the_traceback_into_later_handlers(self, handler, submitted):
        class RedactingFormatter(logging.Formatter):
            def formatException(self, exc_info):
                return "[REDACTED]"

        stream = io.StringIO()
        application_handler = logging.StreamHandler(stream)
        application_handler.setFormatter(RedactingFormatter())
        # A logger of its own, so that handlers other than these two (e.g. pytest's) cannot cache the traceback.
        logger = logging.getLogger("test.app.redaction")
        logger.propagate = False
        logger.addHandler(handler)
        logger.addHandler(application_handler)
        try:
            try:
                raise ValueError("boom")
            except ValueError:
                logger.exception("a message")
        finally:
            logger.handlers.clear()
            logger.propagate = True
        (event,) = submitted.call_args[0]
        assert "ValueError: boom" in event["message"]
        assert "[REDACTED]" in stream.getvalue()
        assert "ValueError" not in stream.getvalue()

    def test_does_not_set_exc_text_on_the_record(self, handler, submitted):
        record = logging.LogRecord("test.app", logging.ERROR, __file__, 1, "a message", None, None)
        try:
            raise ValueError("boom")
        except ValueError:
            record.exc_info = sys.exc_info()
        handler.handle(record)
        (event,) = submitted.call_args[0]
        assert "ValueError: boom" in event["message"]
        assert record.exc_text is None

    def test_ignores_custom_formatter(self, handler, submitted):
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        self._log()
        (event,) = submitted.call_args[0]
        assert event["message"] == "a message"

    def test_truncates_huge_message(self, handler, submitted):
        logging.getLogger("test.app").setLevel(logging.DEBUG)
        logging.getLogger("test.app").warning("x" * (2 * 1024 * 1024))
        (event,) = submitted.call_args[0]
        assert event["message"].endswith("... [truncated]")
        assert len(event["message"]) <= handler._MAX_MESSAGE_BYTES

    def test_truncates_huge_non_ascii_message_by_bytes(self, handler, submitted):
        logging.getLogger("test.app").setLevel(logging.DEBUG)
        logging.getLogger("test.app").warning("\u4e2d" * (1024 * 1024))
        (event,) = submitted.call_args[0]
        assert event["message"].endswith("... [truncated]")
        assert len(event["message"].encode("utf-8")) <= handler._MAX_MESSAGE_BYTES

    def test_uses_injected_trace_attributes(self, handler, submitted):
        record = logging.LogRecord("test.app", logging.WARNING, "path", 1, "m", (), None)
        record.__dict__[LOG_ATTR_TRACE_ID] = "123"
        record.__dict__[LOG_ATTR_SPAN_ID] = "456"
        handler.handle(record)
        (event,) = submitted.call_args[0]
        assert event["dd.trace_id"] == "123"
        assert event["dd.span_id"] == "456"

    def test_correlation_attributes_from_extra_are_strings(self, handler, submitted):
        trace_id = uuid.uuid4()
        logging.getLogger("test.app").warning("m", extra={LOG_ATTR_TRACE_ID: trace_id, LOG_ATTR_SPAN_ID: 42})
        (event,) = submitted.call_args[0]
        assert event["dd.trace_id"] == str(trace_id)
        assert event["dd.span_id"] == "42"

    def test_payload_includes_traceback_from_exc_text(self, handler, submitted):
        # As rebuilt from another process, e.g. by SocketHandler: the traceback text without exc_info.
        record = logging.makeLogRecord({"name": "test.app", "levelno": logging.ERROR, "msg": "a message"})
        record.exc_text = "Traceback (most recent call last):\nValueError: boom"
        handler.handle(record)
        (event,) = submitted.call_args[0]
        assert event["message"] == "a message\nTraceback (most recent call last):\nValueError: boom"

    def test_does_not_call_the_log_record_factory_again(self, handler, submitted):
        default_factory = logging.getLogRecordFactory()

        def factory(*args: Any, **kwargs: Any) -> Any:
            record = default_factory(*args, **kwargs)
            # Like an application factory deriving attributes from the level, which is None when called
            # by logging.makeLogRecord().
            record.is_error = record.levelno >= logging.ERROR
            return record

        logging.setLogRecordFactory(factory)
        try:
            try:
                raise ValueError("boom")
            except ValueError:
                self._log(level="exception")
        finally:
            logging.setLogRecordFactory(default_factory)
        (event,) = submitted.call_args[0]
        assert "ValueError: boom" in event["message"]

    def test_handle_error_does_not_raise(self, handler):
        record = logging.LogRecord("test.app", logging.WARNING, "path", 1, "m", (), None)
        with mock.patch.object(handler, "_submit", side_effect=RuntimeError("nope")):
            with mock.patch.object(handler, "handleError") as handle_error:
                handler.handle(record)
            handle_error.assert_called_once()


# Starts a writer that submits to the intake URL given as the first argument.
_WRITER_SCRIPT = """
import sys

from ddtrace.internal.log_intake import LogsIntakeWriter

writer = LogsIntakeWriter(api_key="test-key", intake_url=sys.argv[1], interval=1000.0)
writer.start()
"""


def test_starting_a_writer_does_not_install_the_module_watchdog(run_python_code_in_subprocess):
    """Starting a writer must not install the module watchdog as a side effect.

    Only the bootstrap installs it, and with it module cloning; a process that only submits
    logs, such as one using the extracted testing package without the tracer, must not get its
    imports reshaped by a process-wide import hook. Importing ddtrace in this repository already
    installs the watchdog through unrelated modules (e.g. ddtrace.internal.threads registers a
    hook on threading), so this uninstalls it first to reproduce a standalone package.
    """
    code = """
import sys

from ddtrace.internal.log_intake import LogsIntakeWriter
from ddtrace.internal.module import ModuleWatchdog

ModuleWatchdog.uninstall()
assert not ModuleWatchdog.is_installed()

writer = LogsIntakeWriter(api_key="test-key", intake_url=sys.argv[1], interval=1000.0)
writer.start()

assert not ModuleWatchdog.is_installed(), "starting a writer must not install the module watchdog"
"""
    _, err, status, _ = run_python_code_in_subprocess(code, args=(_UNREACHABLE_URL,))
    assert status == 0, err


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires the fork start method")
def test_flushes_at_exit_and_from_forked_children(run_python_code_in_subprocess, log_intake_receiver):
    """What is buffered is sent once at exit, by the process that buffered it: a fork child does not resend it."""
    code = (
        _WRITER_SCRIPT
        + """
import os

writer.enqueue({"message": "before fork"})
pid = os.fork()
if pid == 0:
    writer.enqueue({"message": "from child"})
    sys.exit(0)
os.waitpid(pid, 0)
writer.enqueue({"message": "after fork"})
"""
    )
    _, err, status, _ = run_python_code_in_subprocess(code, args=(log_intake_receiver.url,))
    assert status == 0, err

    messages = [event["message"] for event in log_intake_receiver.events()]
    for message in ("before fork", "from child", "after fork"):
        assert messages.count(message) == 1, messages


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires the fork start method")
@pytest.mark.parametrize("module_cloning", [False, True])
def test_flushes_from_multiprocessing_workers(
    run_python_code_in_subprocess, ddtrace_run_python_code_in_subprocess, log_intake_receiver, module_cloning
):
    """Fork-started workers leave through os._exit(), skipping atexit, and must still flush.

    That includes what their non-daemon threads log after the target returns, `Pool` workers after
    close() and join(), and with module cloning, where the application has its own copy of
    multiprocessing.
    """
    code = (
        _WRITER_SCRIPT
        + """
import multiprocessing
import threading
import time


def work(message):
    writer.enqueue({"message": message})


def work_in_thread():
    def log_late():
        time.sleep(0.2)
        writer.enqueue({"message": "from non-daemon thread"})

    threading.Thread(target=log_late).start()


if __name__ == "__main__":
    context = multiprocessing.get_context("fork")
    for target, args in ((work, ("from process",)), (work_in_thread, ())):
        process = context.Process(target=target, args=args)
        process.start()
        process.join()
    # close() and join() let the worker exit normally; the context manager would terminate it.
    pool = context.Pool(1)
    pool.apply(work, ("from pool",))
    pool.close()
    pool.join()
"""
    )
    if module_cloning:
        env = dict(os.environ, DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE="true", DD_TRACE_AGENT_URL=log_intake_receiver.url)
        run = functools.partial(ddtrace_run_python_code_in_subprocess, env=env)
    else:
        run = run_python_code_in_subprocess
    _, err, status, _ = run(code, args=(log_intake_receiver.url,))
    assert status == 0, err

    messages = [event["message"] for event in log_intake_receiver.events()]
    for message in ("from process", "from non-daemon thread", "from pool"):
        assert messages.count(message) == 1, messages


def test_exit_with_unresponsive_intake_is_delayed_at_most_by_the_deadline(run_python_code_in_subprocess):
    """A normal exit waits for an intake that never responds no longer than the exit flush deadline."""
    code = (
        _WRITER_SCRIPT
        + """
for _ in range(2500):
    writer.enqueue({"message": "pending"})
"""
    )
    with unresponsive_intake() as url:
        start = time.monotonic()
        _, err, status, _ = run_python_code_in_subprocess("import sys", args=(url,))
        baseline = time.monotonic() - start
        start = time.monotonic()
        _, err, status, _ = run_python_code_in_subprocess(code, args=(url,))
        elapsed = time.monotonic() - start
    assert status == 0, err
    assert elapsed < baseline + LogsIntakeWriter._EXIT_FLUSH_SECONDS + 1.0, (elapsed, baseline)


def test_discard_drops_buffered_events_and_leaves_the_exit_flush(log_intake_receiver):
    writer = _make_writer(intake_url=log_intake_receiver.url)
    writer.start()
    writer.enqueue({"message": "discarded"})
    writer.discard()
    assert writer._buffer == []
    assert writer not in log_intake._started_writers
    log_intake._flush_started_writers()
    assert log_intake_receiver.events() == []
