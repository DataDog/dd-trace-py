"""
API for code coverage collection for use by ddtrace.testing.

The rest of ddtrace.testing should only use the interface exposed in this file to set up code coverage and get
coverage data.
"""

import contextlib
import contextvars
import functools
import gc
import logging
import os
from pathlib import Path
import types
import typing as t

from ddtrace.contrib.internal.coverage.patch import get_coverage_percentage as _get_coverage_percentage
from ddtrace.contrib.internal.coverage.patch import patch as patch_coverage
from ddtrace.contrib.internal.coverage.patch import run_coverage_report
from ddtrace.contrib.internal.coverage.patch import unpatch as unpatch_coverage
from ddtrace.contrib.internal.coverage.utils import _is_coverage_invoked_by_coverage_run
from ddtrace.contrib.internal.coverage.utils import _is_coverage_patched
from ddtrace.internal.coverage import native_lines
from ddtrace.internal.coverage.code import ModuleCodeCollector
from ddtrace.internal.coverage.coverage_lines import CoverageLines
import ddtrace.internal.coverage.installer
from ddtrace.internal.coverage.util import resolved_path
from ddtrace.internal.utils.paths import relative_path
from ddtrace.testing.internal.logging import catch_and_log_exceptions


log = logging.getLogger(__name__)


log = logging.getLogger(__name__)


def install_coverage(workspace_path: Path, file_level_coverage: t.Optional[bool] = None) -> None:
    """Install and start the collector. With file_level_coverage None, the collector decides its mode as it
    starts: line-level where native line collection runs, else the Python collector's default.
    """
    native_lines.set_report_root(resolved_path(str(workspace_path)))
    ddtrace.internal.coverage.installer.install(
        include_paths=[workspace_path],
        collect_import_time_coverage=True,
        file_level_coverage=file_level_coverage,
    )
    ModuleCodeCollector.start_coverage()


def uninstall_coverage() -> None:
    global _following_children

    native_lines.stop_following_children()
    _following_children = False
    ModuleCodeCollector.uninstall()


def _follow_child_processes() -> None:
    """Make the Python child processes of tests record their lines for this process.

    Started at the first test rather than at install: a pytest-xdist controller runs no tests, and
    its workers must not start as children of it.
    """
    global _following_children

    _following_children = True
    collector = ModuleCodeCollector._instance
    if collector is None:
        return
    native_lines.follow_children(
        [str(path) for path in collector._include_paths], [str(path) for path in collector._exclude_paths]
    )


_following_children = False


@functools.lru_cache(maxsize=65536)
def _relative_coverage_path(absolute_path: str, relative_to: str) -> t.Optional[str]:
    relative = relative_path(Path(absolute_path), Path(relative_to))
    if relative is None:
        return None  # covered file does not belong to current repo
    return f"/{relative}"


@functools.lru_cache(maxsize=8)
def _resolved_workspace(workspace: Path) -> str:
    # Resolved once: the workspace is the same for every test, and its symlinks do not change mid-run.
    return resolved_path(str(workspace))


_FILE_LEVEL_BITMAP = bytes(CoverageLines.from_list([0]).to_bytes())


class CoverageData:
    def __init__(self) -> None:
        self._covered_lines: t.Optional[dict[str, CoverageLines]] = None
        self._covered_file_paths: t.Optional[t.Iterable[str]] = None
        self._native: t.Any = None

    def get_coverage_bitmaps(self, relative_to: Path) -> t.Iterable[tuple[str, bytes]]:
        if self._native is not None:
            return _native_bitmaps(self._native, _resolved_workspace(relative_to))
        return self._get_coverage_bitmaps(relative_to)

    def get_packed_files(self, relative_to: Path, keys: tuple[str, str]) -> t.Optional[tuple[int, bytes]]:
        """The files get_coverage_bitmaps() returns, with their count, packed as a msgpack array of
        maps {keys[0]: path, keys[1]: bitmap}; None when only get_coverage_bitmaps() can build them.
        """
        native = self._native
        if native is None or _resolved_workspace(relative_to) != native_lines.report_root():
            return None
        return t.cast(tuple[int, bytes], native.pack(*keys))

    def include(self, other: t.Any) -> None:
        """Add the own lines of other, a record or native window whose window enclosed this one's, to this
        record. Native collection only.
        """
        native = self._native
        if native is not None:
            native.include(other._native if isinstance(other, CoverageData) else other)

    def _get_coverage_bitmaps(self, relative_to: Path) -> t.Iterable[tuple[str, bytes]]:
        # Canonicalize the workspace: instrumentation records covered paths under
        # realpath(co_filename), so a symlinked CI workspace (e.g. Jenkins
        # WORKSPACE) must be resolved to match, or files recorded under the real
        # path are silently dropped from uploads. Memoized because this runs per
        # test with the same workspace.
        relative_to_str = resolved_path(str(relative_to))

        if self._covered_file_paths is not None:
            for absolute_path in self._covered_file_paths:
                path_str = _relative_coverage_path(absolute_path, relative_to_str)
                if path_str is not None:
                    yield path_str, _FILE_LEVEL_BITMAP
            return

        if not self._covered_lines:
            return

        for absolute_path, covered_lines in self._covered_lines.items():
            path_str = _relative_coverage_path(absolute_path, relative_to_str)
            if path_str is not None:
                yield path_str, covered_lines.to_bytes()


def native_coverage_window_type() -> t.Optional[t.Any]:
    """The type of a native coverage window, or None when native line collection is not enabled.

    Calling the type makes a window for one test or test execution; a with statement runs the code
    of the current thread and task in it. Its record is packed with pack(), or read with
    native_record_bitmaps(). The first call starts following child processes.
    """
    if not native_lines.enabled():
        return None
    if not _following_children:
        _follow_child_processes()
    return native_lines.context_type()


def native_records_packable(relative_to: Path) -> bool:
    """Whether the pack() of a native window names files relative to relative_to."""
    return _resolved_workspace(relative_to) == native_lines.report_root()


def native_record_bitmaps(window: t.Any, relative_to: Path) -> list[tuple[str, bytes]]:
    """The bitmaps of a native window's record, by path relative to relative_to."""
    return _native_bitmaps(window, _resolved_workspace(relative_to))


def _native_bitmaps(native: t.Any, workspace: str) -> list[tuple[str, bytes]]:
    """The test's own lines, the lines of the suite-scope fixture setups it depends on, and the
    initialiser lines of every file either touched, by path relative to workspace.
    """
    bitmaps: list[tuple[str, bytes]] = native.bitmaps(True)
    root = native_lines.report_root()
    if root is None or workspace == root:
        return bitmaps
    # The collector names files relative to the root it was installed with.
    rebased = []
    for report_path, bitmap in bitmaps:
        path_str = _relative_coverage_path(os.path.join(root, report_path), workspace)
        if path_str is not None:
            rebased.append((path_str, bitmap))
    return rebased


def get_shared_coverage_bitmaps() -> dict[str, list[tuple[str, bytes]]]:
    """The lines this process ran outside every test, in three parts.

    init: initialiser lines (module and class bodies); suiteSetup: suite-scope fixture setups;
    unowned: everything else, such as session fixtures, suite teardown and work that carries no test.
    Empty unless native line collection is enabled.
    """
    return native_lines.shared()


def native_line_coverage_status() -> tuple[t.Optional[str], dict[str, str]]:
    """Native line collection, once coverage started.

    Returns the marker that says why it does not run where it was expected, and what is collected instead (None
    otherwise), and, while it runs, the path each start-up self-test chose, by self-test name.
    """
    marker = native_lines.unavailable(ModuleCodeCollector.file_level_coverage_enabled())
    return marker, native_lines.self_tests()


def native_line_coverage_requested() -> bool:
    return native_lines.requested()


def native_line_coverage_enabled() -> bool:
    return native_lines.enabled()


def new_fixture_coverage_context() -> t.Any:
    return native_lines.new_context(fixture=True)


def get_native_coverage_context() -> t.Any:
    return native_lines.ctx_native.get()


def set_native_coverage_context(context: t.Any) -> None:
    native_lines.set_running(context)


def carry_native_coverage_context(copied: contextvars.Context) -> None:
    """Make the code that runs in copied, a contextvars copy taken before the current native coverage
    context was entered, run in that context too.
    """
    if not native_lines.enabled():
        return
    try:
        copied.run(native_lines.ctx_native.set, native_lines.ctx_native.get())
    except RuntimeError:
        # The copy is entered on some thread right now: its code keeps the context it has.
        log.debug("Could not carry the coverage context into a copied context", exc_info=True)


def collect_child_coverage() -> None:
    """Merge the lines of the child processes that exited since the last call into their contexts."""
    native_lines.collect_children()


class _NativeCollection:
    """Runs one test in its own native coverage context, and gives its record as a CoverageData.

    Native collection needs only its own context: the generic collector stack serves the Python
    hooks, which native collection does not register. Callers that run every test natively use
    native_coverage_window_type() instead, which skips this wrapper.
    """

    __slots__ = ("_data", "_context")

    def __init__(self) -> None:
        self._data = CoverageData()
        self._context = native_lines.new_context()

    def __enter__(self) -> CoverageData:
        # Entering re-arms the lines disabled since the previous push.
        self._context.__enter__()
        return self._data

    def __exit__(self, exc_type: t.Any, exc_value: t.Any, tb: t.Any) -> None:
        # Children that exited inside the window are the test's: the native exit merges their records.
        self._context.__exit__(exc_type, exc_value, tb)
        # The payload is built after the test finishes, from the native bitmaps.
        self._data._native = self._context


def coverage_collection(test_file: t.Optional[Path] = None) -> t.ContextManager[CoverageData]:
    if native_lines.enabled():
        if not _following_children:
            _follow_child_processes()
        return _NativeCollection()
    return _collection_in_context(test_file)


@contextlib.contextmanager
def _collection_in_context(test_file: t.Optional[Path]) -> t.Generator[CoverageData, None, None]:
    with ModuleCodeCollector.CollectInContext(test_file=test_file) as coverage_collector:
        coverage_data = CoverageData()
        yield coverage_data
        if ModuleCodeCollector.file_level_coverage_enabled():
            coverage_data._covered_file_paths = coverage_collector.get_covered_file_paths()
        else:
            coverage_data._covered_lines = coverage_collector.get_covered_lines()


def install_coverage_percentage():
    """
    Patch coverage.py to obtain coverage percentage from pytest-cov.
    """
    patch_coverage()


def uninstall_coverage_percentage():
    """
    Undo patching of coverage.py.
    """
    unpatch_coverage()


@catch_and_log_exceptions()
def get_coverage_percentage(pytest_cov_status: bool) -> t.Optional[float]:
    """
    Retrieve coverage percentage collected during a pytest-cov test session, if available.

    This retrieves the coverage percentage from coverage.py patching, coverage report upload,
    or generates a report if using 'coverage run' without pytest-cov.
    """
    # Generate report if using coverage run without pytest-cov
    if not pytest_cov_status and _is_coverage_invoked_by_coverage_run() and _is_coverage_patched():
        run_coverage_report()

    # Get cached percentage (works for pytest-cov, coverage run, and coverage report upload)
    lines_pct_value = _get_coverage_percentage()

    if lines_pct_value is None:
        log.debug("Unable to retrieve coverage data for the session span")
        return None

    if not isinstance(lines_pct_value, (float, int)):
        log.warning(
            "Unexpected format for total covered percentage: type=%s.%s, value=%r",
            type(lines_pct_value).__module__,
            type(lines_pct_value).__name__,
            lines_pct_value,
        )
        return None

    log.debug("Code coverage: %s%%", lines_pct_value)
    return float(lines_pct_value)


def live_function_code() -> list[types.CodeType]:
    """The code of every Python function alive in the process, each code object once.

    Taken before install_coverage(), it holds the code of modules imported before the collector started; once the
    collector is installed, instrument_live_code() arms the code of the repository's files among it.
    """
    seen: set[int] = set()
    codes = []
    for obj in gc.get_objects():
        if type(obj) is types.FunctionType:
            code = obj.__code__
            if id(code) not in seen:
                seen.add(id(code))
                codes.append(code)
    return codes


def instrument_live_code(codes: t.Iterable[types.CodeType]) -> tuple[int, int]:
    """Arm the native line events of code that ran before install_coverage(), for the files the collector covers.

    Their module and class bodies ran before the collector started, so their initialiser lines are not recorded.
    Code nested in another one of codes is armed with it. Returns how many code trees were armed, and in how many
    files. Native collection only.
    """
    collector = ModuleCodeCollector._instance
    if not native_lines.enabled() or collector is None:
        return 0, 0
    decisions: dict[str, t.Optional[str]] = {}
    candidates = []
    for code in codes:
        filename = code.co_filename
        path = decisions.get(filename, "")
        if path == "":
            path = None
            if filename.endswith(".py"):
                resolved = resolved_path(filename)
                if collector._is_instrumentable_file(resolved):
                    path = resolved
            decisions[filename] = path
        if path is not None:
            candidates.append((code, path))
    # A nested code object is armed through its parent's constants: arm only the roots.
    nested: set[int] = set()
    pending = [const for code, _ in candidates for const in code.co_consts if isinstance(const, types.CodeType)]
    while pending:
        const = pending.pop()
        if id(const) not in nested:
            nested.add(id(const))
            pending.extend(c for c in const.co_consts if isinstance(c, types.CodeType))
    files = set()
    armed = 0
    for code, path in candidates:
        if id(code) in nested:
            continue
        if native_lines.instrument(code, path) >= 0:
            armed += 1
            files.add(path)
    return armed, len(files)
