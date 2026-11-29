from __future__ import annotations

import ast
from collections import defaultdict
import contextlib
import contextvars
from functools import lru_cache
import inspect
from io import StringIO
import logging
from pathlib import Path
import random
import traceback
import typing as t

from _pytest import hookspec as pytest_hookspec
from _pytest.reports import TestReport
from _pytest.runner import runtestprotocol
import pluggy
import pytest

from ddtrace.contrib.internal.coverage.patch import clear_coverage_instance
from ddtrace.contrib.internal.coverage.patch import owns_coverage_instance
from ddtrace.contrib.internal.coverage.patch import stop_coverage
from ddtrace.contrib.internal.coverage.utils import _is_pytest_cov_available
from ddtrace.contrib.internal.coverage.utils import _is_pytest_cov_enabled
from ddtrace.contrib.internal.coverage.utils import handle_coverage_report
from ddtrace.internal.ci_visibility.utils import get_relative_path as _cached_relative_path
from ddtrace.internal.ci_visibility.utils import get_source_lines_for_test_method
from ddtrace.internal.settings import env
from ddtrace.internal.settings._agentless import config as agentless_config
from ddtrace.internal.settings._telemetry import config as telemetry_config
from ddtrace.internal.utils import deprecations as deprecation_utils
from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning
from ddtrace.internal.utils.inspection import undecorated
from ddtrace.internal.utils.paths import relative_parts
from ddtrace.testing.internal.ci import CITag
from ddtrace.testing.internal.constants import TAG_TRUE
from ddtrace.testing.internal.constants import ITRSkippingLevel
from ddtrace.testing.internal.errors import SetupError
from ddtrace.testing.internal.git import get_workspace_path
from ddtrace.testing.internal.logging import protect_ddtrace_stream_handlers
from ddtrace.testing.internal.logging import setup_logging
from ddtrace.testing.internal.offline_mode import get_offline_mode
from ddtrace.testing.internal.pytest._discovery import is_discovery_mode_enabled
from ddtrace.testing.internal.pytest._protocols import TestOptPluginProtocol
from ddtrace.testing.internal.pytest._xdist import _COVERAGE_TAGS_WORKER_OUTPUT
from ddtrace.testing.internal.pytest._xdist import _CRASH_RETRY_READY_WORKER_INPUT
from ddtrace.testing.internal.pytest._xdist import _CRASH_RETRY_STATE_WORKER_INPUT
from ddtrace.testing.internal.pytest._xdist import XdistTestOptPlugin
from ddtrace.testing.internal.pytest._xdist import no_auto_retry_path
from ddtrace.testing.internal.pytest._xdist import read_atr_crash_retry_state
from ddtrace.testing.internal.pytest.bdd import BddTestOptPlugin
from ddtrace.testing.internal.pytest.benchmark import BenchmarkData
from ddtrace.testing.internal.pytest.benchmark import get_benchmark_tags_and_metrics
from ddtrace.testing.internal.pytest.fixture_coverage import install_fixture_tracking
from ddtrace.testing.internal.pytest.hookspecs import TestOptHooks
from ddtrace.testing.internal.pytest.report_links import print_test_report_links
from ddtrace.testing.internal.pytest.utils import _get_test_parameters_json
from ddtrace.testing.internal.pytest.utils import item_to_test_ref
from ddtrace.testing.internal.pytest.xdist import XdistManifest
from ddtrace.testing.internal.pytest.xdist import cleanup_xdist_manifest
from ddtrace.testing.internal.pytest.xdist import generate_xdist_manifest
from ddtrace.testing.internal.pytest.xdist import resolve_inherited_manifest_env
from ddtrace.testing.internal.retry_handlers import AutoTestRetriesHandler
from ddtrace.testing.internal.retry_handlers import RetryHandler
from ddtrace.testing.internal.session_manager import SessionManager
from ddtrace.testing.internal.telemetry import TelemetryAPI
from ddtrace.testing.internal.test_data import SuiteRef
from ddtrace.testing.internal.test_data import Test
from ddtrace.testing.internal.test_data import TestModule
from ddtrace.testing.internal.test_data import TestRef
from ddtrace.testing.internal.test_data import TestRun
from ddtrace.testing.internal.test_data import TestSession
from ddtrace.testing.internal.test_data import TestStatus
from ddtrace.testing.internal.test_data import TestSuite
from ddtrace.testing.internal.test_data import TestTag
from ddtrace.testing.internal.tracer_api.context import enable_all_ddtrace_integrations
from ddtrace.testing.internal.tracer_api.context import install_global_trace_filter
from ddtrace.testing.internal.tracer_api.context import trace_context
from ddtrace.testing.internal.tracer_api.coverage import CoverageData
from ddtrace.testing.internal.tracer_api.coverage import carry_native_coverage_context
from ddtrace.testing.internal.tracer_api.coverage import coverage_collection
from ddtrace.testing.internal.tracer_api.coverage import get_coverage_percentage
from ddtrace.testing.internal.tracer_api.coverage import get_shared_coverage_bitmaps
from ddtrace.testing.internal.tracer_api.coverage import install_coverage
from ddtrace.testing.internal.tracer_api.coverage import install_coverage_percentage
from ddtrace.testing.internal.tracer_api.coverage import native_coverage_window_type
from ddtrace.testing.internal.tracer_api.coverage import native_line_coverage_enabled
from ddtrace.testing.internal.tracer_api.coverage import native_line_coverage_requested
from ddtrace.testing.internal.tracer_api.coverage import native_line_coverage_status
from ddtrace.testing.internal.tracer_api.coverage import native_record_bitmaps
from ddtrace.testing.internal.tracer_api.coverage import native_records_packable
from ddtrace.testing.internal.tracer_api.coverage import uninstall_coverage
from ddtrace.testing.internal.tracer_api.coverage import uninstall_coverage_percentage
from ddtrace.testing.internal.utils import TestContext
from ddtrace.testing.internal.utils import asbool
from ddtrace.testing.internal.writer import _get_async_flush_events


try:
    from pytest_timeout import _get_item_settings as _pytest_timeout_get_item_settings
except (ImportError, AttributeError):
    _pytest_timeout_get_item_settings = None


try:
    pytest.hookimpl(specname="pytest_runtest_protocol")(lambda: None)
    _HOOKIMPL_SUPPORTS_SPECNAME = True
except TypeError:
    # pluggy < 1.0.0 (used by pytest 6) does not accept specname=. Keep module importable;
    # TestOptPluginWithProtocol has an inline fallback for these environments.
    _HOOKIMPL_SUPPORTS_SPECNAME = False

_PYTEST_IGNORE_COLLECT_USES_COLLECTION_PATH = (
    "collection_path" in inspect.signature(pytest_hookspec.pytest_ignore_collect).parameters
)
_STORE_PASSING_REPORTS_ENV = "_DD_CIVISIBILITY_PYTEST_STORE_PASSING_REPORTS"


if t.TYPE_CHECKING:
    from _pytest.terminal import TerminalReporter


DISABLED_BY_TEST_MANAGEMENT_REASON = "Flaky test is disabled by Datadog"
SKIPPED_BY_ITR_REASON = "Skipped by Datadog Intelligent Test Runner"
ITR_UNSKIPPABLE_REASON = "datadog_itr_unskippable"

try:
    SESSION_MANAGER_STASH_KEY = pytest.StashKey[SessionManager]()
    XDIST_MANIFEST_STASH_KEY = pytest.StashKey[XdistManifest]()
    _HAS_STASH = True
except AttributeError:
    # pytest < 7.0 does not have StashKey/Config.stash; fall back to a plain attribute name.
    # Do not check pytest.Config.stash at class level: on supported pytest versions, stash is an instance attribute.
    _HAS_STASH = False
    SESSION_MANAGER_STASH_KEY = "session_manager_key"
    XDIST_MANIFEST_STASH_KEY = "xdist_manifest_key"


def _stash_set(config, key, value):
    """Store a value on a pytest Config, using config.stash on pytest >= 7.0
    and a private attribute on older versions.
    """
    if _HAS_STASH:
        config.stash[key] = value
    else:
        setattr(config, "_dd_" + str(key), value)


def _stash_get(config, key, default=None):
    """Retrieve a value from a pytest Config, using config.stash on pytest >= 7.0
    and a private attribute on older versions.
    """
    if _HAS_STASH:
        return config.stash.get(key, default)
    return getattr(config, "_dd_" + str(key), default)


TEST_FRAMEWORK = "pytest"

# Mapping of external rerun plugin names to the -p flag that disables them.
_EXTERNAL_RERUN_PLUGINS = {"rerunfailures": "no:rerunfailures", "flaky": "no:flaky"}

# Out-of-session retries (OSR): after the main run loop finishes (and all fixtures, including session-scoped ones, have
# been torn down), a randomly-chosen subset (at most _OSR_MAX_TESTS) of the tests that exhausted Auto Test Retries
# (failed every in-session ATR attempt) is re-run once each, in isolation, with `nextitem=None` so pytest re-creates and
# tears down their full fixture chain — a "clean slate" for tests that leak state and would therefore fail every
# in-session ATR retry. Each re-run is recorded as one more TestRun on the existing test (tagged
# retry_reason=out_of_session), not a separate session. Because OSR targets ATR-exhausted failures, it only does
# anything when ATR is enabled. Opt-in and disabled by default: set _DD_CIVISIBILITY_OSR_ENABLED=1 to enable it.
_OSR_ENABLED_ENV = "_DD_CIVISIBILITY_OUT_OF_SESSION_RETRIES_ENABLED"
_OSR_MAX_TESTS = 5
OUT_OF_SESSION_RETRY_REASON = "out_of_session"
OUT_OF_SESSION_RETRY_PRETTY_NAME = "Out-of-Session Retry"

log = logging.getLogger(__name__)


# The tuple pytest expects as the output of the `pytest_report_teststatus` hook.
_ReportTestStatus = tuple[
    # 1st field: the status category in which the test will be counted in the final stats (X passed, Y failed, etc).
    # Usually this is the same as report.outcome, but does not have to be! For example if a report has report.outcome =
    # "skipped" but `pytest_report_teststatus` returns "quarantined" as the first tuple item here, the test will be
    # counted as "quarantined" in the final stats.
    str,
    # 2nd field: the short (single-character) representation of the test status (e.g., "F" for failed tests).
    str,
    # 3rd field: the long representation of the test status (e.g., "FAILED" for failed tests). It can be either:
    t.Union[
        # - a simple string; or
        str,
        # - a tuple (text, properties_dict), where the properties_dict can contain properties such as {"blue": True}.
        #   These properties are also applied to the short representation.
        tuple[str, dict[str, bool]],
    ],
]
# The `pytest_report_teststatus` hook can return a tuple of empty strings ("", "", ""), in which case the test report is
# not logged at all. On the other hand, if the hook returns `None`, the next hook will be tried (so you can return
# `None` if you want the default pytest log output).

# The tuple stored in the `location` attribute of a `pytest.Item`
_Location = tuple[
    str,  # 1st field: file name
    int,  # 2nd field: line number
    str,  # 3rd field: test name
]


def _get_module_path_from_item(item: pytest.Item) -> Path:
    try:
        item_path = getattr(item, "path", None)
        if item_path is not None:
            return item.path.absolute().parent
        return Path(item.module.__file__).absolute().parent
    except Exception:  # noqa: E722
        return Path.cwd()


def _get_relative_module_path_from_item(item: pytest.Item, workspace_path: Path) -> Path:
    """Get module path from pytest item, converted to relative path."""
    abs_path = _get_module_path_from_item(item)

    relative = _cached_relative_path(abs_path, workspace_path)
    return Path(relative) if relative is not None else abs_path


def _get_test_location_info(item: pytest.Item, workspace_path: Path) -> tuple[t.Optional[str], int, int]:
    """
    Extract test location information (file path, start line, end line) from a pytest item.

    Returns:
        Tuple of (relative_path, start_line, end_line)
        - relative_path: path relative to workspace, or None on failure
        - start_line: starting line number, or 0 if unavailable
        - end_line: ending line number, or 0 if unavailable
    """
    try:
        # Get absolute path from item
        item_path = Path(item.path if hasattr(item, "path") else getattr(item, "fspath", "unknown")).absolute()
        relative_path = _cached_relative_path(item_path, workspace_path)
        if relative_path is None:
            raise ValueError(f"{item_path!r} is not under workspace {workspace_path!r}")

        # Try to get precise source line information
        start_line, end_line = _get_source_lines(item, item_path)

        return relative_path, start_line, end_line

    except (ValueError, OSError, Exception):
        # Fallback to pytest's reportinfo
        try:
            path, start_line, _test_name = item.reportinfo()
            return path, start_line or 0, 0
        except Exception:
            return None, 0, 0


def _get_source_lines(item: pytest.Item, item_path: Path) -> tuple[int, int]:
    """
    Get start and end line numbers for a test item.

    Returns:
        Tuple of (start_line, end_line), with 0 indicating unavailable information
    """
    if not hasattr(item, "_obj"):
        # No test object available, fallback to reportinfo
        try:
            return item.reportinfo()[1] or 0, 0
        except Exception:
            return 0, 0

    try:
        # Get undecorated test object and extract source lines
        test_method_object = undecorated(item._obj, item.name, item_path)
        source_lines = get_source_lines_for_test_method(test_method_object)
        # Convert None to 0 (our plugin uses 0 as sentinel, but shared util uses None)
        return source_lines[0] or 0, source_lines[1] or 0
    except Exception:
        # Fallback to reportinfo
        try:
            return item.reportinfo()[1] or 0, 0
        except Exception:
            return 0, 0


@lru_cache(maxsize=4096)
def _test_file(item: pytest.Item) -> t.Optional[Path]:
    """The test's own file path, or None for mocked/abstract items."""
    try:
        path = Path(item.path) if hasattr(item, "path") else Path(item.fspath)
        return path if path.is_file() else None
    except (TypeError, ValueError, OSError):
        return None


class _CoverageTelemetry:
    """Tests run under coverage, recorded once per session: a metric point per test costs microseconds."""

    started = 0
    finished = 0

    @classmethod
    def record(cls) -> None:
        api = TelemetryAPI.get()
        if cls.started:
            api.record_coverage_started(test_framework=TEST_FRAMEWORK, coverage_library="ddtrace", count=cls.started)
        if cls.finished:
            api.record_coverage_finished(test_framework=TEST_FRAMEWORK, coverage_library="ddtrace", count=cls.finished)
        cls.started = cls.finished = 0


class _CollectCoverage:
    """Runs one test in coverage_collection() and counts it for the session's coverage telemetry."""

    __slots__ = ("_collection",)

    def __init__(self, test_file: t.Optional[Path]) -> None:
        self._collection = coverage_collection(test_file=test_file)

    def __enter__(self) -> CoverageData:
        _CoverageTelemetry.started += 1
        return self._collection.__enter__()

    def __exit__(self, exc_type: t.Any, exc_value: t.Any, tb: t.Any) -> t.Optional[bool]:
        suppressed = self._collection.__exit__(exc_type, exc_value, tb)
        if exc_type is None:
            _CoverageTelemetry.finished += 1
        return suppressed


def _carry_coverage_context_into_test_case(item: pytest.Item) -> None:
    """Run a unittest IsolatedAsyncioTestCase in the coverage context of the current execution.

    The test case runs setUp, the test method and tearDown in a copy of the contextvars context taken
    when it is created, and pytest creates it at collection, before any coverage context exists. The
    cached instance is read without the instance property, which would create one.
    """
    copied = getattr(item.__dict__.get("_instance"), "_asyncioTestContext", None)
    if isinstance(copied, contextvars.Context):
        carry_native_coverage_context(copied)


def _maybe_collect_coverage(
    coverage_enabled: bool, test_file: t.Optional[Path] = None
) -> t.ContextManager[CoverageData]:
    """Return a per-test coverage collector, or a no-op when coverage is disabled.

    Entering coverage_collection() is only meaningful when the ModuleCodeCollector is
    installed, which setup_coverage_collection() gates on the same coverage_enabled flag.
    Entering it regardless left the interpreter misreporting its own state for the
    duration of every test: CollectInContext sets the ctx_coverage_enabled ContextVar,
    which makes ModuleCodeCollector.coverage_enabled() answer True even though no
    collector exists, and on Python 3.12+ it calls the global sys.monitoring
    restart_events() once per test on behalf of a tool that was never registered. The
    collected bitmaps were empty either way, so nothing was gained by it.

    An empty CoverageData is what the disabled collector produced anyway, and it flows
    through the same put_coverage empty fast path, so uploads are unchanged.

    The code_coverage_started/finished telemetry counts the tests entered here, so it
    describes coverage actually running rather than merely a test executing. That matches
    the legacy plugin, which only reaches record_code_coverage_started() when
    InternalTestSession.should_collect_coverage() is true. The counts are recorded at
    session finish.
    """
    if coverage_enabled:
        return _CollectCoverage(test_file)
    return contextlib.nullcontext(CoverageData())


class TestPhase:
    SETUP = "setup"
    CALL = "call"
    TEARDOWN = "teardown"
    __test__ = False


if t.TYPE_CHECKING:
    _ReportGroup = dict[str, pytest.TestReport]
else:
    _ReportGroup = dict


class TestOptPlugin(TestOptPluginProtocol):
    """
    pytest plugin for test optimization.
    """

    __test__ = False

    def __init__(self, session_manager: SessionManager) -> None:
        # DEV: If one day we become a separate package usable independently from ddtrace, installing the trace filter
        # can be made optional. For now, it has to always be enabled to ensure any non-test traces generated by ddtrace
        # during tests are captured by us (and not sent to the APM agent, for instance).
        self.enable_ddtrace_trace_filter = True

        # EXCEPTION: When testing ddtrace itself, we don't want to interfere with the normal operation of the tracer,
        # and want ddtrace spans to be entirely independent from the test spans.
        if asbool(env.get("_DD_CIVISIBILITY_USE_CI_CONTEXT_PROVIDER")):
            self.enable_ddtrace_trace_filter = False

        # Log correlation: if DD_LOGS_INJECTION is enabled, a real ddtrace span must be active during tests so that
        # the logging patch can read the test's trace_id/span_id. Re-enable the trace filter unless it was explicitly
        # disabled via _DD_CIVISIBILITY_USE_CI_CONTEXT_PROVIDER.
        if asbool(env.get("DD_LOGS_INJECTION")) and not asbool(env.get("_DD_CIVISIBILITY_USE_CI_CONTEXT_PROVIDER")):
            self.enable_ddtrace_trace_filter = True

        # Agentless log submission: explicit opt-in via DD_AGENTLESS_LOG_SUBMISSION_ENABLED.
        # Requires agentless mode (i.e. DD_AGENTLESS_ENABLED or DD_CIVISIBILITY_AGENTLESS_ENABLED)
        self.enable_agentless_log_submission = asbool(env.get("DD_AGENTLESS_LOG_SUBMISSION_ENABLED"))
        if self.enable_agentless_log_submission:
            if not agentless_config.ci_visibility:
                log.warning(
                    "DD_AGENTLESS_LOG_SUBMISSION_ENABLED is set but agentless mode is not enabled. "
                    "Set DD_AGENTLESS_ENABLED or DD_CIVISIBILITY_AGENTLESS_ENABLED; "
                    "logs will not be forwarded."
                )
                self.enable_agentless_log_submission = False
            elif not asbool(env.get("_DD_CIVISIBILITY_USE_CI_CONTEXT_PROVIDER")):
                # Agentless log submission needs a real ddtrace span to carry trace/span IDs.
                self.enable_ddtrace_trace_filter = True

        # Log submission via connector: active when DD_LOGS_INJECTION is set (works with both EVP proxy and agentless
        # connectors), or when explicit agentless log submission is enabled.
        self.enable_log_submission = self.enable_agentless_log_submission or (
            asbool(env.get("DD_LOGS_INJECTION")) and not asbool(env.get("_DD_CIVISIBILITY_USE_CI_CONTEXT_PROVIDER"))
        )

        self._logs_writer: t.Optional[t.Any] = None
        self._logs_handler: t.Optional[t.Any] = None

        self.enable_all_ddtrace_integrations = False
        self.reports_by_nodeid: dict[str, _ReportGroup] = defaultdict(lambda: {})
        self.excinfo_by_report: dict[pytest.TestReport, t.Optional[pytest.ExceptionInfo[t.Any]]] = {}
        self.outcomes_by_nodeid: dict[str, tuple[TestStatus, dict[str, str]]] = {}
        self._store_passing_reports = asbool(env.get(_STORE_PASSING_REPORTS_ENV, "false"))
        self.benchmark_data_by_nodeid: dict[str, BenchmarkData] = {}
        self.tests_by_nodeid: dict[str, Test] = {}
        self.is_xdist_worker = False
        # Whether this worker hands the coverage report upload over to the xdist
        # controller, which produces a single combined report for the session.
        self._coverage_upload_delegated = False
        # Coverage data files persisted by delegated xdist workers; only meaningful
        # in the controller, filled by XdistTestOptPlugin.pytest_testnodedown.
        self.delegated_coverage_data_files: list[str] = []
        # The native line coverage tags of each xdist worker, filled the same way.
        self.worker_coverage_tags: list[dict[str, str]] = []
        # Whether this process is responsible for emitting ITR-ignored-suite events/metrics.
        # Every xdist worker performs a full, unsharded collection pass (so they all discover the
        # same ignored suites), but we must only report/count them once per session. We elect the
        # first worker ("gw0") as the sole owner; non-xdist runs always own it.
        self._is_itr_ignored_suite_event_owner = True
        self._itr_ignored_suite_paths: list[Path] = []
        self._itr_unskippable_suites: set[SuiteRef] = set()

        self.manager = session_manager
        self.session = self.manager.session
        self.xdist_manifest: t.Optional[XdistManifest] = None
        self.xdist_atr_crash_state_path: t.Optional[Path] = None
        self.xdist_atr_collection_ready_path: t.Optional[Path] = None

        self.extra_failed_reports: list[pytest.TestReport] = []

        # Out-of-session retries (OSR) state. See module-level docstring near `_OSR_ENABLED_ENV`.
        self._osr_enabled = asbool(env.get(_OSR_ENABLED_ENV, "false"))
        # pytest items whose test exhausted Auto Test Retries and are eligible to be retried out of session.
        self._osr_candidates: list[pytest.Item] = []
        # Whether the current test's executions send their own coverage records (native line coverage).
        self._coverage_sent_per_run = False
        # The latest execution and its record (a native window), until the next execution or the end of
        # the test's window.
        self._pending_run_coverage: t.Optional[tuple[TestRun, t.Any]] = None
        # The type of the native coverage window each test and each execution runs in: None until known,
        # False when tests never run in one (see _native_window_type). And whether the writer takes those
        # windows' records packed.
        self._native_window: t.Any = None
        self._pack_native_records = False

    def pytest_sessionstart(self, session: pytest.Session) -> None:
        if xdist_worker_input := getattr(session.config, "workerinput", None):
            if session_id := xdist_worker_input.get("dd_session_id"):
                self.session.set_session_id(session_id)
                self.is_xdist_worker = True
                self._is_itr_ignored_suite_event_owner = xdist_worker_input.get("workerid") == "gw0"
                # Set by the controller (XdistTestOptPlugin.pytest_configure_node) when every
                # worker is local: only then can workers persist coverage data files that the
                # controller combines into one report (see pytest_sessionfinish).
                self._coverage_upload_delegated = bool(xdist_worker_input.get("dd_coverage_upload_delegated"))
            if crash_state_path := xdist_worker_input.get(_CRASH_RETRY_STATE_WORKER_INPUT):
                self.xdist_atr_crash_state_path = Path(crash_state_path)
            if ready_path := xdist_worker_input.get(_CRASH_RETRY_READY_WORKER_INPUT):
                self.xdist_atr_collection_ready_path = Path(ready_path)
        else:
            self.session.itr_suite_reporting_enabled = True

        if session.config.getoption("ddtrace-patch-all") or session.config.getini("ddtrace-patch-all"):
            # TODO: honor patch-all even when Test Optimization is not enabled. The legacy
            # plugin applied it via a session-scoped autouse fixture without requiring
            # `--ddtrace`; this hook only runs when the plugin is enabled, so standalone
            # `--ddtrace-patch-all` / `ddtrace-patch-all` ini usage is currently ignored.
            self.enable_all_ddtrace_integrations = True

        self.session.start()
        self.manager.start()

        TelemetryAPI.get().record_session_created(
            test_framework=TEST_FRAMEWORK,
            has_codeowners=self.manager.has_codeowners(),
            is_unsupported_ci=(self.manager.env_tags.get(CITag.PROVIDER_NAME) is None),
        )

        if self.enable_ddtrace_trace_filter:
            install_global_trace_filter(self.manager.writer)
            try:
                import ddtrace
            except ImportError:
                log.debug("ddtrace is not available, skipping logging patch")
            else:
                if ddtrace.config._logs_injection or self.enable_log_submission:
                    try:
                        from ddtrace.contrib.internal.logging.patch import patch as _patch_logging

                        _patch_logging()
                    except ImportError:
                        log.warning(
                            "Could not import ddtrace logging patch; log records will not carry trace/span IDs."
                        )

        if self.enable_log_submission:
            from ddtrace.testing.internal.logs import LogsHandler
            from ddtrace.testing.internal.logs import LogsWriter

            self._logs_writer = LogsWriter(
                connector_setup=self.manager.connector_setup,
                service=self.manager.session.service,
            )
            self._logs_writer.start()
            self._logs_handler = LogsHandler(self._logs_writer)
            logging.getLogger().addHandler(self._logs_handler)

        if self.enable_all_ddtrace_integrations:
            enable_all_ddtrace_integrations()
        elif self.enable_ddtrace_trace_filter:
            # Patch Selenium so browser tests get test visibility tags (test.is_browser, test.browser.*).
            # We create a root span with type=test in trace_context(); Selenium integration checks for that span.
            try:
                from ddtrace.contrib.internal.selenium.patch import patch as patch_selenium

                patch_selenium()
            except Exception:
                log.debug("Could not patch Selenium for test visibility", exc_info=True)

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        original_exitstatus = session.exitstatus
        # When suite-level ITR skips every collected file, pytest exits with NO_TESTS_COLLECTED (5).
        # Override to OK so CI jobs don't fail when ITR legitimately skips the entire run.
        if original_exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED and self._itr_ignored_suite_paths:
            session.exitstatus = pytest.ExitCode.OK

        # With xdist, the main process does not execute tests, so we cannot rely on the normal `session.get_status()`
        # behavior of determining the status based on the status of the children. Instead, we set the status manually
        # based on the exit status reported by pytest, before the ITR override above.
        if original_exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED:
            self.session.set_status(TestStatus.SKIP)
        elif original_exitstatus == pytest.ExitCode.OK:
            self.session.set_status(TestStatus.PASS)
        else:
            self.session.set_status(TestStatus.FAIL)

        if self.is_xdist_worker and hasattr(session.config, "workeroutput"):
            # Propagate number of skipped tests to the main process.
            session.config.workeroutput["tests_skipped_by_itr"] = self.session.tests_skipped_by_itr
            if self.manager.settings.coverage_enabled:
                session.config.workeroutput[_COVERAGE_TAGS_WORKER_OUTPUT] = _native_line_coverage_tags()
        elif self.manager.settings.coverage_enabled:
            # Under xdist the workers run the tests, so their coverage is the session's.
            processes = self.worker_coverage_tags or [_native_line_coverage_tags()]
            self.session.set_tags(_merge_coverage_tags(processes))

        # If coverage report upload is enabled, generate and upload the report.
        # NOTE: Skip in payload-files mode (Bazel): coverage data is already
        # written as JSON files by TestCoverageWriter; network upload is not possible.
        #
        # Under xdist, the controller uploads a single report for the whole session.
        # Workers that share the controller's filesystem delegate to it: generating an
        # LCOV report in every process meant re-parsing and re-analyzing every measured
        # file in every worker, a per-worker CPU cost on the order of a full-repository
        # coverage analysis that could dominate the test job itself.
        #   - with pytest-cov, workers ship their data to the controller and pytest-cov
        #     combines it in its pytest_runtestloop wrapper, i.e. before this hook, so the
        #     controller's report is complete;
        #   - with ddtrace-owned coverage, workers persist parallel data files
        #     (".coverage.*") that the controller combines before reporting.
        # NOTE: delegation assumes workers run as local popen subprocesses (the only
        # supported pytest-xdist setup with coverage report upload); detecting remote
        # workers consistently across xdist handoffs is deferred to a follow-up. Processes
        # holding a coverage.py instance ddtrace neither owns nor knows how to persist
        # (an external session started by user code) keep uploading per-process.
        if self.manager.settings.coverage_report_upload_enabled and not get_offline_mode().payload_files_enabled:
            can_delegate = _is_pytest_cov_enabled(session.config) or owns_coverage_instance()
            if self.is_xdist_worker and self._coverage_upload_delegated and can_delegate:
                # The controller reports for the whole session; just make sure our
                # coverage data is persisted so the controller can combine it.
                # (With pytest-cov the worker's own plugin already persists its data.)
                if not _is_pytest_cov_enabled(session.config) and hasattr(session.config, "workeroutput"):
                    cov = stop_coverage(save=True)
                    if cov is not None:
                        # Tell the controller which file to combine; it merges exactly
                        # the files its workers report rather than every parallel data
                        # file it can find in the workspace.
                        session.config.workeroutput["dd_coverage_data_file"] = cov.get_data().data_filename()
            else:
                # Create upload function wrapper for manager
                def upload_func(coverage_report_bytes: bytes, coverage_format: str) -> bool:
                    return self.manager.upload_coverage_report(
                        coverage_report_bytes=coverage_report_bytes, coverage_format=coverage_format, tags=None
                    )

                handle_coverage_report(
                    config=session.config,
                    upload_func=upload_func,
                    is_pytest_cov_enabled_func=_is_pytest_cov_enabled,
                    stop_coverage_func=stop_coverage,
                    delegated_coverage_data_paths=self.delegated_coverage_data_files,
                )

        coverage_percentage = get_coverage_percentage(_is_pytest_cov_enabled(session.config))
        if coverage_percentage is not None:
            self.session.metrics[TestTag.CODE_COVERAGE_LINES_PCT] = coverage_percentage
            uninstall_coverage_percentage()

            # Clean up external coverage instance registration
            clear_coverage_instance()

        self.session.finish()

        TelemetryAPI.get().record_session_finished(
            test_framework=TEST_FRAMEWORK,
            has_codeowners=self.manager.has_codeowners(),
            is_unsupported_ci=(self.manager.env_tags.get(CITag.PROVIDER_NAME) is None),
            efd_abort_reason=self.session.get_early_flake_detection_abort_reason(),
        )

        if not self.is_xdist_worker:
            # When running with xdist, only the main process writes the session event.
            self.manager.writer.put_item(self.session)
            # All workers have finished by this point. Remove the upload sentinel;
            # the lock file stays in place for other controllers sharing the checkout.
            self.manager.cleanup_upload_artifacts()

        if self.manager.settings.coverage_enabled:
            _CoverageTelemetry.record()
            self._send_run_coverage()
            self._put_shared_coverage()
            uninstall_coverage()

        if self._logs_handler is not None:
            logging.getLogger().removeHandler(self._logs_handler)
            self._logs_handler = None

        if self._logs_writer is not None:
            self._logs_writer.signal_finish()
            self._logs_writer.wait_finish(timeout=30.0)
            self._logs_writer = None

        self.manager.finish()

        if self.xdist_manifest is not None:
            # All workers have finished, so the generated manifest cache is no longer needed.
            cleanup_xdist_manifest(self.xdist_manifest, self.manager.env_tags)
            self.xdist_manifest = None

    def _put_test_coverage(self, test_run: TestRun, coverage_data: t.Any) -> None:
        """Send the record of a test or test execution: a native window, or a CoverageData."""
        writer = self.manager.coverage_writer
        if type(coverage_data) is self._native_window:
            # The window packs the event itself, which saves building its files as Python objects.
            if self._pack_native_records:
                try:
                    packed = coverage_data.pack_event(
                        writer.FILE_KEYS,
                        writer.EVENT_KEYS,
                        test_run.session.item_id,
                        test_run.suite.item_id,
                        test_run.span_id,
                    )
                except OverflowError:
                    # An id outside [0, 2**64): the writer packs it as before.
                    writer.put_packed_coverage(test_run, *coverage_data.pack(*writer.FILE_KEYS))
                else:
                    writer.put_packed_event(*packed)
            else:
                writer.put_coverage(test_run, native_record_bitmaps(coverage_data, self.manager.workspace_path))
            return
        workspace = self.manager.workspace_path
        if native_line_coverage_enabled() and writer.accepts_packed_files:
            packed = coverage_data.get_packed_files(workspace, writer.FILE_KEYS)
            if packed is not None:
                writer.put_packed_coverage(test_run, *packed)
                return
        writer.put_coverage(test_run, coverage_data.get_coverage_bitmaps(relative_to=workspace))

    def _put_shared_coverage(self) -> None:
        """Send, once per process, the lines that ran outside every test."""
        try:
            for part, bitmaps in get_shared_coverage_bitmaps().items():
                self.manager.coverage_writer.put_shared_coverage(self.session, part, bitmaps)
        except Exception:
            log.debug("Could not send shared coverage", exc_info=True)

    def pytest_collection_modifyitems(
        self, session: pytest.Session, config: pytest.Config, items: list[pytest.Item]
    ) -> None:
        if self.manager.atf_all_flaky_tests:
            selected = []
            deselected = []
            for item in items:
                if item_to_test_ref(item) in self.manager.test_properties:
                    selected.append(item)
                else:
                    deselected.append(item)
            if deselected:
                config.hook.pytest_deselected(items=deselected)
            items[:] = selected

    def _pytest_ignore_collect_impl(self, collection_path: Path, config: pytest.Config) -> t.Optional[bool]:
        """Skip collection of entire test files whose suite is ITR-skippable.

        This fires before the file is imported, saving the cost of module import and test discovery.
        We only ignore a file when we are sure it is safe to do so:
          - suite-level ITR skipping is active, and
          - no test in the file carries a statically-detectable unskippable marker. Comments mentioning
            the marker reason do not force normal collection.
        """
        if collection_path.suffix != ".py":
            return None

        # Check suite-level skippability first (cheap: returns False immediately in test mode
        # or when the suite is not in the skippable set) to avoid unnecessary file I/O.
        if not self.manager.is_skippable_suite_path(collection_path, root_path=config.rootpath):
            return None

        # The suite is skippable — scan the source for a real unskippable marker before committing
        # to the skip. A comment mentioning datadog_itr_unskippable is not enough to make the
        # suite run.
        try:
            source = collection_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return None

        if _source_has_itr_unskippable_marker(source):
            return None

        self._itr_ignored_suite_paths.append(collection_path)
        return True

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        """
        Discover modules, suites, and tests that have been selected by pytest.

        NOTE: Using pytest_collection_finish instead of pytest_collection_modifyitems allows us to capture only the
        tests that pytest has selection for run (eg: with the use of -k as an argument).
        """
        exclusions_published = True
        for item in session.items:
            test_ref = item_to_test_ref(item)
            self.manager.collected_tests.add(test_ref)
            if self.xdist_atr_crash_state_path is not None and item.get_closest_marker("dd_no_auto_retry") is not None:
                try:
                    no_auto_retry_path(self.xdist_atr_crash_state_path, item.nodeid).touch()
                except OSError:
                    exclusions_published = False
                    # Remote xdist workers may not share the controller's temporary directory.
                    log.debug("Unable to publish test retry exclusion to the controller", exc_info=True)
            if (
                self.manager.itr_skipping_level == ITRSkippingLevel.SUITE
                and self.manager.is_skippable_test(test_ref)
                and _is_test_unskippable(item)
            ):
                self._itr_unskippable_suites.add(test_ref.suite)

        if exclusions_published and self.xdist_atr_collection_ready_path is not None:
            try:
                self.xdist_atr_collection_ready_path.touch()
            except OSError:
                log.debug("Unable to acknowledge test retry exclusions to the controller", exc_info=True)

        async_flush_events = _get_async_flush_events(len(session.items))
        self.manager.writer.set_async_flush_events(async_flush_events)
        self.manager.coverage_writer.set_async_flush_events(async_flush_events)

        self.manager.finish_collection()
        self._emit_itr_ignored_suite_events(session)

    def _emit_itr_ignored_suite_events(self, session: pytest.Session) -> None:
        """Emit test_suite_end (status=skip) events for suites skipped wholesale by pytest_ignore_collect.

        Mirrors what the JS tracer has always done: one suite-skip event per ignored file, no
        test-level spans inside it.  Also starts/finishes any TestModule whose every suite was
        ignored (mixed modules are finished later by pytest_runtest_protocol_wrapper).

        Under xdist, every worker performs a full, unsharded collection pass and so discovers the
        same ignored suites; only the elected owner (see `_is_itr_ignored_suite_event_owner`)
        actually emits events/metrics to avoid multiplying counts by the number of workers.
        """
        if not self._itr_ignored_suite_paths or not self._is_itr_ignored_suite_event_owner:
            return

        # Use rootdir so module names match what item_to_test_ref produces from nodeids.
        root_path = session.config.rootpath

        running_module_names = {item_to_test_ref(item).suite.module.name for item in session.items}

        ignored_by_module: dict[str, list[Path]] = defaultdict(list)
        for path in self._itr_ignored_suite_paths:
            relative = relative_parts(path, root_path)
            if relative is None:
                continue
            module_name = ".".join(relative[:-1])
            ignored_by_module[module_name].append(path)

        for module_name, paths in ignored_by_module.items():
            test_module, created_module = self.session.get_or_create_child(module_name)
            if created_module:
                # paths[0] already passed the root-relative filter above, so this cannot raise.
                module_path = paths[0].parent.relative_to(root_path)
                test_module.set_location(module_path=module_path)
                test_module.start()
                TelemetryAPI.get().record_module_created(test_framework=TEST_FRAMEWORK)

            for path in paths:
                suite_name = path.name
                test_suite, _ = test_module.get_or_create_child(suite_name)
                if not test_suite.is_started():
                    test_suite.start()
                    TelemetryAPI.get().record_suite_created(test_framework=TEST_FRAMEWORK)
                test_suite.mark_skipped_by_itr()
                test_suite.finish()
                self.manager.writer.put_item(test_suite)
                TelemetryAPI.get().record_suite_finished(test_framework=TEST_FRAMEWORK)
                self.session.tests_skipped_by_itr += 1

            if module_name not in running_module_names:
                test_module.finish()
                self.manager.writer.put_item(test_module)
                TelemetryAPI.get().record_module_finished(test_framework=TEST_FRAMEWORK)

    def _discover_test(self, item: pytest.Item, test_ref: TestRef) -> tuple[TestModule, TestSuite, Test]:
        """
        Return the module, suite and test objects for a given test item, creating them if necessary.
        """

        def _on_new_module(module: TestModule) -> None:
            module.set_location(module_path=_get_relative_module_path_from_item(item, self.manager.workspace_path))

        def _on_new_suite(suite: TestSuite) -> None:
            pass

        def _on_new_test(test: Test) -> None:
            """Initialize test with location, parameters, and custom attributes."""
            # Get test location information (path and line numbers)
            relative_path, start_line, end_line = _get_test_location_info(item, self.manager.workspace_path)

            # Set test original name if available
            if test_original_name := _get_test_original_name(item):
                test.tags[TestTag.TEST_ORIGINAL_NAME] = test_original_name

            # Store current test name as parameterized_name (same as test.name)
            test.tags[TestTag.TEST_PARAMETERIZED_NAME] = test.name

            # Set test location (use "unknown" path if none found, 0 is default for missing line info)
            test.set_location(path=relative_path or "unknown", start_line=start_line)

            # Add end line as a tag if available
            if end_line:
                test.tags[TestTag.SOURCE_END] = str(end_line)

            # Set test parameters if available
            if parameters := _get_test_parameters_json(item):
                test.set_parameters(parameters)

            # Mark test as unskippable if needed (only when ITR skipping is enabled, to match v2 and avoid inflating
            # telemetry). _discover_test runs at run time (from pytest_runtest_protocol_wrapper), so skippable_items
            # is already populated when the SessionManager was created in pytest_load_initial_conftest.
            if self.manager.is_skippable_test(test_ref) and _is_test_unskippable(item):
                test.mark_unskippable()
                if self.manager.itr_skipping_level == ITRSkippingLevel.SUITE:
                    self._itr_unskippable_suites.add(test_ref.suite)

            # Add custom tags if available
            if custom_tags := _get_test_custom_tags(item):
                test.set_tags(custom_tags)

            # Resolve pytest markers on the item, including inherited and per-parameter markers.
            # Reporting tags alone do not change execution policy.
            test.prevent_failure_suppression = item.get_closest_marker("dd_prevent_failure_suppression") is not None
            test.no_auto_retry = item.get_closest_marker("dd_no_auto_retry") is not None
            if test.prevent_failure_suppression:
                test.tags[TestTag.PREVENT_FAILURE_SUPPRESSION] = TAG_TRUE
            if test.no_auto_retry:
                test.tags[TestTag.NO_AUTO_RETRY] = TAG_TRUE

        return self.manager.discover_test(
            test_ref,
            on_new_module=_on_new_module,
            on_new_suite=_on_new_suite,
            on_new_test=_on_new_test,
        )

    def _apply_test_management_markers(self, item: pytest.Item, test: Test) -> None:
        """Apply test management markers for the base plugin (used when an external rerun plugin drives execution).

        ATF retries are not supported in this mode — the external plugin controls the protocol and we cannot intercept
        individual test runs to capture real FAIL statuses. ATF therefore takes precedence over quarantine/disable
        markers so failures are still reported by pytest.

        Overridden in TestOptPluginWithProtocol, which drives retries itself and needs real FAIL outcomes for ATF.
        """
        if not self.manager.settings.test_management.enabled:
            return
        if test.should_disable() and not test.should_attempt_to_fix():
            item.add_marker(pytest.mark.skip(reason=DISABLED_BY_TEST_MANAGEMENT_REASON))
        elif test.should_attempt_to_fix():
            return
        elif test.should_quarantine():
            if test.no_auto_retry and any(
                item.config.pluginmanager.hasplugin(name) for name in _EXTERNAL_RERUN_PLUGINS
            ):
                # Let native plugins decide retries from real failures, then mask their final logged report.
                return
            item.add_marker(pytest.mark.xfail(strict=False, reason="dd_quarantined", run=True))

    def pytest_runtest_protocol_wrapper(
        self, item: pytest.Item, nextitem: t.Optional[pytest.Item]
    ) -> t.Generator[None, None, None]:
        test_ref = item_to_test_ref(item)
        next_test_ref = item_to_test_ref(nextitem) if nextitem else None

        test_module, test_suite, test = self._discover_test(item, test_ref)

        if not test_module.is_started():
            test_module.start()
            TelemetryAPI.get().record_module_created(test_framework=TEST_FRAMEWORK)

        if not test_suite.is_started():
            test_suite.start()
            TelemetryAPI.get().record_suite_created(test_framework=TEST_FRAMEWORK)

        test.start()

        self.tests_by_nodeid[item.nodeid] = test

        self._handle_itr(item, test_ref, test)
        self._apply_test_management_markers(item, test)

        if self._pending_run_coverage is not None:
            # A record left waiting by a test that did not finish normally.
            self._send_run_coverage()
        self._coverage_sent_per_run = False
        with trace_context(self.enable_ddtrace_trace_filter) as context:
            coverage_enabled = self.manager.settings.coverage_enabled
            window_type = self._native_window
            if window_type is None and coverage_enabled:
                window_type = self._native_window_type()
            if window_type:
                # The test's own window, around its executions, each of which runs in a window of its own.
                coverage_data = window_type()
                _CoverageTelemetry.started += 1
                with coverage_data:
                    yield
                _CoverageTelemetry.finished += 1
            else:
                # Only the import-only mode anchors the test's own file, so native collection skips the lookup.
                needs_test_file = coverage_enabled and not native_line_coverage_enabled()
                with _maybe_collect_coverage(
                    coverage_enabled, test_file=_test_file(item) if needs_test_file else None
                ) as coverage_data:
                    yield

        if not test.test_runs:
            # No test runs: our pytest_runtest_protocol did not run. This can happen if some other plugin (such as
            # `flaky` or `rerunfailures`) did it instead, or if there is a user-defined `pytest_runtest_protocol` in
            # `conftest.py`. In this case, we create a test run now with the test results of the plugin run as a
            # fallback, but we are unable to do retries in this case.
            log.debug(
                "Test Optimization pytest_runtest_protocol did not run for %s; "
                "perhaps some plugin or conftest.py has overridden it",
                item.nodeid,
            )
            test_run = test.make_test_run()
            test_run.start(start_ns=test.start_ns)
            self._set_test_run_data(test_run, item, context)
            test_run.finish()
            final_status = test_run.get_status()
            test_run.set_final_status(final_status)
            test.set_status(final_status)
            self.manager.writer.put_item(test_run)

        test.finish()

        if self.manager.itr_skipping_level == ITRSkippingLevel.SUITE:
            self.manager.coverage_writer.put_suite_coverage(
                test_suite, coverage_data.get_coverage_bitmaps(relative_to=self.manager.workspace_path)
            )
        elif self._coverage_sent_per_run:
            self._send_run_coverage(enclosing=coverage_data)
        else:
            # Another plugin ran the test protocol, so its executions did not send records of their own.
            self._put_test_coverage(test.last_test_run, coverage_data)

        if not next_test_ref or test_ref.suite != next_test_ref.suite:
            self.manager._set_suite_source_location(test_suite)
            if codeowners := test.tags.get(TestTag.CODEOWNERS):
                test_suite.tags[TestTag.CODEOWNERS] = codeowners
            test_suite.finish()
            self.manager.writer.put_item(test_suite)
            TelemetryAPI.get().record_suite_finished(test_framework=TEST_FRAMEWORK)

        if not next_test_ref or test_ref.suite.module != next_test_ref.suite.module:
            test_module.finish()
            self.manager.writer.put_item(test_module)
            TelemetryAPI.get().record_module_finished(test_framework=TEST_FRAMEWORK)

    if _HOOKIMPL_SUPPORTS_SPECNAME:
        pytest_runtest_protocol_wrapper = pytest.hookimpl(
            tryfirst=True, hookwrapper=True, specname="pytest_runtest_protocol"
        )(pytest_runtest_protocol_wrapper)
    else:
        pytest_runtest_protocol = pytest.hookimpl(tryfirst=True, hookwrapper=True)(pytest_runtest_protocol_wrapper)
        del pytest_runtest_protocol_wrapper

    def _reset_pytest_timeout(self, item: pytest.Item) -> None:
        """Cancel and re-arm pytest-timeout's timer so this attempt gets a fresh budget.

        pytest-timeout installs its per-test timer in its pytest_runtest_protocol hookwrapper,
        which only fires once even when we retry by calling runtestprotocol() directly. Without
        this reset, all retry attempts share the original timer and later attempts can time out
        mid-teardown despite each attempt individually being well within the budget.

        We only reset when func_only=False (the default), because when func_only=True pytest-timeout
        installs the timer in pytest_runtest_call, which runtestprotocol() re-invokes per attempt
        and therefore already gets a fresh budget on every retry.
        """
        if _pytest_timeout_get_item_settings is None or not item.config.pluginmanager.hasplugin("timeout"):
            return
        try:
            settings = _pytest_timeout_get_item_settings(item)
            if settings.timeout and settings.timeout > 0 and not settings.func_only:
                hooks = item.config.pluginmanager.hook
                hooks.pytest_timeout_cancel_timer(item=item)
                hooks.pytest_timeout_set_timer(item=item, settings=settings)
        except Exception:
            log.debug("Could not reset pytest-timeout timer for test attempt", exc_info=True)

    def _do_one_test_run(
        self, item: pytest.Item, nextitem: t.Optional[pytest.Item], context: TestContext
    ) -> tuple[TestRun, _ReportGroup]:
        self._reset_pytest_timeout(item)

        test = self.tests_by_nodeid[item.nodeid]
        test_run = test.make_test_run()
        test_run.start()

        TelemetryAPI.get().record_test_created(test_framework=TEST_FRAMEWORK, test_run=test_run)

        window_type = self._native_window
        if window_type is None and self.manager.settings.coverage_enabled:
            window_type = self._native_window_type()
        if window_type:
            # Each execution, a retry included, gets its own record. The window nests in the test's.
            coverage_data = window_type()
            with coverage_data:
                if "_instance" in item.__dict__:
                    _carry_coverage_context_into_test_case(item)
                reports = _make_reports_dict(runtestprotocol(item, nextitem=nextitem, log=False))
        else:
            coverage_data = None
            reports = _make_reports_dict(runtestprotocol(item, nextitem=nextitem, log=False))
        self._set_test_run_data(test_run, item, context)
        if coverage_data is not None:
            # A record waits for the next execution, or for the test's window to close: the last one
            # also gets the lines run around the executions (see _send_run_coverage).
            if self._pending_run_coverage is not None:
                self._send_run_coverage()
            self._pending_run_coverage = (test_run, coverage_data)
            self._coverage_sent_per_run = True

        TelemetryAPI.get().record_test_finished(
            test_framework=TEST_FRAMEWORK,
            test_run=test_run,
            ci_provider_name=self.manager.env_tags.get(CITag.PROVIDER_NAME),
            is_auto_injected=self.manager.is_auto_injected,
        )

        return test_run, reports

    def _send_run_coverage(self, enclosing: t.Any = None) -> None:
        """Send the record of the latest execution, if it waits.

        enclosing is the record of the test's own window, which runs around its executions: the
        repo's hooks that run there (pytest_runtest_logstart, logreport and logfinish,
        pytest_runtest_protocol wrappers) run for the test, so the last execution's record gets
        their lines.
        """
        pending = self._pending_run_coverage
        if pending is None:
            return
        self._pending_run_coverage = None
        test_run, coverage_data = pending
        if enclosing is not None:
            coverage_data.include(enclosing)
        self._put_test_coverage(test_run, coverage_data)

    def _native_window_type(self) -> t.Any:
        """The type of the native coverage window each test and each of its executions runs in.

        Each execution, a retry included, gets its own record. False when tests never run in one:
        native line coverage is not requested, or coverage goes per suite in suite-skipping mode. None
        while native collection is not enabled: the next test asks again.
        """
        if self.manager.itr_skipping_level == ITRSkippingLevel.SUITE or not native_line_coverage_requested():
            self._native_window = False
            return False
        window_type = native_coverage_window_type()
        if window_type is not None:
            writer = self.manager.coverage_writer
            self._pack_native_records = writer.accepts_packed_files and native_records_packable(
                self.manager.workspace_path
            )
            self._native_window = window_type
        return window_type

    def _do_test_runs(self, item: pytest.Item, nextitem: t.Optional[pytest.Item]) -> None:
        test = self.tests_by_nodeid[item.nodeid]
        self._sync_xdist_atr_crash_budget(item.nodeid, test)
        retry_handler = self._check_applicable_retry_handlers(test)

        with trace_context(self.enable_ddtrace_trace_filter) as context:
            test_run, reports = self._do_one_test_run(item, nextitem, context)

        should_retry = not test.is_skipped_by_itr() and retry_handler is not None and retry_handler.should_retry(test)

        if should_retry:
            retry_reports, last_reports = self._do_retries(
                item, nextitem, test, t.cast(RetryHandler, retry_handler), reports
            )
        else:
            # Apply quarantine masking before logging reports (non-retry path).
            self._apply_quarantine_masking(test, reports)
            self._log_test_reports(item, reports)
            test_run.finish()

        # Finalization: when a retry handler applies, it always determines final status and tags,
        # regardless of whether retries were actually performed.
        if retry_handler:
            final_status = retry_handler.get_final_status(test)
        else:
            final_status = test_run.get_status()
        test.set_status(final_status)

        if should_retry:
            self._log_retry_final_reports(item, test, retry_reports, final_status, last_reports)

        # Set final status on the last test run (single location for both retry and non-retry paths)
        if test.test_runs:
            test.test_runs[-1].set_final_status(test.get_status())

        for test_run in test.test_runs:
            self.manager.writer.put_item(test_run)

        if self._osr_enabled and self._is_osr_candidate(test, retry_handler):
            self._osr_candidates.append(item)

    def _sync_xdist_atr_crash_budget(self, nodeid: str, test: Test) -> None:
        """Apply controller-consumed crash retries to the worker's ATR handler."""
        if self.xdist_atr_crash_state_path is None:
            return

        atr_handler = next(
            (handler for handler in self.manager.retry_handlers if isinstance(handler, AutoTestRetriesHandler)),
            None,
        )
        if atr_handler is None:
            return

        try:
            state = read_atr_crash_retry_state(self.xdist_atr_crash_state_path)
        except (OSError, ValueError):
            # A crash-requeued attempt still runs, but no further worker retry is safe without the consumed budget.
            atr_handler.disable_retries()
            return

        budget = state.get(nodeid)
        atr_handler.set_external_retry_budget(
            test,
            retries=budget.retries if budget is not None else 0,
            retry_limit=budget.retry_limit if budget is not None else atr_handler.max_retries_per_test,
            session_retries=len(state),
        )

    def _set_test_run_data(self, test_run: TestRun, item: pytest.Item, context: TestContext) -> None:
        status, tags = self._get_test_outcome(item.nodeid)
        test_run.set_status(status)
        test_run.set_tags(tags)
        test_run.set_context(context)

        if benchmark_data := self.benchmark_data_by_nodeid.pop(item.nodeid, None):
            test_run.set_tags(benchmark_data.tags)
            test_run.set_metrics(benchmark_data.metrics)
            test_run.mark_benchmark()

    def _do_retries(
        self,
        item: pytest.Item,
        nextitem: t.Optional[pytest.Item],
        test: Test,
        retry_handler: RetryHandler,
        reports: _ReportGroup,
    ) -> tuple[RetryReports, _ReportGroup]:
        """Execute retry loop and collect reports. Returns (retry_reports, last_reports)."""
        retry_reports = RetryReports()

        # Log initial attempt.
        self._mark_test_reports_as_retry(reports, retry_handler)
        retry_reports.log_test_report(item, reports, TestPhase.SETUP)
        # The call report may not exist if setup failed or skipped.
        retry_reports.log_test_report(item, reports, TestPhase.CALL)
        # Track teardown outcome without logging it to pytest (other plugins expect only one teardown per
        # test). We still need it in reports_by_outcome because _get_test_outcome considers teardown when
        # setting the test_run status, and make_final_report must be able to find a matching source report.
        if teardown_report := reports.get(TestPhase.TEARDOWN):
            retry_reports.track_report(teardown_report)

        test_run = test.last_test_run
        retry_handler.set_tags_for_test_run(test_run)
        test_run.finish()

        while retry_handler.should_retry(test):
            with trace_context(self.enable_ddtrace_trace_filter) as context:
                test_run, reports = self._do_one_test_run(item, nextitem, context)

            retry_handler.set_tags_for_test_run(test_run)
            self._mark_test_reports_as_retry(reports, retry_handler)

            # Even though we run setup, call, teardown for each retry, we only log _one_ report per retry, as various
            # pytest plugins generally expect only one teardown to be logged for a test (as they run test finish actions
            # on teardown). If the call report is available, we log that, otherwise we log the setup report. (Logging
            # multiple setups for a test does not seem to cause an issue with junitxml, at least.)
            if not retry_reports.log_test_report(item, reports, TestPhase.CALL):
                retry_reports.log_test_report(item, reports, TestPhase.SETUP)
            if teardown_report := reports.get(TestPhase.TEARDOWN):
                retry_reports.track_report(teardown_report)

            test_run.finish()

        return retry_reports, reports

    def _apply_quarantine_masking(self, test: Test, reports: _ReportGroup) -> None:
        """Apply quarantine masking to test reports so failures don't break the pipeline.

        For quarantined tests (that are not ATF), this converts failed reports to look like xfail results.
        This is applied after all retries so that ATR can see real FAIL status during retries.
        """
        for report in reports.values():
            self._apply_quarantine_masking_to_report(test, report)

    def _apply_quarantine_masking_to_report(self, test: Test, report: pytest.TestReport) -> None:
        """Apply quarantine masking to a single report (e.g. the final retry report)."""
        if not test.should_quarantine() or test.should_attempt_to_fix():
            return

        if report.outcome == "failed":
            report.outcome = "skipped"
            report.wasxfail = "dd_quarantined"

    def _log_retry_final_reports(
        self,
        item: pytest.Item,
        test: Test,
        retry_reports: RetryReports,
        final_status: TestStatus,
        last_reports: _ReportGroup,
    ) -> None:
        """Create and log the final report and teardown after retries."""
        final_report = retry_reports.make_final_report(test, item, final_status)

        if extra_failed_report := retry_reports.get_extra_failed_report(test, final_status):
            self.extra_failed_reports.append(extra_failed_report)

        # Apply quarantine masking to the final report after retries are done.
        self._apply_quarantine_masking_to_report(test, final_report)

        item.ihook.pytest_runtest_logreport(report=final_report)

        # Log teardown. There should be just one teardown logged for all of the retries, because the junitxml plugin
        # closes the <testcase> element when teardown is logged.
        teardown_report = last_reports.get(TestPhase.TEARDOWN)
        self._apply_quarantine_masking_to_report(test, teardown_report)
        item.ihook.pytest_runtest_logreport(report=teardown_report)

    def _check_applicable_retry_handlers(self, test: Test) -> t.Optional[RetryHandler]:
        if test.no_auto_retry:
            return None
        for handler in self.manager.retry_handlers:
            if handler.should_apply(test):
                return handler

        return None

    # Out-of-session retries (OSR). See the module-level docstring near `_OSR_ENABLED_ENV`.

    def _is_osr_candidate(self, test: Test, retry_handler: t.Optional[RetryHandler]) -> bool:
        """Return whether a finished test is eligible to be retried out of session.

        Only ATR-exhausted failures qualify: the test was retried by Auto Test Retries and failed *every* in-session
        attempt. ATR stops as soon as any attempt passes, so a test that is still failing after ATR is exhausted is
        failing consistently (not flaky/intermittent within the session) — yet it may still be a state leak that a
        clean-slate rerun in a fresh session can clear. This is the only "not flaky" signal we can derive: there is no
        general backend flag for it. Tests we *do* know are special-cased — quarantined, disabled — are excluded, as
        are tests owned by another retry policy (Early Flake Detection, attempt-to-fix), which is why the handler must
        be ATR. (ATR being the applicable handler already implies the test is not new/EFD-eligible.)
        """
        if (test.get_status() != TestStatus.FAIL) or test.should_quarantine() or test.should_disable():
            return False
        if not isinstance(retry_handler, AutoTestRetriesHandler):
            return False
        # Require that ATR actually retried the test (and it still failed), i.e. it is genuinely exhausted rather than,
        # e.g., configured with zero retries.
        return len(test.test_runs) > 1

    def _do_out_of_session_run(self, item: pytest.Item) -> None:
        """Re-run a single ATR-exhausted test once, in isolation, after the main run loop.

        The test runs with ``nextitem=None``, so pytest tears down and re-creates its entire fixture chain (function,
        class, module and session scopes) for this attempt — a genuine clean slate. Fixture lifecycle is driven by
        pytest's ``SetupState``, independent of the Datadog session, so we simply record the result as one more
        ``TestRun`` on the existing test, tagged ``retry_reason=out_of_session`` and marked 'rerun' so it does not
        change pytest's pass/fail tally. The original in-session failure stands.
        """
        with trace_context(self.enable_ddtrace_trace_filter) as context:
            test_run, _ = self._do_one_test_run(item, nextitem=None, context=context)
        # No test window runs around this execution.
        self._send_run_coverage()

        test_run.set_tags({TestTag.IS_RETRY: TAG_TRUE, TestTag.RETRY_REASON: OUT_OF_SESSION_RETRY_REASON})
        test_run.finish()
        self.manager.writer.put_item(test_run)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtestloop(self, session: pytest.Session) -> t.Generator[None, None, None]:
        yield
        # After the main loop, all fixtures (including session-scoped) have been torn down, so re-running a test now
        # gives it a clean slate. If the loop raised (e.g. -x stopped the session), the exception propagates through the
        # yield above and OSR is skipped.
        try:
            self._maybe_run_out_of_session_retries()
        except Exception:
            log.debug("Error during out-of-session retries", exc_info=True)

    def _maybe_run_out_of_session_retries(self) -> None:
        if not self._osr_enabled:
            return

        candidates = self._select_out_of_session_candidates()
        if not candidates:
            return

        log.debug("Out-of-session retries: re-running %d ATR-exhausted test(s) in isolation", len(candidates))
        for item in candidates:
            self._do_out_of_session_run(item)

    def _select_out_of_session_candidates(self) -> list[pytest.Item]:
        """Pick up to ``_OSR_MAX_TESTS`` of the ATR-exhausted tests, sampled at random when there are more."""
        # Candidates are already unique (each test is recorded once), but dedupe defensively.
        unique = list(dict.fromkeys(self._osr_candidates))
        if len(unique) <= _OSR_MAX_TESTS:
            return unique
        return random.sample(unique, _OSR_MAX_TESTS)

    def _extract_longrepr(self, reports: _ReportGroup) -> tuple[t.Any, t.Any]:
        """
        Extract the most relevant report `longrepr` for a report group.

        Errors that happened during the call phase have more useful information, so we try to use that if available.

        Also return the corresponding `wasxfail` attribute if present, for correct indication of xfail/xpass tests.
        """
        for when in (TestPhase.CALL, TestPhase.SETUP, TestPhase.TEARDOWN):
            if report := reports.get(when):
                if report.longrepr:
                    return report.longrepr, getattr(report, "wasxfail", None)

        return None, None

    def _mark_test_reports_as_retry(self, reports: _ReportGroup, retry_handler: RetryHandler) -> None:
        if not self._mark_test_report_as_retry(reports, retry_handler, TestPhase.CALL):
            self._mark_test_report_as_retry(reports, retry_handler, TestPhase.SETUP)

    def _mark_test_report_as_retry(self, reports: _ReportGroup, retry_handler: RetryHandler, when: str) -> bool:
        if call_report := reports.get(when):
            call_report.user_properties += [
                ("dd_retry_outcome", call_report.outcome),
                ("dd_retry_reason", retry_handler.get_pretty_name()),
            ]
            call_report.outcome = "rerun"
            return True

        return False

    def _log_test_reports(self, item: pytest.Item, reports: _ReportGroup) -> None:
        for when in (TestPhase.SETUP, TestPhase.CALL, TestPhase.TEARDOWN):
            if report := reports.get(when):
                item.ihook.pytest_runtest_logreport(report=report)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(
        self, item: pytest.Item, call: pytest.CallInfo[t.Any]
    ) -> t.Generator[None, pluggy.Result[t.Any], None]:
        """
        Save report and exception information for later use.
        """
        outcome = yield
        report: pytest.TestReport = outcome.get_result()

        if self._store_passing_reports:
            # Opt-out for the outcome aggregation optimization. This keeps the previous behavior: retain every pytest
            # phase report and derive the final Datadog outcome later in _get_test_outcome(). It is slower because the
            # common pass path stores a report object and exception-info entry for every setup/call/teardown phase, but
            # it is useful as a private safety valve if a third-party plugin relies on report storage in an unexpected
            # way.
            self.reports_by_nodeid[item.nodeid][call.when] = report
            self.excinfo_by_report[report] = call.excinfo
        elif (
            report.passed
            and not getattr(report, "wasxfail", None)
            and call.when == TestPhase.CALL
            and item.nodeid in self.outcomes_by_nodeid
        ):
            # Fast path: a normal passing report carries no status metadata we need to preserve, so we do not store it.
            # The implicit outcome is PASS when _get_test_outcome() finds no aggregate outcome for the item.
            #
            # The one important exception is external retry plugins (for example pytest-flaky or pytest-rerunfailures):
            # they may emit a failed call report followed by a passing call report for the same pytest item. Since the
            # later pass is no longer stored and cannot overwrite the earlier failure in reports_by_nodeid, clear the
            # aggregate failure here. A later teardown failure, if any, will still be recorded by the non-passing path.
            self.outcomes_by_nodeid.pop(item.nodeid, None)
        elif not report.passed or getattr(report, "wasxfail", None):
            # Non-passing and xfail/xpass reports carry status, error, skip, or xfail metadata. Aggregate just that
            # final outcome data instead of retaining all phase reports. This keeps the frequent PASS path allocation
            # free while preserving the information needed to tag the Datadog test run.
            self._update_test_outcome(item.nodeid, report, call.excinfo)

        if call.when == TestPhase.TEARDOWN:
            # We need to extract pytest-benchmark data _before_ the fixture teardown.
            if benchmark_data := get_benchmark_tags_and_metrics(item):
                self.benchmark_data_by_nodeid[item.nodeid] = benchmark_data

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if (test := self.tests_by_nodeid.get(report.nodeid)) is not None and test.no_auto_retry:
            # Native rerun plugins change intermediate failures to "rerun" before publishing them here.
            # Mask only final failures, after their retry decision and our raw outcome bookkeeping.
            self._apply_quarantine_masking_to_report(test, report)

    def pytest_report_teststatus(self, report: pytest.TestReport) -> t.Optional[_ReportTestStatus]:
        if retry_outcome := _get_user_property(report, "dd_retry_outcome"):
            retry_reason = _get_user_property(report, "dd_retry_reason")
            return ("rerun", "R", f"RETRY {retry_outcome.upper()} ({retry_reason})")

        if getattr(report, "wasxfail", None) == "dd_quarantined":
            return ("quarantined", "Q", ("QUARANTINED", {"blue": True}))

        if _get_user_property(report, "dd_flaky"):
            return ("flaky", "K", ("FLAKY", {"yellow": True}))

        return None

    def _update_test_outcome(
        self,
        nodeid: str,
        report: pytest.TestReport,
        excinfo: t.Optional[pytest.ExceptionInfo[t.Any]],
    ) -> None:
        status, tags = self.outcomes_by_nodeid.get(nodeid, (TestStatus.PASS, {}))

        if (wasxfail := getattr(report, "wasxfail", None)) and wasxfail != "dd_quarantined":
            tags[TestTag.XFAIL_REASON] = str(wasxfail)
            tags[TestTag.TEST_RESULT] = "xpass" if report.passed else "xfail"

        # Preserve a failure once recorded. A later teardown failure may still override a skip, matching pytest's
        # session outcome semantics for fixture finalizer errors.
        if status == TestStatus.FAIL:
            self.outcomes_by_nodeid[nodeid] = (status, tags)
            return

        if report.failed:
            status = TestStatus.FAIL
            tags.update(_get_exception_tags(excinfo))
        elif (
            report.skipped
            and getattr(report, "wasxfail", None) == "dd_quarantined"
            and (test := self.tests_by_nodeid.get(nodeid)) is not None
            and test.no_auto_retry
        ):
            # External retry plugins see quarantine as xfail, but the executed callback still failed.
            status = TestStatus.FAIL
            tags.update(_get_exception_tags(excinfo))
        elif report.skipped:
            status = TestStatus.SKIP
            reason = str(excinfo.value) if excinfo else "Unknown skip reason"
            tags[TestTag.SKIP_REASON] = reason

        self.outcomes_by_nodeid[nodeid] = (status, tags)

    def _get_test_outcome(self, nodeid: str) -> tuple[TestStatus, dict[str, str]]:
        """
        Return test status and tags with exception/skip information for a given executed test.
        """
        if outcome := self.outcomes_by_nodeid.pop(nodeid, None):
            return outcome

        # Compatibility fallback for callers/tests that still populate the old report dictionaries directly.
        status = TestStatus.PASS
        tags: dict[str, str] = {}
        reports_dict = self.reports_by_nodeid.pop(nodeid, {})

        for phase in (TestPhase.SETUP, TestPhase.CALL, TestPhase.TEARDOWN):
            report = reports_dict.get(phase)
            if not report:
                continue
            self._update_test_outcome(nodeid, report, self.excinfo_by_report.pop(report, None))
            status, tags = self.outcomes_by_nodeid[nodeid]
            if status == TestStatus.FAIL:
                break

        self.outcomes_by_nodeid.pop(nodeid, None)
        return status, tags

    def _handle_itr(self, item: pytest.Item, test_ref: TestRef, test: Test) -> None:
        if not self.manager.is_skippable_test(test_ref):
            return

        if self.manager.itr_skipping_level == ITRSkippingLevel.SUITE and test_ref.suite in self._itr_unskippable_suites:
            test.mark_forced_run()
            return

        if test.is_unskippable():
            test.mark_forced_run()
            return

        if test.should_attempt_to_fix():
            return

        item.add_marker(pytest.mark.skip(reason=SKIPPED_BY_ITR_REASON))
        test.mark_skipped_by_itr()

    @pytest.hookimpl(tryfirst=True, hookwrapper=True)
    def pytest_terminal_summary(
        self, terminalreporter: TerminalReporter, exitstatus: int, config: pytest.Config
    ) -> t.Generator[None, None, None]:
        """
        Modify terminal summary before letting pytest emit it.

        During the test session, all retry attempt reports are logged with a 'rerun' category. We remove this
        category here so it doesn't show up in the final stat counts.

        To make the extra failed reports collected during retries (see `get_extra_failed_report` for details) show up
        with the rest of the failure exception reports, we modify them to look like normal failures, and append them to
        the failed reports. After they have been shown by pytest, we undo the change so that the final count of failed
        tests is not affected.
        """
        # Do not show rerun in final stats.
        terminalreporter.stats.pop("rerun", None)

        original_failed_reports = terminalreporter.stats.get("failed", [])

        # Make extra failed reports look like normal failed reports.
        for report in self.extra_failed_reports:
            report.outcome = "failed"
            report.user_properties = [(k, v) for (k, v) in report.user_properties if k != "dd_retry_outcome"]

        terminalreporter.stats["failed"] = original_failed_reports + self.extra_failed_reports

        yield

        terminalreporter.stats["failed"] = original_failed_reports
        if not terminalreporter.stats["failed"]:
            del terminalreporter.stats["failed"]

        # TODO: report list of attempt-to-fix results.
        print_test_report_links(terminalreporter, self.manager)


def _pytest_ignore_collect_collection_path(
    self: TestOptPlugin, collection_path: Path, config: pytest.Config
) -> t.Optional[bool]:
    return self._pytest_ignore_collect_impl(collection_path, config)


def _pytest_ignore_collect_path(self: TestOptPlugin, path: t.Any, config: pytest.Config) -> t.Optional[bool]:
    return self._pytest_ignore_collect_impl(Path(str(path)), config)


if _PYTEST_IGNORE_COLLECT_USES_COLLECTION_PATH:
    setattr(TestOptPlugin, "pytest_ignore_collect", _pytest_ignore_collect_collection_path)
else:
    setattr(TestOptPlugin, "pytest_ignore_collect", _pytest_ignore_collect_path)


class TestOptPluginWithProtocol(TestOptPlugin):
    """
    TestOptPlugin subclass that registers pytest_runtest_protocol, taking ownership of test execution and retries.
    Used when no external rerun plugin (e.g. pytest-rerunfailures, flaky) is present. When such a plugin IS present,
    the base class is registered instead, so the external plugin drives retries while the wrapper hook still handles
    span bookkeeping.
    """

    def _apply_test_management_markers(self, item: pytest.Item, test: Test) -> None:
        """Apply test management markers for the plugin that drives retries itself.

        ATF tests must NOT use skip or xfail here: ATF takes precedence over quarantine/disable markers, and any
        failed attempt should fail the test from pytest's point of view.

        Quarantined tests also do NOT use xfail here: applying xfail upfront causes pytest to report failures as
        "skipped" (xfail), which prevents ATR from seeing a FAIL status and retrying. Instead, quarantine masking is
        applied after all retries in _apply_quarantine_masking.
        """
        if not self.manager.settings.test_management.enabled:
            return
        if test.should_disable() and not test.should_attempt_to_fix():
            item.add_marker(pytest.mark.skip(reason=DISABLED_BY_TEST_MANAGEMENT_REASON))

    def pytest_runtest_protocol(self, item: pytest.Item, nextitem: t.Optional[pytest.Item]) -> t.Optional[bool]:
        # Catch errors here so older pluggy can inspect the hook's concrete argument names.
        try:
            # Let explicitly configured retry plugins drive excluded tests through the ordinary wrapper.
            if item.get_closest_marker("dd_no_auto_retry") is not None and any(
                item.config.pluginmanager.hasplugin(name) for name in _EXTERNAL_RERUN_PLUGINS
            ):
                return None
            # In pytest 6 (pluggy < 1.0.0), the base class's pytest_runtest_protocol_wrapper
            # (registered via specname="pytest_runtest_protocol") does not fire as a hookwrapper.
            # We detect this by checking whether tests_by_nodeid was populated by the wrapper.
            # If not, we perform the full setup+run+teardown lifecycle here.
            if item.nodeid not in self.tests_by_nodeid:
                return self._protocol_with_setup(item, nextitem)

            item.ihook.pytest_runtest_logstart(nodeid=item.nodeid, location=item.location)
            self._do_test_runs(item, nextitem)
            item.ihook.pytest_runtest_logfinish(nodeid=item.nodeid, location=item.location)
            return True  # Do not run other pytest_runtest_protocol hooks after this one.
        except Exception:
            log.exception("Error while calling pytest_runtest_protocol")
            return None

    def _protocol_with_setup(self, item: pytest.Item, nextitem: t.Optional[pytest.Item]) -> bool:
        """Full test protocol including lifecycle setup and teardown.

        Used in pytest 6 where pluggy does not support the ``specname`` parameter on
        ``@pytest.hookimpl``, so the base class ``pytest_runtest_protocol_wrapper``
        (which relies on ``specname="pytest_runtest_protocol"``) never fires as a hookwrapper.
        This method replicates the wrapper's behaviour inline so that EFD retries,
        span tracking, and event emission all work correctly.
        """
        test_ref = item_to_test_ref(item)
        next_test_ref = item_to_test_ref(nextitem) if nextitem else None

        test_module, test_suite, test = self._discover_test(item, test_ref)

        if not test_module.is_started():
            test_module.start()
            TelemetryAPI.get().record_module_created(test_framework=TEST_FRAMEWORK)

        if not test_suite.is_started():
            test_suite.start()
            TelemetryAPI.get().record_suite_created(test_framework=TEST_FRAMEWORK)

        test.start()
        self.tests_by_nodeid[item.nodeid] = test
        self._handle_itr(item, test_ref, test)
        self._apply_test_management_markers(item, test)

        # A record left waiting by a test that did not finish normally.
        self._send_run_coverage()
        self._coverage_sent_per_run = False
        with trace_context(self.enable_ddtrace_trace_filter) as _context:
            coverage_enabled = self.manager.settings.coverage_enabled
            # Only the import-only mode anchors the test's own file, so native collection skips the lookup.
            needs_test_file = coverage_enabled and not native_line_coverage_enabled()
            with _maybe_collect_coverage(
                coverage_enabled, test_file=_test_file(item) if needs_test_file else None
            ) as coverage_data:
                item.ihook.pytest_runtest_logstart(nodeid=item.nodeid, location=item.location)
                self._do_test_runs(item, nextitem)
                item.ihook.pytest_runtest_logfinish(nodeid=item.nodeid, location=item.location)

        test.finish()

        if self._coverage_sent_per_run:
            self._send_run_coverage(enclosing=coverage_data)
        else:
            self._put_test_coverage(test.last_test_run, coverage_data)

        if not next_test_ref or test_ref.suite != next_test_ref.suite:
            self.manager._set_suite_source_location(test_suite)
            if codeowners := test.tags.get(TestTag.CODEOWNERS):
                test_suite.tags[TestTag.CODEOWNERS] = codeowners
            test_suite.finish()
            self.manager.writer.put_item(test_suite)
            TelemetryAPI.get().record_suite_finished(test_framework=TEST_FRAMEWORK)

        if not next_test_ref or test_ref.suite.module != next_test_ref.suite.module:
            test_module.finish()
            self.manager.writer.put_item(test_module)
            TelemetryAPI.get().record_module_finished(test_framework=TEST_FRAMEWORK)

        return True


class _ExcludedTestProtocolWrapper:
    """Retain lifecycle tracing when older pluggy versions delegate excluded tests to retry plugins."""

    def __init__(self, plugin: TestOptPlugin) -> None:
        self.plugin = plugin

    @pytest.hookimpl(tryfirst=True, hookwrapper=True)
    def pytest_runtest_protocol(
        self, item: pytest.Item, nextitem: t.Optional[pytest.Item]
    ) -> t.Generator[None, None, None]:
        if item.get_closest_marker("dd_no_auto_retry") is not None:
            protocol = getattr(TestOptPlugin, "pytest_runtest_protocol")
            yield from protocol(self.plugin, item, nextitem)
        else:
            yield


class RetryReports:
    """
    Collect and manage reports for the retries of a single test.
    """

    def __init__(self):
        self.reports_by_outcome = defaultdict(lambda: [])

    def track_report(self, report: pytest.TestReport) -> None:
        """Track a report's outcome in reports_by_outcome without logging it to pytest."""
        outcome = _get_user_property(report, "dd_retry_outcome") or report.outcome
        self.reports_by_outcome[outcome].append(report)

    def log_test_report(self, item: pytest.Item, reports: _ReportGroup, when: str) -> bool:
        """
        Collect and log the test report for a given test phase, if it exists.

        Returns True if the report exists, and False if not.
        Tests that fail or skip during setup do not have the call phase report.
        """
        if report := reports.get(when):
            item.ihook.pytest_runtest_logreport(report=report)
            self.track_report(report)
            return True

        return False

    def make_final_report(self, test: Test, item: pytest.Item, final_status: TestStatus) -> pytest.TestReport:
        """
        Make the final report for the retries of a single test.

        The final status is provided by the retry handler. We assume that for a test to have a given outcome, at least
        one attempt must have had that outcome (e.g., for a test to have a 'failed' outcome, at least one retry must
        have failed).

        The attributes of the final report will be copied from the first retry report that had the same outcome. For
        instance, if the final report outcome is 'failed', it will have the same `longrepr` and `wasxfail` features as
        the first failed report.

        Additionally, if a test is marked as flaky (e.g., it both passed and failed during EFD), the final report will
        contain the `dd_flaky` user property. This allows us to identify the test as 'flaky' during logging, even though
        the final outcome is still one of 'passed', 'failed', or 'skipped'.
        """

        outcomes = {
            TestStatus.PASS: "passed",
            TestStatus.FAIL: "failed",
            TestStatus.SKIP: "skipped",
        }

        outcome = outcomes.get(final_status, str(final_status))

        try:
            source_report = self.reports_by_outcome[outcome][0]
            longrepr = source_report.longrepr
            wasxfail = getattr(source_report, "wasxfail", None)
        except IndexError:
            log.warning(
                "Test %s has final outcome %r, but no retry had this outcome; this should never happen. "
                "Outcomes seen: %s",
                test,
                outcome,
                sorted(self.reports_by_outcome.keys()),
            )
            longrepr = None
            wasxfail = None

        extra_user_properties = []
        if test.is_flaky_run():
            extra_user_properties += [("dd_flaky", True)]

        final_report = TestReport(
            nodeid=item.nodeid,
            location=item.location,
            keywords={k: 1 for k in item.keywords},
            when=TestPhase.CALL,
            longrepr=longrepr,
            outcome=outcome,
            user_properties=item.user_properties + extra_user_properties,
        )
        if wasxfail is not None:
            setattr(final_report, "wasxfail", wasxfail)

        return final_report

    def get_extra_failed_report(self, test: Test, final_status: TestStatus) -> t.Optional[pytest.TestReport]:
        """
        Get an extra failed report to log at the end of the test session.

        If a test is retried and all retries failed, the final report will have a 'failed' status and contain the
        `longrepr` of one of the failures, and so the failure exception will be automatically logged at the end of the
        test session by pytest. In this case, this function returns None.

        But if some retries pass and others fail, the test will have a 'passed' final status, and no failure exception
        will be logged for the test. In this case, this function returns one of the failed reports, which is saved for
        logging at the end of the test session. This ensures we provide some failure log to the user.

        If the test is quarantined or disabled, and not attempt-to-fix, the failed report is not returned. If the test
        is attempt-to-fix, the failed report is returned, even if the test is quarantined or disabled: if the user is
        attempting to fix the test, and the attempt fails, we need to provide some feedback on the failure.

        Note that we only report _one_ failure per test (either the one embedded in the 'failed' final report, or the
        one returned by this function), even if the test failed multiple times. This is to avoid spamming the test
        output with multiple copies of the same error.
        """
        suppress_errors = (test.should_quarantine() or test.should_disable()) and not test.should_attempt_to_fix()
        if suppress_errors:
            return None

        if self.reports_by_outcome["failed"] and final_status != TestStatus.FAIL:
            return self.reports_by_outcome["failed"][0]

        return None


def _make_reports_dict(reports: list[pytest.TestReport]) -> _ReportGroup:
    return {report.when: report for report in reports}


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add ddtrace options."""
    group = parser.getgroup("ddtrace")

    group.addoption(
        "--ddtrace",
        action="store_true",
        dest="ddtrace",
        default=False,
        help="Enable Datadog Test Optimization",
    )

    group.addoption(
        "--no-ddtrace",
        action="store_true",
        dest="no-ddtrace",
        default=False,
        help="Disable Datadog Test Optimization (overrides --ddtrace)",
    )

    group.addoption(
        "--ddtrace-patch-all",
        action="store_true",
        dest="ddtrace-patch-all",
        default=False,
        help="Enable all integrations with ddtrace",
    )

    parser.addini("ddtrace", "Enable Datadog Test Optimization", type="bool")
    parser.addini("no-ddtrace", "Disable Datadog Test Optimization (overrides 'ddtrace')", type="bool")
    parser.addini("ddtrace-patch-all", "Enable all integrations with ddtrace", type="bool")

    # Compatibility: the legacy plugin accepted --ddtrace-include-class-name (and the
    # ddtrace-include-class-name ini) to prepend class names to test names. The new plugin
    # always includes the class name in test names, so the option is a no-op, but it stays
    # accepted so existing commands do not fail with "unrecognized arguments".
    group.addoption(
        "--ddtrace-include-class-name",
        action="store_true",
        dest="ddtrace-include-class-name",
        default=False,
        help="Deprecated no-op: class names are always included in test names",
    )
    parser.addini(
        "ddtrace-include-class-name", "Deprecated no-op: class names are always included in test names", type="bool"
    )


def _is_test_optimization_disabled_by_kill_switch() -> bool:
    return not asbool(env.get("DD_CIVISIBILITY_ENABLED", "true"))


def _is_enabled_early(early_config: pytest.Config, args: list[str]) -> bool:
    if _is_test_optimization_disabled_by_kill_switch():
        return False

    if is_discovery_mode_enabled():
        return False

    if _is_option_true("no-ddtrace", early_config, args):
        return False

    return _is_option_true("ddtrace", early_config, args)


def _is_option_true(option: str, early_config: pytest.Config, args: list[str]) -> bool:
    return early_config.getoption(option) or early_config.getini(option) or f"--{option}" in args


@pytest.hookimpl(tryfirst=True, hookwrapper=True)
def pytest_load_initial_conftests(
    early_config: pytest.Config, parser: pytest.Parser, args: list[str]
) -> t.Generator[None, None, None]:
    # NOTE: Register before the enablement guard: importing the tracer also
    # registers its exit hook without --ddtrace (#16712). Cleanup runs in LIFO order,
    # so registering before capture starts lets this rescan run after capture cleanup
    # and include handlers installed by later hooks. Never disable propagation: healthy
    # root handlers must still receive tracer diagnostics, including at shutdown.
    early_config.add_cleanup(protect_ddtrace_stream_handlers)

    if not _is_enabled_early(early_config, args):
        yield
        return

    setup_logging()

    # An inherited manifest env var only applies to this process if our own controller generated it.
    resolve_inherited_manifest_env()

    session = TestSession(name=TEST_FRAMEWORK)
    session.set_attributes(
        test_command=_get_test_command(early_config),
        test_framework=TEST_FRAMEWORK,
        test_framework_version=pytest.__version__,
    )

    try:
        session_manager = SessionManager(session=session)
    except SetupError as e:
        log.error("%s", e)
        yield
        return

    # When running with xdist, let the workers reuse what this controller fetched instead of querying the backend.
    _stash_set(early_config, XDIST_MANIFEST_STASH_KEY, generate_xdist_manifest(session_manager, args))

    _stash_set(early_config, SESSION_MANAGER_STASH_KEY, session_manager)

    # NOTE: Coverage collection decision tree:
    # - coverage_enabled: Use ddtrace's ModuleCodeCollector (internal) for per-test ITR bitmaps.
    # - coverage_report_upload_enabled: Use coverage.py (external) to generate full-session reports.
    # Both can run simultaneously. CollectInContext.__enter__ dynamically detects other
    # sys.monitoring tools (e.g. coverage.py) and disables the DISABLE optimisation + restart_events()
    # to avoid corrupting their state.
    # The coverage.py startup itself is handled later in pytest_configure.
    if session_manager.settings.coverage_enabled:
        setup_coverage_collection()
        if native_line_coverage_requested():
            fixture_plugin = install_fixture_tracking()
            if fixture_plugin is not None:
                early_config.pluginmanager.register(fixture_plugin, "ddtrace-fixture-coverage")

    yield


@pytest.hookimpl(tryfirst=True, hookwrapper=True)
def pytest_sessionfinish() -> t.Generator[None, None, None]:
    # Fixture capture streams can already be closed when session teardown starts.
    protect_ddtrace_stream_handlers()
    yield


@pytest.hookimpl(tryfirst=True, hookwrapper=True)
def pytest_unconfigure() -> t.Generator[None, None, None]:
    # This also runs after collection errors and includes sessionfinish reconfiguration.
    protect_ddtrace_stream_handlers()
    yield


def setup_coverage_collection() -> None:
    workspace_path = get_workspace_path()
    # The collector decides its mode as it starts. When native line collection fails to start, coverage is file-level,
    # but the skippable-tests request, sent before, did not ask the backend to skip filling in the skipped tests'
    # coverage: that work goes unused.
    install_coverage(workspace_path)


def _native_line_coverage_tags() -> dict[str, str]:
    """This process's session tags on native line coverage: why it does not run, or what its self-tests chose."""
    fallback, self_tests = native_line_coverage_status()
    tags = {TestTag.CODE_COVERAGE_NATIVE_SELF_TEST_PREFIX + name: value for name, value in self_tests.items()}
    if fallback is not None:
        tags[TestTag.CODE_COVERAGE_FALLBACK] = fallback
    return tags


def _merge_coverage_tags(processes: list[dict[str, str]]) -> dict[str, str]:
    """The session tags of the processes' coverage tags: a value they share, or their distinct values, sorted."""
    values: dict[str, set[str]] = defaultdict(set)
    for tags in processes:
        for name, value in tags.items():
            values[name].add(value)
    return {name: "; ".join(sorted(distinct)) for name, distinct in values.items()}


def pytest_configure(config: pytest.Config) -> None:
    # The legacy pytest plugin (ddtrace/contrib/internal/pytest) has been removed. The
    # DD_PYTEST_USE_NEW_PLUGIN* environment variables no longer select a plugin: surface stale
    # configuration with a deprecation warning, but do nothing else. This runs before the kill
    # switch check because the notice is about plugin selection, not test tracing.
    if env.get("DD_PYTEST_USE_NEW_PLUGIN"):
        config.issue_config_time_warning(
            DDTraceDeprecationWarning(
                deprecation_utils.generate_message(
                    "DD_PYTEST_USE_NEW_PLUGIN is deprecated",
                    message=(
                        "the legacy pytest plugin has been removed. The environment variable no longer has any "
                        "effect; this pytest plugin is always used. Remove the environment variable from your "
                        "configuration."
                    ),
                )
            ),
            stacklevel=2,
        )
    if env.get("DD_PYTEST_USE_NEW_PLUGIN_BETA"):
        config.issue_config_time_warning(
            DDTraceDeprecationWarning(
                deprecation_utils.generate_message(
                    "DD_PYTEST_USE_NEW_PLUGIN_BETA is deprecated",
                    message=(
                        "the legacy pytest plugin has been removed. The environment variable no longer has any "
                        "effect and can be removed from your configuration."
                    ),
                )
            ),
            stacklevel=2,
        )
    if config.getoption("ddtrace-include-class-name", False) or config.getini("ddtrace-include-class-name"):
        config.issue_config_time_warning(
            DDTraceDeprecationWarning(
                deprecation_utils.generate_message(
                    "--ddtrace-include-class-name / ddtrace-include-class-name are deprecated",
                    message=(
                        "the legacy pytest plugin that supported them has been removed. Class names are always "
                        "included in test names; remove the option from your command line or configuration."
                    ),
                )
            ),
            stacklevel=2,
        )

    # We register the marker even if the kill switch is on, to avoid "Unknown pytest.mark.dd_tags" warnings in tests
    # when the plugin is disabled. This is similar to command line arguments, which are also registered in
    # `pytest_addoption` regardless of the kill switch, to avoid breaking pytest invocations using --ddtrace and other
    # options.
    config.addinivalue_line("markers", "dd_tags(**kwargs): add tags to current span")
    config.addinivalue_line(
        "markers", "dd_no_auto_retry: exclude this test from Datadog automatic retries (ATR, EFD, and Attempt to Fix)"
    )
    config.addinivalue_line(
        "markers", "dd_prevent_failure_suppression: override Datadog quarantine and disabling for this test"
    )

    if _is_test_optimization_disabled_by_kill_switch():
        return

    if is_discovery_mode_enabled():
        # Register hook specs so item_to_test_ref can call the custom name hooks during
        # discovery, giving the same module/suite/name resolution as a real test run.
        # BddTestOptPlugin is not registered here, so pytest-bdd tests will
        # fall back to nodeid-based names rather than feature-file names during discovery.
        # TODO: register BddTestOptPlugin in discovery mode to support pytest-bdd.
        import ddtrace.testing.internal.pytest._discovery as _ddtrace_discovery

        config.pluginmanager.add_hookspecs(TestOptHooks)
        config.pluginmanager.register(_ddtrace_discovery, "_ddtrace_discovery")
        return

    session_manager = _stash_get(config, SESSION_MANAGER_STASH_KEY, None)
    if not session_manager:
        log.debug("Session manager not initialized (plugin was not enabled)")
        return

    detected_rerun_plugins = [name for name in _EXTERNAL_RERUN_PLUGINS if config.pluginmanager.hasplugin(name)]
    dd_retries_enabled = (
        session_manager.settings.auto_test_retries.enabled or session_manager.settings.early_flake_detection.enabled
    )
    plugin_class: type[TestOptPlugin]
    if detected_rerun_plugins and dd_retries_enabled:
        for plugin_name in detected_rerun_plugins:
            log.warning(
                "%s is installed alongside Datadog Test Optimization. "
                "Datadog retries (ATR, EFD) take precedence over %s, "
                "which will be overridden for this test session.",
                plugin_name,
                plugin_name,
            )
        plugin_class = TestOptPluginWithProtocol
    elif detected_rerun_plugins:
        if session_manager.settings.test_management.enabled:
            for plugin_name in detected_rerun_plugins:
                log.warning(
                    "%s is installed and Datadog Auto Test Retries and Early Flake Detection are disabled. "
                    "Attempt to Fix retries will not work while %s drives test execution. "
                    "To use Attempt to Fix, disable %s with: -p %s",
                    plugin_name,
                    plugin_name,
                    plugin_name,
                    _EXTERNAL_RERUN_PLUGINS[plugin_name],
                )
        plugin_class = TestOptPlugin
    else:
        plugin_class = TestOptPluginWithProtocol

    try:
        plugin = plugin_class(session_manager=session_manager)
        plugin.xdist_manifest = _stash_get(config, XDIST_MANIFEST_STASH_KEY, None)
    except Exception:
        log.exception("Error setting up Test Optimization plugin")
        return

    config.pluginmanager.register(plugin)
    if not _HOOKIMPL_SUPPORTS_SPECNAME and detected_rerun_plugins and dd_retries_enabled:
        config.pluginmanager.register(_ExcludedTestProtocolWrapper(plugin))
    config.pluginmanager.add_hookspecs(TestOptHooks)

    if config.pluginmanager.hasplugin("xdist"):
        config.pluginmanager.register(XdistTestOptPlugin(plugin))

    if config.pluginmanager.hasplugin("pytest-bdd") or config.pluginmanager.hasplugin("bdd"):
        try:
            config.pluginmanager.register(BddTestOptPlugin(plugin))
        except Exception:
            log.debug("Could not register BDD plugin integration (pytest-bdd may not be installed)", exc_info=True)

    # Disable telemetry dependency collection for test sessions. This used to live in
    # tracer_api/pytest_hooks.py alongside the IAST integration that was removed from the
    # plugin; it is not IAST-related, so it is kept here.
    telemetry_config.DEPENDENCY_COLLECTION = False

    # NOTE: Coverage.py integration when report upload is enabled
    # If coverage_report_upload_enabled and pytest-cov is NOT running, we need to start coverage.py ourselves
    if session_manager.settings.coverage_report_upload_enabled and not _is_pytest_cov_enabled(config):
        # Start coverage.py ourselves for report generation. Data files get a
        # parallel suffix exactly when this process delegates its coverage
        # report upload to the xdist controller: every worker then persists its
        # own data file (".coverage.*", no clobbering) for the controller to
        # combine into the single session report (see pytest_sessionfinish).
        # Every other process, the controller included, keeps the data file
        # naming from the coverage.py configuration: reports are generated from
        # in-memory data, and a suffix the controller's combine never consumes
        # would just accumulate one stale parallel file per session.
        # NOTE: config.workerinput is set by pytest-xdist before any
        # pytest_configure hook runs, so workers already see the delegation
        # flag their controller published (XdistTestOptPlugin.pytest_configure_node).
        from ddtrace.contrib.internal.coverage.patch import start_coverage

        # Only a delegating worker needs a unique parallel data file for the
        # controller to combine; data_suffix=None leaves the naming to the
        # coverage.py configuration (e.g. [run] parallel = true) instead of
        # overriding it.
        worker_input = getattr(config, "workerinput", None)
        suffixed = bool(worker_input.get("dd_coverage_upload_delegated")) if worker_input is not None else None

        workspace_path = get_workspace_path()
        start_coverage(source=[str(workspace_path)], data_suffix=True if suffixed else None)
        log.debug("Started coverage.py collection for report upload (pytest-cov not enabled)")

    # Patch coverage.py to capture percentage if it's available and (enabled OR needed for report upload)
    if _is_pytest_cov_available(config):
        if _is_pytest_cov_enabled(config) or session_manager.settings.coverage_report_upload_enabled:
            install_coverage_percentage()


def _get_test_command(config: pytest.Config) -> str:
    """Extract and re-create pytest session command from pytest config."""
    command = "pytest"
    if invocation_params := getattr(config, "invocation_params", None):
        command += " {}".format(" ".join(invocation_params.args))
    if addopts := env.get("PYTEST_ADDOPTS"):
        command += f" {addopts}"
    return command


def _get_exception_tags(excinfo: t.Optional[pytest.ExceptionInfo[t.Any]]) -> dict[str, str]:
    if excinfo is None:
        return {}

    max_entries = 30
    buf = StringIO()
    # TODO: handle MAX_SPAN_META_VALUE_LEN
    traceback.print_exception(excinfo.type, excinfo.value, excinfo.tb, limit=-max_entries, file=buf)

    return {
        TestTag.ERROR_STACK: buf.getvalue(),
        TestTag.ERROR_TYPE: "%s.%s" % (excinfo.type.__module__, excinfo.type.__name__),
        TestTag.ERROR_MESSAGE: str(excinfo.value),
    }


def _get_user_property(report: pytest.TestReport, user_property: str) -> t.Optional[t.Any]:
    user_properties = getattr(report, "user_properties", [])  # pytest.CollectReport does not have `user_properties`.

    for key, value in user_properties:
        if key == user_property:
            return value

    return None


def _get_test_original_name(item: pytest.Item) -> t.Optional[str]:
    return getattr(item, "originalname", None)


def _get_skipif_condition(marker: pytest.Mark) -> t.Any:
    # DEV: pytest allows the condition to be a string to be evaluated. We currently don't support this.
    if marker.args:
        condition = marker.args[0]
    elif marker.kwargs:
        condition = marker.kwargs.get("condition")
    else:
        condition = True  # `skipif` with no condition is equivalent to plain `skip`.

    return condition


_UNKNOWN_AST_VALUE = object()


def _ast_resolve_constant(node: t.Optional[ast.AST], constants: dict[str, t.Any]) -> t.Any:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.JoinedStr):
        values = []
        for value in node.values:
            if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
                return _UNKNOWN_AST_VALUE
            values.append(value.value)
        return "".join(values)
    if isinstance(node, ast.Name):
        return constants.get(node.id, _UNKNOWN_AST_VALUE)
    return _UNKNOWN_AST_VALUE


def _ast_is_skipif_factory(node: ast.AST, skipif_aliases: set[str]) -> bool:
    if isinstance(node, ast.Attribute) and node.attr == "skipif":
        return True
    if isinstance(node, ast.Name) and node.id in skipif_aliases:
        return True
    return False


def _ast_call_is_itr_unskippable_skipif(node: ast.AST, constants: dict[str, t.Any], skipif_aliases: set[str]) -> bool:
    if not isinstance(node, ast.Call):
        return False
    if not _ast_is_skipif_factory(node.func, skipif_aliases):
        return False

    condition = node.args[0] if node.args else None
    reason = None
    for keyword in node.keywords:
        if keyword.arg == "condition":
            condition = keyword.value
        elif keyword.arg == "reason":
            reason = keyword.value

    condition_value = _ast_resolve_constant(condition, constants)
    reason_value = _ast_resolve_constant(reason, constants)

    return reason_value == ITR_UNSKIPPABLE_REASON and (
        condition_value is False or condition_value is _UNKNOWN_AST_VALUE
    )


def _ast_expr_contains_itr_unskippable_marker(
    node: ast.AST, constants: dict[str, t.Any], skipif_aliases: set[str]
) -> bool:
    return any(_ast_call_is_itr_unskippable_skipif(child, constants, skipif_aliases) for child in ast.walk(node))


def _ast_assign_name_targets(statement: t.Union[ast.Assign, ast.AnnAssign]) -> list[str]:
    if isinstance(statement, ast.Assign):
        return [target.id for target in statement.targets if isinstance(target, ast.Name)]
    if isinstance(statement.target, ast.Name):
        return [statement.target.id]
    return []


def _ast_update_static_bindings(
    statement: t.Union[ast.Assign, ast.AnnAssign], constants: dict[str, t.Any], skipif_aliases: set[str]
) -> None:
    targets = _ast_assign_name_targets(statement)
    value = statement.value

    for target in targets:
        if value is not None and _ast_is_skipif_factory(value, skipif_aliases):
            skipif_aliases.add(target)
        else:
            skipif_aliases.discard(target)

        resolved_value = _ast_resolve_constant(value, constants)
        if resolved_value is _UNKNOWN_AST_VALUE:
            constants.pop(target, None)
        else:
            constants[target] = resolved_value


def _source_has_itr_unskippable_marker(source: str) -> bool:
    """Return whether source contains a real pytest unskippable marker.

    Collection-time suite skipping must be conservative about actual pytest markers, but comments
    mentioning the marker reason should not force normal collection.
    """
    if ITR_UNSKIPPABLE_REASON not in source:
        return False

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return True

    constants: dict[str, t.Any] = {}
    skipif_aliases: set[str] = set()
    for statement in tree.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if any(
                _ast_expr_contains_itr_unskippable_marker(decorator, constants, skipif_aliases)
                for decorator in statement.decorator_list
            ):
                return True
        elif isinstance(statement, (ast.Assign, ast.AnnAssign)):
            value = statement.value
            if value is not None and _ast_expr_contains_itr_unskippable_marker(value, constants, skipif_aliases):
                return True
            _ast_update_static_bindings(statement, constants, skipif_aliases)

    return False


def _is_test_unskippable(item: pytest.Item) -> bool:
    return any(
        (_get_skipif_condition(marker) is False and marker.kwargs.get("reason") == ITR_UNSKIPPABLE_REASON)
        for marker in item.iter_markers(name="skipif")
    )


def _get_test_custom_tags(item: pytest.Item) -> dict[str, str]:
    tags: dict[str, str] = {}

    for marker in item.iter_markers(name="dd_tags"):
        for key, value in marker.kwargs.items():
            tags[key] = str(value)

    return tags


@pytest.fixture(scope="session")
def ddtracer():
    """Return the current tracer instance."""
    import ddtrace

    return ddtrace.tracer


@pytest.fixture(scope="function")
def ddspan(ddtracer):
    """Return the current root span."""
    if ddtracer is None:
        return None

    return ddtracer.current_root_span()
