"""Unit tests for pytest plugin functionality.

This file is organized with high-level feature tests first, followed by unit tests.
Integration tests are in tests/test_integration.py.
"""

from __future__ import annotations

from collections import OrderedDict
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import textwrap
import time
import typing as t
from unittest.mock import MagicMock
from unittest.mock import Mock
from unittest.mock import patch

from _pytest.pytester import Pytester
import pytest

from ddtrace.testing.internal.constants import ITRSkippingLevel
from ddtrace.testing.internal.pytest._xdist import CrashRetryBudget
from ddtrace.testing.internal.pytest._xdist import XdistTestOptPlugin
from ddtrace.testing.internal.pytest._xdist import read_atr_crash_retry_state
from ddtrace.testing.internal.pytest.plugin import DISABLED_BY_TEST_MANAGEMENT_REASON
from ddtrace.testing.internal.pytest.plugin import SKIPPED_BY_ITR_REASON
from ddtrace.testing.internal.pytest.plugin import TestOptPlugin
from ddtrace.testing.internal.pytest.plugin import _get_exception_tags
from ddtrace.testing.internal.pytest.plugin import _get_module_path_from_item
from ddtrace.testing.internal.pytest.plugin import _get_source_lines
from ddtrace.testing.internal.pytest.plugin import _get_test_command
from ddtrace.testing.internal.pytest.plugin import _get_test_location_info
from ddtrace.testing.internal.pytest.plugin import _get_test_original_name
from ddtrace.testing.internal.pytest.plugin import _get_user_property
from ddtrace.testing.internal.pytest.plugin import setup_coverage_collection
from ddtrace.testing.internal.pytest.utils import _encode_test_parameter
from ddtrace.testing.internal.pytest.utils import _get_test_parameters_json
from ddtrace.testing.internal.pytest.utils import item_to_test_ref
from ddtrace.testing.internal.pytest.utils import nodeid_to_names
from ddtrace.testing.internal.test_data import TestStatus
from ddtrace.testing.internal.test_data import TestTag
from tests.testing.mocks import EventCapture
from tests.testing.mocks import MockDefaults
from tests.testing.mocks import TestDataFactory
from tests.testing.mocks import mock_api_client_settings
from tests.testing.mocks import mock_test
from tests.testing.mocks import mock_test_session
from tests.testing.mocks import pytest_item_mock
from tests.testing.mocks import session_manager_mock
from tests.testing.mocks import setup_standard_mocks
from tests.testing.mocks import test_report


# =============================================================================
# HIGH-LEVEL FEATURE TESTS (organized by feature)
# =============================================================================


class TestSkippingAndITRFeatures:
    """Test intelligent test running and skipping functionality."""

    def test_skippable_test_without_attempt_to_fix_gets_skipped(self) -> None:
        """Test that a skippable test that is NOT attempt_to_fix gets skipped."""
        # Create test references using TestDataFactory
        test_ref = TestDataFactory.create_test_ref("test_module", "test_suite.py", "test_function")

        # Create mock session manager with test in skippable_items
        mock_manager = session_manager_mock().with_skipping_enabled(True).with_skippable_items({test_ref}).build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Create mock test that is NOT attempt_to_fix
        test = mock_test(test_ref)
        mock_manager.discover_test.return_value = (test.module, test.suite, test)

        # Store test in plugin's dictionary
        plugin.tests_by_nodeid = {"test_module/test_suite.py::test_function": test}

        # Create mock pytest item
        mock_item = pytest_item_mock("test_module/test_suite.py::test_function").build()

        # Mock the trace_context and coverage_collection context managers
        with (
            patch("ddtrace.testing.internal.pytest.plugin.trace_context"),
            patch("ddtrace.testing.internal.pytest.plugin.coverage_collection"),
        ):
            # Call the method that applies skipping logic
            list(plugin.pytest_runtest_protocol_wrapper(mock_item, None))

        # Verify that the test was marked as skipped
        mock_item.add_marker.assert_called()
        call_args = mock_item.add_marker.call_args
        assert call_args[0][0].mark.name == "skip"
        assert call_args[0][0].mark.kwargs["reason"] == SKIPPED_BY_ITR_REASON

    def test_skippable_test_with_attempt_to_fix_not_skipped(self) -> None:
        """Test that a skippable test that IS attempt_to_fix does NOT get skipped."""
        # Create test references using TestDataFactory
        test_ref = TestDataFactory.create_test_ref("test_module", "test_suite.py", "test_function")

        # Create mock session manager with test in skippable_items
        mock_manager = session_manager_mock().with_skipping_enabled(True).with_skippable_items({test_ref}).build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Create mock test that IS attempt_to_fix
        test = mock_test(test_ref)
        test.set_attributes(is_attempt_to_fix=True)
        mock_manager.discover_test.return_value = (test.module, test.suite, test)

        # Store test in plugin's dictionary
        plugin.tests_by_nodeid = {"test_module/test_suite.py::test_function": test}

        # Create mock pytest item
        mock_item = pytest_item_mock("test_module/test_suite.py::test_function").build()

        # Mock the trace_context and coverage_collection context managers
        with (
            patch("ddtrace.testing.internal.pytest.plugin.trace_context"),
            patch("ddtrace.testing.internal.pytest.plugin.coverage_collection"),
        ):
            # Call the method that applies skipping logic
            list(plugin.pytest_runtest_protocol_wrapper(mock_item, None))

        # Verify that the test was NOT marked as skipped with ITR reason
        skip_calls = [
            call
            for call in mock_item.add_marker.call_args_list
            if len(call[0]) > 0 and hasattr(call[0][0], "mark") and call[0][0].mark.name == "skip"
        ]

        itr_skip_calls = [call for call in skip_calls if call[0][0].mark.kwargs.get("reason") == SKIPPED_BY_ITR_REASON]

        assert len(itr_skip_calls) == 0, "Test should not be skipped with ITR reason when is_attempt_to_fix=True"

    def test_suite_level_skipping_works(self) -> None:
        """Test that tests from a skippable suite get skipped."""
        # Create test references using TestDataFactory
        test_ref = TestDataFactory.create_test_ref("test_module", "test_suite.py", "test_function")
        suite_ref = test_ref.suite

        # Create mock session manager with SUITE in skippable_items (not individual test)
        mock_manager = (
            session_manager_mock()
            .with_skipping_enabled(True)
            .with_skippable_items({suite_ref})  # Suite is skippable, not individual test
            .build_mock()
        )
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Create mock test that is NOT attempt_to_fix
        test = mock_test(test_ref)
        mock_manager.discover_test.return_value = (test.module, test.suite, test)

        # Store test in plugin's dictionary
        plugin.tests_by_nodeid = {"test_module/test_suite.py::test_function": test}

        # Create mock pytest item
        mock_item = pytest_item_mock("test_module/test_suite.py::test_function").build()

        # Mock the trace_context and coverage_collection context managers
        with (
            patch("ddtrace.testing.internal.pytest.plugin.trace_context"),
            patch("ddtrace.testing.internal.pytest.plugin.coverage_collection"),
        ):
            # Call the method that applies skipping logic
            list(plugin.pytest_runtest_protocol_wrapper(mock_item, None))

        # Verify that the test was marked as skipped
        mock_item.add_marker.assert_called()
        call_args = mock_item.add_marker.call_args
        assert call_args[0][0].mark.name == "skip"
        assert call_args[0][0].mark.kwargs["reason"] == SKIPPED_BY_ITR_REASON

    def test_disabled_test_management_features(self) -> None:
        """Test test management features like disabled and quarantined tests."""
        # Create test references using TestDataFactory
        test_ref = TestDataFactory.create_test_ref("test_module", "test_suite.py", "test_function")

        # Create plugin and mock dependencies
        mock_manager = session_manager_mock().with_settings(MockDefaults.settings(test_management=True)).build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Create mock test that is disabled but NOT attempt_to_fix
        test = mock_test(test_ref)
        test.set_attributes(is_disabled=True, is_attempt_to_fix=False)
        mock_manager.discover_test.return_value = (test.module, test.suite, test)

        # Store test in plugin's dictionary
        plugin.tests_by_nodeid = {"test_module/test_suite.py::test_function": test}

        # Create mock pytest item
        mock_item = pytest_item_mock("test_module/test_suite.py::test_function").build()

        # Mock the trace_context and coverage_collection context managers
        with (
            patch("ddtrace.testing.internal.pytest.plugin.trace_context"),
            patch("ddtrace.testing.internal.pytest.plugin.coverage_collection"),
        ):
            # Call the method that applies skipping logic
            list(plugin.pytest_runtest_protocol_wrapper(mock_item, None))

        # Verify that the test was marked as skipped for test management reason
        skip_calls = [
            call
            for call in mock_item.add_marker.call_args_list
            if len(call[0]) > 0 and hasattr(call[0][0], "mark") and call[0][0].mark.name == "skip"
        ]

        tm_skip_calls = [
            call for call in skip_calls if call[0][0].mark.kwargs.get("reason") == DISABLED_BY_TEST_MANAGEMENT_REASON
        ]

        assert len(tm_skip_calls) == 1, "Disabled test should be skipped with test management reason"

    def test_pytest_ignore_collect_records_ignored_path(self, tmp_path: Path) -> None:
        """pytest_ignore_collect appends the path when the suite is ITR-skippable."""
        workspace = tmp_path
        test_file = workspace / "test_foo.py"
        test_file.write_text("def test_dummy(): pass")

        from ddtrace.testing.internal.test_data import ModuleRef
        from ddtrace.testing.internal.test_data import SuiteRef

        suite_ref = SuiteRef(ModuleRef(""), "test_foo.py")

        mock_manager = (
            session_manager_mock()
            .with_workspace_path(str(workspace))
            .with_skipping_enabled(True)
            .with_skippable_items({suite_ref})
            .with_itr_skipping_level(ITRSkippingLevel.SUITE)
            .build_mock()
        )
        mock_manager.is_skippable_suite_path = Mock(return_value=True)

        plugin = TestOptPlugin(session_manager=mock_manager)

        result = plugin._pytest_ignore_collect_impl(test_file, config=Mock())

        assert result is True
        assert test_file in plugin._itr_ignored_suite_paths

    def test_pytest_ignore_collect_returns_none_for_unskippable_file(self, tmp_path: Path) -> None:
        """pytest_ignore_collect returns None when the file contains the unskippable marker."""
        workspace = tmp_path
        test_file = workspace / "test_foo.py"
        test_file.write_text("@pytest.mark.skipif(False, reason='datadog_itr_unskippable')\ndef test_x(): pass")

        from ddtrace.testing.internal.test_data import ModuleRef
        from ddtrace.testing.internal.test_data import SuiteRef

        suite_ref = SuiteRef(ModuleRef(""), "test_foo.py")

        mock_manager = (
            session_manager_mock()
            .with_workspace_path(str(workspace))
            .with_skipping_enabled(True)
            .with_skippable_items({suite_ref})
            .with_itr_skipping_level(ITRSkippingLevel.SUITE)
            .build_mock()
        )
        mock_manager.is_skippable_suite_path = Mock(return_value=True)

        plugin = TestOptPlugin(session_manager=mock_manager)

        result = plugin._pytest_ignore_collect_impl(test_file, config=Mock())

        assert result is None
        assert not plugin._itr_ignored_suite_paths

    def test_pytest_ignore_collect_returns_none_for_nested_unskippable_marker(self, tmp_path: Path) -> None:
        """pytest_ignore_collect returns None for unskippable markers nested in pytest.param."""
        workspace = tmp_path
        test_file = workspace / "test_foo.py"
        test_file.write_text(
            "import pytest\n"
            "@pytest.mark.parametrize(\n"
            "    'value',\n"
            "    [pytest.param(1, marks=pytest.mark.skipif(False, reason='datadog_itr_unskippable'))],\n"
            ")\n"
            "def test_x(value): pass"
        )

        from ddtrace.testing.internal.test_data import ModuleRef
        from ddtrace.testing.internal.test_data import SuiteRef

        suite_ref = SuiteRef(ModuleRef(""), "test_foo.py")

        mock_manager = (
            session_manager_mock()
            .with_workspace_path(str(workspace))
            .with_skipping_enabled(True)
            .with_skippable_items({suite_ref})
            .with_itr_skipping_level(ITRSkippingLevel.SUITE)
            .build_mock()
        )
        mock_manager.is_skippable_suite_path = Mock(return_value=True)

        plugin = TestOptPlugin(session_manager=mock_manager)

        result = plugin._pytest_ignore_collect_impl(test_file, config=Mock())

        assert result is None
        assert not plugin._itr_ignored_suite_paths

    def test_pytest_ignore_collect_returns_none_for_constant_unskippable_marker(self, tmp_path: Path) -> None:
        """pytest_ignore_collect returns None when the unskippable marker uses module-level constants."""
        workspace = tmp_path
        test_file = workspace / "test_foo.py"
        test_file.write_text(
            "import pytest\n"
            "NEVER = False\n"
            "REASON = 'datadog_itr_unskippable'\n"
            "@pytest.mark.skipif(NEVER, reason=REASON)\n"
            "def test_x(): pass"
        )

        from ddtrace.testing.internal.test_data import ModuleRef
        from ddtrace.testing.internal.test_data import SuiteRef

        suite_ref = SuiteRef(ModuleRef(""), "test_foo.py")

        mock_manager = (
            session_manager_mock()
            .with_workspace_path(str(workspace))
            .with_skipping_enabled(True)
            .with_skippable_items({suite_ref})
            .with_itr_skipping_level(ITRSkippingLevel.SUITE)
            .build_mock()
        )
        mock_manager.is_skippable_suite_path = Mock(return_value=True)

        plugin = TestOptPlugin(session_manager=mock_manager)

        result = plugin._pytest_ignore_collect_impl(test_file, config=Mock())

        assert result is None
        assert not plugin._itr_ignored_suite_paths

    def test_pytest_ignore_collect_uses_decorator_time_constant_values(self, tmp_path: Path) -> None:
        """A later constant reassignment does not hide an earlier unskippable marker."""
        workspace = tmp_path
        test_file = workspace / "test_foo.py"
        test_file.write_text(
            "import pytest\n"
            "REASON = 'datadog_itr_unskippable'\n"
            "@pytest.mark.skipif(False, reason=REASON)\n"
            "def test_x(): pass\n"
            "REASON = 'other'\n"
        )

        from ddtrace.testing.internal.test_data import ModuleRef
        from ddtrace.testing.internal.test_data import SuiteRef

        suite_ref = SuiteRef(ModuleRef(""), "test_foo.py")

        mock_manager = (
            session_manager_mock()
            .with_workspace_path(str(workspace))
            .with_skipping_enabled(True)
            .with_skippable_items({suite_ref})
            .with_itr_skipping_level(ITRSkippingLevel.SUITE)
            .build_mock()
        )
        mock_manager.is_skippable_suite_path = Mock(return_value=True)

        plugin = TestOptPlugin(session_manager=mock_manager)

        result = plugin._pytest_ignore_collect_impl(test_file, config=Mock())

        assert result is None
        assert not plugin._itr_ignored_suite_paths

    def test_pytest_ignore_collect_returns_none_for_aliased_skipif_marker(self, tmp_path: Path) -> None:
        """pytest_ignore_collect returns None when the unskippable marker uses a skipif alias."""
        workspace = tmp_path
        test_file = workspace / "test_foo.py"
        test_file.write_text(
            "import pytest\n"
            "skipif = pytest.mark.skipif\n"
            "@skipif(False, reason='datadog_itr_unskippable')\n"
            "def test_x(): pass"
        )

        from ddtrace.testing.internal.test_data import ModuleRef
        from ddtrace.testing.internal.test_data import SuiteRef

        suite_ref = SuiteRef(ModuleRef(""), "test_foo.py")

        mock_manager = (
            session_manager_mock()
            .with_workspace_path(str(workspace))
            .with_skipping_enabled(True)
            .with_skippable_items({suite_ref})
            .with_itr_skipping_level(ITRSkippingLevel.SUITE)
            .build_mock()
        )
        mock_manager.is_skippable_suite_path = Mock(return_value=True)

        plugin = TestOptPlugin(session_manager=mock_manager)

        result = plugin._pytest_ignore_collect_impl(test_file, config=Mock())

        assert result is None
        assert not plugin._itr_ignored_suite_paths

    def test_pytest_ignore_collect_returns_none_for_fstring_unskippable_marker(self, tmp_path: Path) -> None:
        """pytest_ignore_collect returns None when the unskippable marker reason uses a literal f-string."""
        workspace = tmp_path
        test_file = workspace / "test_foo.py"
        test_file.write_text(
            'import pytest\n@pytest.mark.skipif(False, reason=f"datadog_itr_unskippable")\ndef test_x(): pass'
        )

        from ddtrace.testing.internal.test_data import ModuleRef
        from ddtrace.testing.internal.test_data import SuiteRef

        suite_ref = SuiteRef(ModuleRef(""), "test_foo.py")

        mock_manager = (
            session_manager_mock()
            .with_workspace_path(str(workspace))
            .with_skipping_enabled(True)
            .with_skippable_items({suite_ref})
            .with_itr_skipping_level(ITRSkippingLevel.SUITE)
            .build_mock()
        )
        mock_manager.is_skippable_suite_path = Mock(return_value=True)

        plugin = TestOptPlugin(session_manager=mock_manager)

        result = plugin._pytest_ignore_collect_impl(test_file, config=Mock())

        assert result is None
        assert not plugin._itr_ignored_suite_paths

    def test_pytest_ignore_collect_ignores_comment_only_unskippable_marker(self, tmp_path: Path) -> None:
        """A comment mentioning datadog_itr_unskippable does not force suite collection."""
        workspace = tmp_path
        test_file = workspace / "test_foo.py"
        test_file.write_text("# datadog_itr_unskippable\ndef test_x(): pass")

        from ddtrace.testing.internal.test_data import ModuleRef
        from ddtrace.testing.internal.test_data import SuiteRef

        suite_ref = SuiteRef(ModuleRef(""), "test_foo.py")

        mock_manager = (
            session_manager_mock()
            .with_workspace_path(str(workspace))
            .with_skipping_enabled(True)
            .with_skippable_items({suite_ref})
            .with_itr_skipping_level(ITRSkippingLevel.SUITE)
            .build_mock()
        )
        mock_manager.is_skippable_suite_path = Mock(return_value=True)

        plugin = TestOptPlugin(session_manager=mock_manager)

        result = plugin._pytest_ignore_collect_impl(test_file, config=Mock())

        assert result is True
        assert plugin._itr_ignored_suite_paths == [test_file]

    def test_emit_itr_ignored_suite_events_emits_skip_event(self, tmp_path: Path) -> None:
        """_emit_itr_ignored_suite_events creates test_suite_end with status=skip for each ignored path."""
        workspace = tmp_path
        test_file = workspace / "test_ignored.py"
        test_file.touch()

        real_session = mock_test_session()
        real_session.set_attributes(test_command="pytest", test_framework="pytest", test_framework_version="1.0.0")

        mock_manager = (
            session_manager_mock()
            .with_workspace_path(str(workspace))
            .with_itr_skipping_level(ITRSkippingLevel.SUITE)
            .build_mock()
        )
        mock_manager.session = real_session

        plugin = TestOptPlugin(session_manager=mock_manager)
        plugin.session = real_session
        plugin._itr_ignored_suite_paths = [test_file]

        mock_pytest_session = Mock()
        mock_pytest_session.items = []
        mock_pytest_session.config.rootpath = workspace

        with patch("ddtrace.testing.internal.pytest.plugin.TelemetryAPI"):
            plugin._emit_itr_ignored_suite_events(mock_pytest_session)

        # Suite and module were written out.
        put_item_calls = [call[0][0] for call in mock_manager.writer.put_item.call_args_list]
        assert len(put_item_calls) == 2  # suite + module

        from ddtrace.testing.internal.test_data import TestModule
        from ddtrace.testing.internal.test_data import TestSuite

        suite_calls = [c for c in put_item_calls if isinstance(c, TestSuite)]
        module_calls = [c for c in put_item_calls if isinstance(c, TestModule)]
        assert len(suite_calls) == 1
        assert len(module_calls) == 1

        suite = suite_calls[0]
        assert suite.get_status().value == "skip"
        assert suite.tags.get("test.skipped_by_itr") == "true"
        assert real_session.tests_skipped_by_itr == 1

    @pytest.mark.parametrize("coverage_pct", [None, 75.0])
    def test_pytest_sessionfinish_overrides_no_tests_collected_when_itr_skipped(
        self, tmp_path: Path, coverage_pct: t.Optional[float]
    ) -> None:
        """When all suites are ITR-skipped, NO_TESTS_COLLECTED exit code is overridden to OK.

        Parametrized over coverage_pct to exercise both the branch where get_coverage_percentage
        returns None (coverage disabled) and where it returns a value (coverage enabled), ensuring
        the metrics assignment path is always covered.
        """
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)
        plugin._itr_ignored_suite_paths = [tmp_path / "test_something.py"]

        mock_session = Mock()
        mock_session.exitstatus = pytest.ExitCode.NO_TESTS_COLLECTED

        with patch("ddtrace.testing.internal.pytest.plugin.get_coverage_percentage", return_value=coverage_pct):
            plugin.pytest_sessionfinish(mock_session)

        assert mock_session.exitstatus == pytest.ExitCode.OK
        plugin.session.set_status.assert_called_once_with(TestStatus.SKIP)
        if coverage_pct is not None:
            assert plugin.session.metrics[TestTag.CODE_COVERAGE_LINES_PCT] == coverage_pct

    @pytest.mark.parametrize("coverage_pct", [None, 75.0])
    def test_pytest_sessionfinish_no_override_when_no_itr_skips(self, coverage_pct: t.Optional[float]) -> None:
        """NO_TESTS_COLLECTED is not overridden when ITR skipped nothing.

        Parametrized over coverage_pct to exercise both the branch where get_coverage_percentage
        returns None (coverage disabled) and where it returns a value (coverage enabled), ensuring
        the metrics assignment path is always covered.
        """
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)
        # _itr_ignored_suite_paths is empty (default)

        mock_session = Mock()
        mock_session.exitstatus = pytest.ExitCode.NO_TESTS_COLLECTED

        with patch("ddtrace.testing.internal.pytest.plugin.get_coverage_percentage", return_value=coverage_pct):
            plugin.pytest_sessionfinish(mock_session)

        assert mock_session.exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED
        if coverage_pct is not None:
            assert plugin.session.metrics[TestTag.CODE_COVERAGE_LINES_PCT] == coverage_pct

    def test_pytest_ignore_collect_passes_rootpath_to_is_skippable_suite_path(self, tmp_path: Path) -> None:
        """pytest_ignore_collect passes config.rootpath to is_skippable_suite_path."""
        test_file = tmp_path / "test_foo.py"
        test_file.write_text("def test_dummy(): pass")

        mock_manager = session_manager_mock().build_mock()
        mock_manager.is_skippable_suite_path = Mock(return_value=False)

        plugin = TestOptPlugin(session_manager=mock_manager)

        mock_config = Mock()
        mock_config.rootpath = tmp_path

        plugin._pytest_ignore_collect_impl(test_file, config=mock_config)

        mock_manager.is_skippable_suite_path.assert_called_once_with(test_file, root_path=tmp_path)

    def test_suite_coverage_uses_put_suite_coverage_in_suite_mode(self) -> None:
        """In SUITE mode, coverage is dispatched via put_suite_coverage (no span_id)."""
        test_ref = TestDataFactory.create_test_ref("", "test_suite.py", "test_function")

        mock_manager = (
            session_manager_mock()
            .with_skipping_enabled(True)
            .with_itr_skipping_level(ITRSkippingLevel.SUITE)
            .build_mock()
        )
        plugin = TestOptPlugin(session_manager=mock_manager)

        test = mock_test(test_ref)
        mock_manager.discover_test.return_value = (test.module, test.suite, test)
        plugin.tests_by_nodeid = {"/test_suite.py::test_function": test}

        mock_item = pytest_item_mock("/test_suite.py::test_function").build()

        with (
            patch("ddtrace.testing.internal.pytest.plugin.trace_context"),
            patch("ddtrace.testing.internal.pytest.plugin.coverage_collection"),
        ):
            list(plugin.pytest_runtest_protocol_wrapper(mock_item, None))

        mock_manager.coverage_writer.put_suite_coverage.assert_called_once()
        mock_manager.coverage_writer.put_coverage.assert_not_called()

    def test_test_mode_coverage_uses_put_coverage(self) -> None:
        """In TEST mode (default), coverage is dispatched via put_coverage (includes span_id)."""
        test_ref = TestDataFactory.create_test_ref("", "test_suite.py", "test_function")

        mock_manager = (
            session_manager_mock()
            .with_skipping_enabled(True)
            .with_itr_skipping_level(ITRSkippingLevel.TEST)
            .build_mock()
        )
        plugin = TestOptPlugin(session_manager=mock_manager)

        test = mock_test(test_ref)
        mock_manager.discover_test.return_value = (test.module, test.suite, test)
        plugin.tests_by_nodeid = {"/test_suite.py::test_function": test}

        mock_item = pytest_item_mock("/test_suite.py::test_function").build()

        with (
            patch("ddtrace.testing.internal.pytest.plugin.trace_context"),
            patch("ddtrace.testing.internal.pytest.plugin.coverage_collection"),
        ):
            list(plugin.pytest_runtest_protocol_wrapper(mock_item, None))

        mock_manager.coverage_writer.put_coverage.assert_called_once()
        mock_manager.coverage_writer.put_suite_coverage.assert_not_called()

    def test_coverage_collection_skipped_when_coverage_disabled(self) -> None:
        """When coverage is disabled, the per-test coverage CM must not be entered.

        ModuleCodeCollector is only installed when settings.coverage_enabled is True.
        Entering coverage_collection() without it made
        ModuleCodeCollector.coverage_enabled() report True for the duration of every
        test and called the global sys.monitoring restart_events() per test, for a
        collector that does not exist. The plugin substitutes an empty CoverageData,
        which is what the disabled collector yielded anyway.
        """
        test_ref = TestDataFactory.create_test_ref("", "test_suite.py", "test_function")

        mock_manager = session_manager_mock().build_mock()  # coverage_enabled defaults to False
        plugin = TestOptPlugin(session_manager=mock_manager)

        test = mock_test(test_ref)
        mock_manager.discover_test.return_value = (test.module, test.suite, test)
        plugin.tests_by_nodeid = {"/test_suite.py::test_function": test}
        mock_item = pytest_item_mock("/test_suite.py::test_function").build()

        with (
            patch("ddtrace.testing.internal.pytest.plugin.trace_context"),
            patch("ddtrace.testing.internal.pytest.plugin.coverage_collection") as mock_coverage_collection,
        ):
            list(plugin.pytest_runtest_protocol_wrapper(mock_item, None))

        # The real coverage_collection CM was never entered.
        mock_coverage_collection.assert_not_called()
        # Coverage is still dispatched (with empty bitmaps) via the same put_coverage path.
        mock_manager.coverage_writer.put_coverage.assert_called_once()

    @pytest.mark.parametrize("coverage_enabled", [False, True])
    def test_coverage_telemetry_follows_coverage_enabled(self, coverage_enabled: bool, mock_telemetry: Mock) -> None:
        """code_coverage_started/finished must describe coverage running, not a test running.

        The legacy plugin only reaches record_code_coverage_started() when
        InternalTestSession.should_collect_coverage() is true, so emitting these per test
        regardless of the setting over-reports coverage activity.
        """
        test_ref = TestDataFactory.create_test_ref("", "test_suite.py", "test_function")

        mock_manager = session_manager_mock().build_mock()
        mock_manager.settings.coverage_enabled = coverage_enabled
        plugin = TestOptPlugin(session_manager=mock_manager)

        test = mock_test(test_ref)
        mock_manager.discover_test.return_value = (test.module, test.suite, test)
        plugin.tests_by_nodeid = {"/test_suite.py::test_function": test}
        mock_item = pytest_item_mock("/test_suite.py::test_function").build()

        with (
            patch("ddtrace.testing.internal.pytest.plugin.trace_context"),
            patch("ddtrace.testing.internal.pytest.plugin.coverage_collection"),
        ):
            list(plugin.pytest_runtest_protocol_wrapper(mock_item, None))

        expected = 1 if coverage_enabled else 0
        assert mock_telemetry.record_coverage_started.call_count == expected
        assert mock_telemetry.record_coverage_finished.call_count == expected


class TestSetupCoverageCollection:
    @pytest.mark.parametrize("file_level_coverage", [True, False])
    def test_installs_coverage_in_the_mode_used_for_skippable_requests(self, file_level_coverage: bool) -> None:
        """The collector mode and the skippable-tests coverage header must come from the same decision."""
        with (
            patch("ddtrace.testing.internal.pytest.plugin.get_workspace_path", return_value=Path("/repo")),
            patch(
                "ddtrace.testing.internal.pytest.plugin.is_file_level_coverage_enabled",
                return_value=file_level_coverage,
            ),
            patch("ddtrace.testing.internal.pytest.plugin.install_coverage") as mock_install_coverage,
        ):
            setup_coverage_collection()

        mock_install_coverage.assert_called_once_with(Path("/repo"), file_level_coverage=file_level_coverage)


class TestFinalStatusFeatures:
    """Test final status tag functionality."""

    def test_final_status_set_for_single_test_run(self) -> None:
        """Test that final status is set for tests without retries."""
        # Create test references using TestDataFactory
        test_ref = TestDataFactory.create_test_ref("test_module", "test_suite.py", "test_function")

        # Create mock session manager
        mock_manager = session_manager_mock().build_mock()
        mock_manager.is_auto_injected = False
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Create test
        test = mock_test(test_ref)
        mock_manager.discover_test.return_value = (test.module, test.suite, test)

        # Store test in plugin's dictionary
        plugin.tests_by_nodeid = {"test_module/test_suite.py::test_function": test}

        # Create mock pytest item and reports
        mock_config = Mock()
        mock_config.get_terminal_writer.return_value = Mock()
        mock_item = (
            pytest_item_mock("test_module/test_suite.py::test_function")
            .with_attribute("fixturenames", [])
            .with_attribute("config", mock_config)
            .build()
        )

        # Mock _get_test_outcome to return a passing test
        with patch.object(plugin, "_get_test_outcome", return_value=(TestStatus.PASS, {})):
            # Mock trace_context
            with patch("ddtrace.testing.internal.tracer_api.context.trace_context") as mock_trace_context:
                mock_context = Mock()
                mock_trace_context.return_value.__enter__.return_value = mock_context

                # Call _do_test_runs (simulating a test without retries)
                plugin._do_test_runs(mock_item, None)

        # Verify that final status was set on the test run
        assert len(test.test_runs) == 1
        test_run = test.test_runs[0]
        assert TestTag.FINAL_STATUS in test_run.tags
        assert test_run.tags[TestTag.FINAL_STATUS] == TestStatus.PASS.value

    def test_final_status_set_for_retry_scenario(self) -> None:
        """Test that final status is set only on the last retry, not on any intermediate retries."""
        from ddtrace.testing.internal.retry_handlers import AutoTestRetriesHandler

        # Create test references using TestDataFactory
        test_ref = TestDataFactory.create_test_ref("test_module", "test_suite.py", "test_function")

        # Create mock session manager with retry handler
        mock_manager = session_manager_mock().build_mock()
        mock_manager.is_auto_injected = False
        retry_handler = Mock(spec=AutoTestRetriesHandler)
        retry_handler.should_apply.return_value = True
        retry_handler.should_retry.side_effect = [True, True, True, True, False]  # Initial check, retry 3 times, stop
        retry_handler.get_final_status.return_value = TestStatus.PASS
        retry_handler.get_pretty_name.return_value = "Auto Test Retries"
        retry_handler.set_tags_for_test_run = Mock()

        mock_manager.retry_handlers = [retry_handler]
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Create test
        test = mock_test(test_ref)
        mock_manager.discover_test.return_value = (test.module, test.suite, test)

        # Store test in plugin's dictionary
        plugin.tests_by_nodeid = {"test_module/test_suite.py::test_function": test}

        # Create mock pytest item
        mock_config = Mock()
        mock_config.get_terminal_writer.return_value = Mock()
        mock_item = (
            pytest_item_mock("test_module/test_suite.py::test_function")
            .with_attribute("fixturenames", [])
            .with_attribute("config", mock_config)
            .build()
        )

        # Mock _get_test_outcome to return different statuses for retries
        # Initial attempt fails, then 2 retries fail, finally the 3rd retry passes
        with patch.object(
            plugin,
            "_get_test_outcome",
            side_effect=[
                (TestStatus.FAIL, {}),  # Initial attempt
                (TestStatus.FAIL, {}),  # Retry 1
                (TestStatus.FAIL, {}),  # Retry 2
                (TestStatus.PASS, {}),  # Retry 3 (final)
            ],
        ):
            # Mock trace_context
            with patch("ddtrace.testing.internal.tracer_api.context.trace_context") as mock_trace_context:
                mock_context = Mock()
                mock_trace_context.return_value.__enter__.return_value = mock_context

                # Mock other methods to avoid side effects
                with (
                    patch.object(plugin, "_log_test_reports"),
                    patch.object(plugin, "_mark_test_reports_as_retry"),
                    patch("ddtrace.testing.internal.pytest.plugin.RetryReports.make_final_report"),
                ):
                    # Call _do_test_runs (simulating a test with retries)
                    plugin._do_test_runs(mock_item, None)

        # Verify that we have 4 test runs (initial + 3 retries)
        assert len(test.test_runs) == 4

        # Verify that final status is set ONLY on the last test run, not on any intermediate ones
        for i, test_run in enumerate(test.test_runs[:-1]):  # All runs except the last
            assert TestTag.FINAL_STATUS not in test_run.tags, (
                f"Test run {i} should not have FINAL_STATUS tag (only the last run should)"
            )

        # The last run should have the final status
        last_run = test.test_runs[-1]
        assert TestTag.FINAL_STATUS in last_run.tags
        assert last_run.tags[TestTag.FINAL_STATUS] == TestStatus.PASS.value


class TestSessionManagement:
    """Test session lifecycle and configuration."""

    def test_plugin_initialization(self) -> None:
        """Test that TestOptPlugin initializes correctly."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        assert plugin.is_xdist_worker is False
        assert plugin.enable_ddtrace_trace_filter is True
        assert plugin.enable_all_ddtrace_integrations is False
        assert isinstance(plugin.reports_by_nodeid, dict)
        assert isinstance(plugin.excinfo_by_report, dict)
        assert isinstance(plugin.tests_by_nodeid, dict)

    def test_xdist_plugin_initialization(self) -> None:
        """Test that XdistTestOptPlugin initializes correctly."""
        mock_manager = session_manager_mock().build_mock()
        plugin = XdistTestOptPlugin(TestOptPlugin(session_manager=mock_manager))

        # Should inherit from TestOptPlugin
        assert plugin.main_plugin.is_xdist_worker is False
        assert hasattr(plugin, "pytest_configure_node")

    def test_session_start_with_xdist_worker_input(self) -> None:
        """Test plugin behavior with xdist worker configuration."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Mock session with xdist worker input
        mock_session = Mock()
        mock_config = Mock()
        mock_config.workerinput = {"dd_session_id": "test-session-123"}
        # Mock invocation_params to avoid the join error
        mock_invocation_params = Mock()
        mock_invocation_params.args = ["test_arg1", "test_arg2"]
        mock_config.invocation_params = mock_invocation_params
        mock_session.config = mock_config

        # Mock the session manager and other dependencies
        with patch("ddtrace.testing.internal.pytest.plugin.SessionManager", return_value=Mock()):
            plugin.pytest_sessionstart(mock_session)

        assert plugin.is_xdist_worker is True

    def test_patch_all_enabled_via_command_line_option(self) -> None:
        """The --ddtrace-patch-all command line flag enables all ddtrace integrations."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        mock_session = Mock()
        mock_config = Mock()
        mock_config.workerinput = {}
        mock_config.invocation_params = Mock(args=[])
        mock_config.getoption.return_value = True
        mock_config.getini.return_value = False
        mock_session.config = mock_config

        with patch("ddtrace.testing.internal.pytest.plugin.SessionManager", return_value=Mock()):
            plugin.pytest_sessionstart(mock_session)

        assert plugin.enable_all_ddtrace_integrations is True

    def test_patch_all_enabled_via_ini(self) -> None:
        """The ddtrace-patch-all ini key enables all ddtrace integrations without the CLI flag."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        mock_session = Mock()
        mock_config = Mock()
        mock_config.workerinput = {}
        mock_config.invocation_params = Mock(args=[])
        mock_config.getoption.return_value = False
        mock_config.getini.return_value = True
        mock_session.config = mock_config

        with patch("ddtrace.testing.internal.pytest.plugin.SessionManager", return_value=Mock()):
            plugin.pytest_sessionstart(mock_session)

        assert plugin.enable_all_ddtrace_integrations is True

    def test_patch_all_disabled_by_default(self) -> None:
        """Without the flag or ini key, all ddtrace integrations stay disabled."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        mock_session = Mock()
        mock_config = Mock()
        mock_config.workerinput = {}
        mock_config.invocation_params = Mock(args=[])
        mock_config.getoption.return_value = False
        mock_config.getini.return_value = False
        mock_session.config = mock_config

        with patch("ddtrace.testing.internal.pytest.plugin.SessionManager", return_value=Mock()):
            plugin.pytest_sessionstart(mock_session)

        assert plugin.enable_all_ddtrace_integrations is False

    def test_get_test_command_extraction(self) -> None:
        """Test that the pytest session command is properly extracted."""
        # Mock config with various command parameters
        mock_config = Mock()
        mock_invocation_params = Mock()
        mock_invocation_params.args = ["--tb=short", "-v", "tests/"]
        mock_config.invocation_params = mock_invocation_params

        # Mock environment variable
        with patch.dict(os.environ, {"PYTEST_ADDOPTS": "--maxfail=1"}):
            command = _get_test_command(mock_config)

        expected = "pytest --tb=short -v tests/ --maxfail=1"
        assert command == expected

    def test_get_test_command_no_params(self) -> None:
        """Test command extraction when no invocation params are available."""
        mock_config = Mock()
        mock_config.invocation_params = None

        with patch.dict(os.environ, {}, clear=True):
            command = _get_test_command(mock_config)

        assert command == "pytest"


class TestReportGeneration:
    """Test report generation and status handling."""

    def test_pytest_report_teststatus_retry(self) -> None:
        """Test report status for retry scenarios."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Mock report with retry properties
        mock_report = test_report()
        mock_report.user_properties = [("dd_retry_outcome", "failed"), ("dd_retry_reason", "Auto Test Retries")]

        result = plugin.pytest_report_teststatus(mock_report)

        assert result == ("rerun", "R", "RETRY FAILED (Auto Test Retries)")

    @pytest.mark.parametrize("when", ["call", "teardown"])
    def test_pytest_report_teststatus_quarantined(self, when: str) -> None:
        """Test report status for quarantined tests: QUARANTINED shown for any phase with wasxfail."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        mock_report = test_report()
        mock_report.when = when
        mock_report.wasxfail = "dd_quarantined"

        result = plugin.pytest_report_teststatus(mock_report)

        assert result == ("quarantined", "Q", ("QUARANTINED", {"blue": True}))

    def test_pytest_report_teststatus_normal(self) -> None:
        """Test report status for normal tests."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Mock normal report
        mock_report = test_report()
        mock_report.user_properties = []

        result = plugin.pytest_report_teststatus(mock_report)

        assert result is None


# =============================================================================
# UNIT TESTS (individual methods and helper functions)
# =============================================================================


class TestNodeIdToTestRef:
    """Unit tests for nodeid_to_names function."""

    def test_nodeid_with_module_suite_and_name(self) -> None:
        """Test parsing a full nodeid with module, suite and test name."""
        nodeid = "tests/internal/test_example.py::TestClass::test_method"
        module, suite, test = nodeid_to_names(nodeid)

        assert module == "tests.internal"
        assert suite == "test_example.py"
        assert test == "TestClass::test_method"

    def test_nodeid_with_suite_and_name_only(self) -> None:
        """Test parsing a nodeid with just suite and test name."""
        nodeid = "test_example.py::test_function"
        module, suite, test = nodeid_to_names(nodeid)

        assert module == ""  # Empty string for root-level tests (matches old plugin)
        assert suite == "test_example.py"
        assert test == "test_function"

    def test_nodeid_fallback_format(self) -> None:
        """Test parsing a nodeid that doesn't match the expected format."""
        nodeid = "some_weird_format"
        module, suite, test = nodeid_to_names(nodeid)

        assert module == "unknown_module"  # Fallback for invalid nodeids (matches old plugin)
        assert suite == "unknown_suite"  # Fallback for invalid nodeids (matches old plugin)
        assert test == "some_weird_format"

    def test_nodeid_with_newline_in_name(self) -> None:
        assert nodeid_to_names("a/b.py::t\nx") == ("a", "b.py", "t\nx")

    def test_nodeid_parsing_takes_linear_time(self) -> None:
        start = time.perf_counter()
        nodeid_to_names("::" + "::." * 20_000 + "x\n\n")
        assert time.perf_counter() - start < 1


class TestItemToTestRef:
    """Unit tests for item_to_test_ref helper."""

    class _HookCaller:
        def __init__(self, value: t.Optional[str] = None, has_impls: bool = False) -> None:
            self.value = value
            self.has_impls = has_impls
            self.calls = 0

        def __call__(self, item: t.Any) -> t.Optional[str]:
            self.calls += 1
            return self.value

        def get_hookimpls(self) -> list[object]:
            return [object()] if self.has_impls else []

    class _Hook:
        def __init__(self, has_impls: bool = False) -> None:
            self.pytest_ddtrace_get_item_module_name = TestItemToTestRef._HookCaller("custom.module", has_impls)
            self.pytest_ddtrace_get_item_suite_name = TestItemToTestRef._HookCaller("custom_suite.py", has_impls)
            self.pytest_ddtrace_get_item_test_name = TestItemToTestRef._HookCaller("custom_test", has_impls)

    class _Config:
        def __init__(self, has_impls: bool = False) -> None:
            self.hook = TestItemToTestRef._Hook(has_impls)

    class _Item:
        def __init__(self, nodeid: str, config: TestItemToTestRef._Config) -> None:
            self.nodeid = nodeid
            self.config = config

    def test_skips_custom_name_hooks_when_none_registered(self) -> None:
        config = self._Config(has_impls=False)
        item = self._Item("tests/internal/test_example.py::test_function", config)

        test_ref = item_to_test_ref(item)

        assert test_ref.name == "test_function"
        assert test_ref.suite.name == "test_example.py"
        assert test_ref.suite.module.name == "tests.internal"
        assert config.hook.pytest_ddtrace_get_item_module_name.calls == 0
        assert config.hook.pytest_ddtrace_get_item_suite_name.calls == 0
        assert config.hook.pytest_ddtrace_get_item_test_name.calls == 0

    def test_caches_test_ref_on_item(self) -> None:
        config = self._Config(has_impls=True)
        item = self._Item("tests/internal/test_example.py::test_function", config)

        first_ref = item_to_test_ref(item)
        second_ref = item_to_test_ref(item)

        assert second_ref is first_ref
        assert config.hook.pytest_ddtrace_get_item_module_name.calls == 1
        assert config.hook.pytest_ddtrace_get_item_suite_name.calls == 1
        assert config.hook.pytest_ddtrace_get_item_test_name.calls == 1

    def test_uses_custom_name_hooks_when_registered(self) -> None:
        config = self._Config(has_impls=True)
        item = self._Item("tests/internal/test_example.py::test_function", config)

        test_ref = item_to_test_ref(item)

        assert test_ref.name == "custom_test"
        assert test_ref.suite.name == "custom_suite.py"
        assert test_ref.suite.module.name == "custom.module"


class TestHelperFunctions:
    """Unit tests for helper functions."""

    def test_get_module_path_from_item_with_path(self) -> None:
        """Test _get_module_path_from_item when item has path attribute."""
        mock_item = Mock()
        mock_path = Mock()
        mock_path.absolute.return_value.parent = "/some/path"
        mock_item.path = mock_path

        result = _get_module_path_from_item(mock_item)

        assert str(result) == "/some/path"

    def test_get_module_path_from_item_with_module(self) -> None:
        """Test _get_module_path_from_item when item has module.__file__."""
        mock_item = Mock()
        # Remove path attribute to force fallback
        del mock_item.path
        mock_item.module.__file__ = "/some/path/file.py"

        from pathlib import Path

        result = _get_module_path_from_item(mock_item)

        assert result == Path("/some/path")

    def test_get_module_path_from_item_exception(self) -> None:
        """Test _get_module_path_from_item when exceptions occur."""
        mock_item = Mock()
        # Remove attributes to force exception
        del mock_item.path
        del mock_item.module

        from pathlib import Path

        result = _get_module_path_from_item(mock_item)

        assert result == Path.cwd()

    def test_get_relative_module_path_from_item_within_workspace(self) -> None:
        """Test _get_relative_module_path_from_item when path is within workspace."""
        from pathlib import Path

        from ddtrace.testing.internal.pytest.plugin import _get_relative_module_path_from_item

        mock_item = Mock()
        mock_path = Mock()
        mock_path.absolute.return_value.parent = Path("/workspace/tests/unit")
        mock_item.path = mock_path

        workspace_path = Path("/workspace")
        result = _get_relative_module_path_from_item(mock_item, workspace_path)

        assert str(result) == "tests/unit"  # Should be relative to workspace

    def test_get_relative_module_path_from_item_outside_workspace(self) -> None:
        """Test _get_relative_module_path_from_item when path is outside workspace."""
        from pathlib import Path

        from ddtrace.testing.internal.pytest.plugin import _get_relative_module_path_from_item

        mock_item = Mock()
        mock_path = Mock()
        mock_path.absolute.return_value.parent = Path("/some/other/path")
        mock_item.path = mock_path

        workspace_path = Path("/workspace")
        result = _get_relative_module_path_from_item(mock_item, workspace_path)

        assert str(result) == "/some/other/path"  # Should return absolute path as fallback

    def test_get_exception_tags_with_excinfo(self) -> None:
        """Test _get_exception_tags with valid exception info."""
        mock_excinfo = Mock()
        mock_excinfo.type = ValueError
        mock_excinfo.value = ValueError("test error")
        mock_excinfo.tb = None

        result = _get_exception_tags(mock_excinfo)

        assert "error.type" in result
        assert "error.message" in result
        assert "error.stack" in result
        assert result["error.type"] == "builtins.ValueError"
        assert result["error.message"] == "test error"

    def test_get_exception_tags_with_none(self) -> None:
        """Test _get_exception_tags with None."""
        result = _get_exception_tags(None)
        assert result == {}

    def test_get_user_property_found(self) -> None:
        """Test _get_user_property when property exists."""
        mock_report = test_report()
        mock_report.user_properties = [("key1", "value1"), ("key2", "value2")]

        result = _get_user_property(mock_report, "key1")
        assert result == "value1"

    def test_get_user_property_not_found(self) -> None:
        """Test _get_user_property when property doesn't exist."""
        mock_report = test_report()
        mock_report.user_properties = [("key1", "value1")]

        result = _get_user_property(mock_report, "missing_key")
        assert result is None

    def test_get_user_property_no_properties(self) -> None:
        """Test _get_user_property when report has no user_properties."""
        mock_report = test_report()
        del mock_report.user_properties

        result = _get_user_property(mock_report, "any_key")
        assert result is None

    def test_get_test_parameters_json_with_callspec(self) -> None:
        """Test _get_test_parameters_json with valid callspec."""
        mock_item = Mock()
        mock_callspec = Mock()
        mock_callspec.params = {"param1": "value1", "param2": 42}
        mock_item.callspec = mock_callspec

        result = _get_test_parameters_json(mock_item)

        # Should return valid JSON
        import json

        parsed = json.loads(result or "{}")
        assert "arguments" in parsed
        assert "metadata" in parsed
        # Values are encoded using repr(), so strings get quotes
        assert parsed["arguments"]["param1"] == "'value1'"
        assert parsed["arguments"]["param2"] == "42"

    def test_get_test_parameters_json_no_callspec(self) -> None:
        """Test _get_test_parameters_json when item has no callspec."""
        mock_item = Mock()
        del mock_item.callspec

        result = _get_test_parameters_json(mock_item)
        assert result is None

    def test_get_test_original_name_uses_originalname(self) -> None:
        mock_item = Mock()
        mock_item.originalname = "test_example"
        mock_item.name = "test_example[param]"

        assert _get_test_original_name(mock_item) == "test_example"

    def test_get_test_original_name_falls_back_to_none(self) -> None:
        mock_item = Mock()
        mock_item.originalname = None
        mock_item.name = "test_example[param]"

        assert _get_test_original_name(mock_item) is None

    def test_encode_test_parameter_simple(self) -> None:
        """Test _encode_test_parameter with simple values."""
        assert _encode_test_parameter("string") == "'string'"
        assert _encode_test_parameter(42) == "42"
        assert _encode_test_parameter(True) == "True"

    def test_encode_test_parameter_removes_memory_addresses(self) -> None:
        """Test _encode_test_parameter removes memory addresses."""
        # Simulate object representation with memory address
        param_with_address = "MyObject at 0x7f8b1c0d2e40"
        result = _encode_test_parameter(param_with_address)

        # Memory address should be removed
        assert "at 0x" not in result
        assert result == "'MyObject'"

    def test_get_source_lines_with_obj(self) -> None:
        """Test _get_source_lines when item has _obj attribute."""
        from pathlib import Path

        mock_item = Mock()
        mock_item._obj = lambda: None  # Mock test object
        mock_item.name = "test_function"
        item_path = Path("/workspace/tests/test_file.py")

        with (
            patch("ddtrace.testing.internal.pytest.plugin.undecorated") as mock_undecorated,
            patch("ddtrace.testing.internal.pytest.plugin.get_source_lines_for_test_method") as mock_get_lines,
        ):
            mock_undecorated.return_value = mock_item._obj
            mock_get_lines.return_value = (10, 20)

            start_line, end_line = _get_source_lines(mock_item, item_path)

            assert start_line == 10
            assert end_line == 20
            mock_undecorated.assert_called_once_with(mock_item._obj, "test_function", item_path)
            mock_get_lines.assert_called_once()

    def test_get_source_lines_without_obj(self) -> None:
        """Test _get_source_lines when item doesn't have _obj attribute."""
        from pathlib import Path

        mock_item = Mock()
        del mock_item._obj  # Remove _obj attribute
        mock_item.reportinfo.return_value = ("/path/to/file.py", 15, "test_name")
        item_path = Path("/workspace/tests/test_file.py")

        start_line, end_line = _get_source_lines(mock_item, item_path)

        assert start_line == 15
        assert end_line == 0

    def test_get_source_lines_exception_fallback(self) -> None:
        """Test _get_source_lines falls back to reportinfo on exception."""
        from pathlib import Path

        mock_item = Mock()
        mock_item._obj = lambda: None
        mock_item.name = "test_function"
        mock_item.reportinfo.return_value = ("/path/to/file.py", 25, "test_name")
        item_path = Path("/workspace/tests/test_file.py")

        with (
            patch("ddtrace.testing.internal.pytest.plugin.undecorated") as mock_undecorated,
            patch("ddtrace.testing.internal.pytest.plugin.get_source_lines_for_test_method"),
        ):
            # Simulate exception in undecorated
            mock_undecorated.side_effect = Exception("Test error")

            start_line, end_line = _get_source_lines(mock_item, item_path)

            assert start_line == 25
            assert end_line == 0
            mock_item.reportinfo.assert_called_once()

    def test_get_source_lines_all_failures(self) -> None:
        """Test _get_source_lines when all methods fail."""
        from pathlib import Path

        mock_item = Mock()
        mock_item._obj = lambda: None
        mock_item.name = "test_function"
        mock_item.reportinfo.side_effect = Exception("reportinfo failed")
        item_path = Path("/workspace/tests/test_file.py")

        with (
            patch("ddtrace.testing.internal.pytest.plugin.undecorated") as mock_undecorated,
            patch("ddtrace.testing.internal.pytest.plugin.get_source_lines_for_test_method"),
        ):
            mock_undecorated.side_effect = Exception("undecorated failed")

            start_line, end_line = _get_source_lines(mock_item, item_path)

            assert start_line == 0
            assert end_line == 0

    def test_get_test_location_info_success(self) -> None:
        """Test _get_test_location_info with successful path extraction."""
        from pathlib import Path

        mock_item = Mock()
        # Mock path as a string that will be converted to Path by the function
        mock_item.path = "/workspace/tests/test_file.py"

        workspace_path = Path("/workspace")

        with patch("ddtrace.testing.internal.pytest.plugin._get_source_lines") as mock_get_lines:
            mock_get_lines.return_value = (10, 20)

            relative_path, start_line, end_line = _get_test_location_info(mock_item, workspace_path)

            assert relative_path == "tests/test_file.py"
            assert start_line == 10
            assert end_line == 20

    def test_get_test_location_info_with_fspath_fallback(self) -> None:
        """Test _get_test_location_info falls back to fspath when path is missing."""
        from pathlib import Path

        mock_item = Mock(spec=[])  # Empty spec means no attributes by default
        # Set only fspath, not path
        mock_item.fspath = "/workspace/tests/test_file.py"

        workspace_path = Path("/workspace")

        with patch("ddtrace.testing.internal.pytest.plugin._get_source_lines") as mock_get_lines:
            mock_get_lines.return_value = (15, 0)

            relative_path, start_line, end_line = _get_test_location_info(mock_item, workspace_path)

            assert relative_path == "tests/test_file.py"
            assert start_line == 15
            assert end_line == 0

    def test_get_test_location_info_reportinfo_fallback(self) -> None:
        """Test _get_test_location_info falls back to reportinfo on path exception."""
        from pathlib import Path

        mock_item = Mock()
        # Use a path that will cause an exception when relative_to is called
        # (path outside workspace) - this triggers ValueError
        mock_item.path = "/other/location/tests/test_file.py"
        mock_item.reportinfo.return_value = ("relative/path.py", 30, "test_name")

        workspace_path = Path("/workspace")

        relative_path, start_line, end_line = _get_test_location_info(mock_item, workspace_path)

        assert relative_path == "relative/path.py"
        assert start_line == 30
        assert end_line == 0

    def test_get_test_location_info_all_failures(self) -> None:
        """Test _get_test_location_info when all methods fail."""
        from pathlib import Path

        mock_item = Mock()
        # Use an invalid path that will cause Path() to fail
        mock_item.path = None  # This will cause Path(None) to raise TypeError
        mock_item.reportinfo.side_effect = Exception("reportinfo failed")

        workspace_path = Path("/workspace")

        relative_path, start_line, end_line = _get_test_location_info(mock_item, workspace_path)

        assert relative_path is None
        assert start_line == 0
        assert end_line == 0

    def test_get_test_location_info_outside_workspace(self) -> None:
        """Test _get_test_location_info when test is outside workspace."""
        from pathlib import Path

        mock_item = Mock()
        # Path is outside workspace - will cause ValueError in relative_to()
        mock_item.path = "/other/location/tests/test_file.py"
        mock_item.reportinfo.return_value = ("tests/test_file.py", 10, "test_name")

        workspace_path = Path("/workspace")

        # Should fall back to reportinfo when path is not relative to workspace
        relative_path, start_line, end_line = _get_test_location_info(mock_item, workspace_path)

        assert relative_path == "tests/test_file.py"
        assert start_line == 10
        assert end_line == 0


class _Thing:
    pass


class _LoudSet(set):
    def __repr__(self) -> str:
        return "LoudSet"


class _UnhashableMeta(type):
    def __eq__(cls, other: object) -> bool:
        return cls is other

    __hash__ = None  # type: ignore[assignment]


class _Parameter(metaclass=_UnhashableMeta):
    def __init__(self, value: int) -> None:
        self.value = value

    def __repr__(self) -> str:
        return "Parameter(%d)" % self.value


def _nested_list(depth: int) -> list:
    value: list = [{"a", "b"}]
    for _ in range(depth):
        value = [value]
    return value


def _cyclic_list() -> list:
    value: list = [1]
    value.append(value)
    return value


def _cyclic_dict() -> dict:
    value: dict = {"a": 1}
    value["self"] = value
    return value


def _cyclic_tuple() -> tuple:
    inner: list = []
    value = (inner,)
    inner.append(value)
    return value


# The values are built in the child process, so the iteration order of their sets follows its hash seed.
_ENCODE_WITH_HASH_SEED = textwrap.dedent(
    """
    import json

    from ddtrace.testing.internal.pytest.utils import _encode_test_parameter


    class Thing:
        pass


    letters = [chr(code) for code in range(ord("a"), ord("z") + 1)]
    values = {
        "set": set(letters),
        "frozenset": frozenset(letters),
        "list_of_sets": [{"a", "b", "c"}, {"d", "e", "f"}],
        "tuple_of_sets": ({"a", "b", "c"}, frozenset({"x", "y", "z"})),
        "dict_of_sets": {"k": set(letters), frozenset({"q", "r", "s"}): "v"},
        "set_of_tuples": {("a", "b"), ("c",), ("d", "e"), ("f", "g")},
        "set_of_frozensets": {frozenset({"a", "b", "c"}), frozenset({"d", "e", "f"})},
        "mixed_types": {1, "a", "b", None, 2.5, b"z", ("t",)},
        "objects": {"x": [Thing(), Thing()], "s": set(letters)},
    }
    print(json.dumps({name: _encode_test_parameter(value) for name, value in values.items()}))
    """
)
_HASH_SEEDS = ("1", "2", "3", "12345")


def _run_with_hash_seed(script: str, seed: str) -> str:
    env = dict(os.environ, PYTHONHASHSEED=seed)
    return subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, check=True).stdout


class TestEncodeTestParameter:
    """Test that _encode_test_parameter gives the same text in every process."""

    def test_set_parameters_do_not_depend_on_hash_seed(self) -> None:
        encodings = [json.loads(_run_with_hash_seed(_ENCODE_WITH_HASH_SEED, seed)) for seed in _HASH_SEEDS]

        for name in encodings[0]:
            assert len({encoding[name] for encoding in encodings}) == 1, name

    def test_hash_seed_changes_set_repr(self) -> None:
        """The hash seeds used above give sets with the same elements a different repr."""
        script = "print(repr(set(chr(code) for code in range(ord('a'), ord('z') + 1))))"

        assert len({_run_with_hash_seed(script, seed) for seed in _HASH_SEEDS}) > 1

    @pytest.mark.parametrize(
        "value,expected",
        [
            ({"d", "b", "a", "c"}, "{'a', 'b', 'c', 'd'}"),
            (frozenset({"b", "a"}), "frozenset({'a', 'b'})"),
            ([{"b", "a"}, {"e"}], "[{'a', 'b'}, {'e'}]"),
            (({"b", "a"},), "({'a', 'b'},)"),
            ({"k": {"b", "a"}}, "{'k': {'a', 'b'}}"),
            ({frozenset({"b", "a"}): 1}, "{frozenset({'a', 'b'}): 1}"),
            ({("b", 2), ("a", 1)}, "{('a', 1), ('b', 2)}"),
            ({frozenset({"d", "c"}), frozenset({"b", "a"})}, "{frozenset({'a', 'b'}), frozenset({'c', 'd'})}"),
            ({1, "a", None}, "{'a', 1, None}"),
            (set(), "set()"),
            (frozenset(), "frozenset()"),
            ([set(), frozenset()], "[set(), frozenset()]"),
        ],
    )
    def test_set_elements_are_sorted_by_their_text(self, value: t.Any, expected: str) -> None:
        assert _encode_test_parameter(value) == expected

    def test_addresses_are_removed_before_sorting(self) -> None:
        thing = "<%s.%s object>" % (__name__, _Thing.__qualname__)

        assert _encode_test_parameter({_Thing(), "a"}) == "{'a', %s}" % thing
        assert _encode_test_parameter({_Thing(), _Thing()}) == "{%s, %s}" % (thing, thing)

    def test_set_subclass_keeps_its_repr(self) -> None:
        assert _encode_test_parameter([_LoudSet({"b", "a"})]) == "[LoudSet]"

    @pytest.mark.parametrize(
        "value",
        [
            "string",
            "MyObject at 0x7f8b1c0d2e40",
            42,
            2.5,
            None,
            b"bytes",
            _Thing(),
            [],
            (),
            {},
            (1,),
            [1, "a", (2, 3), {"k": [None, b"v"]}],
            {"a": (1,), "b": {"c": [_Thing(), _Thing()]}},
            OrderedDict([("b", 1), ("a", {"x": 2})]),
            defaultdict(list, {"a": [1]}),
            _cyclic_list(),
            _cyclic_dict(),
            _cyclic_tuple(),
            [[[["deep"]]]] * 3,
        ],
    )
    def test_values_without_sets_keep_their_repr(self, value: t.Any) -> None:
        assert _encode_test_parameter(value) == re.sub(r" at 0[xX][0-9a-fA-F]+", "", repr(value))

    def test_deeply_nested_values_keep_their_repr(self) -> None:
        value = _nested_list(200)

        assert _encode_test_parameter(value) == repr(value)

    def test_get_test_parameters_json_with_set(self) -> None:
        mock_item = Mock()
        mock_item.callspec.params = {"nodes": {3, 1, 2}, "names": frozenset({"b", "a"})}

        parsed = json.loads(_get_test_parameters_json(mock_item) or "{}")

        assert parsed["arguments"] == {"names": "frozenset({'a', 'b'})", "nodes": "{1, 2, 3}"}

    def test_class_with_unhashable_metaclass_keeps_its_repr(self) -> None:
        mock_item = Mock()
        mock_item.callspec.params = {"first": _Parameter(1), "second": [_Parameter(2)]}

        parsed = json.loads(_get_test_parameters_json(mock_item) or "{}")

        assert parsed["arguments"] == {"first": "Parameter(1)", "second": "[Parameter(2)]"}


class TestPrivateMethods:
    """Unit tests for private methods that need more coverage."""

    def test_extract_longrepr_call_phase(self) -> None:
        """Test _extract_longrepr prioritizes call phase."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        reports = {
            "setup": test_report(longrepr="setup error"),
            "call": test_report(longrepr="call error"),
            "teardown": test_report(longrepr="teardown error"),
        }

        result = plugin._extract_longrepr(reports)
        assert result == ("call error", None)

    def test_extract_longrepr_setup_fallback(self) -> None:
        """Test _extract_longrepr falls back to setup when call is missing."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        reports = {
            "setup": test_report(longrepr="setup error"),
            "teardown": test_report(longrepr="teardown error"),
        }

        result = plugin._extract_longrepr(reports)
        assert result == ("setup error", None)

    def test_extract_longrepr_no_errors(self) -> None:
        """Test _extract_longrepr returns None when no errors."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        reports = {
            "setup": test_report(longrepr=None),
            "call": test_report(longrepr=None),
            "teardown": test_report(longrepr=None),
        }

        result = plugin._extract_longrepr(reports)
        assert result == (None, None)

    def test_extract_longrepr_xfail(self) -> None:
        """Test _extract_longrepr extracts the wasxfail attribute if present."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        reports = {
            "setup": test_report(longrepr="setup error"),
            "call": test_report(longrepr="call error", wasxfail="call xfail"),
            "teardown": test_report(longrepr="teardown error"),
        }

        result = plugin._extract_longrepr(reports)
        assert result == ("call error", "call xfail")

    def test_check_applicable_retry_handlers_found(self) -> None:
        """Test _check_applicable_retry_handlers when handler applies."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Mock retry handlers
        handler1 = Mock()
        handler1.should_apply.return_value = False
        handler2 = Mock()
        handler2.should_apply.return_value = True

        mock_manager = Mock()
        mock_manager.retry_handlers = [handler1, handler2]
        plugin = TestOptPlugin(session_manager=mock_manager)

        mock_test = Mock(no_auto_retry=False)
        result = plugin._check_applicable_retry_handlers(mock_test)

        assert result == handler2
        handler1.should_apply.assert_called_once_with(mock_test)
        handler2.should_apply.assert_called_once_with(mock_test)

    def test_automation_exclusions_skip_all_retry_handlers(self) -> None:
        manager = session_manager_mock().build_mock()
        handler = Mock()
        handler.should_apply.return_value = True
        manager.retry_handlers = [handler]
        plugin = TestOptPlugin(session_manager=manager)

        assert plugin._check_applicable_retry_handlers(Mock(no_auto_retry=True)) is None
        handler.should_apply.assert_not_called()

    def test_check_applicable_retry_handlers_none_found(self) -> None:
        """Test _check_applicable_retry_handlers when no handler applies."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Mock retry handlers that don't apply
        handler1 = Mock()
        handler1.should_apply.return_value = False
        handler2 = Mock()
        handler2.should_apply.return_value = False

        mock_manager = Mock()
        mock_manager.retry_handlers = [handler1, handler2]
        plugin = TestOptPlugin(session_manager=mock_manager)

        mock_test = Mock(no_auto_retry=False)
        result = plugin._check_applicable_retry_handlers(mock_test)

        assert result is None


class TestResetPytestTimeout:
    """Unit tests for TestOptPlugin._reset_pytest_timeout."""

    def _make_item(self, hasplugin: bool = True) -> Mock:
        item = Mock()
        item.config.pluginmanager.hasplugin.return_value = hasplugin
        return item

    def _make_settings(self, timeout: t.Optional[float] = 5.0, func_only: bool = False) -> Mock:
        settings = Mock()
        settings.timeout = timeout
        settings.func_only = func_only
        return settings

    def test_no_op_when_import_unavailable(self) -> None:
        """No-op when pytest-timeout was not importable at startup."""
        plugin = TestOptPlugin(session_manager=session_manager_mock().build_mock())
        item = self._make_item()

        with patch("ddtrace.testing.internal.pytest.plugin._pytest_timeout_get_item_settings", None):
            plugin._reset_pytest_timeout(item)

        item.config.pluginmanager.hook.pytest_timeout_cancel_timer.assert_not_called()
        item.config.pluginmanager.hook.pytest_timeout_set_timer.assert_not_called()

    def test_no_op_when_timeout_plugin_not_registered(self) -> None:
        """No-op when the 'timeout' plugin is absent from the session."""
        plugin = TestOptPlugin(session_manager=session_manager_mock().build_mock())
        item = self._make_item(hasplugin=False)

        with patch(
            "ddtrace.testing.internal.pytest.plugin._pytest_timeout_get_item_settings",
            return_value=self._make_settings(),
        ):
            plugin._reset_pytest_timeout(item)

        item.config.pluginmanager.hook.pytest_timeout_cancel_timer.assert_not_called()
        item.config.pluginmanager.hook.pytest_timeout_set_timer.assert_not_called()

    def test_no_op_when_func_only_true(self) -> None:
        """No-op when func_only=True: pytest-timeout already resets the timer per attempt in that mode."""
        plugin = TestOptPlugin(session_manager=session_manager_mock().build_mock())
        item = self._make_item()

        with patch(
            "ddtrace.testing.internal.pytest.plugin._pytest_timeout_get_item_settings",
            return_value=self._make_settings(func_only=True),
        ):
            plugin._reset_pytest_timeout(item)

        item.config.pluginmanager.hook.pytest_timeout_cancel_timer.assert_not_called()
        item.config.pluginmanager.hook.pytest_timeout_set_timer.assert_not_called()

    def test_no_op_when_timeout_is_none(self) -> None:
        """No-op when no timeout is configured for the item."""
        plugin = TestOptPlugin(session_manager=session_manager_mock().build_mock())
        item = self._make_item()

        with patch(
            "ddtrace.testing.internal.pytest.plugin._pytest_timeout_get_item_settings",
            return_value=self._make_settings(timeout=None),
        ):
            plugin._reset_pytest_timeout(item)

        item.config.pluginmanager.hook.pytest_timeout_cancel_timer.assert_not_called()
        item.config.pluginmanager.hook.pytest_timeout_set_timer.assert_not_called()

    def test_no_op_when_timeout_is_zero(self) -> None:
        """No-op when timeout=0 (explicitly disabled)."""
        plugin = TestOptPlugin(session_manager=session_manager_mock().build_mock())
        item = self._make_item()

        with patch(
            "ddtrace.testing.internal.pytest.plugin._pytest_timeout_get_item_settings",
            return_value=self._make_settings(timeout=0),
        ):
            plugin._reset_pytest_timeout(item)

        item.config.pluginmanager.hook.pytest_timeout_cancel_timer.assert_not_called()
        item.config.pluginmanager.hook.pytest_timeout_set_timer.assert_not_called()

    def test_cancels_and_rearms_timer(self) -> None:
        """Cancels the existing timer then arms a fresh one when all conditions are met."""
        plugin = TestOptPlugin(session_manager=session_manager_mock().build_mock())
        item = self._make_item()
        settings = self._make_settings(timeout=30.0)

        with patch(
            "ddtrace.testing.internal.pytest.plugin._pytest_timeout_get_item_settings",
            return_value=settings,
        ):
            plugin._reset_pytest_timeout(item)

        item.config.pluginmanager.hook.pytest_timeout_cancel_timer.assert_called_once_with(item=item)
        item.config.pluginmanager.hook.pytest_timeout_set_timer.assert_called_once_with(item=item, settings=settings)

    def test_exception_is_swallowed(self) -> None:
        """Exceptions from _get_item_settings must not propagate and break retries."""
        plugin = TestOptPlugin(session_manager=session_manager_mock().build_mock())
        item = self._make_item()

        with patch(
            "ddtrace.testing.internal.pytest.plugin._pytest_timeout_get_item_settings",
            side_effect=RuntimeError("unexpected error from pytest-timeout"),
        ):
            plugin._reset_pytest_timeout(item)  # must not raise


# =============================================================================
# COVERAGE GAPS - Additional tests for missing methods
# =============================================================================


class TestSessionLifecycleMethods:
    """Test session lifecycle methods that need coverage."""

    @pytest.mark.parametrize(
        "source,extra_args,exit_code,test_count,session_status",
        [
            pytest.param("", [], 5, 0, "skip", id="empty-file"),
            pytest.param(
                "import pytest\npytest.skip('Unavailable on this worker', allow_module_level=True)",
                [],
                5,
                0,
                "skip",
                id="module-skip",
            ),
            pytest.param("def test_pass(): pass", ["-k", "not test_pass"], 5, 0, "skip", id="deselected"),
            pytest.param("def test_pass(): pass", [], 0, 1, "pass", id="passing-test"),
            pytest.param(
                "import pytest\n@pytest.mark.skip(reason='Unavailable')\ndef test_skip(): pass",
                [],
                0,
                1,
                "pass",
                id="skipped-test-event",
            ),
            pytest.param("raise RuntimeError('Collection failed')", [], 2, 0, "fail", id="collection-error"),
        ],
    )
    def test_pytest_collection_session_status(
        self,
        pytester: Pytester,
        source: str,
        extra_args: list[str],
        exit_code: int,
        test_count: int,
        session_status: str,
    ) -> None:
        pytester.makepyfile(test_example=source)
        with (
            patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_api_client_settings()),
            setup_standard_mocks(),
            EventCapture.capture() as event_capture,
        ):
            result = pytester.inline_run("--ddtrace", "-p", "no:xdist", "test_example.py", *extra_args)

        assert result.ret == exit_code
        tests = list(event_capture.events_by_type("test"))
        assert len(tests) == test_count
        [session] = event_capture.events_by_type("test_session_end")
        for test_event in tests:
            assert test_event["content"]["test_session_id"] == session["content"]["test_session_id"]
        assert session["content"]["meta"]["test.status"] == session_status, session

    def test_pytest_sessionfinish_normal_completion(self) -> None:
        """Test pytest_sessionfinish with normal exit status."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Set up session and manager
        plugin.session = MagicMock()
        plugin.manager = Mock()
        plugin.is_xdist_worker = False

        # Mock session with normal exit
        mock_session = Mock()
        mock_session.exitstatus = pytest.ExitCode.OK
        # Mock the pluginmanager to return an empty list
        mock_session.config.pluginmanager.list_name_plugin.return_value = []

        plugin.pytest_sessionfinish(mock_session)

        # Verify session was finished with PASS status

        plugin.session.set_status.assert_called_once_with(TestStatus.PASS)
        plugin.session.finish.assert_called_once()
        plugin.manager.writer.put_item.assert_called_once_with(plugin.session)
        plugin.manager.finish.assert_called_once()

    def test_pytest_sessionfinish_test_failure(self) -> None:
        """Test pytest_sessionfinish with test failures."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Set up session and manager
        plugin.session = MagicMock()
        plugin.manager = Mock()
        plugin.is_xdist_worker = False

        # Mock session with test failures
        mock_session = Mock()
        mock_session.exitstatus = pytest.ExitCode.TESTS_FAILED
        # Mock the pluginmanager to return an empty list
        mock_session.config.pluginmanager.list_name_plugin.return_value = []

        plugin.pytest_sessionfinish(mock_session)

        # Verify session was finished with FAIL status

        plugin.session.set_status.assert_called_once_with(TestStatus.FAIL)

    def test_pytest_sessionfinish_collection_errors(self) -> None:
        """Test pytest_sessionfinish with collection errors (INTERRUPTED exit code).

        When all tests error during collection, pytest returns ExitCode.INTERRUPTED (2),
        not ExitCode.TESTS_FAILED (1). The session must still be marked as FAIL.
        """
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Set up session and manager
        plugin.session = MagicMock()
        plugin.manager = Mock()
        plugin.is_xdist_worker = False

        # Mock session with collection errors (INTERRUPTED)
        mock_session = Mock()
        mock_session.exitstatus = pytest.ExitCode.INTERRUPTED
        # Mock the pluginmanager to return an empty list
        mock_session.config.pluginmanager.list_name_plugin.return_value = []

        plugin.pytest_sessionfinish(mock_session)

        # Verify session was finished with FAIL status
        plugin.session.set_status.assert_called_once_with(TestStatus.FAIL)

    def test_pytest_sessionfinish_internal_error(self) -> None:
        """Test pytest_sessionfinish with internal error exit code."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        plugin.session = MagicMock()
        plugin.manager = Mock()
        plugin.is_xdist_worker = False

        mock_session = Mock()
        mock_session.exitstatus = pytest.ExitCode.INTERNAL_ERROR
        mock_session.config.pluginmanager.list_name_plugin.return_value = []

        plugin.pytest_sessionfinish(mock_session)

        plugin.session.set_status.assert_called_once_with(TestStatus.FAIL)

    def test_pytest_sessionfinish_usage_error(self) -> None:
        """Test pytest_sessionfinish with usage error exit code."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        plugin.session = MagicMock()
        plugin.manager = Mock()
        plugin.is_xdist_worker = False

        mock_session = Mock()
        mock_session.exitstatus = pytest.ExitCode.USAGE_ERROR
        mock_session.config.pluginmanager.list_name_plugin.return_value = []

        plugin.pytest_sessionfinish(mock_session)

        plugin.session.set_status.assert_called_once_with(TestStatus.FAIL)

    def test_pytest_sessionfinish_no_tests_collected(self) -> None:
        """Test pytest_sessionfinish with NO_TESTS_COLLECTED exit code (no ITR skips).

        When no tests are collected and ITR did not skip anything, the session
        should be marked as SKIP because no tests ran.
        """
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        plugin.session = MagicMock()
        plugin.manager = Mock()
        plugin.is_xdist_worker = False

        mock_session = Mock()
        mock_session.exitstatus = pytest.ExitCode.NO_TESTS_COLLECTED
        mock_session.config.pluginmanager.list_name_plugin.return_value = []

        plugin.pytest_sessionfinish(mock_session)

        plugin.session.set_status.assert_called_once_with(TestStatus.SKIP)

    def test_pytest_sessionfinish_xdist_worker(self) -> None:
        """Test pytest_sessionfinish as xdist worker."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Set up session and manager
        plugin.session = MagicMock()
        plugin.manager = Mock()
        plugin.is_xdist_worker = True  # Worker mode

        # Mock session
        mock_session = Mock()
        mock_session.exitstatus = pytest.ExitCode.OK
        mock_session.config = Mock(workeroutput={})
        # Mock the pluginmanager to return an empty list
        mock_session.config.pluginmanager.list_name_plugin.return_value = []

        plugin.pytest_sessionfinish(mock_session)

        # Verify session was finished but NOT written (only main process writes)
        plugin.session.finish.assert_called_once()
        plugin.manager.writer.put_item.assert_not_called()
        plugin.manager.finish.assert_called_once()


class TestReportAndLoggingMethods:
    """Test report generation and logging methods."""

    def test_mark_test_report_as_retry_success(self) -> None:
        """Test _mark_test_report_as_retry when report exists."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        mock_handler = Mock()
        mock_handler.get_pretty_name.return_value = "Test Handler"

        mock_report = test_report(outcome="failed")
        mock_report.user_properties = []
        reports = {"call": mock_report}

        result = plugin._mark_test_report_as_retry(reports, mock_handler, "call")

        assert result is True
        assert mock_report.outcome == "rerun"
        expected_properties = [("dd_retry_outcome", "failed"), ("dd_retry_reason", "Test Handler")]
        assert mock_report.user_properties == expected_properties

    def test_mark_test_report_as_retry_missing(self) -> None:
        """Test _mark_test_report_as_retry when report doesn't exist."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        mock_handler = Mock()
        reports: dict[str, Mock] = {}

        result = plugin._mark_test_report_as_retry(reports, mock_handler, "call")

        assert result is False

    def test_mark_test_reports_as_retry_call_phase(self) -> None:
        """Test _mark_test_reports_as_retry prioritizes call phase."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        mock_handler = Mock()
        mock_call_report = test_report(outcome="failed")
        mock_call_report.user_properties = []

        reports = {
            "setup": Mock(),
            "call": mock_call_report,
        }

        plugin._mark_test_reports_as_retry(reports, mock_handler)

        # Should only mark call report
        assert mock_call_report.outcome == "rerun"

    def test_mark_test_reports_as_retry_setup_fallback(self) -> None:
        """Test _mark_test_reports_as_retry falls back to setup when call missing."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        mock_handler = Mock()
        mock_setup_report = test_report(outcome="failed")
        mock_setup_report.user_properties = []

        reports = {
            "setup": mock_setup_report,
            "teardown": Mock(),
        }

        plugin._mark_test_reports_as_retry(reports, mock_handler)

        # Should mark setup report
        assert mock_setup_report.outcome == "rerun"


class TestXdistPlugin:
    """Test XdistTestOptPlugin specific functionality."""

    def test_pytest_configure_node(self) -> None:
        """Test pytest_configure_node method."""
        session_manager = session_manager_mock().build_mock()
        plugin = XdistTestOptPlugin(TestOptPlugin(session_manager=session_manager))

        # Mock session with session_id
        plugin.main_plugin.session = Mock()
        plugin.main_plugin.session.item_id = "test-session-123"

        # Mock node
        mock_node = Mock()
        mock_node.workerinput = {}

        plugin.pytest_configure_node(mock_node)

        # Verify session ID was passed to worker
        assert mock_node.workerinput["dd_session_id"] == "test-session-123"


class TestXdistCrashRequeue:
    """Test the controller policy for retrying worker crashes."""

    @staticmethod
    def _build_plugin(
        *, atr: bool = False, efd: bool = False, test_management: bool = False, dynamic: bool = False
    ) -> XdistTestOptPlugin:
        from ddtrace.testing.internal.settings_data import AutoTestRetriesSettings
        from ddtrace.testing.internal.settings_data import EarlyFlakeDetectionSettings
        from ddtrace.testing.internal.settings_data import Settings
        from ddtrace.testing.internal.settings_data import TestManagementSettings

        builder = session_manager_mock()
        builder._settings = Settings(
            auto_test_retries=AutoTestRetriesSettings(enabled=atr),
            early_flake_detection=EarlyFlakeDetectionSettings(enabled=efd),
            test_management=TestManagementSettings(enabled=test_management),
        )
        manager = builder.build_mock()
        with patch("ddtrace.testing.internal.pytest._xdist.is_xdist_worker_process", return_value=False):
            plugin = XdistTestOptPlugin(TestOptPlugin(session_manager=manager))
        plugin._dynamic_retries = dynamic
        node = Mock(workerinput={})
        plugin.pytest_configure_node(node)
        if ready_path := node.workerinput.get("dd_atr_crash_collection_ready"):
            Path(ready_path).touch()
        return plugin

    @staticmethod
    def _make_report(plugin: XdistTestOptPlugin, nodeid: str = "test_foo.py::test_a") -> Mock:
        from _pytest.reports import TestReport

        report = Mock(spec=TestReport)
        report.nodeid = nodeid
        report.outcome = "failed"
        report.user_properties = []
        report.node = next(iter(plugin._crash_retry_ready_paths), None)
        return report

    def test_automation_exclusions_prevent_crash_requeue(self) -> None:
        from ddtrace.testing.internal.pytest._xdist import no_auto_retry_path

        plugin = self._build_plugin(atr=True)
        report = self._make_report(plugin)
        sched = Mock()
        assert plugin._crash_retry_state_path is not None
        no_auto_retry_path(plugin._crash_retry_state_path, report.nodeid).touch()

        plugin.pytest_runtest_logstart(report.nodeid, None)
        plugin.pytest_handlecrashitem(report.nodeid, report, sched)

        sched.mark_test_pending.assert_not_called()
        assert report.outcome == "failed"
        plugin.pytest_sessionfinish()

    def test_requeues_crash_with_atr(self) -> None:
        plugin = self._build_plugin(atr=True)
        report = self._make_report(plugin)
        sched = Mock()

        plugin.pytest_runtest_logstart(report.nodeid, None)
        plugin.pytest_handlecrashitem(report.nodeid, report, sched)

        sched.mark_test_pending.assert_called_once_with(report.nodeid)
        assert report.outcome == "rerun"
        assert dict(report.user_properties) == {
            "dd_retry_outcome": "failed",
            "dd_retry_reason": "xdist_worker_crash",
            "dd_retry_number": 1,
        }
        plugin.main_plugin.manager.writer.put_item.assert_not_called()
        assert plugin._crash_retry_state_path is not None
        assert read_atr_crash_retry_state(plugin._crash_retry_state_path) == {
            report.nodeid: CrashRetryBudget(retries=1, retry_limit=plugin._flat_retry_limit)
        }

    @pytest.mark.parametrize("crashed_replacement", [False, True])
    def test_automation_exclusions_only_require_crashed_worker_acknowledgement(self, crashed_replacement: bool) -> None:
        plugin = self._build_plugin(atr=True)
        report = self._make_report(plugin)
        replacement = Mock(workerinput={})
        plugin.pytest_configure_node(replacement)
        if crashed_replacement:
            report.node = replacement
        sched = Mock()
        try:
            plugin.pytest_handlecrashitem(report.nodeid, report, sched)
            assert sched.mark_test_pending.call_count == int(not crashed_replacement)
            assert report.outcome == ("failed" if crashed_replacement else "rerun")
        finally:
            plugin.pytest_sessionfinish()

    def test_automation_exclusions_unknown_worker_is_not_requeued(self) -> None:
        plugin = self._build_plugin(atr=True)
        report = self._make_report(plugin)
        del report.node
        sched = Mock()
        try:
            plugin.pytest_handlecrashitem(report.nodeid, report, sched)
            sched.mark_test_pending.assert_not_called()
            assert report.outcome == "failed"
        finally:
            plugin.pytest_sessionfinish()

    def test_does_not_requeue_when_budget_handoff_fails(self) -> None:
        plugin = self._build_plugin(atr=True)
        report = self._make_report(plugin)
        sched = Mock()

        with patch.object(plugin, "_write_crash_retry_state", side_effect=OSError):
            plugin.pytest_handlecrashitem(report.nodeid, report, sched)

        sched.mark_test_pending.assert_not_called()
        assert report.outcome == "failed"
        assert plugin._remaining_session_retries == 1000

    @pytest.mark.parametrize("feature", ["efd", "test_management"])
    def test_does_not_requeue_when_worker_policy_is_ambiguous(self, feature: str) -> None:
        plugin = self._build_plugin(atr=True, **{feature: True})
        report = self._make_report(plugin)
        sched = Mock()

        plugin.pytest_handlecrashitem(report.nodeid, report, sched)

        sched.mark_test_pending.assert_not_called()
        assert report.outcome == "failed"

    def test_honors_flat_per_test_limit(self) -> None:
        plugin = self._build_plugin(atr=True)
        plugin._flat_retry_limit = 2
        sched = Mock()
        nodeid = "test_foo.py::test_a"

        for expected_retry_number in (1, 2):
            report = self._make_report(plugin, nodeid)
            plugin.pytest_runtest_logstart(nodeid, None)
            plugin.pytest_handlecrashitem(nodeid, report, sched)
            assert dict(report.user_properties)["dd_retry_number"] == expected_retry_number

        final_report = self._make_report(plugin, nodeid)
        plugin.pytest_runtest_logstart(nodeid, None)
        plugin.pytest_handlecrashitem(nodeid, final_report, sched)

        assert sched.mark_test_pending.call_count == 2
        assert final_report.outcome == "failed"

    def test_caches_dynamic_limit_from_first_crash(self) -> None:
        plugin = self._build_plugin(atr=True, dynamic=True)
        nodeid = "test_foo.py::test_a"

        with patch("ddtrace.testing.internal.pytest._xdist.time.monotonic", side_effect=[100.0, 106.0]):
            plugin.pytest_runtest_logstart(nodeid, None)
            plugin.pytest_handlecrashitem(nodeid, self._make_report(plugin, nodeid), Mock())

        assert plugin._crash_retry_limits[nodeid] == 5
        assert plugin._crash_retry_state_path is not None
        assert read_atr_crash_retry_state(plugin._crash_retry_state_path)[nodeid] == CrashRetryBudget(1, 5)

    def test_honors_atr_session_limit(self) -> None:
        with patch.dict(os.environ, {"DD_CIVISIBILITY_TOTAL_FLAKY_RETRY_COUNT": "1"}):
            plugin = self._build_plugin(atr=True)
        sched = Mock()

        plugin.pytest_handlecrashitem("test_a.py::test_a", self._make_report(plugin, "test_a.py::test_a"), sched)
        second_report = self._make_report(plugin, "test_b.py::test_b")
        plugin.pytest_handlecrashitem(second_report.nodeid, second_report, sched)

        sched.mark_test_pending.assert_called_once_with("test_a.py::test_a")
        assert second_report.outcome == "failed"

    def test_does_not_requeue_after_in_worker_atr_attempt(self) -> None:
        plugin = self._build_plugin(atr=True)
        nodeid = "test_foo.py::test_mixed"
        retry_report = self._make_report(plugin, nodeid)
        retry_report.outcome = "rerun"
        retry_report.user_properties = [
            ("dd_retry_outcome", "failed"),
            ("dd_retry_reason", "Auto Test Retries"),
        ]
        plugin.pytest_runtest_logreport(retry_report)
        crash_report = self._make_report(plugin, nodeid)
        sched = Mock()

        plugin.pytest_handlecrashitem(nodeid, crash_report, sched)

        sched.mark_test_pending.assert_not_called()
        assert crash_report.outcome == "failed"

    def test_normal_completion_discards_per_test_state(self) -> None:
        plugin = self._build_plugin(atr=True)
        nodeid = "test_foo.py::test_a"
        plugin._start_times[nodeid] = 1.0
        plugin._crash_retry_counts[nodeid] = 1
        plugin._crash_retry_limits[nodeid] = 5
        plugin._worker_retried_nodeids.add(nodeid)

        plugin.pytest_runtest_logfinish(nodeid, None)

        assert nodeid not in plugin._start_times
        assert nodeid not in plugin._crash_retry_counts
        assert nodeid not in plugin._crash_retry_limits
        assert nodeid not in plugin._worker_retried_nodeids


class TestOutcomeProcessing:
    """Test test outcome processing methods."""

    def test_passing_makereport_does_not_store_report(self) -> None:
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)
        item = pytest_item_mock("test_id").build()
        call = Mock(when="call", excinfo=None)
        report = test_report(nodeid="test_id", outcome="passed", when="call")
        outcome = Mock()
        outcome.get_result.return_value = report

        generator = plugin.pytest_runtest_makereport(item, call)
        next(generator)
        with pytest.raises(StopIteration):
            generator.send(outcome)

        assert plugin.reports_by_nodeid == {}
        assert plugin.excinfo_by_report == {}
        assert plugin.outcomes_by_nodeid == {}
        assert plugin._get_test_outcome("test_id") == (TestStatus.PASS, {})

    def test_passing_makereport_can_store_report_when_optimization_disabled(self) -> None:
        mock_manager = session_manager_mock().build_mock()
        with patch.dict(os.environ, {"_DD_CIVISIBILITY_PYTEST_STORE_PASSING_REPORTS": "true"}):
            plugin = TestOptPlugin(session_manager=mock_manager)
        item = pytest_item_mock("test_id").build()
        call = Mock(when="call", excinfo=None)
        report = test_report(nodeid="test_id", outcome="passed", when="call")
        outcome = Mock()
        outcome.get_result.return_value = report

        generator = plugin.pytest_runtest_makereport(item, call)
        next(generator)
        with pytest.raises(StopIteration):
            generator.send(outcome)

        assert plugin.reports_by_nodeid["test_id"] == {"call": report}
        assert plugin.excinfo_by_report == {report: None}
        assert plugin.outcomes_by_nodeid == {}
        assert plugin._get_test_outcome("test_id") == (TestStatus.PASS, {})

    def test_failing_makereport_stores_aggregate_outcome(self) -> None:
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)
        item = pytest_item_mock("test_id").build()
        excinfo = Mock()
        excinfo.type = ValueError
        excinfo.value = ValueError("boom")
        excinfo.tb = None
        call = Mock(when="call", excinfo=excinfo)
        report = test_report(nodeid="test_id", outcome="failed", when="call")
        outcome = Mock()
        outcome.get_result.return_value = report

        generator = plugin.pytest_runtest_makereport(item, call)
        next(generator)
        with pytest.raises(StopIteration):
            generator.send(outcome)

        status, tags = plugin._get_test_outcome("test_id")
        assert status == TestStatus.FAIL
        assert tags[TestTag.ERROR_TYPE] == "builtins.ValueError"
        assert tags[TestTag.ERROR_MESSAGE] == "boom"
        assert plugin.reports_by_nodeid == {}
        assert plugin.excinfo_by_report == {}
        assert plugin.outcomes_by_nodeid == {}

    def test_later_passing_call_report_clears_external_retry_failure(self) -> None:
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)
        item = pytest_item_mock("test_id").build()
        excinfo = Mock()
        excinfo.type = ValueError
        excinfo.value = ValueError("first attempt failed")
        excinfo.tb = None

        for call, report in (
            (Mock(when="call", excinfo=excinfo), test_report(nodeid="test_id", outcome="failed", when="call")),
            (Mock(when="call", excinfo=None), test_report(nodeid="test_id", outcome="passed", when="call")),
        ):
            outcome = Mock()
            outcome.get_result.return_value = report
            generator = plugin.pytest_runtest_makereport(item, call)
            next(generator)
            with pytest.raises(StopIteration):
                generator.send(outcome)

        assert plugin.outcomes_by_nodeid == {}
        assert plugin._get_test_outcome("test_id") == (TestStatus.PASS, {})

    def test_get_test_outcome_pass(self) -> None:
        """Test _get_test_outcome for passing test."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Set up reports for a passing test
        setup_report = test_report(outcome="passed")

        call_report = test_report(outcome="passed")

        teardown_report = test_report(outcome="passed")

        plugin.reports_by_nodeid["test_id"] = {
            "setup": setup_report,
            "call": call_report,
            "teardown": teardown_report,
        }

        plugin.excinfo_by_report = {
            setup_report: None,
            call_report: None,
            teardown_report: None,
        }

        status, tags = plugin._get_test_outcome("test_id")

        assert status == TestStatus.PASS
        assert tags == {}

    def test_get_test_outcome_fail(self) -> None:
        """Test _get_test_outcome for failing test."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Set up reports for a failing test
        setup_report = test_report(outcome="passed")

        call_report = test_report(outcome="failed")

        plugin.reports_by_nodeid["test_id"] = {
            "setup": setup_report,
            "call": call_report,
        }

        # Mock exception info
        mock_excinfo = Mock()
        mock_excinfo.type = ValueError
        mock_excinfo.value = ValueError("test failed")
        mock_excinfo.tb = None

        plugin.excinfo_by_report = {
            setup_report: None,
            call_report: mock_excinfo,
        }

        status, tags = plugin._get_test_outcome("test_id")

        assert status == TestStatus.FAIL
        assert "error.type" in tags
        assert "error.message" in tags

    def test_get_test_outcome_skip_with_reason(self) -> None:
        """Test _get_test_outcome for skipped test with reason."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Set up reports for a skipped test
        setup_report = test_report(outcome="skipped")

        plugin.reports_by_nodeid["test_id"] = {
            "setup": setup_report,
        }

        # Mock exception info with skip reason
        mock_excinfo = Mock()
        mock_excinfo.value = "Test skipped because X"

        plugin.excinfo_by_report = {
            setup_report: mock_excinfo,
        }

        status, tags = plugin._get_test_outcome("test_id")

        assert status == TestStatus.SKIP
        assert tags[TestTag.SKIP_REASON] == "Test skipped because X"

    def test_get_test_outcome_skip_no_reason(self) -> None:
        """Test _get_test_outcome for skipped test without excinfo."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Set up reports for a skipped test
        setup_report = test_report(outcome="skipped")

        plugin.reports_by_nodeid["test_id"] = {
            "setup": setup_report,
        }

        plugin.excinfo_by_report = {
            setup_report: None,
        }

        status, tags = plugin._get_test_outcome("test_id")

        assert status == TestStatus.SKIP
        assert tags[TestTag.SKIP_REASON] == "Unknown skip reason"

    def test_get_test_outcome_teardown_failure_overrides_skip(self) -> None:
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        setup_report = test_report(outcome="skipped", when="setup")
        teardown_report = test_report(outcome="failed", when="teardown")
        excinfo = Mock()
        excinfo.type = RuntimeError
        excinfo.value = RuntimeError("teardown failed")
        excinfo.tb = None

        plugin.reports_by_nodeid["test_id"] = {
            "setup": setup_report,
            "teardown": teardown_report,
        }
        plugin.excinfo_by_report = {
            setup_report: None,
            teardown_report: excinfo,
        }

        status, tags = plugin._get_test_outcome("test_id")

        assert status == TestStatus.FAIL
        assert tags[TestTag.ERROR_TYPE] == "builtins.RuntimeError"
        assert tags[TestTag.ERROR_MESSAGE] == "teardown failed"

    def test_get_test_outcome_xfail_call(self) -> None:
        """Test _get_test_outcome for xfail test."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Set up reports for a failing test
        setup_report = test_report(outcome="passed")
        call_report = test_report(outcome="skipped", wasxfail="reason: no fun")
        teardown_report = test_report(outcome="passed")

        plugin.reports_by_nodeid["test_id"] = {
            "setup": setup_report,
            "call": call_report,
            "teardown": teardown_report,
        }

        # Mock exception info
        mock_excinfo = Mock()
        mock_excinfo.type = ValueError
        mock_excinfo.value = ValueError("test failed")
        mock_excinfo.tb = None

        plugin.excinfo_by_report = {
            setup_report: None,
            call_report: mock_excinfo,
        }

        status, tags = plugin._get_test_outcome("test_id")

        assert status == TestStatus.SKIP
        assert tags[TestTag.XFAIL_REASON] == "reason: no fun"
        assert tags[TestTag.TEST_RESULT] == "xfail"

    def test_get_test_outcome_xpass_call(self) -> None:
        """Test _get_test_outcome for xpass test."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Set up reports for a failing test
        setup_report = test_report(outcome="passed")
        call_report = test_report(outcome="passed", wasxfail="reason: no fun")
        teardown_report = test_report(outcome="passed")

        plugin.reports_by_nodeid["test_id"] = {
            "setup": setup_report,
            "call": call_report,
            "teardown": teardown_report,
        }

        # Mock exception info
        mock_excinfo = Mock()
        mock_excinfo.type = ValueError
        mock_excinfo.value = ValueError("test failed")
        mock_excinfo.tb = None

        plugin.excinfo_by_report = {
            setup_report: None,
            call_report: mock_excinfo,
        }

        status, tags = plugin._get_test_outcome("test_id")

        assert status == TestStatus.PASS
        assert tags[TestTag.XFAIL_REASON] == "reason: no fun"
        assert tags[TestTag.TEST_RESULT] == "xpass"

    def test_get_test_outcome_xfail_setup(self) -> None:
        """Test _get_test_outcome for xfail test."""
        mock_manager = session_manager_mock().build_mock()
        plugin = TestOptPlugin(session_manager=mock_manager)

        # Set up reports for a failing test
        setup_report = test_report(outcome="skipped", wasxfail="reason: no fun")
        teardown_report = test_report(outcome="passed")

        plugin.reports_by_nodeid["test_id"] = {
            "setup": setup_report,
            "teardown": teardown_report,
        }

        plugin.excinfo_by_report = {}

        status, tags = plugin._get_test_outcome("test_id")

        assert status == TestStatus.SKIP
        assert tags[TestTag.XFAIL_REASON] == "reason: no fun"
        assert tags[TestTag.TEST_RESULT] == "xfail"


class TestRetryReportsTeardownTracking:
    """Regression tests: teardown outcomes must be tracked in reports_by_outcome during retries.

    Root cause of the IndexError in make_final_report: _get_test_outcome considers all three phases
    (setup, call, teardown) when determining the test_run status. A teardown failure makes the
    test_run FAIL. But reports_by_outcome only tracked setup/call outcomes — teardown was not logged
    during retries to avoid confusing other pytest plugins. So "failed" was never recorded in
    reports_by_outcome, causing reports_by_outcome["failed"][0] to raise IndexError.

    The fix: track_report_outcome records teardown outcomes in reports_by_outcome without logging
    them to pytest, keeping both systems in sync.
    """

    def test_track_report_records_outcome(self) -> None:
        """track_report should record a report's outcome in reports_by_outcome."""
        from ddtrace.testing.internal.pytest.plugin import RetryReports

        retry_reports = RetryReports()
        teardown = test_report(outcome="failed", longrepr="Error during teardown", when="teardown")

        retry_reports.track_report(teardown)

        assert len(retry_reports.reports_by_outcome["failed"]) == 1
        assert retry_reports.reports_by_outcome["failed"][0] is teardown

    def test_make_final_report_with_teardown_failure(self) -> None:
        """Regression: make_final_report should find the teardown report when final status is FAIL.

        When teardown fails, _get_test_outcome returns FAIL, the retry handler returns FAIL, and
        make_final_report needs "failed" in reports_by_outcome. With teardown tracking, it finds it.
        """
        from ddtrace.testing.internal.pytest.plugin import RetryReports

        retry_reports = RetryReports()

        # Simulate the retry path: setup and call pass, teardown fails.
        setup = test_report(outcome="passed", when="setup")
        call = test_report(outcome="passed", when="call")
        call.user_properties = [("dd_retry_outcome", "passed")]
        teardown = test_report(outcome="failed", longrepr="Error during teardown", when="teardown")

        retry_reports.track_report(setup)
        retry_reports.track_report(call)
        retry_reports.track_report(teardown)

        test_ref = TestDataFactory.create_test_ref()
        test = mock_test(test_ref)
        item = pytest_item_mock("test_module/test_suite.py::test_function").build()

        final_report = retry_reports.make_final_report(test, item, TestStatus.FAIL)

        assert final_report.outcome == "failed"
        assert final_report.longrepr == "Error during teardown"

    def test_make_final_report_without_teardown_tracking_hits_index_error(self) -> None:
        """Without teardown tracking, make_final_report falls into the IndexError branch.

        This reproduces the original bug: only setup/call are tracked, teardown is not.
        The retry handler returns FAIL (from teardown), but "failed" is missing from
        reports_by_outcome, so make_final_report produces a degraded report with longrepr=None.
        """
        from ddtrace.testing.internal.pytest.plugin import RetryReports

        retry_reports = RetryReports()

        setup = test_report(outcome="passed", when="setup")
        call = test_report(outcome="passed", when="call")
        call.user_properties = [("dd_retry_outcome", "passed")]

        retry_reports.track_report(setup)
        retry_reports.track_report(call)
        # Teardown NOT tracked — pre-fix behavior.

        test_ref = TestDataFactory.create_test_ref()
        test = mock_test(test_ref)
        item = pytest_item_mock("test_module/test_suite.py::test_function").build()

        final_report = retry_reports.make_final_report(test, item, TestStatus.FAIL)

        # Degraded report — the bug's symptom.
        assert final_report.outcome == "failed"
        assert final_report.longrepr is None


@pytest.mark.parametrize("excluded", [True, False])
def test_automation_exclusions_legacy_external_lifecycle(monkeypatch: pytest.MonkeyPatch, excluded: bool) -> None:
    from ddtrace.testing.internal.pytest.plugin import _ExcludedTestProtocolWrapper

    item = pytest_item_mock("test_foo.py::test_excluded").build()
    item.get_closest_marker.return_value = pytest.mark.dd_no_auto_retry.mark if excluded else None
    main_plugin = Mock()
    lifecycle: list[str] = []

    def protocol(plugin, item, nextitem):
        assert plugin is main_plugin
        lifecycle.append("start")
        yield
        lifecycle.append("finish")

    monkeypatch.setattr(TestOptPlugin, "pytest_runtest_protocol", protocol, raising=False)
    wrapper = _ExcludedTestProtocolWrapper(main_plugin).pytest_runtest_protocol(item, None)
    next(wrapper)
    assert lifecycle == (["start"] if excluded else [])
    with pytest.raises(StopIteration):
        next(wrapper)
    assert lifecycle == (["start", "finish"] if excluded else [])


@pytest.mark.parametrize("shared", [False, True])
def test_automation_exclusions_unshared_crash_ledger(tmp_path: Path, shared: bool) -> None:
    manager = session_manager_mock().build_mock()
    manager.collected_tests = set()
    plugin = TestOptPlugin(session_manager=manager)
    ledger_dir = tmp_path if shared else tmp_path / "controller-only"
    plugin.xdist_atr_crash_state_path = ledger_dir / "crash_retries.json"
    plugin.xdist_atr_collection_ready_path = tmp_path / "worker-ready"
    item = pytest_item_mock("test_suite.py::test_excluded").build()
    item.get_closest_marker.return_value = pytest.mark.dd_no_auto_retry.mark
    session = Mock(items=[item])

    plugin.pytest_collection_finish(session)

    manager.finish_collection.assert_called_once()
    assert item_to_test_ref(item) in manager.collected_tests
    assert plugin.xdist_atr_collection_ready_path.is_file() is shared


@pytest.mark.parametrize("popen,via,shared", [(True, None, True), (False, None, False), (True, "ssh-gateway", False)])
def test_automation_exclusions_remote_crash_fallback(popen: bool, via: t.Optional[str], shared: bool) -> None:
    from types import SimpleNamespace

    plugin = TestXdistCrashRequeue._build_plugin(atr=True)
    node = Mock(workerinput={})
    node.gateway.spec = SimpleNamespace(popen=popen, via=via)
    plugin.pytest_configure_node(node)
    if shared and (ready_path := node.workerinput.get("dd_atr_crash_collection_ready")):
        Path(ready_path).touch()
    report = TestXdistCrashRequeue._make_report(plugin, "test_remote.py::test_excluded")
    report.node = node
    sched = Mock()
    budget = plugin._remaining_session_retries
    try:
        # No shared marker can reach the controller when the worker's filesystem is isolated.
        plugin.pytest_handlecrashitem(report.nodeid, report, sched)

        assert sched.mark_test_pending.call_count == int(shared)
        assert report.outcome == ("rerun" if shared else "failed")
        assert plugin._remaining_session_retries == budget - int(shared)
    finally:
        plugin.pytest_sessionfinish()


@pytest.mark.parametrize("consumer", ["module", "source"])
@pytest.mark.parametrize("root_is_alias", [False, True])
def test_checkout_symlink_paths(tmp_path: Path, consumer: str, root_is_alias: bool) -> None:
    from ddtrace.testing.internal.pytest.plugin import _get_relative_module_path_from_item

    checkout = tmp_path / "checkout"
    (checkout / "tests").mkdir(parents=True)
    (checkout / "tests/test_example.py").write_text("def test_example(): pass\n")
    alias = tmp_path / "workspace"
    alias.symlink_to(checkout, target_is_directory=True)
    workspace = alias if root_is_alias else checkout
    item = Mock(spec=["path", "reportinfo"])
    item.path = (checkout if root_is_alias else alias) / "tests/test_example.py"
    item.reportinfo.return_value = (str(item.path), 7, "test_example")

    if consumer == "module":
        assert _get_relative_module_path_from_item(item, workspace) == Path("tests")
    else:
        with patch("ddtrace.testing.internal.pytest.plugin._get_source_lines", return_value=(7, 8)):
            assert _get_test_location_info(item, workspace) == ("tests/test_example.py", 7, 8)


@pytest.mark.parametrize("consumer", ["module", "source"])
def test_checkout_paths_keep_lexical_fast_path(tmp_path: Path, consumer: str) -> None:
    from ddtrace.testing.internal.pytest.plugin import _get_relative_module_path_from_item

    item = Mock(spec=["path", "reportinfo"])
    item.path = tmp_path / "tests/test_example.py"
    with patch.object(Path, "resolve", side_effect=AssertionError("unexpected filesystem lookup")):
        if consumer == "module":
            assert _get_relative_module_path_from_item(item, tmp_path) == Path("tests")
        else:
            with patch("ddtrace.testing.internal.pytest.plugin._get_source_lines", return_value=(7, 8)):
                assert _get_test_location_info(item, tmp_path) == ("tests/test_example.py", 7, 8)


@pytest.mark.parametrize("consumer", ["module", "source"])
def test_checkout_symlink_outside_root(tmp_path: Path, consumer: str) -> None:
    from ddtrace.testing.internal.pytest.plugin import _get_relative_module_path_from_item

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    alias = tmp_path / "workspace"
    alias.symlink_to(outside, target_is_directory=True)
    item = Mock(spec=["path", "reportinfo"])
    item.path = alias / "test_example.py"
    item.reportinfo.return_value = (str(item.path), 7, "test_example")
    if consumer == "module":
        assert _get_relative_module_path_from_item(item, checkout) == alias
    else:
        assert _get_test_location_info(item, checkout) == (str(item.path), 7, 0)
