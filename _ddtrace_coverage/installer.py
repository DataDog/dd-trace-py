"""Extracted from dd-trace-py (``ddtrace/internal/coverage/installer.py`` at
DataDog/dd-trace-py@1d6d27488d463e2489ee99007cff3e3f0e0a640e).
"""

from pathlib import Path
import typing as t

from _ddtrace_coverage.code import ModuleCodeCollector
from _ddtrace_coverage.multiprocessing_coverage import _patch_multiprocessing
from _ddtrace_coverage.threading_coverage import _patch_threading


def install(
    include_paths: t.Optional[list[Path]] = None,
    collect_import_time_coverage: bool = False,
    file_level_coverage: t.Optional[bool] = None,
) -> None:
    ModuleCodeCollector.install(
        include_paths=include_paths,
        collect_import_time_coverage=collect_import_time_coverage,
        file_level_coverage=file_level_coverage,
    )
    _patch_multiprocessing()
    _patch_threading()
