"""Tests for log correlation and agentless log submission in the ddtrace.testing pytest plugin.

Log correlation (DD_LOGS_INJECTION): log records emitted during a test carry the test's
dd.trace_id/dd.span_id, injected by the ddtrace logging patch.

Agentless log submission (DD_AGENTLESS_LOG_SUBMISSION_ENABLED): log records are forwarded to
the Datadog logs intake, also enriched with trace/span IDs via the logging patch.

Uses subprocess runs so env vars are picked up by ddtrace during initialisation.
"""

from __future__ import annotations

import os

from _pytest.pytester import Pytester
import msgpack
import pytest

from tests.utils import logs_intake_receiver


@pytest.fixture()
def subprocess_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate pytester subprocesses from the outer CI environment.

    pytester.runpytest_subprocess() inherits the full parent environment, so the inner
    subprocess picks up CI env vars that interfere with the test:

    - _DD_CIVISIBILITY_USE_CI_CONTEXT_PROVIDER: disables the trace filter and log submission.
    - Agent URL / EVP proxy vars: cause SessionManager.detect_setup() to attempt (and fail)
      a connection to an unreachable agent.  Force agentless mode with a fake API key instead,
      so detect_setup() succeeds without network calls and get_settings() falls back to
      defaults on auth failure.

    Note: agentless mode only affects how the backend *connector* is created (no network call
    during init).  The plugin features under test — log injection, LogsHandler installation —
    are connector-agnostic and behave identically in both modes.
    """
    monkeypatch.delenv("_DD_CIVISIBILITY_USE_CI_CONTEXT_PROVIDER", raising=False)
    monkeypatch.delenv("_CI_DD_API_KEY", raising=False)
    monkeypatch.setenv("DD_CIVISIBILITY_AGENTLESS_ENABLED", "true")
    monkeypatch.setenv("DD_API_KEY", "test-key")
    # The global switch now also turns log submission on; tests opt in explicitly.
    monkeypatch.delenv("DD_AGENTLESS_ENABLED", raising=False)


# Infrastructure mock plugin — loaded via "-p dd_log_corr_infra".
#
# The subprocess_env fixture sets DD_CIVISIBILITY_AGENTLESS_ENABLED=true and
# DD_API_KEY=test-key so that SessionManager.detect_setup() succeeds without network
# calls (agentless mode) and get_settings() falls back to defaults on auth failure.
#
# This plugin's pytest_configure then replaces the writer *instances* on the already-created
# SessionManager with mocks, preventing any event data from being sent to Datadog.
_INFRA_PLUGIN = """\
from unittest.mock import Mock


def pytest_configure(config):
    # Replace the already-created writer instances on the SessionManager with mocks.
    # The real writers are constructed during pytest_load_initial_conftests (before this
    # hook fires), but they only start background threads and make HTTP calls when
    # start() is called in pytest_sessionstart (after this hook).  Swapping them here
    # prevents any network I/O and CI Visibility data leakage.
    from ddtrace.testing.internal.pytest.plugin import SESSION_MANAGER_STASH_KEY, _stash_get

    session_manager = _stash_get(config, SESSION_MANAGER_STASH_KEY, None)
    if session_manager is not None:
        session_manager.writer = Mock()
        session_manager.coverage_writer = Mock()
"""


# Variant of _INFRA_PLUGIN that makes the ddtrace logging patch unimportable,
# simulating an environment where the contrib logging module is missing.
_INFRA_PLUGIN_NO_LOGGING_PATCH = """\
import sys
from unittest.mock import Mock


def pytest_configure(config):
    # Setting a module to None in sys.modules causes ImportError on subsequent imports.
    sys.modules["ddtrace.contrib.internal.logging.patch"] = None

    from ddtrace.testing.internal.pytest.plugin import SESSION_MANAGER_STASH_KEY, _stash_get

    session_manager = _stash_get(config, SESSION_MANAGER_STASH_KEY, None)
    if session_manager is not None:
        session_manager.writer = Mock()
        session_manager.coverage_writer = Mock()
"""


# ---------------------------------------------------------------------------
# Test file content strings — each asserts directly so a passing subprocess
# (exit 0) proves the feature works.
# ---------------------------------------------------------------------------

_TEST_WITH_LOG_CORRELATION = """\
import logging
import ddtrace
from ddtrace.internal.utils.formats import format_trace_id


class _CaptureHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


def test_log_correlation():
    handler = _CaptureHandler()
    logger = logging.getLogger("dd_log_corr_test")
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    logger.warning("correlation check")

    assert len(handler.records) == 1, f"Expected 1 record, got {len(handler.records)}"
    record = handler.records[0]

    assert hasattr(record, "dd.trace_id"), (
        f"dd.trace_id missing from log record. "
        f"Is DD_LOGS_INJECTION set? Record keys: {sorted(record.__dict__)}"
    )
    assert hasattr(record, "dd.span_id"), "dd.span_id missing from log record"

    active = ddtrace.tracer.context_provider.active()
    assert active is not None, "No active ddtrace span during test"

    assert getattr(record, "dd.span_id") == str(active.span_id), (
        f"span_id mismatch: log has {getattr(record, 'dd.span_id')!r}, "
        f"active span has {active.span_id}"
    )
    assert getattr(record, "dd.trace_id") == format_trace_id(active.trace_id), (
        f"trace_id mismatch: log has {getattr(record, 'dd.trace_id')!r}, "
        f"active span has {active.trace_id}"
    )
"""

_TEST_WITHOUT_LOG_INJECTION = """\
import logging


class _CaptureHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


def test_no_trace_ids_without_logs_injection():
    handler = _CaptureHandler()
    logger = logging.getLogger("dd_no_injection_test")
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    logger.warning("no injection")

    assert len(handler.records) == 1
    record = handler.records[0]
    assert not hasattr(record, "dd.trace_id"), (
        "dd.trace_id should not be injected when DD_LOGS_INJECTION is not set"
    )
    assert not hasattr(record, "dd.span_id"), (
        "dd.span_id should not be injected when DD_LOGS_INJECTION is not set"
    )
"""

_TEST_AGENTLESS_HANDLER_INSTALLED = """\
import logging
import ddtrace
from ddtrace.internal.utils.formats import format_trace_id
from ddtrace.testing.internal.logs import LogsHandler


def test_agentless_handler_installed_and_forwards():
    root_handlers = logging.getLogger().handlers
    logs_handlers = [h for h in root_handlers if isinstance(h, LogsHandler)]
    assert len(logs_handlers) == 1, (
        f"Expected 1 LogsHandler on root logger, got {len(logs_handlers)}: {root_handlers}"
    )

    captured = []
    logs_handlers[0]._writer.put_event = lambda e: captured.append(e)

    logger = logging.getLogger("agentless_test")
    logger.warning("agentless check")

    assert len(captured) == 1, f"Expected 1 forwarded event, got {len(captured)}"
    event = captured[0]

    active = ddtrace.tracer.context_provider.active()
    assert active is not None, "No active ddtrace span"

    assert event["dd.trace_id"] == format_trace_id(active.trace_id), (
        f"trace_id mismatch: event has {event['dd.trace_id']!r}, active span has {active.trace_id}"
    )
    assert event["dd.span_id"] == str(active.span_id), (
        f"span_id mismatch: event has {event['dd.span_id']!r}, active span has {active.span_id}"
    )
    assert event["message"] == "agentless check"
    assert event["status"] == "warning"
"""

_TEST_NO_HANDLER_WITHOUT_FLAG = """\
import logging
from ddtrace.testing.internal.logs import LogsHandler


def test_no_handler_without_submission_flag():
    logs_handlers = [h for h in logging.getLogger().handlers if isinstance(h, LogsHandler)]
    assert len(logs_handlers) == 0, (
        "LogsHandler should not be installed when DD_AGENTLESS_LOG_SUBMISSION_ENABLED is not set"
    )
"""

_TEST_ROOT_LEVEL_FILTERING = """\
import logging
from ddtrace.testing.internal.logs import LogsHandler


def test_root_level_filters_child_logger_records():
    logging.root.setLevel(logging.ERROR)

    logs_handlers = [h for h in logging.getLogger().handlers if isinstance(h, LogsHandler)]
    assert len(logs_handlers) == 1

    captured = []
    logs_handlers[0]._writer.put_event = lambda e: captured.append(e)

    # Child logger with an explicit level below root's ERROR. Python's propagation passes its
    # records directly to root's handlers WITHOUT re-checking root's level — our LogsHandler.emit
    # must enforce root's level itself.
    child = logging.getLogger("root_level_test")
    child.setLevel(logging.WARNING)

    child.warning("should be filtered")
    child.error("should be forwarded")

    assert len(captured) == 1, f"Expected 1 forwarded event (ERROR only), got {len(captured)}"
    assert captured[0]["message"] == "should be forwarded"
    assert captured[0]["status"] == "error"
"""

# A test that emits a log record during the session; with log submission enabled the record
# would be uploaded to the logs intake, with it disabled nothing may be sent for it.
_TEST_WITH_LOG_EMISSION = """\
import logging


def test_emits_logs():
    logging.getLogger("agentless_opt_out").warning("opt-out probe")
"""

# Loaded with "-p", so it is imported before the plugin's pytest_load_initial_conftests runs: it
# records whether the ddtrace bootstrap (ddtrace-run) had started APM agentless log submission.
_APM_LOGS_PROBE_PLUGIN = """\
import logging

from ddtrace.internal import logs

ENABLED_AT_STARTUP = logs._handler is not None

# Buffered by the APM writer before the plugin turns it off; it must be discarded, not sent.
logging.getLogger("pre_session").warning("pre-session record")
"""

_TEST_APM_LOG_SUBMISSION_DISABLED = """\
import logging

import dd_apm_logs_probe
from ddtrace.internal import logs
from ddtrace.testing.internal.logs import LogsHandler

EXPECTED_LOGS_HANDLERS = {expected_logs_handlers}


def test_apm_log_submission_disabled():
    assert dd_apm_logs_probe.ENABLED_AT_STARTUP, "the bootstrap did not start APM log submission"
    assert logs._handler is None, "APM log submission still enabled during the test session"
    assert logging.Logger.callHandlers is logs._original_call_handlers
    logs_handlers = [h for h in logging.getLogger().handlers if isinstance(h, LogsHandler)]
    assert len(logs_handlers) == EXPECTED_LOGS_HANDLERS, logging.getLogger().handlers
"""


class TestLogCorrelation:
    def test_log_records_carry_test_span_ids(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch, subprocess_env: None
    ) -> None:
        """Logs emitted during a test must have dd.trace_id/dd.span_id matching the active test span."""
        monkeypatch.setenv("DD_LOGS_INJECTION", "true")

        pytester.makepyfile(dd_log_corr_infra=_INFRA_PLUGIN)
        pytester.makepyfile(test_file=_TEST_WITH_LOG_CORRELATION)

        result = pytester.runpytest_subprocess("--ddtrace", "-p", "dd_log_corr_infra", "-v", "-s")
        result.assert_outcomes(passed=1)

    def test_logging_patch_import_error_does_not_crash_session(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch, subprocess_env: None
    ) -> None:
        """If the ddtrace logging patch module cannot be imported, the session must not crash.

        A warning is emitted and tests continue to run normally.
        """
        monkeypatch.setenv("DD_LOGS_INJECTION", "true")

        pytester.makepyfile(dd_log_corr_infra=_INFRA_PLUGIN_NO_LOGGING_PATCH)
        pytester.makepyfile(test_file="def test_pass(): pass")

        result = pytester.runpytest_subprocess("--ddtrace", "-p", "dd_log_corr_infra", "-v", "-s")
        result.assert_outcomes(passed=1)

    def test_without_logs_injection_no_ids_injected(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch, subprocess_env: None
    ) -> None:
        """Without DD_LOGS_INJECTION, log records must not have dd.trace_id/dd.span_id."""
        monkeypatch.setenv("DD_LOGS_INJECTION", "false")

        pytester.makepyfile(dd_log_corr_infra=_INFRA_PLUGIN)
        pytester.makepyfile(test_file=_TEST_WITHOUT_LOG_INJECTION)

        result = pytester.runpytest_subprocess("--ddtrace", "-p", "dd_log_corr_infra", "-v", "-s")
        result.assert_outcomes(passed=1)


class TestAgentlessLogSubmission:
    def test_handler_installed_and_forwards_logs(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch, subprocess_env: None
    ) -> None:
        """LogsHandler must be installed and forward events with correct trace IDs when both agentless flags are set."""
        monkeypatch.setenv("DD_AGENTLESS_LOG_SUBMISSION_ENABLED", "true")
        monkeypatch.setenv("DD_CIVISIBILITY_AGENTLESS_ENABLED", "true")

        pytester.makepyfile(dd_log_corr_infra=_INFRA_PLUGIN)
        pytester.makepyfile(test_file=_TEST_AGENTLESS_HANDLER_INSTALLED)

        result = pytester.runpytest_subprocess("--ddtrace", "-p", "dd_log_corr_infra", "-v", "-s")
        result.assert_outcomes(passed=1)

    def test_handler_installed_with_the_global_agentless_flag(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch, subprocess_env: None
    ) -> None:
        """The global DD_AGENTLESS_ENABLED must satisfy the agentless requirement on its own.

        Log submission used to insist on DD_CIVISIBILITY_AGENTLESS_ENABLED specifically, so a
        session running agentless via the global switch silently forwarded nothing.
        """
        monkeypatch.setenv("DD_AGENTLESS_LOG_SUBMISSION_ENABLED", "true")
        monkeypatch.delenv("DD_CIVISIBILITY_AGENTLESS_ENABLED", raising=False)
        monkeypatch.setenv("DD_AGENTLESS_ENABLED", "true")

        pytester.makepyfile(dd_log_corr_infra=_INFRA_PLUGIN)
        pytester.makepyfile(test_file=_TEST_AGENTLESS_HANDLER_INSTALLED)

        result = pytester.runpytest_subprocess("--ddtrace", "-p", "dd_log_corr_infra", "-v", "-s")
        result.assert_outcomes(passed=1)

    @pytest.mark.parametrize(
        "env, test_file",
        [
            ({}, _TEST_AGENTLESS_HANDLER_INSTALLED),
            ({"DD_LOGS_OTEL_ENABLED": "true", "DD_LOGS_INJECTION": "false"}, _TEST_NO_HANDLER_WITHOUT_FLAG),
            (
                {"DD_AGENTLESS_LOG_SUBMISSION_ENABLED": "false", "DD_LOGS_INJECTION": "false"},
                _TEST_NO_HANDLER_WITHOUT_FLAG,
            ),
        ],
        ids=["submits", "left to OpenTelemetry", "opted out"],
    )
    def test_global_agentless_flag(
        self,
        pytester: Pytester,
        monkeypatch: pytest.MonkeyPatch,
        subprocess_env: None,
        env: dict[str, str],
        test_file: str,
    ) -> None:
        """DD_AGENTLESS_ENABLED alone turns log submission on, unless DD_LOGS_OTEL_ENABLED takes the logs or
        DD_AGENTLESS_LOG_SUBMISSION_ENABLED=false opts out.
        """
        monkeypatch.delenv("DD_AGENTLESS_LOG_SUBMISSION_ENABLED", raising=False)
        monkeypatch.delenv("DD_CIVISIBILITY_AGENTLESS_ENABLED", raising=False)
        monkeypatch.setenv("DD_AGENTLESS_ENABLED", "true")
        for name, value in env.items():
            monkeypatch.setenv(name, value)

        pytester.makepyfile(dd_log_corr_infra=_INFRA_PLUGIN)
        pytester.makepyfile(test_file=test_file)

        result = pytester.runpytest_subprocess("--ddtrace", "-p", "dd_log_corr_infra", "-v", "-s")
        result.assert_outcomes(passed=1)

    def test_disabled_without_log_submission_flag(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch, subprocess_env: None
    ) -> None:
        """LogsHandler must not be installed when DD_AGENTLESS_LOG_SUBMISSION_ENABLED is not set,
        even if DD_CIVISIBILITY_AGENTLESS_ENABLED is true.
        """
        monkeypatch.delenv("DD_AGENTLESS_LOG_SUBMISSION_ENABLED", raising=False)
        pytester.makepyfile(dd_log_corr_infra=_INFRA_PLUGIN)
        pytester.makepyfile(test_file=_TEST_NO_HANDLER_WITHOUT_FLAG)

        result = pytester.runpytest_subprocess("--ddtrace", "-p", "dd_log_corr_infra", "-v", "-s")
        result.assert_outcomes(passed=1)

    def test_no_handler_without_flag(self, pytester: Pytester, subprocess_env: None) -> None:
        """Without DD_AGENTLESS_LOG_SUBMISSION_ENABLED or DD_LOGS_INJECTION, LogsHandler must not be installed."""
        pytester.makepyfile(dd_log_corr_infra=_INFRA_PLUGIN)
        pytester.makepyfile(test_file=_TEST_NO_HANDLER_WITHOUT_FLAG)

        result = pytester.runpytest_subprocess("--ddtrace", "-p", "dd_log_corr_infra", "-v", "-s")
        result.assert_outcomes(passed=1)

    def test_handler_installed_via_logs_injection(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch, subprocess_env: None
    ) -> None:
        """LogsHandler must be installed when DD_LOGS_INJECTION=true.

        The subprocess_env fixture forces agentless mode for CI reliability (no reachable agent
        needed), but the feature under test — LogsHandler installation via DD_LOGS_INJECTION —
        is connector-agnostic.
        """
        monkeypatch.setenv("DD_LOGS_INJECTION", "true")

        pytester.makepyfile(dd_log_corr_infra=_INFRA_PLUGIN)
        pytester.makepyfile(test_file=_TEST_AGENTLESS_HANDLER_INSTALLED)

        result = pytester.runpytest_subprocess("--ddtrace", "-p", "dd_log_corr_infra", "-v", "-s")
        result.assert_outcomes(passed=1)

    def test_no_handler_in_ci_context_provider_mode(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch, subprocess_env: None
    ) -> None:
        """DD_LOGS_INJECTION=true must not install LogsHandler when _DD_CIVISIBILITY_USE_CI_CONTEXT_PROVIDER=1.

        That flag enables a separate CIVisibilityTracer with its own CIContextProvider for test spans,
        independent from the global ddtrace.tracer. The ddtrace logging patch reads from the global
        tracer, so it sees no active test span and would produce zero trace/span IDs.
        """
        monkeypatch.setenv("DD_LOGS_INJECTION", "true")
        monkeypatch.setenv("_DD_CIVISIBILITY_USE_CI_CONTEXT_PROVIDER", "1")

        pytester.makepyfile(dd_log_corr_infra=_INFRA_PLUGIN)
        pytester.makepyfile(test_file=_TEST_NO_HANDLER_WITHOUT_FLAG)

        result = pytester.runpytest_subprocess("--ddtrace", "-p", "dd_log_corr_infra", "-v", "-s")
        result.assert_outcomes(passed=1)

    def test_root_level_filters_child_logger_records(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch, subprocess_env: None
    ) -> None:
        """Records from a child logger set below root's level must not be forwarded to Datadog.

        Python's propagation bypasses the parent's level check, so LogsHandler.emit enforces it.
        """
        monkeypatch.setenv("DD_AGENTLESS_LOG_SUBMISSION_ENABLED", "true")
        monkeypatch.setenv("DD_CIVISIBILITY_AGENTLESS_ENABLED", "true")

        pytester.makepyfile(dd_log_corr_infra=_INFRA_PLUGIN)
        pytester.makepyfile(test_file=_TEST_ROOT_LEVEL_FILTERING)

        result = pytester.runpytest_subprocess("--ddtrace", "-p", "dd_log_corr_infra", "-v", "-s")
        result.assert_outcomes(passed=1)

    def test_opt_out_sends_no_logs_but_still_reports_tests(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch, subprocess_env: None
    ) -> None:
        """DD_AGENTLESS_LOG_SUBMISSION_ENABLED=false opts the session out under DD_AGENTLESS_ENABLED.

        Log records emitted during the tests must not reach the logs intake, while the session's
        test events are still reported to the CI Visibility backend.
        """
        monkeypatch.setenv("DD_AGENTLESS_ENABLED", "true")
        monkeypatch.setenv("DD_AGENTLESS_LOG_SUBMISSION_ENABLED", "false")
        monkeypatch.setenv("DD_SERVICE", "log-submission-test-service")
        # Git info, so the API client can build its requests (the answers it gets are defaults).
        monkeypatch.setenv("DD_GIT_REPOSITORY_URL", "https://github.com/test/repo.git")
        monkeypatch.setenv("DD_GIT_COMMIT_SHA", "abc123")
        monkeypatch.setenv("DD_GIT_BRANCH", "main")

        pytester.makepyfile(test_file=_TEST_WITH_LOG_EMISSION)

        # One receiver stands in for the whole backend: the CI Visibility intakes (test events)
        # and the logs intake (log records) are told apart by request path.
        with logs_intake_receiver() as backend:
            monkeypatch.setenv("DD_CIVISIBILITY_AGENTLESS_URL", backend.url)
            monkeypatch.setenv("DD_AGENTLESS_LOG_SUBMISSION_URL", backend.url)
            result = pytester.runpytest_subprocess("--ddtrace", "-v", "-s")
        result.assert_outcomes(passed=1)

        assert not [request for request in backend.requests if request.path == "/api/v2/logs"], (
            "no log record may be uploaded with DD_AGENTLESS_LOG_SUBMISSION_ENABLED=false"
        )
        test_events = [
            event
            for request in backend.requests
            if request.path == "/api/v2/citestcycle"
            for event in msgpack.unpackb(request.body).get("events", [])
            if event.get("type") == "test"
        ]
        assert any(event["content"]["meta"]["test.name"] == "test_emits_logs" for event in test_events), (
            "test events must still be reported"
        )

    @pytest.mark.parametrize("civisibility_agentless", [True, False])
    def test_apm_agentless_log_submission_disabled(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch, subprocess_env: None, civisibility_agentless: bool
    ) -> None:
        """Under the ddtrace bootstrap, Test Optimization turns APM log submission off before conftests load.

        DD_AGENTLESS_LOG_SUBMISSION_ENABLED also enables APM log submission in any process started
        with ddtrace-run. Test sessions must keep submitting logs only through the plugin's own
        LogsHandler, and nothing at all without agentless mode, as before APM support existed. Records
        the APM writer buffered before the session are discarded, not sent to the APM intake.
        """
        import ddtrace.bootstrap

        monkeypatch.setenv("DD_AGENTLESS_LOG_SUBMISSION_ENABLED", "true")
        if not civisibility_agentless:
            monkeypatch.setenv("DD_CIVISIBILITY_AGENTLESS_ENABLED", "false")
            monkeypatch.setenv("DD_TRACE_AGENT_URL", "http://127.0.0.1:9")
        # Activate the ddtrace bootstrap sitecustomize (normally done by ddtrace-run) so the
        # preload starts APM log submission before pytest starts.
        monkeypatch.setenv("PYTHONPATH", os.path.dirname(ddtrace.bootstrap.__file__))

        pytester.makepyfile(dd_log_corr_infra=_INFRA_PLUGIN, dd_apm_logs_probe=_APM_LOGS_PROBE_PLUGIN)
        pytester.makepyfile(
            test_file=_TEST_APM_LOG_SUBMISSION_DISABLED.format(expected_logs_handlers=int(civisibility_agentless))
        )

        with logs_intake_receiver() as apm_intake:
            monkeypatch.setenv("DD_AGENTLESS_LOG_SUBMISSION_URL", apm_intake.url)
            result = pytester.runpytest_subprocess(
                "--ddtrace", "-p", "dd_apm_logs_probe", "-p", "dd_log_corr_infra", "-v", "-s"
            )
        result.assert_outcomes(passed=1)
        submitted = [event["message"] for event in apm_intake.events()]
        assert "pre-session record" not in submitted, submitted
