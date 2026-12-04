"""
API for code coverage collection for use by ddtrace.testing.

The rest of ddtrace.testing should only use the interface exposed in this file to set up code coverage and get
coverage data.


Extracted from dd-trace-py (``ddtrace/testing/internal/tracer_api/coverage.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

import contextlib
import functools
import logging
from pathlib import Path
import typing as t

from _ddtrace_coverage.code import ModuleCodeCollector
from _ddtrace_coverage.coverage_lines import CoverageLines
import _ddtrace_coverage.installer
from _ddtrace_coverage.util import resolved_path
from _ddtrace_internal.logger import (
    logger_name,
)  # port-deviation: the ddtrace.testing modules need dd-trace-py#22394's logger_name too
from _ddtrace_internal.utils.paths import relative_path
from _ddtrace_testing.internal.coverage_py.patch import get_coverage_percentage as _get_coverage_percentage
from _ddtrace_testing.internal.coverage_py.patch import patch as patch_coverage
from _ddtrace_testing.internal.coverage_py.patch import run_coverage_report
from _ddtrace_testing.internal.coverage_py.patch import unpatch as unpatch_coverage
from _ddtrace_testing.internal.coverage_py.utils import _is_coverage_invoked_by_coverage_run
from _ddtrace_testing.internal.coverage_py.utils import _is_coverage_patched
from _ddtrace_testing.internal.logging import catch_and_log_exceptions


log = logging.getLogger(
    logger_name(__name__)
)  # port-deviation: the ddtrace.testing modules need dd-trace-py#22394's logger_name too


log = logging.getLogger(__name__)


def install_coverage(workspace_path: Path, file_level_coverage: bool = False) -> None:
    _ddtrace_coverage.installer.install(  # port-deviation: the attribute path follows the rewritten import
        include_paths=[workspace_path],
        collect_import_time_coverage=True,
        file_level_coverage=file_level_coverage,
    )
    ModuleCodeCollector.start_coverage()


def uninstall_coverage() -> None:
    ModuleCodeCollector.uninstall()


@functools.lru_cache(maxsize=65536)
def _relative_coverage_path(absolute_path: str, relative_to: str) -> t.Optional[str]:
    relative = relative_path(Path(absolute_path), Path(relative_to))
    if relative is None:
        return None  # covered file does not belong to current repo
    return f"/{relative}"


_FILE_LEVEL_BITMAP = bytes(CoverageLines.from_list([0]).to_bytes())


class CoverageData:
    def __init__(self) -> None:
        self._covered_lines: t.Optional[dict[str, CoverageLines]] = None
        self._covered_file_paths: t.Optional[t.Iterable[str]] = None

    def get_coverage_bitmaps(self, relative_to: Path) -> t.Iterable[tuple[str, bytes]]:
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


@contextlib.contextmanager
def coverage_collection(
    test_file: t.Optional[Path] = None,
) -> t.Generator[CoverageData, None, None]:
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
