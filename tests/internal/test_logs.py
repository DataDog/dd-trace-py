"""Tests for agentless submission of application logs (DD_AGENTLESS_ENABLED, DD_AGENTLESS_LOG_SUBMISSION_ENABLED)."""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import socket
import time
from typing import Any
from unittest import mock

import pytest

import ddtrace
from ddtrace.internal import logs as agentless_logs
from ddtrace.internal.log_intake import LogsIntakeWriter
from ddtrace.internal.logs import AgentlessLogsHandler
from ddtrace.internal.logs import disable_agentless_log_submission
from ddtrace.internal.logs import enable_agentless_log_submission
from tests.utils import logs_intake_receiver


# An unreachable local URL, used wherever a writer must not reach the network.
_UNREACHABLE_URL = "http://127.0.0.1:9"


@contextlib.contextmanager
def agentless_settings(env: dict[str, str] | None = None, remove: tuple[str, ...] = ()):
    """Run the body with a patched environment and freshly resolved agentless settings."""
    from ddtrace.internal.settings._agentless import config as agentless_config
    from tests.utils import reinitialize_agentless_config

    original_state = agentless_config.__dict__
    with mock.patch.dict(os.environ, env or {}):
        for key in remove:
            os.environ.pop(key, None)
        reinitialize_agentless_config()
        try:
            yield agentless_config
        finally:
            agentless_config.__dict__ = original_state


@contextlib.contextmanager
def patched_config(**attrs: Any):
    """Temporarily override ddtrace.config attributes.

    ``mock.patch.object`` cannot restore ``ddtrace.config`` attributes: it
    deletes the attribute on exit, which the Config machinery does not support.
    """
    originals = {key: getattr(ddtrace.config, key) for key in attrs}
    for key, value in attrs.items():
        setattr(ddtrace.config, key, value)
    try:
        yield
    finally:
        for key, value in originals.items():
            setattr(ddtrace.config, key, value)


@pytest.fixture(autouse=True)
def restore_logging_state():
    """Restore the root logger and turn agentless log submission off after every test."""
    root = logging.getLogger()
    handlers = list(root.handlers)
    level = root.level
    yield
    disable_agentless_log_submission()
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


class TestAgentlessLogsHandler:
    @pytest.fixture
    def mock_writer(self):
        return mock.Mock(spec=LogsIntakeWriter)

    @pytest.fixture
    def handler(self, mock_writer):
        with (
            patched_config(service="test-service", env="test-env", version="1.2.3", tags={}),
            mock.patch("ddtrace.internal.logs.get_hostname", return_value="test-host"),
        ):
            handler = AgentlessLogsHandler(mock_writer)
            logging.getLogger().addHandler(handler)
            try:
                yield handler
            finally:
                logging.getLogger().removeHandler(handler)

    def _log(self, logger_name="test.app", level="warning", message="a message"):
        logger = logging.getLogger(logger_name)
        logger.setLevel(logging.DEBUG)
        getattr(logger, level)(message)

    def test_payload_shape(self, handler, mock_writer):
        self._log()
        (event,) = mock_writer.enqueue.call_args[0]
        assert event["message"] == "a message"
        assert event["ddsource"] == "python"
        assert event["service"] == "test-service"
        assert event["hostname"] == "test-host"
        assert event["status"] == "warning"
        assert event["ddtags"] == "env:test-env,version:1.2.3"
        assert isinstance(event["date"], int)
        assert event["dd.trace_id"] == "0"
        assert event["dd.span_id"] == "0"

    def test_payload_ddtags_include_dd_tags(self, mock_writer):
        with patched_config(service="s", tags={"team": "apm"}, env="", version=""):
            handler = AgentlessLogsHandler(mock_writer)
            logging.getLogger().addHandler(handler)
            try:
                self._log()
                (event,) = mock_writer.enqueue.call_args[0]
                assert event["ddtags"] == "team:apm"
            finally:
                logging.getLogger().removeHandler(handler)

    def test_reads_service_metadata_for_every_record(self, handler, mock_writer):
        # As when the application reconfigures them after startup, e.g. with LLMObs.enable(service=...).
        with patched_config(service="later-service", env="later-env"):
            self._log()
        (event,) = mock_writer.enqueue.call_args[0]
        assert event["service"] == "later-service"
        assert event["ddtags"] == "env:later-env,version:1.2.3"

    def test_emit_does_not_write_the_per_record_service_to_the_handler(self, handler, mock_writer):
        # The threads that log emit records concurrently, so emit() must not write the record's
        # service to the handler: another record in flight could be tagged with it.
        handler._service, handler._ddtags = "configured-service", "configured:tags"
        with patched_config(service="per-record-service", env="per-record-env"):
            self._log()
        (event,) = mock_writer.enqueue.call_args[0]
        assert event["service"] == "per-record-service"
        assert event["ddtags"] == "env:per-record-env,version:1.2.3"
        assert handler._service == "configured-service"
        assert handler._ddtags == "configured:tags"

    def test_excludes_ddtrace_loggers(self, handler, mock_writer):
        self._log(logger_name="ddtrace")
        self._log(logger_name="ddtrace.internal.something")
        assert mock_writer.enqueue.call_count == 0
        self._log(logger_name="myapp.ddtrace")
        assert mock_writer.enqueue.call_count == 1


class TestLogSubmissionRequested:
    _OTEL_ENV = ("DD_LOGS_OTEL_ENABLED", "OTEL_LOGS_EXPORTER", "OTEL_SDK_DISABLED")

    @pytest.mark.parametrize(
        "env, expected",
        [
            ({"DD_AGENTLESS_ENABLED": "true"}, True),
            ({"DD_AGENTLESS_ENABLED": "true", "DD_LOGS_OTEL_ENABLED": "true"}, False),
            ({"DD_AGENTLESS_LOG_SUBMISSION_ENABLED": "true", "DD_LOGS_OTEL_ENABLED": "true"}, True),
            ({"DD_AGENTLESS_ENABLED": "true", "DD_AGENTLESS_LOG_SUBMISSION_ENABLED": "false"}, False),
            ({}, False),
        ],
    )
    def test_log_submission_requested(self, env, expected):
        from ddtrace.internal.settings._log_submission import log_submission_requested

        remove = tuple(
            k for k in ("DD_AGENTLESS_ENABLED", "DD_AGENTLESS_LOG_SUBMISSION_ENABLED") + self._OTEL_ENV if k not in env
        )
        with agentless_settings(dict(env, DD_API_KEY="test-key"), remove=remove):
            assert log_submission_requested() is expected


class TestEnable:
    def _enable_env(self, **extra: str) -> dict[str, str]:
        env = {
            "DD_AGENTLESS_LOG_SUBMISSION_ENABLED": "true",
            "DD_API_KEY": "test-key",
            "DD_AGENTLESS_LOG_SUBMISSION_URL": _UNREACHABLE_URL,
        }
        env.update(extra)
        return env

    @pytest.mark.parametrize("otel_logs", [False, True])
    @pytest.mark.parametrize(
        "env, remove",
        [({}, ("DD_API_KEY",)), ({"DD_AGENTLESS_LOG_SUBMISSION_URL": "ftp://example.com"}, ())],
        ids=["no API key", "invalid URL"],
    )
    def test_enable_without_valid_setup_warns_and_installs_nothing(self, env, remove, otel_logs):
        with (
            agentless_settings(self._enable_env(**env), remove=remove),
            mock.patch.object(ddtrace.config, "_otel_logs_enabled", otel_logs),
            mock.patch("ddtrace.internal.logs.logger") as mock_logger,
            mock.patch("ddtrace.internal.logs.LogsIntakeWriter") as writer_cls,
        ):
            assert not enable_agentless_log_submission()
            # OpenTelemetry logs are only turned off once their replacement is known to work.
            assert ddtrace.config._otel_logs_enabled is otel_logs
        writer_cls.assert_not_called()
        mock_logger.warning.assert_called_once()
        assert agentless_logs._handler is None
        assert logging.Logger.callHandlers is agentless_logs._original_call_handlers

    def test_explicit_setting_wins_over_otel_logs(self):
        with (
            agentless_settings(self._enable_env()),
            mock.patch.object(ddtrace.config, "_otel_logs_enabled", True),
            mock.patch("ddtrace.internal.logs.logger") as mock_logger,
            mock.patch("ddtrace.internal.logs.LogsIntakeWriter"),
        ):
            assert enable_agentless_log_submission()
            assert ddtrace.config._otel_logs_enabled is False
        mock_logger.warning.assert_called_once()
        assert "DD_LOGS_OTEL_ENABLED is ignored" in mock_logger.warning.call_args[0][0]
        assert agentless_logs._handler is not None

    def test_global_switch_leaves_logs_to_otel(self):
        with (
            agentless_settings(
                {"DD_AGENTLESS_ENABLED": "true", "DD_API_KEY": "test-key", "DD_LOGS_OTEL_ENABLED": "true"},
                remove=("DD_AGENTLESS_LOG_SUBMISSION_ENABLED",),
            ),
            mock.patch.object(ddtrace.config, "_otel_logs_enabled", True),
            mock.patch("ddtrace.internal.logs.logger") as mock_logger,
            mock.patch("ddtrace.internal.logs.LogsIntakeWriter") as writer_cls,
        ):
            assert not enable_agentless_log_submission()
            assert ddtrace.config._otel_logs_enabled is True
        writer_cls.assert_not_called()
        mock_logger.warning.assert_not_called()
        assert agentless_logs._handler is None

    def test_enable_submits_records_reaching_root(self):
        with (
            agentless_settings(self._enable_env()),
            mock.patch.object(ddtrace.config, "_otel_logs_enabled", False),
            mock.patch("ddtrace.internal.logs.LogsIntakeWriter") as writer_cls,
        ):
            assert enable_agentless_log_submission()
        writer_cls.assert_called_once_with(api_key="test-key", intake_url=_UNREACHABLE_URL)
        writer = writer_cls.return_value
        writer.start.assert_called_once()
        # No handler is added, so logging.lastResort and basicConfig() keep working.
        assert not any(isinstance(h, AgentlessLogsHandler) for h in logging.getLogger().handlers)

        logging.getLogger("test.app.child").warning("submitted")
        (event,) = writer.enqueue.call_args[0]
        assert event["message"] == "submitted"

        writer.enqueue.reset_mock()
        not_propagated = logging.getLogger("test.app.no_propagate")
        not_propagated.propagate = False
        try:
            not_propagated.warning("not submitted")
        finally:
            not_propagated.propagate = True
        logging.getLogger("ddtrace.internal.something").warning("not submitted either")
        writer.enqueue.assert_not_called()

    def test_ships_records_below_the_root_level(self):
        # Level filtering differs from the Test Optimization logs handler, which drops records
        # below the root logger's level. Agentless submission takes, as a root handler would,
        # everything that passed the emitting logger's own level check.
        with (
            agentless_settings(self._enable_env()),
            mock.patch.object(ddtrace.config, "_otel_logs_enabled", False),
            mock.patch("ddtrace.internal.logs.LogsIntakeWriter") as writer_cls,
        ):
            assert enable_agentless_log_submission()
        assert logging.getLogger().level >= logging.WARNING
        library = logging.getLogger("library.app")
        library.setLevel(logging.DEBUG)
        try:
            library.debug("debug while the root logger is at warning")
        finally:
            library.setLevel(logging.NOTSET)
        (event,) = writer_cls.return_value.enqueue.call_args[0]
        assert event["message"] == "debug while the root logger is at warning"

    def test_disable_stops_submission_and_discards_buffer(self):
        with (
            agentless_settings(self._enable_env()),
            mock.patch.object(ddtrace.config, "_otel_logs_enabled", False),
            mock.patch("ddtrace.internal.logs.LogsIntakeWriter") as writer_cls,
        ):
            assert enable_agentless_log_submission()
        writer = writer_cls.return_value

        disable_agentless_log_submission()

        assert logging.Logger.callHandlers is agentless_logs._original_call_handlers
        writer.discard.assert_called_once()
        logging.getLogger("test.app").warning("after disable")
        writer.enqueue.assert_not_called()
        # Disabling twice is a no-op.
        disable_agentless_log_submission()

    def test_enable_in_a_uwsgi_master_starts_in_each_worker(self):
        with (
            agentless_settings(self._enable_env()),
            mock.patch.object(ddtrace.config, "_otel_logs_enabled", False),
            mock.patch("ddtrace.internal.logs.uwsgi.will_fork_without_fork_hooks", return_value=True),
            mock.patch("ddtrace.internal.logs.forksafe") as forksafe,
            mock.patch("ddtrace.internal.logs.LogsIntakeWriter") as writer_cls,
        ):
            assert enable_agentless_log_submission()
            # No thread in the uWSGI master: its workers are forked without Python's fork hooks.
            writer_cls.assert_not_called()
            (start_in_worker,) = forksafe.register.call_args[0]
            start_in_worker()
        writer_cls.return_value.start.assert_called_once()
        forksafe.unregister.assert_called_once_with(start_in_worker)
        assert agentless_logs._handler is not None

    def test_submission_does_not_take_the_handler_lock(self):
        with (
            agentless_settings(self._enable_env()),
            mock.patch.object(ddtrace.config, "_otel_logs_enabled", False),
            mock.patch("ddtrace.internal.logs.LogsIntakeWriter") as writer_cls,
        ):
            assert enable_agentless_log_submission()
        handler = agentless_logs._handler
        assert handler is not None

        class ForbiddenLock:
            # handle() takes the handler lock, which dictConfig() can be waiting on too while
            # holding the logging module lock (deadlock). acquire() covers Python <3.13 and
            # __enter__ the `with self.lock:` of 3.13+: a lock merely held elsewhere would let
            # handle() wait it out and false-pass once the holder releases.
            def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
                raise AssertionError("handler lock acquired")

            def __enter__(self) -> ForbiddenLock:
                raise AssertionError("handler lock acquired")

            def release(self) -> None:
                pass

            def __exit__(self, *exc_info: Any) -> None:
                pass

        with mock.patch.object(handler, "lock", ForbiddenLock()):
            logging.getLogger("test.app").warning("submitted")
        writer_cls.return_value.enqueue.assert_called_once()

    def test_enable_defaults_to_site_intake(self):
        with (
            agentless_settings(self._enable_env(DD_SITE="datadoghq.eu"), remove=("DD_AGENTLESS_LOG_SUBMISSION_URL",)),
            mock.patch.object(ddtrace.config, "_otel_logs_enabled", False),
            mock.patch("ddtrace.internal.logs.LogsIntakeWriter") as writer_cls,
        ):
            assert enable_agentless_log_submission()
        writer_cls.assert_called_once_with(api_key="test-key", intake_url="https://http-intake.logs.datadoghq.eu")


@pytest.mark.subprocess(
    ddtrace_run=True,
    env=dict(
        DD_AGENTLESS_ENABLED="true",
        DD_AGENTLESS_LOG_SUBMISSION_ENABLED=None,
        DD_AGENTLESS_LOG_SUBMISSION_URL="http://127.0.0.1:9",
        DD_LOGS_OTEL_ENABLED=None,
        DD_API_KEY="test-key",
    ),
)
def test_global_switch_enables_submission_in_subprocess():
    """DD_AGENTLESS_ENABLED alone turns log submission on."""
    from ddtrace.internal import logs

    assert logs._handler is not None, "log submission not enabled by DD_AGENTLESS_ENABLED"


@pytest.mark.subprocess(ddtrace_run=True, env=dict(DD_AGENTLESS_LOG_SUBMISSION_ENABLED=None))
def test_not_imported_when_disabled_in_subprocess():
    """With the flag off, the log submission modules must not even be imported."""
    import sys

    assert "ddtrace.internal.logs" not in sys.modules, "log submission modules imported while disabled"


@pytest.mark.usefixtures("log_intake_receiver")
def test_submits_logs_to_intake_in_subprocess(ddtrace_run_python_code_in_subprocess, log_intake_receiver, monkeypatch):
    """Under ddtrace-run, application logs are submitted directly to the (overridden) intake URL."""
    env = os.environ.copy()
    env.update(
        {
            "DD_AGENTLESS_LOG_SUBMISSION_ENABLED": "true",
            "DD_API_KEY": "test-key",
            "DD_AGENTLESS_LOG_SUBMISSION_URL": log_intake_receiver.url,
            "DD_TRACE_AGENT_URL": log_intake_receiver.url,
            "DD_SERVICE": "agentless-logs-test",
        }
    )
    env.pop("DD_LOGS_OTEL_ENABLED", None)

    out, err, status, _ = ddtrace_run_python_code_in_subprocess(
        """
import logging

from ddtrace.internal.utils.formats import format_trace_id
from ddtrace.trace import tracer

logger = logging.getLogger("agentless.app")

# Without any logging configuration, warnings still reach stderr through logging.lastResort.
logger.warning("standalone message")

# basicConfig() still configures the root logger.
logging.basicConfig(level=logging.INFO, format="console: %(message)s")
logger.info("info message")

with tracer.trace("submission-op") as span:
    logger.warning("correlated message")
    print("TRACE_ID=%s" % format_trace_id(span.trace_id))
""",
        env=env,
    )
    assert status == 0, err
    err_text = err.decode() if isinstance(err, bytes) else err
    assert "standalone message" in err_text, err_text
    assert "console: info message" in err_text, err_text
    assert "console: correlated message" in err_text, err_text

    events = log_intake_receiver.events()
    messages = ("standalone message", "info message", "correlated message")
    submitted = [event for event in events if event.get("message") in messages]
    assert len(submitted) == 3, events

    by_message = {event["message"]: event for event in submitted}
    assert by_message["standalone message"]["dd.trace_id"] == "0"
    assert by_message["standalone message"]["status"] == "warning"
    assert by_message["standalone message"]["ddsource"] == "python"
    assert by_message["standalone message"]["service"] == "agentless-logs-test"
    assert by_message["info message"]["status"] == "info"

    out_text = out.decode() if isinstance(out, bytes) else out
    trace_id = next(line.split("=", 1)[1] for line in out_text.splitlines() if line.startswith("TRACE_ID="))
    correlated = by_message["correlated message"]
    assert correlated["dd.trace_id"] == trace_id
    assert correlated["dd.span_id"] != "0"


@pytest.mark.usefixtures("log_intake_receiver")
def test_logging_reconfiguration_keeps_submission(ddtrace_run_python_code_in_subprocess, log_intake_receiver, tmp_path):
    """basicConfig(force=True), dictConfig() and fileConfig() replace the root handlers; submission must survive."""
    config_file = tmp_path / "logging.ini"
    config_file.write_text(
        "[loggers]\nkeys=root\n\n"
        "[handlers]\nkeys=console\n\n"
        "[formatters]\nkeys=\n\n"
        "[logger_root]\nlevel=WARNING\nhandlers=console\n\n"
        "[handler_console]\nclass=StreamHandler\nargs=(sys.stderr,)\n"
    )
    env = os.environ.copy()
    env.update(
        {
            "DD_AGENTLESS_LOG_SUBMISSION_ENABLED": "true",
            "DD_API_KEY": "test-key",
            "DD_AGENTLESS_LOG_SUBMISSION_URL": log_intake_receiver.url,
            "DD_TRACE_AGENT_URL": log_intake_receiver.url,
        }
    )
    env.pop("DD_LOGS_OTEL_ENABLED", None)

    _, err, status, _ = ddtrace_run_python_code_in_subprocess(
        """
import logging
import logging.config

logger = logging.getLogger("reconfigured.app")

logging.basicConfig(force=True)
logger.warning("after basicConfig force")

logging.config.dictConfig({"version": 1, "disable_existing_loggers": False, "root": {"handlers": []}})
logger.warning("after dictConfig")

logging.config.fileConfig(%r, disable_existing_loggers=False)
logger.warning("after fileConfig")
"""
        % str(config_file),
        env=env,
    )
    assert status == 0, err

    messages = [event["message"] for event in log_intake_receiver.events()]
    for message in ("after basicConfig force", "after dictConfig", "after fileConfig"):
        assert messages.count(message) == 1, messages


def _run_against_unresponsive_intake(run, code: str, enabled: bool) -> tuple[int, float, Any]:
    with unresponsive_intake() as url:
        env = os.environ.copy()
        env.update({"DD_API_KEY": "test-key", "DD_AGENTLESS_LOG_SUBMISSION_URL": url})
        # A closed port, so the tracer's own shutdown flush fails fast.
        env["DD_TRACE_AGENT_URL"] = "http://127.0.0.1:9"
        env["DD_AGENTLESS_LOG_SUBMISSION_ENABLED"] = "true" if enabled else "false"
        env.pop("DD_LOGS_OTEL_ENABLED", None)
        start = time.monotonic()
        _, err, status, _ = run(code, env=env)
        return status, time.monotonic() - start, err


def test_sigterm_with_unresponsive_intake_exits_promptly(ddtrace_run_python_code_in_subprocess):
    """Pending logs must not delay a SIGTERM'd process: it exits as fast, and as SIGTERM'd, as with the feature off."""
    code = """
import logging
import os
import signal
import time

logging.getLogger("app").warning("pending")
os.kill(os.getpid(), signal.SIGTERM)
time.sleep(30)
"""
    off_status, off_elapsed, _ = _run_against_unresponsive_intake(ddtrace_run_python_code_in_subprocess, code, False)
    on_status, on_elapsed, err = _run_against_unresponsive_intake(ddtrace_run_python_code_in_subprocess, code, True)
    assert off_status == on_status == -signal.SIGTERM, err
    assert on_elapsed < off_elapsed + 0.5, (on_elapsed, off_elapsed)
