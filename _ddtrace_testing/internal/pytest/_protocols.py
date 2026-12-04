"""Protocols for testing.internal.pytest types, to break circular imports.

These protocols allow modules to depend on the interface rather than the
concrete implementation, avoiding circular imports between pytest plugin modules.


Extracted from dd-trace-py (``ddtrace/testing/internal/pytest/_protocols.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

from pathlib import Path
import typing as t

from _ddtrace_testing.internal.session_manager import SessionManager
from _ddtrace_testing.internal.test_data import TestSession


class TestOptPluginProtocol(t.Protocol):
    """Protocol for TestOptPlugin, to avoid a circular import between bdd.py and plugin.py."""

    manager: SessionManager
    session: TestSession
    xdist_atr_crash_state_path: t.Optional[Path]
    # Coverage data files persisted by xdist workers that delegated their coverage
    # report upload to this controller (collected by XdistTestOptPlugin.pytest_testnodedown).
    delegated_coverage_data_files: list[str]
