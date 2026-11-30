"""Per-test line coverage from ddtrace's own collector, for integrations on the CI Visibility recorder (unittest).

Where native line collection runs (CPython 3.12+ builds with the GIL and the extension), each test runs in a native
window and its lines go on the test span. Where it does not, coverage.py is kept when it can be imported, as before;
otherwise the collector's own fallback, file-level coverage, is used. The session span says which, and why.

The collector instruments modules as they are imported, so start() must run before the tests' modules load.
"""

from enum import Enum
from pathlib import Path
import sys
import typing as t

from ddtrace import config
from ddtrace.ext.test_visibility._constants import ITR_SKIPPING_LEVEL
from ddtrace.internal.ci_visibility.constants import COVERAGE_TAG_NAME
from ddtrace.internal.ci_visibility.constants import SHARED_COVERAGE_TAG_NAME
from ddtrace.internal.ci_visibility.telemetry.constants import TEST_FRAMEWORKS
from ddtrace.internal.ci_visibility.telemetry.coverage import COVERAGE_LIBRARY
from ddtrace.internal.ci_visibility.telemetry.coverage import record_code_coverage_empty
from ddtrace.internal.ci_visibility.telemetry.coverage import record_code_coverage_error
from ddtrace.internal.ci_visibility.telemetry.coverage import record_code_coverage_files
from ddtrace.internal.ci_visibility.telemetry.coverage import record_code_coverage_finished
from ddtrace.internal.ci_visibility.telemetry.coverage import record_code_coverage_started
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings import env
from ddtrace.internal.utils.time import StopWatch
from ddtrace.testing.internal.tracer_api import coverage as tracer_coverage


if t.TYPE_CHECKING:
    from ddtrace.trace import Span


log = get_logger(__name__)

# Session tags, the same names the pytest plugin sets.
FALLBACK_TAG = "test.code_coverage.fallback"
NATIVE_SELF_TEST_TAG_PREFIX = "_dd.ci.code_coverage.native_lines."
# The number of the repository's files whose module bodies ran before the collector started: their initialiser
# lines are missing from the records.
LOADED_BEFORE_START_TAG = "_dd.ci.code_coverage.loaded_before_start"

_COVERAGE_PY_INSTEAD = "lines from coverage.py"


class CoverageSource(str, Enum):
    # The collector with native per-test lines.
    NATIVE = "native"
    # The collector without native lines: file-level coverage on CPython 3.12+.
    COLLECTOR = "collector"
    COVERAGE_PY = "coverage.py"
    NONE = "none"


_source: t.Optional[CoverageSource] = None
_workspace: t.Optional[Path] = None
# How many of the repository's files had run before the collector started, their code armed late.
_files_loaded_before_start = 0


def prefer_test_level_skipping() -> None:
    """Make test-level skipping the default where native lines can run, before the recorder starts.

    In suite-skipping mode the coverage encoder sends each test's lines as its suite's, which loses per-test
    coverage. The pytest plugin defaults to test level; _DD_CIVISIBILITY_ITR_SUITE_MODE still decides when set.
    """
    if env.get("_DD_CIVISIBILITY_ITR_SUITE_MODE") is None and tracer_coverage.native_line_coverage_requested():
        config.test_visibility.itr_skipping_level = ITR_SKIPPING_LEVEL.TEST


def start(workspace: Path, coverage_py_available: bool) -> CoverageSource:
    """Choose and start this process's per-test coverage source; later calls return the first choice.

    COVERAGE_PY means the caller keeps using coverage.py, and NONE that no per-test coverage can be collected.
    """
    global _source, _workspace, _files_loaded_before_start

    if _source is not None:
        return _source
    _workspace = workspace
    if tracer_coverage.native_line_coverage_requested():
        # Runners such as Django's import the project before its tests load: the code of those modules is
        # armed late, and only their initialiser lines, which already ran, are missing.
        with StopWatch() as walk_time:
            loaded_code = tracer_coverage.live_function_code()
        tracer_coverage.install_coverage(workspace)
        if tracer_coverage.native_line_coverage_enabled():
            _source = CoverageSource.NATIVE
            with StopWatch() as arm_time:
                armed, _files_loaded_before_start = tracer_coverage.instrument_live_code(loaded_code)
            log.debug(
                "Armed %d code trees in %d files loaded before coverage started (%d functions; %.3fs walk, %.3fs arm)",
                armed,
                _files_loaded_before_start,
                len(loaded_code),
                walk_time.elapsed(),
                arm_time.elapsed(),
            )
        elif coverage_py_available:
            # Native collection failed to start: coverage.py keeps lines where the collector would give files.
            tracer_coverage.uninstall_coverage()
            _source = CoverageSource.COVERAGE_PY
        else:
            _source = CoverageSource.COLLECTOR
    elif coverage_py_available:
        _source = CoverageSource.COVERAGE_PY
    elif sys.version_info >= (3, 12):
        tracer_coverage.install_coverage(workspace)
        _source = CoverageSource.COLLECTOR
    else:
        # Before 3.12 the integration's behaviour stays as it was: no coverage without coverage.py.
        _source = CoverageSource.NONE
    log.debug("Per-test coverage source: %s", _source.value)
    return _source


def source() -> t.Optional[CoverageSource]:
    return _source


def uses_collector() -> bool:
    return _source in (CoverageSource.NATIVE, CoverageSource.COLLECTOR)


def collection(framework: t.Optional[TEST_FRAMEWORKS] = None) -> t.ContextManager[tracer_coverage.CoverageData]:
    """A window that collects the lines of one test. Only when uses_collector()."""
    record_code_coverage_started(COVERAGE_LIBRARY.DD_COVERAGE, framework)
    return tracer_coverage.coverage_collection()


class FixtureWindow:
    """Runs a suite-scope setup (setUpClass, setUpModule) in a coverage context of its own.

    The tests that depend on the setup get its lines with include_fixtures(). Only with native collection: elsewhere
    the setup's lines stay out of every test, as before.
    """

    __slots__ = ("context", "_previous")

    def __init__(self) -> None:
        self.context: t.Any = (
            tracer_coverage.new_fixture_coverage_context() if _source is CoverageSource.NATIVE else None
        )
        self._previous: t.Any = None

    def __enter__(self) -> "FixtureWindow":
        if self.context is not None:
            # A test running the setup, if any, is suspended until the window closes.
            self._previous = self.context.enter()
        return self

    def __exit__(self, exc_type: t.Any, exc_value: t.Any, tb: t.Any) -> None:
        if self.context is not None:
            # Children that exited inside the setup's window are the setup's.
            tracer_coverage.collect_child_coverage()
            self.context.exit(self._previous)


class NoTestWindow:
    """Runs code that belongs to no test (tearDownModule) outside the coverage context current when it starts."""

    __slots__ = ("_previous",)

    def __enter__(self) -> "NoTestWindow":
        if _source is CoverageSource.NATIVE:
            self._previous = tracer_coverage.get_native_coverage_context()
            tracer_coverage.set_native_coverage_context(None)
        return self

    def __exit__(self, exc_type: t.Any, exc_value: t.Any, tb: t.Any) -> None:
        if _source is CoverageSource.NATIVE:
            tracer_coverage.set_native_coverage_context(self._previous)


def include_fixtures(fixture_contexts: t.Iterable[t.Any]) -> None:
    """Make the running test's record include the lines of the suite-scope setups it depends on."""
    if _source is not CoverageSource.NATIVE:
        return
    test_context = tracer_coverage.get_native_coverage_context()
    if test_context is None:
        return
    for context in fixture_contexts:
        if context is not None and context not in test_context.fixtures:
            test_context.fixtures.append(context)


def report_to_span(
    coverage_data: tracer_coverage.CoverageData, span: "Span", framework: t.Optional[TEST_FRAMEWORKS] = None
) -> None:
    """Put a test's lines on its span, as the per-file bitmaps the coverage encoder sends."""
    assert _workspace is not None  # nosec: set by start()
    try:
        files = [
            {"filename": path, "bitmap": bitmap} for path, bitmap in coverage_data.get_coverage_bitmaps(_workspace)
        ]
    except Exception:
        log.debug("Could not read the coverage of a test", exc_info=True)
        record_code_coverage_error()
        return
    record_code_coverage_finished(COVERAGE_LIBRARY.DD_COVERAGE, framework)
    record_code_coverage_files(len(files))
    if not files:
        record_code_coverage_empty()
        return
    span._set_struct_tag(COVERAGE_TAG_NAME, {"files": files})


def report_shared_to_span(span: "Span") -> None:
    """Put the lines this process ran outside every test on its session span, once, as the coverage encoder's
    Shared records: initialiser lines, suite-scope setups, and everything else no test owns.
    """
    if _source is not CoverageSource.NATIVE:
        return
    try:
        shared = {
            part: [{"filename": path, "bitmap": bitmap} for path, bitmap in bitmaps]
            for part, bitmaps in tracer_coverage.get_shared_coverage_bitmaps().items()
        }
    except Exception:
        log.debug("Could not read the shared coverage", exc_info=True)
        return
    if any(shared.values()):
        span._set_struct_tag(SHARED_COVERAGE_TAG_NAME, shared)


def session_tags() -> dict[str, str]:
    """The session span's tags on native line coverage: why it does not run, or what its self-tests chose."""
    if _source is None or _source is CoverageSource.NONE:
        return {}
    marker, self_tests = tracer_coverage.native_line_coverage_status()
    tags = {NATIVE_SELF_TEST_TAG_PREFIX + name: value for name, value in self_tests.items()}
    if marker is not None:
        if _source is CoverageSource.COVERAGE_PY:
            # The marker ends with what is collected instead, in parentheses.
            marker = f"{marker.rsplit(' (', 1)[0]} ({_COVERAGE_PY_INSTEAD})"
        tags[FALLBACK_TAG] = marker
    if _files_loaded_before_start:
        tags[LOADED_BEFORE_START_TAG] = str(_files_loaded_before_start)
    return tags
