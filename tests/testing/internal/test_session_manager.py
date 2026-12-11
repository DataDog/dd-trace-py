from contextlib import contextmanager
from contextlib import nullcontext
from dataclasses import replace
import os
from pathlib import Path
import subprocess
import sys
import typing as t
from unittest.mock import Mock
from unittest.mock import call
from unittest.mock import patch

import pytest

from ddtrace.testing.internal.ci import CITag
from ddtrace.testing.internal.constants import ITRSkippingLevel
from ddtrace.testing.internal.session_manager import SessionManager
from ddtrace.testing.internal.settings_data import AutoTestRetriesSettings
from ddtrace.testing.internal.settings_data import EarlyFlakeDetectionSettings
from ddtrace.testing.internal.settings_data import Settings
from ddtrace.testing.internal.settings_data import TestManagementSettings
from ddtrace.testing.internal.settings_data import TestProperties
from ddtrace.testing.internal.test_data import ModuleRef
from ddtrace.testing.internal.test_data import SuiteRef
from ddtrace.testing.internal.test_data import TestRef
from ddtrace.testing.internal.test_data import TestSession
from tests.testing.mocks import MockDefaults
from tests.testing.mocks import mock_api_client_settings
from tests.testing.mocks import mock_test_environment
from tests.testing.mocks import session_manager_mock
from tests.testing.mocks import setup_standard_mocks


class TestSessionManagerIsSkippableTest:
    """Test the new is_skippable_test method in SessionManager."""

    def setup_method(self) -> None:
        """Set up test environment and mocks."""
        self.test_env = MockDefaults.test_environment()

    def test_skipping_disabled_returns_false(self) -> None:
        """Test that is_skippable_test returns False when skipping is disabled."""
        # Create test references
        module_ref = ModuleRef("test_module")
        suite_ref = SuiteRef(module_ref, "test_suite.py")
        test_ref = TestRef(suite_ref, "test_function")

        # Create session manager with skipping disabled
        session_manager = (
            session_manager_mock()
            .with_skipping_enabled(False)
            .with_skippable_items({test_ref})  # Even if test is in skippable_items
            .build_real_with_mocks(self.test_env)
        )

        # Should return False because skipping is disabled
        assert session_manager.is_skippable_test(test_ref) is False

    def test_test_in_skippable_items_returns_true(self) -> None:
        """Test that is_skippable_test returns True when test is in skippable_items."""
        # Create test references
        module_ref = ModuleRef("test_module")
        suite_ref = SuiteRef(module_ref, "test_suite.py")
        test_ref = TestRef(suite_ref, "test_function")

        # Create session manager with test in skippable_items
        session_manager = (
            session_manager_mock()
            .with_skipping_enabled(True)
            .with_skippable_items({test_ref})
            .build_real_with_mocks(self.test_env)
        )

        # Should return True because test is in skippable_items
        assert session_manager.is_skippable_test(test_ref) is True

    def test_suite_in_skippable_items_returns_true(self) -> None:
        """Test that is_skippable_test returns True when test's suite is in skippable_items."""
        # Create test references
        module_ref = ModuleRef("test_module")
        suite_ref = SuiteRef(module_ref, "test_suite.py")
        test_ref = TestRef(suite_ref, "test_function")

        # Create session manager with suite in skippable_items (but not the individual test)
        session_manager = (
            session_manager_mock()
            .with_skipping_enabled(True)
            .with_skippable_items({suite_ref})
            .build_real_with_mocks(self.test_env)
        )

        # Should return True because test's suite is in skippable_items
        assert session_manager.is_skippable_test(test_ref) is True

    def test_both_test_and_suite_in_skippable_items_returns_true(self) -> None:
        """Test that is_skippable_test returns True when both test and suite are in skippable_items."""
        # Create test references
        module_ref = ModuleRef("test_module")
        suite_ref = SuiteRef(module_ref, "test_suite.py")
        test_ref = TestRef(suite_ref, "test_function")

        # Create session manager with both test and suite in skippable_items
        session_manager = (
            session_manager_mock()
            .with_skipping_enabled(True)
            .with_skippable_items({test_ref, suite_ref})
            .build_real_with_mocks(self.test_env)
        )

        # Should return True
        assert session_manager.is_skippable_test(test_ref) is True

    def test_neither_test_nor_suite_in_skippable_items_returns_false(self) -> None:
        """Test that is_skippable_test returns False when neither test nor suite is in skippable_items."""
        # Create test references
        module_ref = ModuleRef("test_module")
        suite_ref = SuiteRef(module_ref, "test_suite.py")
        test_ref = TestRef(suite_ref, "test_function")

        # Create different test/suite that are not the ones we're testing
        other_module_ref = ModuleRef("other_module")
        other_suite_ref = SuiteRef(other_module_ref, "other_suite.py")
        other_test_ref = TestRef(other_suite_ref, "other_function")

        # Create session manager with different test/suite in skippable_items
        session_manager = (
            session_manager_mock()
            .with_skipping_enabled(True)
            .with_skippable_items({other_test_ref, other_suite_ref})
            .build_real_with_mocks(self.test_env)
        )

        # Should return False because neither our test nor suite is in skippable_items
        assert session_manager.is_skippable_test(test_ref) is False

    def test_empty_skippable_items_returns_false(self) -> None:
        """Test that is_skippable_test returns False when skippable_items is empty."""
        # Create test references
        module_ref = ModuleRef("test_module")
        suite_ref = SuiteRef(module_ref, "test_suite.py")
        test_ref = TestRef(suite_ref, "test_function")

        # Create session manager with empty skippable_items
        session_manager = (
            session_manager_mock()
            .with_skipping_enabled(True)
            .with_skippable_items(set())
            .build_real_with_mocks(self.test_env)
        )

        # Should return False because skippable_items is empty
        assert session_manager.is_skippable_test(test_ref) is False

    def test_different_test_same_suite_name_different_module(self) -> None:
        """Test that suite matching is exact (including module)."""
        # Create test references
        module_ref1 = ModuleRef("module1")
        module_ref2 = ModuleRef("module2")
        suite_ref1 = SuiteRef(module_ref1, "test_suite.py")
        suite_ref2 = SuiteRef(module_ref2, "test_suite.py")  # Same suite name, different module
        test_ref = TestRef(suite_ref1, "test_function")

        # Create session manager with suite from different module in skippable_items
        session_manager = (
            session_manager_mock()
            .with_skipping_enabled(True)
            .with_skippable_items({suite_ref2})  # Different module, same suite name
            .build_real_with_mocks(self.test_env)
        )

        # Should return False because the suite is from a different module
        assert session_manager.is_skippable_test(test_ref) is False

    def test_multiple_tests_same_skippable_suite(self) -> None:
        """Test that multiple tests from the same skippable suite are all skippable."""
        # Create test references
        module_ref = ModuleRef("test_module")
        suite_ref = SuiteRef(module_ref, "test_suite.py")
        test_ref1 = TestRef(suite_ref, "test_function1")
        test_ref2 = TestRef(suite_ref, "test_function2")
        test_ref3 = TestRef(suite_ref, "test_function3")

        # Create session manager with suite in skippable_items
        session_manager = (
            session_manager_mock()
            .with_skipping_enabled(True)
            .with_skippable_items({suite_ref})
            .build_real_with_mocks(self.test_env)
        )

        # All tests from the same suite should be skippable
        assert session_manager.is_skippable_test(test_ref1) is True
        assert session_manager.is_skippable_test(test_ref2) is True
        assert session_manager.is_skippable_test(test_ref3) is True

    def test_api_empty_name_module_does_not_match_real_module(self) -> None:
        """API returns ModuleRef('.') (EMPTY_NAME) but local item has a real directory module.

        When test.bundle is absent the API stores module=EMPTY_NAME. This must NOT
        match a local TestRef with a real module name — otherwise tests in different
        directories with the same filename would be incorrectly skipped.
        """
        from ddtrace.testing.internal.constants import EMPTY_NAME

        api_suite = SuiteRef(ModuleRef(EMPTY_NAME), "test_outcomes.py")
        api_test_ref = TestRef(api_suite, "test_function")

        local_suite = SuiteRef(ModuleRef("tests.subdir"), "test_outcomes.py")
        local_test_ref = TestRef(local_suite, "test_function")

        session_manager = (
            session_manager_mock()
            .with_skipping_enabled(True)
            .with_skippable_items({api_test_ref})
            .build_real_with_mocks(self.test_env)
        )

        assert session_manager.is_skippable_test(local_test_ref) is False


class TestSessionManagerITRCorrelationId:
    def test_session_manager_propagates_itr_correlation_id_to_session(self) -> None:
        session_manager = (
            session_manager_mock()
            .with_settings(MockDefaults.settings(itr_enabled=True, skipping_enabled=True))
            .with_itr_correlation_id("itr-correlation-id")
            .build_real_with_mocks(MockDefaults.test_environment())
        )

        assert session_manager.itr_correlation_id == "itr-correlation-id"
        assert session_manager.session.itr_correlation_id == "itr-correlation-id"


class TestSessionManagerIsSkippableSuitePath:
    """Test is_skippable_suite_path, including the EMPTY_NAME module fallback."""

    def setup_method(self) -> None:
        self.test_env = MockDefaults.test_environment()

    def test_suite_path_matches_exact_module(self, tmp_path: pytest.fixture) -> None:
        """is_skippable_suite_path matches when SuiteRef has the real directory module."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        suite_file = workspace / "tests" / "test_foo.py"
        suite_file.parent.mkdir(parents=True)
        suite_file.touch()

        suite_ref = SuiteRef(ModuleRef("tests"), "test_foo.py")
        session_manager = (
            session_manager_mock()
            .with_skipping_enabled(True)
            .with_workspace_path(str(workspace))
            .with_itr_skipping_level(ITRSkippingLevel.SUITE)
            .with_skippable_items({suite_ref})
            .build_real_with_mocks(self.test_env)
        )

        assert session_manager.is_skippable_suite_path(suite_file) is True

    def test_suite_path_empty_name_module_does_not_match_real_module(self, tmp_path: pytest.fixture) -> None:
        """API returns module=EMPTY_NAME; is_skippable_suite_path must NOT match a file in a real subdirectory.

        Without a module discriminator (test.bundle absent) we cannot tell which directory
        the suite belongs to, so we must not skip to avoid cross-directory false positives.
        """
        from ddtrace.testing.internal.constants import EMPTY_NAME

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        suite_file = workspace / "tests" / "test_foo.py"
        suite_file.parent.mkdir(parents=True)
        suite_file.touch()

        api_suite_ref = SuiteRef(ModuleRef(EMPTY_NAME), "test_foo.py")
        session_manager = (
            session_manager_mock()
            .with_skipping_enabled(True)
            .with_workspace_path(str(workspace))
            .with_itr_skipping_level(ITRSkippingLevel.SUITE)
            .with_skippable_items({api_suite_ref})
            .build_real_with_mocks(self.test_env)
        )

        assert session_manager.is_skippable_suite_path(suite_file) is False

    def test_suite_path_no_match_different_name(self, tmp_path: pytest.fixture) -> None:
        """is_skippable_suite_path returns False when the suite filename is different."""
        from ddtrace.testing.internal.constants import EMPTY_NAME

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        suite_file = workspace / "tests" / "test_foo.py"
        suite_file.parent.mkdir(parents=True)
        suite_file.touch()

        api_suite_ref = SuiteRef(ModuleRef(EMPTY_NAME), "test_bar.py")
        session_manager = (
            session_manager_mock()
            .with_skipping_enabled(True)
            .with_workspace_path(str(workspace))
            .with_itr_skipping_level(ITRSkippingLevel.SUITE)
            .with_skippable_items({api_suite_ref})
            .build_real_with_mocks(self.test_env)
        )

        assert session_manager.is_skippable_suite_path(suite_file) is False

    def test_suite_path_skipping_disabled(self, tmp_path: pytest.fixture) -> None:
        """is_skippable_suite_path always returns False when skipping is disabled."""
        from ddtrace.testing.internal.constants import EMPTY_NAME

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        suite_file = workspace / "test_foo.py"
        suite_file.touch()

        api_suite_ref = SuiteRef(ModuleRef(EMPTY_NAME), "test_foo.py")
        session_manager = (
            session_manager_mock()
            .with_skipping_enabled(False)
            .with_workspace_path(str(workspace))
            .with_itr_skipping_level(ITRSkippingLevel.SUITE)
            .with_skippable_items({api_suite_ref})
            .build_real_with_mocks(self.test_env)
        )

        assert session_manager.is_skippable_suite_path(suite_file) is False

    def test_suite_path_test_level_mode_returns_false(self, tmp_path: pytest.fixture) -> None:
        """is_skippable_suite_path returns False in TEST-level mode (skippable_items has TestRefs)."""
        from ddtrace.testing.internal.constants import EMPTY_NAME

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        suite_file = workspace / "test_foo.py"
        suite_file.touch()

        api_suite_ref = SuiteRef(ModuleRef(EMPTY_NAME), "test_foo.py")
        session_manager = (
            session_manager_mock()
            .with_skipping_enabled(True)
            .with_workspace_path(str(workspace))
            .with_itr_skipping_level(ITRSkippingLevel.TEST)
            .with_skippable_items({api_suite_ref})
            .build_real_with_mocks(self.test_env)
        )

        assert session_manager.is_skippable_suite_path(suite_file) is False

    def test_suite_path_not_skipped_when_atf_test_in_suite(self, tmp_path: pytest.fixture) -> None:
        """is_skippable_suite_path returns False when any test in the suite has attempt_to_fix=True."""
        from ddtrace.testing.internal.settings_data import TestProperties

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        suite_file = workspace / "tests" / "test_foo.py"
        suite_file.parent.mkdir(parents=True)
        suite_file.touch()

        suite_ref = SuiteRef(ModuleRef("tests"), "test_foo.py")
        atf_test_ref = TestRef(suite_ref, "test_fix_me")
        other_test_ref = TestRef(suite_ref, "test_normal")

        session_manager = (
            session_manager_mock()
            # test_management must be enabled so SessionManager actually loads test_properties
            .with_settings(MockDefaults.settings(skipping_enabled=True, test_management=True))
            .with_workspace_path(str(workspace))
            .with_itr_skipping_level(ITRSkippingLevel.SUITE)
            .with_skippable_items({suite_ref})
            .with_test_properties(
                {
                    atf_test_ref: TestProperties(attempt_to_fix=True),
                    other_test_ref: TestProperties(),
                }
            )
            .build_real_with_mocks(self.test_env)
        )

        assert session_manager.is_skippable_suite_path(suite_file) is False

    def test_suite_path_skippable_when_no_atf_test_in_suite(self, tmp_path: pytest.fixture) -> None:
        """is_skippable_suite_path returns True when no test in the suite has attempt_to_fix."""
        from ddtrace.testing.internal.settings_data import TestProperties

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        suite_file = workspace / "tests" / "test_foo.py"
        suite_file.parent.mkdir(parents=True)
        suite_file.touch()

        suite_ref = SuiteRef(ModuleRef("tests"), "test_foo.py")
        test_ref = TestRef(suite_ref, "test_normal")

        session_manager = (
            session_manager_mock()
            # test_management must be enabled so SessionManager actually loads test_properties
            .with_settings(MockDefaults.settings(skipping_enabled=True, test_management=True))
            .with_workspace_path(str(workspace))
            .with_itr_skipping_level(ITRSkippingLevel.SUITE)
            .with_skippable_items({suite_ref})
            .with_test_properties({test_ref: TestProperties(quarantined=True)})
            .build_real_with_mocks(self.test_env)
        )

        assert session_manager.is_skippable_suite_path(suite_file) is True

    def test_suite_path_uses_root_path_over_workspace(self, tmp_path: pytest.fixture) -> None:
        """When root_path differs from workspace_path, the module is derived from root_path."""
        workspace = tmp_path / "workspace"
        rootdir = workspace / "tests"
        rootdir.mkdir(parents=True)
        suite_file = rootdir / "test_foo.py"
        suite_file.touch()

        # Backend reports module="" (rootdir-relative: file is at rootdir root)
        suite_ref_rootdir = SuiteRef(ModuleRef(""), "test_foo.py")

        session_manager = (
            session_manager_mock()
            .with_skipping_enabled(True)
            .with_workspace_path(str(workspace))
            .with_itr_skipping_level(ITRSkippingLevel.SUITE)
            .with_skippable_items({suite_ref_rootdir})
            .build_real_with_mocks(self.test_env)
        )

        # Without root_path: workspace-relative gives module="tests", no match
        assert session_manager.is_skippable_suite_path(suite_file) is False
        # With root_path=rootdir: rootdir-relative gives module="", matches
        assert session_manager.is_skippable_suite_path(suite_file, root_path=rootdir) is True


class TestSessionNameTest:
    def test_session_name_explicitly_from_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        env = {"DD_TEST_SESSION_NAME": "the_name", "DD_API_KEY": "somekey", "DD_CIVISIBILITY_AGENTLESS_ENABLED": "true"}
        monkeypatch.setattr(os, "environ", env)
        session_manager = session_manager_mock().with_env_tags({CITag.JOB_NAME: "the_job"}).build_real_with_mocks(env)

        expected_name = "the_name"
        assert session_manager._get_test_session_name() == expected_name
        assert session_manager.writer.metadata["*"]["test_session.name"] == expected_name

    def test_session_name_from_job_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        env = {"DD_API_KEY": "somekey", "DD_CIVISIBILITY_AGENTLESS_ENABLED": "true"}
        monkeypatch.setattr(os, "environ", env)
        session_manager = session_manager_mock().with_env_tags({CITag.JOB_NAME: "the_job"}).build_real_with_mocks(env)

        expected_name = "the_job-pytest"
        assert session_manager._get_test_session_name() == expected_name
        assert session_manager.writer.metadata["*"]["test_session.name"] == expected_name

    def test_session_name_from_test_command(self, monkeypatch: pytest.MonkeyPatch) -> None:
        env = {"DD_API_KEY": "somekey", "DD_CIVISIBILITY_AGENTLESS_ENABLED": "true"}
        monkeypatch.setattr(os, "environ", env)
        session_manager = session_manager_mock().with_env_tags({}).build_real_with_mocks(env)

        expected_name = "pytest"
        assert session_manager._get_test_session_name() == expected_name
        assert session_manager.writer.metadata["*"]["test_session.name"] == expected_name


class TestSessionManagerEnvVarOverrides:
    def setup_method(self) -> None:
        self.session = TestSession("pytest")
        self.session.set_attributes(
            test_command="pytest --ddtrace", test_framework="pytest", test_framework_version="9.0.0"
        )

    @contextmanager
    def mock_settings(self, **kwargs) -> t.Generator[Mock, None, None]:
        mock_client = mock_api_client_settings(**kwargs)
        with (
            patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client),
            setup_standard_mocks(),
        ):
            yield mock_client

    @pytest.mark.parametrize("env_var_value, expected_setting", [(None, True), ("true", True), ("false", False)])
    def test_session_manager_efd_kill_switch(self, monkeypatch, env_var_value, expected_setting):
        with self.mock_settings(efd_enabled=True):
            if env_var_value is not None:
                monkeypatch.setenv("DD_CIVISIBILITY_EARLY_FLAKE_DETECTION_ENABLED", env_var_value)
            session_manager = SessionManager(self.session)
            assert session_manager.settings.early_flake_detection.enabled is expected_setting

    @pytest.mark.parametrize("env_var_value, expected_setting", [(None, True), ("true", True), ("false", False)])
    def test_session_manager_atr_kill_switch(self, monkeypatch, env_var_value, expected_setting):
        with self.mock_settings(auto_retries_enabled=True):
            if env_var_value is not None:
                monkeypatch.setenv("DD_CIVISIBILITY_FLAKY_RETRY_ENABLED", env_var_value)
            session_manager = SessionManager(self.session)
            assert session_manager.settings.auto_test_retries.enabled is expected_setting

    @pytest.mark.parametrize("env_var_value, expected_setting", [(None, True), ("true", True), ("false", False)])
    def test_session_manager_itr_kill_switch(self, monkeypatch, env_var_value, expected_setting):
        with self.mock_settings(skipping_enabled=True, coverage_enabled=True, known_tests_enabled=True):
            if env_var_value is not None:
                monkeypatch.setenv("DD_CIVISIBILITY_ITR_ENABLED", env_var_value)
            session_manager = SessionManager(self.session)
            assert session_manager.settings.itr_enabled is expected_setting
            assert session_manager.settings.skipping_enabled is expected_setting
            assert session_manager.settings.coverage_enabled is expected_setting
            assert session_manager.settings.known_tests_enabled is True

    @pytest.mark.parametrize("require_git", [False, True])
    @pytest.mark.parametrize("itr_disabled", [False, True])
    @pytest.mark.parametrize(
        "override, backend_coverage, force_coverage, expected, expected_with_itr_disabled",
        [
            (None, False, False, False, False),
            (None, True, False, True, False),
            (None, False, True, True, True),
            ("true", False, False, True, True),
            ("0", True, False, False, False),
            ("false", True, True, False, False),
            ("invalid", True, False, True, False),
        ],
    )
    def test_session_manager_coverage_override(
        self,
        monkeypatch,
        override,
        backend_coverage,
        force_coverage,
        expected,
        expected_with_itr_disabled,
        itr_disabled,
        require_git,
    ):
        if override is not None:
            monkeypatch.setenv("DD_CIVISIBILITY_CODE_COVERAGE_ENABLED", override)
        if force_coverage:
            monkeypatch.setenv("_DD_CIVISIBILITY_ITR_FORCE_ENABLE_COVERAGE", "true")
        if itr_disabled:
            monkeypatch.setenv("DD_CIVISIBILITY_ITR_ENABLED", "false")

        with self.mock_settings(coverage_enabled=backend_coverage, skipping_enabled=True) as mock_client:
            if require_git:
                refreshed = mock_client.get_settings.return_value
                initial = replace(refreshed, require_git=True, coverage_enabled=not backend_coverage)
                mock_client.get_settings.side_effect = [initial, refreshed]
            session_manager = SessionManager(self.session)

        assert mock_client.get_settings.call_count == (2 if require_git else 1)
        assert session_manager.settings.coverage_enabled is (expected_with_itr_disabled if itr_disabled else expected)
        assert session_manager.settings.skipping_enabled is (not itr_disabled)
        assert mock_client.get_skippable_tests.call_count == (0 if itr_disabled else 1)

    @pytest.mark.parametrize("env_var_value, expected_setting", [(None, True), ("true", True), ("false", False)])
    def test_session_manager_test_management_kill_switch(self, monkeypatch, env_var_value, expected_setting):
        with self.mock_settings(test_management_enabled=True):
            if env_var_value is not None:
                monkeypatch.setenv("DD_TEST_MANAGEMENT_ENABLED", env_var_value)
            session_manager = SessionManager(self.session)
            assert session_manager.settings.test_management.enabled is expected_setting

    def test_session_manager_test_management_kill_switch_skips_properties_fetch(self, monkeypatch):
        mock_client = mock_api_client_settings(test_management_enabled=True)
        monkeypatch.setenv("DD_TEST_MANAGEMENT_ENABLED", "0")

        with patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client):
            with setup_standard_mocks():
                SessionManager(self.session)

        mock_client.get_test_management_properties.assert_not_called()

    @pytest.mark.parametrize("env_var_value, expected_setting", [(None, True), ("true", False), ("false", True)])
    def test_session_manager_skipping_kill_switch(self, monkeypatch, env_var_value, expected_setting):
        with self.mock_settings(skipping_enabled=True):
            if env_var_value is not None:
                monkeypatch.setenv("_DD_CIVISIBILITY_ITR_PREVENT_TEST_SKIPPING", env_var_value)
            session_manager = SessionManager(self.session)
            assert session_manager.settings.skipping_enabled is expected_setting

    @pytest.mark.parametrize("env_var_value, expected_setting", [(None, False), ("true", True), ("false", False)])
    def test_session_manager_force_coverage(self, monkeypatch, env_var_value, expected_setting):
        with self.mock_settings():
            if env_var_value is not None:
                monkeypatch.setenv("_DD_CIVISIBILITY_ITR_FORCE_ENABLE_COVERAGE", env_var_value)
            session_manager = SessionManager(self.session)
            assert session_manager.settings.coverage_enabled is expected_setting

    @pytest.mark.parametrize(
        "env_var, env_value, setting_attr, expected",
        [
            ("DD_CIVISIBILITY_CODE_COVERAGE_REPORT_UPLOAD_ENABLED", "false", "coverage_report_upload_enabled", False),
            ("DD_CIVISIBILITY_EARLY_FLAKE_DETECTION_ENABLED", "false", "early_flake_detection.enabled", False),
            ("DD_CIVISIBILITY_FLAKY_RETRY_ENABLED", "false", "auto_test_retries.enabled", False),
            ("DD_CIVISIBILITY_ITR_ENABLED", "false", "itr_enabled", False),
            ("DD_CIVISIBILITY_CODE_COVERAGE_ENABLED", "false", "coverage_enabled", False),
            ("DD_CIVISIBILITY_ITR_ENABLED", "false", "skipping_enabled", False),
            ("DD_TEST_MANAGEMENT_ENABLED", "false", "test_management.enabled", False),
        ],
    )
    def test_kill_switches_honored_after_require_git_refetch(
        self, monkeypatch, env_var, env_value, setting_attr, expected
    ):
        """Regression test: when require_git=True the session manager fetches settings twice.
        Kill switch env vars must be re-applied after the second fetch so they are not silently
        overwritten by the backend response.
        """
        backend_settings = Settings(
            coverage_report_upload_enabled=True,
            coverage_enabled=True,
            itr_enabled=True,
            skipping_enabled=True,
            require_git=True,
            early_flake_detection=EarlyFlakeDetectionSettings(enabled=True),
            auto_test_retries=AutoTestRetriesSettings(enabled=True),
            test_management=TestManagementSettings(enabled=True),
        )
        # Second fetch (after git upload) returns the same backend-enabled values but
        # without require_git, simulating the normal post-git-upload response.
        backend_settings_after_git = Settings(
            coverage_report_upload_enabled=True,
            coverage_enabled=True,
            itr_enabled=True,
            skipping_enabled=True,
            require_git=False,
            early_flake_detection=EarlyFlakeDetectionSettings(enabled=True),
            auto_test_retries=AutoTestRetriesSettings(enabled=True),
            test_management=TestManagementSettings(enabled=True),
        )

        mock_client = Mock()
        mock_client.get_settings.side_effect = [backend_settings, backend_settings_after_git]
        mock_client.get_known_tests.return_value = set()
        mock_client.get_test_management_properties.return_value = {}
        mock_client.get_known_commits.return_value = []
        mock_client.send_git_pack_file.return_value = None
        mock_client.get_skippable_tests.return_value = (set(), None)
        mock_client.close.return_value = None
        mock_client.configuration_errors = {}

        monkeypatch.setenv(env_var, env_value)

        with patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client):
            with setup_standard_mocks():
                session_manager = SessionManager(self.session)

        # Navigate dotted attribute path (e.g. "early_flake_detection.enabled")
        obj = session_manager.settings
        for attr in setting_attr.split("."):
            obj = getattr(obj, attr)
        assert obj is expected


class TestSessionManagerGitHandling:
    def test_upload_git_data_skips_when_git_missing(self, tmp_path: Path) -> None:
        # Create a session_manager avoid running __init__ bc of side-effects
        session_manager = SessionManager.__new__(SessionManager)
        session_manager.workspace_path = tmp_path
        session_manager.env_tags = {"git.commit.sha": "selected-sha"}
        with (
            patch("ddtrace.testing.internal.session_manager.Git", side_effect=RuntimeError("`git` command not found")),
            patch("ddtrace.testing.internal.session_manager.log.warning") as mock_warning,
        ):
            session_manager.upload_git_data()

        mock_warning.assert_any_call("Error calling git binary, skipping metadata upload")

    def test_upload_git_data_records_telemetry_when_git_missing(self, tmp_path: Path) -> None:
        session_manager = SessionManager.__new__(SessionManager)
        session_manager.workspace_path = tmp_path
        session_manager.env_tags = {"git.commit.sha": "selected-sha"}
        mock_telemetry_instance = Mock()

        with (
            patch("ddtrace.testing.internal.session_manager.Git", side_effect=RuntimeError("`git` command not found")),
            patch("ddtrace.testing.internal.session_manager.log"),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI") as mock_telemetry_cls,
        ):
            mock_telemetry_cls._instance = Mock()
            mock_telemetry_cls.get.return_value = mock_telemetry_instance
            session_manager.upload_git_data()

        mock_telemetry_instance.record_git_missing.assert_called_once()

    def test_upload_git_data_aborts_when_search_commits_fails(self, tmp_path: Path) -> None:
        session_manager = SessionManager.__new__(SessionManager)
        session_manager.workspace_path = tmp_path
        session_manager.env_tags = {"git.commit.sha": "selected-sha"}
        session_manager.env_tags.setdefault("git.commit.sha", "selected-sha")
        session_manager.api_client = Mock()
        session_manager.api_client.get_known_commits.return_value = None

        mock_git = Mock()
        mock_git.get_git_path.return_value = None
        mock_git.get_latest_commits.return_value = ["commit-1", "commit-2"]

        with patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git):
            with patch("ddtrace.testing.internal.session_manager.TelemetryAPI") as mock_telemetry:
                with patch("ddtrace.testing.internal.session_manager.log") as mock_log:
                    session_manager.upload_git_data()

        session_manager.api_client.get_known_commits.assert_called_once_with(["commit-1", "commit-2"])
        mock_git.get_filtered_revisions.assert_not_called()
        mock_git.pack_objects.assert_not_called()
        session_manager.api_client.send_git_pack_file.assert_not_called()
        mock_log.warning.assert_called_with("search_commits failed, aborting git metadata upload")
        mock_telemetry.get.return_value.record_git_pack_data.assert_called_once_with(0, 0)

    def test_upload_git_data_aborts_when_search_commits_fails_after_unshallow(self, tmp_path: Path) -> None:
        session_manager = SessionManager.__new__(SessionManager)
        session_manager.workspace_path = tmp_path
        session_manager.env_tags = {}
        session_manager.env_tags.setdefault("git.commit.sha", "selected-sha")
        session_manager.api_client = Mock()
        session_manager.api_client.get_known_commits.side_effect = [[], None]

        mock_git = Mock()
        mock_git.get_git_path.return_value = None
        mock_git.get_latest_commits.side_effect = [["commit-1"], ["commit-1", "commit-2"]]
        mock_git.is_shallow_repository.return_value = True
        mock_git.get_git_version.return_value = (2, 27, 0)
        mock_git.try_all_unshallow_repository_methods.return_value = True

        with patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git):
            with patch("ddtrace.testing.internal.session_manager.TelemetryAPI") as mock_telemetry:
                with patch("ddtrace.testing.internal.session_manager.log") as mock_log:
                    session_manager.upload_git_data()

        assert session_manager.api_client.get_known_commits.call_args_list == [
            call(["commit-1"]),
            call(["commit-1", "commit-2"]),
        ]
        mock_git.get_filtered_revisions.assert_not_called()
        mock_git.pack_objects.assert_not_called()
        session_manager.api_client.send_git_pack_file.assert_not_called()
        mock_log.warning.assert_called_with("search_commits failed after unshallow, aborting git metadata upload")
        mock_telemetry.get.return_value.record_git_pack_data.assert_called_once_with(0, 0)


class TestUpdatePrMergeBase:
    """Tests for SessionManager._update_pr_merge_base and its integration in upload_git_data."""

    def _make_session_manager(self, env_tags: dict[str, str]) -> SessionManager:
        sm = SessionManager.__new__(SessionManager)
        sm.env_tags = env_tags
        return sm

    def test_skips_when_already_set(self) -> None:
        from ddtrace.testing.internal.git import GitTag

        sm = self._make_session_manager(
            {
                GitTag.PULL_REQUEST_BASE_BRANCH_SHA: "existing",
                GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA: "base",
                GitTag.COMMIT_HEAD_SHA: "head",
            }
        )
        mock_git = Mock()
        sm._update_pr_merge_base(mock_git)
        mock_git.get_merge_base.assert_not_called()

    def test_skips_when_shas_missing(self) -> None:
        sm = self._make_session_manager({})
        mock_git = Mock()
        sm._update_pr_merge_base(mock_git)
        mock_git.get_merge_base.assert_not_called()

    def test_sets_merge_base_when_both_shas_present(self) -> None:
        from ddtrace.testing.internal.git import GitTag

        sm = self._make_session_manager(
            {
                GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA: "base-sha",
                GitTag.COMMIT_HEAD_SHA: "head-sha",
            }
        )
        mock_git = Mock()
        mock_git.get_merge_base.return_value = "merge-base-sha"
        assert sm._update_pr_merge_base(mock_git) == "merge-base-sha"
        mock_git.get_merge_base.assert_called_once_with("base-sha", "head-sha", warn=True)
        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == "merge-base-sha"

    def test_quiet_probe_passes_warn_false(self) -> None:
        """quiet=True forwards warn=False to git so the expected pre-fetch failure stays at debug level."""
        from ddtrace.testing.internal.git import GitTag

        sm = self._make_session_manager(
            {
                GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA: "base-sha",
                GitTag.COMMIT_HEAD_SHA: "head-sha",
            }
        )
        mock_git = Mock()
        mock_git.get_merge_base.return_value = ""
        assert sm._update_pr_merge_base(mock_git, quiet=True) == ""
        mock_git.get_merge_base.assert_called_once_with("base-sha", "head-sha", warn=False)
        assert GitTag.PULL_REQUEST_BASE_BRANCH_SHA not in sm.env_tags

    def test_skips_update_when_merge_base_empty(self) -> None:
        from ddtrace.testing.internal.git import GitTag

        sm = self._make_session_manager(
            {
                GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA: "base-sha",
                GitTag.COMMIT_HEAD_SHA: "head-sha",
            }
        )
        mock_git = Mock()
        mock_git.get_merge_base.return_value = ""
        sm._update_pr_merge_base(mock_git)
        assert GitTag.PULL_REQUEST_BASE_BRANCH_SHA not in sm.env_tags

    def test_upload_git_data_computes_merge_base_after_unshallow(self, tmp_path: Path) -> None:
        """merge-base is computed after unshallow succeeds on a shallow repo."""
        from ddtrace.testing.internal.git import GitTag

        base_sha = "base-sha"
        head_sha = "head-sha"
        expected_merge_base = "merge-base-sha"

        sm = SessionManager.__new__(SessionManager)
        sm.workspace_path = tmp_path
        sm.env_tags = {
            GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA: base_sha,
            GitTag.COMMIT_HEAD_SHA: head_sha,
        }
        sm.env_tags.setdefault("git.commit.sha", "selected-sha")
        sm.api_client = Mock()
        sm.api_client.get_known_commits.side_effect = [["commit-1"], ["commit-1"]]

        mock_git = Mock()
        mock_git.get_git_path.return_value = None
        mock_git.get_latest_commits.return_value = ["commit-1", "commit-2"]
        mock_git.is_shallow_repository.return_value = True
        mock_git.get_git_version.return_value = (2, 27, 0)
        mock_git.try_all_unshallow_repository_methods.return_value = True
        mock_git.get_merge_base.return_value = expected_merge_base
        mock_git.get_filtered_revisions.return_value = []
        mock_git.pack_objects.return_value = iter([])

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        # Pre-fetch probe (quiet) then post-fetch recomputation (authoritative).
        assert mock_git.get_merge_base.call_args_list == [
            call(base_sha, head_sha, warn=False),
            call(base_sha, head_sha, warn=True),
        ]
        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == expected_merge_base

    def test_upload_git_data_computes_merge_base_on_non_shallow_repo(self, tmp_path: Path) -> None:
        """merge-base is computed even when the repo is not shallow."""
        from ddtrace.testing.internal.git import GitTag

        base_sha = "base-sha"
        head_sha = "head-sha"
        expected_merge_base = "merge-base-sha"

        sm = SessionManager.__new__(SessionManager)
        sm.workspace_path = tmp_path
        sm.env_tags = {
            GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA: base_sha,
            GitTag.COMMIT_HEAD_SHA: head_sha,
        }
        sm.env_tags.setdefault("git.commit.sha", "selected-sha")
        sm.api_client = Mock()
        sm.api_client.get_known_commits.return_value = []

        mock_git = Mock()
        mock_git.get_git_path.return_value = None
        mock_git.get_latest_commits.return_value = ["commit-1", "commit-2"]
        mock_git.is_shallow_repository.return_value = False
        mock_git.get_merge_base.return_value = expected_merge_base
        mock_git.get_filtered_revisions.return_value = []
        mock_git.pack_objects.return_value = iter([])

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        # Non-shallow repository: the local computation is authoritative (and warns on failure).
        mock_git.get_merge_base.assert_called_once_with(base_sha, head_sha, warn=True)
        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == expected_merge_base

    def test_upload_git_data_computes_merge_base_when_all_commits_known(self, tmp_path: Path) -> None:
        """merge-base is populated even when all commits are already in the backend (no pack upload)."""
        from ddtrace.testing.internal.git import GitTag

        base_sha = "base-sha"
        head_sha = "head-sha"
        expected_merge_base = "merge-base-sha"

        sm = SessionManager.__new__(SessionManager)
        sm.workspace_path = tmp_path
        sm.env_tags = {
            GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA: base_sha,
            GitTag.COMMIT_HEAD_SHA: head_sha,
        }
        sm.env_tags.setdefault("git.commit.sha", "selected-sha")
        sm.api_client = Mock()
        # Backend already knows all commits — no pack upload will happen.
        sm.api_client.get_known_commits.return_value = ["commit-1", "commit-2"]

        mock_git = Mock()
        mock_git.get_git_path.return_value = None
        mock_git.get_latest_commits.return_value = ["commit-1", "commit-2"]
        mock_git.is_shallow_repository.return_value = False
        mock_git.get_merge_base.return_value = expected_merge_base

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        mock_git.get_merge_base.assert_called_once_with(base_sha, head_sha, warn=True)
        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == expected_merge_base
        mock_git.pack_objects.assert_not_called()

    def test_upload_git_data_skips_unshallow_when_merge_base_supplied_by_user(self) -> None:
        """When the merge-base is user-supplied (DD_GIT_PULL_REQUEST_BASE_BRANCH_SHA), no fetch is needed.

        Restores the legacy plugin's early return (ddtrace/internal/ci_visibility/git_client.py):
        with no commits missing from the backend and the merge-base already known,
        shallow clones are left untouched.
        """
        from ddtrace.testing.internal.git import GitTag

        sm = SessionManager.__new__(SessionManager)
        # Merge-base supplied via DD_GIT_PULL_REQUEST_BASE_BRANCH_SHA takes precedence
        # over computing it from the base/head SHAs.
        sm.env_tags = {
            GitTag.PULL_REQUEST_BASE_BRANCH_SHA: "supplied-merge-base",
            GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA: "base-sha",
            GitTag.COMMIT_HEAD_SHA: "head-sha",
        }
        sm.api_client = Mock()
        sm.api_client.get_known_commits.return_value = ["commit-1", "commit-2"]

        mock_git = Mock()
        mock_git.get_latest_commits.return_value = ["commit-1", "commit-2"]
        mock_git.is_shallow_repository.return_value = True
        mock_git.get_git_version.return_value = (2, 27, 0)

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        mock_git.try_all_unshallow_repository_methods.assert_not_called()
        mock_git.get_merge_base.assert_not_called()
        mock_git.pack_objects.assert_not_called()
        sm.api_client.send_git_pack_file.assert_not_called()

    def test_upload_git_data_skips_unshallow_when_all_commits_known(self) -> None:
        """No fetch when the backend knows all commits and no merge-base is needed."""
        sm = SessionManager.__new__(SessionManager)
        sm.env_tags = {}
        sm.api_client = Mock()
        # Backend already knows all commits — no pack upload will happen.
        sm.api_client.get_known_commits.return_value = ["commit-1", "commit-2"]

        mock_git = Mock()
        mock_git.get_latest_commits.return_value = ["commit-1", "commit-2"]
        mock_git.is_shallow_repository.return_value = True
        mock_git.get_git_version.return_value = (2, 27, 0)

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        mock_git.try_all_unshallow_repository_methods.assert_not_called()
        mock_git.get_merge_base.assert_not_called()
        mock_git.pack_objects.assert_not_called()
        sm.api_client.send_git_pack_file.assert_not_called()

    def test_upload_git_data_unshallows_to_recompute_provisional_merge_base(self, tmp_path: Path) -> None:
        """A merge-base computed from the shallow graph does not suppress the fetch.

        git treats shallow boundary commits as roots, so a local merge-base can be an
        older ancestor while the true merge-base is hidden behind a truncated parent.
        The fetch therefore still runs and the merge-base is recomputed over the
        extended history, replacing the provisional local value.
        """
        from ddtrace.testing.internal.git import GitTag

        base_sha = "base-sha"
        head_sha = "head-sha"

        sm = SessionManager.__new__(SessionManager)
        sm.workspace_path = tmp_path
        sm.env_tags = {
            GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA: base_sha,
            GitTag.COMMIT_HEAD_SHA: head_sha,
        }
        sm.env_tags.setdefault("git.commit.sha", "selected-sha")
        sm.api_client = Mock()
        sm.api_client.get_known_commits.return_value = ["commit-1", "commit-2"]

        mock_git = Mock()
        mock_git.get_git_path.return_value = None
        mock_git.get_latest_commits.return_value = ["commit-1", "commit-2"]
        mock_git.is_shallow_repository.return_value = True
        mock_git.get_git_version.return_value = (2, 27, 0)
        mock_git.try_all_unshallow_repository_methods.return_value = True
        # First attempt on the shallow graph returns a stale ancestor; the
        # recomputation after the fetch returns the true merge-base.
        mock_git.get_merge_base.side_effect = ["stale-merge-base", "true-merge-base"]

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        mock_git.try_all_unshallow_repository_methods.assert_called_once()
        assert mock_git.get_merge_base.call_args_list == [
            call(base_sha, head_sha, warn=False),
            call(base_sha, head_sha, warn=True),
        ]
        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == "true-merge-base"
        # Nothing missing from the backend — no pack upload despite the unshallow.
        mock_git.pack_objects.assert_not_called()
        sm.api_client.send_git_pack_file.assert_not_called()

    def test_upload_git_data_keeps_local_merge_base_when_unshallow_fails(self, tmp_path: Path) -> None:
        """When the fetch fails, the provisional local merge-base is kept as a best-effort fallback."""
        from ddtrace.testing.internal.git import GitTag

        base_sha = "base-sha"
        head_sha = "head-sha"

        sm = SessionManager.__new__(SessionManager)
        sm.workspace_path = tmp_path
        sm.env_tags = {
            GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA: base_sha,
            GitTag.COMMIT_HEAD_SHA: head_sha,
        }
        sm.env_tags.setdefault("git.commit.sha", "selected-sha")
        sm.api_client = Mock()
        sm.api_client.get_known_commits.return_value = ["commit-1", "commit-2"]

        mock_git = Mock()
        mock_git.get_git_path.return_value = None
        mock_git.get_latest_commits.return_value = ["commit-1", "commit-2"]
        mock_git.is_shallow_repository.return_value = True
        mock_git.get_git_version.return_value = (2, 27, 0)
        mock_git.try_all_unshallow_repository_methods.return_value = False
        mock_git.get_merge_base.return_value = "local-merge-base"

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        mock_git.try_all_unshallow_repository_methods.assert_called_once()
        mock_git.get_merge_base.assert_called_once_with(base_sha, head_sha, warn=False)
        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == "local-merge-base"
        mock_git.pack_objects.assert_not_called()
        sm.api_client.send_git_pack_file.assert_not_called()

    def test_upload_git_data_recomputes_merge_base_when_search_commits_fails_after_unshallow(
        self, tmp_path: Path
    ) -> None:
        """The merge-base is recomputed before the post-unshallow search_commits can abort the flow.

        If the second search_commits request fails, upload_git_data returns early —
        but the fetch already succeeded, so the provisional shallow-graph merge-base
        must already have been replaced with the recomputed one.
        """
        from ddtrace.testing.internal.git import GitTag

        base_sha = "base-sha"
        head_sha = "head-sha"

        sm = SessionManager.__new__(SessionManager)
        sm.workspace_path = tmp_path
        sm.env_tags = {
            GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA: base_sha,
            GitTag.COMMIT_HEAD_SHA: head_sha,
        }
        sm.env_tags.setdefault("git.commit.sha", "selected-sha")
        sm.api_client = Mock()
        # First search_commits succeeds (commit-1 unknown), the post-unshallow retry fails.
        sm.api_client.get_known_commits.side_effect = [["commit-1"], None]

        mock_git = Mock()
        mock_git.get_git_path.return_value = None
        mock_git.get_latest_commits.return_value = ["commit-1", "commit-2"]
        mock_git.is_shallow_repository.return_value = True
        mock_git.get_git_version.return_value = (2, 27, 0)
        mock_git.try_all_unshallow_repository_methods.return_value = True
        # Local probe returns a stale ancestor; the recomputation returns the true merge-base.
        mock_git.get_merge_base.side_effect = ["stale-merge-base", "true-merge-base"]

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        # The recomputation ran before the failing search_commits aborted the upload.
        assert mock_git.get_merge_base.call_args_list == [
            call(base_sha, head_sha, warn=False),
            call(base_sha, head_sha, warn=True),
        ]
        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == "true-merge-base"
        mock_git.pack_objects.assert_not_called()

    def test_upload_git_data_unshallows_for_merge_base_when_all_commits_known(self, tmp_path: Path) -> None:
        """The fetch still runs when all commits are known but the merge-base needs more history."""
        from ddtrace.testing.internal.git import GitTag

        base_sha = "base-sha"
        head_sha = "head-sha"
        expected_merge_base = "merge-base-sha"

        sm = SessionManager.__new__(SessionManager)
        sm.workspace_path = tmp_path
        sm.env_tags = {
            GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA: base_sha,
            GitTag.COMMIT_HEAD_SHA: head_sha,
        }
        sm.env_tags.setdefault("git.commit.sha", "selected-sha")
        sm.api_client = Mock()
        sm.api_client.get_known_commits.return_value = ["commit-1", "commit-2"]

        mock_git = Mock()
        mock_git.get_git_path.return_value = None
        mock_git.get_latest_commits.return_value = ["commit-1", "commit-2"]
        mock_git.is_shallow_repository.return_value = True
        mock_git.get_git_version.return_value = (2, 27, 0)
        mock_git.try_all_unshallow_repository_methods.return_value = True
        # First attempt with local history fails; retry after unshallow succeeds.
        mock_git.get_merge_base.side_effect = ["", expected_merge_base]

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        mock_git.try_all_unshallow_repository_methods.assert_called_once()
        assert mock_git.get_merge_base.call_args_list == [
            call(base_sha, head_sha, warn=False),
            call(base_sha, head_sha, warn=True),
        ]
        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == expected_merge_base
        # Nothing missing from the backend — no pack upload despite the unshallow.
        mock_git.pack_objects.assert_not_called()
        sm.api_client.send_git_pack_file.assert_not_called()


class TestGitUploadKillSwitch:
    """Tests for DD_CIVISIBILITY_GIT_UPLOAD_ENABLED and DD_CIVISIBILITY_GIT_UNSHALLOW_ENABLED."""

    def test_upload_disabled_skips_upload_entirely(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """DD_CIVISIBILITY_GIT_UPLOAD_ENABLED=false skips search_commits, fetch, and pack upload."""
        monkeypatch.setenv("DD_CIVISIBILITY_GIT_UPLOAD_ENABLED", "false")

        sm = SessionManager.__new__(SessionManager)
        sm.workspace_path = tmp_path
        sm.env_tags = {}
        sm.env_tags.setdefault("git.commit.sha", "selected-sha")
        sm.api_client = Mock()

        mock_git = Mock()
        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        sm.api_client.get_known_commits.assert_not_called()
        sm.api_client.send_git_pack_file.assert_not_called()
        mock_git.try_all_unshallow_repository_methods.assert_not_called()
        mock_git.pack_objects.assert_not_called()
        # No PR tags to resolve — not even a local merge-base is attempted.
        mock_git.get_merge_base.assert_not_called()

    def test_upload_disabled_still_computes_local_merge_base(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """With the upload disabled, the PR merge-base is still computed from local history."""
        from ddtrace.testing.internal.git import GitTag

        monkeypatch.setenv("DD_CIVISIBILITY_GIT_UPLOAD_ENABLED", "false")

        sm = SessionManager.__new__(SessionManager)
        sm.workspace_path = tmp_path
        sm.env_tags = {
            GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA: "base-sha",
            GitTag.COMMIT_HEAD_SHA: "head-sha",
        }
        sm.env_tags.setdefault("git.commit.sha", "selected-sha")
        sm.api_client = Mock()

        mock_git = Mock()
        mock_git.is_shallow_repository.return_value = True
        mock_git.get_merge_base.return_value = "merge-base-sha"
        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        # Best-effort local computation on the shallow graph: quiet (no fetch will follow).
        mock_git.get_merge_base.assert_called_once_with("base-sha", "head-sha", warn=False)
        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == "merge-base-sha"
        # No network activity whatsoever.
        sm.api_client.get_known_commits.assert_not_called()
        sm.api_client.send_git_pack_file.assert_not_called()
        mock_git.try_all_unshallow_repository_methods.assert_not_called()
        mock_git.pack_objects.assert_not_called()

    def test_unshallow_disabled_skips_fetch_but_uploads_pack_data(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """DD_CIVISIBILITY_GIT_UNSHALLOW_ENABLED=false skips the fetch, not the upload."""
        monkeypatch.setenv("DD_CIVISIBILITY_GIT_UNSHALLOW_ENABLED", "false")

        sm = SessionManager.__new__(SessionManager)
        sm.workspace_path = tmp_path
        sm.env_tags = {}
        sm.env_tags.setdefault("git.commit.sha", "selected-sha")
        sm.api_client = Mock()
        # Backend knows nothing — every commit is missing, pack upload must proceed.
        sm.api_client.get_known_commits.return_value = []
        sm.api_client.send_git_pack_file.return_value = 123

        mock_git = Mock()
        mock_git.get_git_path.return_value = None
        mock_git.get_latest_commits.return_value = ["commit-1", "commit-2"]
        mock_git.is_shallow_repository.return_value = True
        mock_git.get_git_version.return_value = (2, 27, 0)
        mock_git.get_filtered_revisions.return_value = ["rev-1"]
        mock_git.pack_objects.return_value = iter(["packfile-1"])

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        mock_git.try_all_unshallow_repository_methods.assert_not_called()
        # The upload continues from the local (shallow) history.
        filtered_kwargs = mock_git.get_filtered_revisions.call_args.kwargs
        assert filtered_kwargs["excluded_commits"] == []
        assert sorted(filtered_kwargs["included_commits"]) == ["commit-1", "commit-2"]
        mock_git.pack_objects.assert_called_once_with(["rev-1"])
        sm.api_client.send_git_pack_file.assert_called_once_with("packfile-1")
        mock_git.get_merge_base.assert_not_called()

    def test_unshallow_disabled_skips_fetch_when_all_commits_known(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """With nothing missing and the unshallow disabled, nothing runs at all."""
        monkeypatch.setenv("DD_CIVISIBILITY_GIT_UNSHALLOW_ENABLED", "false")

        sm = SessionManager.__new__(SessionManager)
        sm.env_tags = {}
        sm.api_client = Mock()
        sm.api_client.get_known_commits.return_value = ["commit-1", "commit-2"]

        mock_git = Mock()
        mock_git.get_latest_commits.return_value = ["commit-1", "commit-2"]
        mock_git.is_shallow_repository.return_value = True
        mock_git.get_git_version.return_value = (2, 27, 0)

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        mock_git.try_all_unshallow_repository_methods.assert_not_called()
        mock_git.pack_objects.assert_not_called()
        sm.api_client.send_git_pack_file.assert_not_called()


class TestUploadSentinel:
    """Tests for the upload-completion sentinel used to deduplicate work across xdist workers."""

    def _make_sm(self, workspace_path, head_sha: t.Optional[str] = None) -> t.Any:
        from ddtrace.testing.internal.git import GitTag

        sm = SessionManager.__new__(SessionManager)
        sm.workspace_path = workspace_path
        sm._git_directory = Path(workspace_path) / ".git"
        sm.env_tags = {GitTag.COMMIT_SHA: head_sha} if head_sha else {}
        sm.api_client = Mock()
        return sm

    def _write_sentinel(self, workspace_path, data) -> None:
        import json as _json

        sentinel_dir = workspace_path / ".git"
        sentinel_dir.mkdir(exist_ok=True)
        (sentinel_dir / "dd-trace-py.upload-done").write_text(_json.dumps(data))

    def test_no_sentinel_returns_false(self, tmp_path) -> None:
        (tmp_path / ".git").mkdir()
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        assert sm._read_upload_sentinel() is None

    def test_fresh_matching_sentinel_returns_true(self, tmp_path) -> None:
        import time as _time

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        self._write_sentinel(tmp_path, {"head_sha": "head-sha", "timestamp": _time.time()})
        assert sm._read_upload_sentinel() is not None

    def test_stale_sentinel_returns_false(self, tmp_path) -> None:
        import time as _time

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        # 1 hour in the past — well beyond the 5-minute TTL.
        self._write_sentinel(tmp_path, {"head_sha": "head-sha", "timestamp": _time.time() - 3600})
        assert sm._read_upload_sentinel() is None

    def test_different_head_sentinel_returns_false(self, tmp_path) -> None:
        import time as _time

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        self._write_sentinel(tmp_path, {"head_sha": "other-sha", "timestamp": _time.time()})
        assert sm._read_upload_sentinel() is None

    def test_malformed_sentinel_returns_false(self, tmp_path) -> None:
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "dd-trace-py.upload-done").write_text("not json{{")
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        assert sm._read_upload_sentinel() is None

    def test_missing_head_sha_skips_check(self, tmp_path) -> None:
        import time as _time

        # No COMMIT_SHA in env_tags: even a matching sentinel must not be honored,
        # because we don't know what HEAD to validate against.
        sm = self._make_sm(tmp_path, head_sha=None)
        self._write_sentinel(tmp_path, {"head_sha": "head-sha", "timestamp": _time.time()})
        assert sm._read_upload_sentinel() is None

    def test_missing_workspace_path_attribute_returns_false(self) -> None:
        from ddtrace.testing.internal.git import GitTag

        # Some tests build SessionManager via __new__ without setting workspace_path.
        sm = SessionManager.__new__(SessionManager)
        sm.env_tags = {GitTag.COMMIT_SHA: "head-sha"}
        assert sm._read_upload_sentinel() is None

    def test_mark_writes_expected_payload(self, tmp_path) -> None:
        import json as _json

        (tmp_path / ".git").mkdir()
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sm._mark_upload_done()
        data = _json.loads((tmp_path / ".git" / "dd-trace-py.upload-done").read_text())
        assert data["head_sha"] == "head-sha"
        assert isinstance(data["timestamp"], (int, float))

    def test_mark_noop_without_head_sha(self, tmp_path) -> None:
        (tmp_path / ".git").mkdir()
        sm = self._make_sm(tmp_path, head_sha=None)
        sm._mark_upload_done()
        assert not (tmp_path / ".git" / "dd-trace-py.upload-done").exists()

    def test_upload_git_data_skips_when_sentinel_fresh(self, tmp_path) -> None:
        """When the sentinel matches, upload_git_data skips git entirely."""
        import time as _time

        from ddtrace.testing.internal.git import GitTag

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        self._write_sentinel(tmp_path, {"head_sha": "head-sha", "timestamp": _time.time()})
        assert sm.env_tags[GitTag.COMMIT_SHA] == "head-sha"

        with patch("ddtrace.testing.internal.session_manager.Git") as mock_git_cls:
            sm.upload_git_data()

        mock_git_cls.assert_not_called()
        sm.api_client.get_known_commits.assert_not_called()

    def test_upload_git_data_writes_sentinel_on_all_commits_known(self, tmp_path) -> None:
        """The sentinel is written when the early-return on all-commits-known path is taken."""
        import json as _json

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        (tmp_path / ".git").mkdir()
        sm.api_client.get_known_commits.return_value = ["commit-1", "commit-2"]

        mock_git = Mock()
        mock_git.get_latest_commits.return_value = ["commit-1", "commit-2"]
        mock_git.is_shallow_repository.return_value = False

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        data = _json.loads((tmp_path / ".git" / "dd-trace-py.upload-done").read_text())
        assert data["head_sha"] == "head-sha"

    def test_upload_git_data_writes_sentinel_after_pack_upload(self, tmp_path) -> None:
        """The sentinel is written after the pack-upload path completes successfully."""
        import json as _json
        from pathlib import Path as _Path

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        (tmp_path / ".git").mkdir()
        sm.api_client.get_known_commits.return_value = []
        sm.api_client.send_git_pack_file.return_value = 123  # bytes uploaded

        mock_git = Mock()
        mock_git.get_latest_commits.return_value = ["commit-1"]
        mock_git.is_shallow_repository.return_value = False
        mock_git.get_filtered_revisions.return_value = ["commit-1"]
        mock_git.pack_objects.return_value = iter([_Path("/tmp/fake.pack")])

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        data = _json.loads((tmp_path / ".git" / "dd-trace-py.upload-done").read_text())
        assert data["head_sha"] == "head-sha"

    def test_upload_git_data_does_not_write_sentinel_when_pack_objects_yields_nothing(self, tmp_path) -> None:
        """If pack_objects fails silently (yields no files), don't trust peers with our sentinel."""
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        (tmp_path / ".git").mkdir()
        sm.api_client.get_known_commits.return_value = []

        mock_git = Mock()
        mock_git.get_latest_commits.return_value = ["commit-1"]
        mock_git.is_shallow_repository.return_value = False
        mock_git.get_filtered_revisions.return_value = ["commit-1"]
        mock_git.pack_objects.return_value = iter([])  # nothing yielded

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        assert not (tmp_path / ".git" / "dd-trace-py.upload-done").exists()

    def test_upload_git_data_does_not_write_sentinel_when_all_uploads_fail(self, tmp_path) -> None:
        """If every send_git_pack_file returns None, peers should retry rather than skip."""
        from pathlib import Path as _Path

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        (tmp_path / ".git").mkdir()
        sm.api_client.get_known_commits.return_value = []
        sm.api_client.send_git_pack_file.return_value = None  # upload failure

        mock_git = Mock()
        mock_git.get_latest_commits.return_value = ["commit-1"]
        mock_git.is_shallow_repository.return_value = False
        mock_git.get_filtered_revisions.return_value = ["commit-1"]
        mock_git.pack_objects.return_value = iter([_Path("/tmp/fake.pack")])

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        assert not (tmp_path / ".git" / "dd-trace-py.upload-done").exists()

    def test_upload_git_data_does_not_write_sentinel_on_partial_upload_failure(self, tmp_path) -> None:
        """Partial success (some packfiles sent, some failed) must not suppress peer retries."""
        from pathlib import Path as _Path

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        (tmp_path / ".git").mkdir()
        sm.api_client.get_known_commits.return_value = []
        # First packfile succeeds, second fails.
        sm.api_client.send_git_pack_file.side_effect = [123, None]

        mock_git = Mock()
        mock_git.get_latest_commits.return_value = ["commit-1"]
        mock_git.is_shallow_repository.return_value = False
        mock_git.get_filtered_revisions.return_value = ["commit-1"]
        mock_git.pack_objects.return_value = iter([_Path("/tmp/fake1.pack"), _Path("/tmp/fake2.pack")])

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        assert not (tmp_path / ".git" / "dd-trace-py.upload-done").exists()

    def test_upload_git_data_does_not_write_sentinel_on_search_commits_failure(self, tmp_path) -> None:
        """If search_commits fails, no sentinel is written so peers can retry."""
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        (tmp_path / ".git").mkdir()
        # API returning None signals a failure that aborts the upload.
        sm.api_client.get_known_commits.return_value = None

        mock_git = Mock()
        mock_git.get_latest_commits.return_value = ["commit-1"]

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        assert not (tmp_path / ".git" / "dd-trace-py.upload-done").exists()

    def test_mark_includes_merge_base_when_set(self, tmp_path) -> None:
        """The sentinel encodes merge_base_sha so peers can recover it on skip."""
        import json as _json

        from ddtrace.testing.internal.git import GitTag

        (tmp_path / ".git").mkdir()
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] = "merge-base-sha"
        sm._mark_upload_done()
        data = _json.loads((tmp_path / ".git" / "dd-trace-py.upload-done").read_text())
        assert data["merge_base_sha"] == "merge-base-sha"

    def test_mark_omits_merge_base_when_unset(self, tmp_path) -> None:
        """If env_tags has no merge-base, the sentinel doesn't include the key."""
        import json as _json

        (tmp_path / ".git").mkdir()
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sm._mark_upload_done()
        data = _json.loads((tmp_path / ".git" / "dd-trace-py.upload-done").read_text())
        assert "merge_base_sha" not in data

    def test_apply_sentinel_populates_merge_base(self, tmp_path) -> None:
        """A peer that skips uploads recovers the merge-base SHA from the sentinel."""
        from ddtrace.testing.internal.git import GitTag

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sm._apply_upload_sentinel({"head_sha": "head-sha", "merge_base_sha": "recovered-sha"})
        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == "recovered-sha"

    def test_apply_sentinel_does_not_overwrite_existing_merge_base(self, tmp_path) -> None:
        """User-supplied PR base SHA takes precedence over the sentinel's value."""
        from ddtrace.testing.internal.git import GitTag

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] = "existing-sha"
        sm._apply_upload_sentinel({"head_sha": "head-sha", "merge_base_sha": "sentinel-sha"})
        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == "existing-sha"

    def test_apply_sentinel_skips_when_merge_base_absent(self, tmp_path) -> None:
        """Sentinel without merge_base_sha leaves env_tags untouched."""
        from ddtrace.testing.internal.git import GitTag

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sm._apply_upload_sentinel({"head_sha": "head-sha"})
        assert GitTag.PULL_REQUEST_BASE_BRANCH_SHA not in sm.env_tags

    def test_upload_git_data_skip_applies_sentinel_merge_base(self, tmp_path) -> None:
        """End-to-end: a peer skipping upload recovers the merge-base from the sentinel."""
        import time as _time

        from ddtrace.testing.internal.git import GitTag

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        self._write_sentinel(
            tmp_path,
            {"head_sha": "head-sha", "timestamp": _time.time(), "merge_base_sha": "peer-merge-base"},
        )

        with patch("ddtrace.testing.internal.session_manager.Git") as mock_git_cls:
            sm.upload_git_data()

        mock_git_cls.assert_not_called()
        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == "peer-merge-base"


class TestUnshallowMarker:
    """Tests for the unshallow-done marker that deduplicates fetches across pytest commands.

    CI instances often run several pytest commands sequentially against the same
    checkout. The shallow-since fetch moves the shallow boundary but usually leaves
    .git/shallow in place, so each new session still sees a shallow repository and
    would repeat the fetch. The marker records that the fetch already ran for this
    HEAD so follow-up commands skip it.
    """

    def _make_sm(self, workspace_path, head_sha: t.Optional[str] = None) -> t.Any:
        from ddtrace.testing.internal.git import GitTag

        sm = SessionManager.__new__(SessionManager)
        sm.workspace_path = workspace_path
        sm._git_directory = Path(workspace_path) / ".git"
        sm.env_tags = {GitTag.COMMIT_SHA: head_sha} if head_sha else {}
        sm.api_client = Mock()
        return sm

    def _write_marker(
        self, workspace_path, head_sha: str = "head-sha", boundary=("boundary-1", "boundary-2"), timestamp=None
    ) -> None:
        import json as _json
        import time as _time

        marker_dir = workspace_path / ".testoptimization" / "git"
        marker_dir.mkdir(parents=True, exist_ok=True)
        (marker_dir / "dd-trace-py.unshallow-done").write_text(
            _json.dumps(
                {
                    "head_sha": head_sha,
                    "shallow_boundary": sorted(boundary),
                    "timestamp": timestamp if timestamp is not None else _time.time(),
                }
            )
        )

    def _make_mock_git(
        self,
        merge_base: str = "",
        try_all: bool = True,
        head_sha: str = "head-sha",
        boundary=("boundary-1", "boundary-2"),
    ) -> Mock:
        mock_git = Mock()
        mock_git.get_latest_commits.return_value = ["commit-1", "commit-2"]
        mock_git.is_shallow_repository.return_value = True
        mock_git.get_git_version.return_value = (2, 27, 0)
        mock_git.try_all_unshallow_repository_methods.return_value = try_all
        mock_git.get_merge_base.return_value = merge_base
        mock_git.get_filtered_revisions.return_value = ["commit-2"]
        mock_git.pack_objects.return_value = iter([])
        mock_git.get_commit_sha.return_value = head_sha
        mock_git.get_shallow_boundary.return_value = set(boundary) if boundary is not None else None
        return mock_git

    def test_no_marker_returns_false(self, tmp_path) -> None:
        (tmp_path / ".testoptimization" / "git").mkdir(parents=True)
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        git = self._make_mock_git()
        assert sm._read_unshallow_done(git) is False
        git.get_commit_sha.assert_not_called()
        git.get_shallow_boundary.assert_not_called()

    @pytest.mark.parametrize("boundary", [[[]], [{}], [None], [1], "boundary-1", None])
    def test_invalid_boundary_returns_false(self, tmp_path, boundary) -> None:
        import json

        self._write_marker(tmp_path)
        sm = self._make_sm(tmp_path)
        marker = sm._unshallow_done_path()
        marker.write_text(json.dumps({"head_sha": "head-sha", "shallow_boundary": boundary}))
        assert sm._read_unshallow_done(self._make_mock_git()) is False

    def test_marker_tracks_real_git_history(self, git_repo) -> None:
        from pathlib import Path

        from ddtrace.testing.internal.git import Git

        workspace = Path(git_repo)
        git = Git(cwd=git_repo)
        head = git.get_commit_sha()
        parent = git._git_output(["rev-parse", "HEAD^"])
        shallow = workspace / ".git" / "shallow"
        shallow.write_text(parent + "\n")
        sm = self._make_sm(workspace)
        sm._mark_unshallow_done(git)

        # A new session can reuse the marker while the fetched history remains.
        sm = self._make_sm(workspace)
        assert sm._read_unshallow_done(git) is True
        assert git._git_output(["rev-list", "--count", "HEAD"]) == "2"

        # Re-shallowing preserves HEAD but hides the parent from traversal.
        shallow.write_text(head + "\n")
        assert git.get_commit_sha() == head
        assert git._git_output(["rev-list", "--count", "HEAD"]) == "1"
        assert sm._read_unshallow_done(git) is False

    def test_matching_marker_returns_true(self, tmp_path) -> None:
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        self._write_marker(tmp_path)
        assert sm._read_unshallow_done(self._make_mock_git()) is True

    def test_marker_has_no_ttl(self, tmp_path) -> None:
        """An old marker still matches: the deepened history it recorded is still local.

        Unlike the upload sentinel (5-minute TTL), the marker gates a local
        state fact (the fetch already ran), not backend knowledge, so a long CI
        instance must keep benefiting from it.
        """
        import time as _time

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        self._write_marker(tmp_path, timestamp=_time.time() - 86400)
        assert sm._read_unshallow_done(self._make_mock_git()) is True

    def test_different_head_marker_returns_false(self, tmp_path) -> None:
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        self._write_marker(tmp_path, head_sha="other-sha")
        assert sm._read_unshallow_done(self._make_mock_git()) is False

    def test_marker_tracks_selected_sha_and_local_head(self, tmp_path) -> None:
        """An explicit SHA override must not reuse another selection's fetch marker."""
        sm = self._make_sm(tmp_path, head_sha="selected-sha")
        mock_git = self._make_mock_git(head_sha="head-sha")

        self._write_marker(tmp_path, head_sha="head-sha")
        assert sm._read_unshallow_done(mock_git) is False

        sm._mark_unshallow_done(mock_git)
        assert sm._read_unshallow_done(mock_git) is True
        sm.env_tags["git.commit.sha"] = "another-selection"
        assert sm._read_unshallow_done(mock_git) is False
        sm.env_tags["git.commit.sha"] = "selected-sha"
        assert sm._read_unshallow_done(mock_git) is True
        mock_git.get_commit_sha.return_value = "another-checkout"
        assert sm._read_unshallow_done(mock_git) is False

    def test_reshallowed_checkout_rejects_marker(self, tmp_path) -> None:
        """A re-shallow at the same commit (a different shallow boundary) re-fetches.

        ``git fetch --depth=1 <same SHA>`` leaves HEAD unchanged while the
        previously fetched ancestors become unreachable; the shallow boundary
        changes, so the recorded boundary no longer matches and the marker is
        rejected.
        """
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        self._write_marker(tmp_path, boundary=("old-boundary-1", "old-boundary-2"))
        mock_git = self._make_mock_git(head_sha="head-sha", boundary=("head-sha",))
        assert sm._read_unshallow_done(mock_git) is False

    def test_merge_checkout_boundary_change_rejected_despite_deeper_history(self, tmp_path) -> None:
        """A merge checkout re-shallowed on one side and deepened on the other.

        On a merge checkout the reachable commit count can *increase* while
        ancestry needed for the merge-base is gone: one parent's side was
        re-shallowed while the other was deepened further. A scalar count
        cannot catch this; the recorded shallow boundary can, because any
        boundary change — in either direction — rejects the marker.
        """
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        # Recorded boundary from the earlier fetch; the current boundary is a
        # different set even though the history is "bigger" overall.
        self._write_marker(tmp_path, boundary=("old-a-boundary",))
        mock_git = self._make_mock_git(head_sha="head-sha", boundary=("new-b-boundary-1", "new-b-boundary-2"))
        assert sm._read_unshallow_done(mock_git) is False

    def test_marker_without_boundary_rejected(self, tmp_path) -> None:
        """Markers from the previous format (no shallow_boundary) are not honored."""
        import json as _json
        import time as _time

        marker_dir = tmp_path / ".testoptimization" / "git"
        marker_dir.mkdir(parents=True)
        (marker_dir / "dd-trace-py.unshallow-done").write_text(
            _json.dumps({"head_sha": "head-sha", "timestamp": _time.time()})
        )
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        assert sm._read_unshallow_done(self._make_mock_git()) is False

    def test_malformed_marker_returns_false(self, tmp_path) -> None:
        marker_dir = tmp_path / ".testoptimization" / "git"
        marker_dir.mkdir(parents=True)
        (marker_dir / "dd-trace-py.unshallow-done").write_text("not json{{")
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        assert sm._read_unshallow_done(self._make_mock_git()) is False

    def test_git_sha_unavailable_returns_false(self, tmp_path) -> None:
        self._write_marker(tmp_path)
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        assert sm._read_unshallow_done(self._make_mock_git(head_sha="")) is False

    def test_boundary_unavailable_returns_false(self, tmp_path) -> None:
        """A shallow boundary that cannot be read rejects the marker (safe path)."""
        self._write_marker(tmp_path)
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        assert sm._read_unshallow_done(self._make_mock_git(boundary=None)) is False

    def test_missing_workspace_path_attribute_returns_false(self) -> None:
        # Some tests build SessionManager via __new__ without setting workspace_path.
        sm = SessionManager.__new__(SessionManager)
        sm.env_tags = {}
        assert sm._read_unshallow_done(self._make_mock_git()) is False

    def test_mark_writes_expected_payload(self, tmp_path) -> None:
        import json as _json

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sm._mark_unshallow_done(self._make_mock_git(head_sha="head-sha", boundary=("boundary-1", "boundary-2")))
        marker_path = tmp_path / ".testoptimization" / "git" / "dd-trace-py.unshallow-done"
        data = _json.loads(marker_path.read_text())
        assert data["head_sha"] == "head-sha"
        assert data["shallow_boundary"] == ["boundary-1", "boundary-2"]
        assert isinstance(data["timestamp"], (int, float))

    def test_mark_noop_without_local_head(self, tmp_path) -> None:
        sm = self._make_sm(tmp_path, head_sha=None)
        sm._mark_unshallow_done(self._make_mock_git(head_sha=""))
        assert not (tmp_path / ".testoptimization" / "git" / "dd-trace-py.unshallow-done").exists()

    def test_mark_noop_without_boundary(self, tmp_path) -> None:
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sm._mark_unshallow_done(self._make_mock_git(boundary=None))
        assert not (tmp_path / ".testoptimization" / "git" / "dd-trace-py.unshallow-done").exists()

    def test_mark_noop_without_workspace_path(self) -> None:
        sm = SessionManager.__new__(SessionManager)
        sm.env_tags = {}
        sm._mark_unshallow_done(self._make_mock_git())  # must not raise

    def test_upload_git_data_skips_fetch_when_marker_present(self, tmp_path) -> None:
        """A follow-up pytest command (marker present) skips the fetch entirely.

        The local history is already the post-fetch one, so the local merge-base
        attempt is authoritative: one merge-base call, warning level on failure.
        """

        from ddtrace.testing.internal.git import GitTag

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA] = "base-sha"
        sm.env_tags[GitTag.COMMIT_HEAD_SHA] = "head-sha"
        self._write_marker(tmp_path)
        # Backend already knows all commits — only the merge-base needs the fetch.
        sm.api_client.get_known_commits.return_value = ["commit-1", "commit-2"]

        mock_git = self._make_mock_git(merge_base="merge-base-sha")

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        mock_git.try_all_unshallow_repository_methods.assert_not_called()
        # Authoritative single local computation (not the quiet pre-fetch probe).
        mock_git.get_merge_base.assert_called_once_with("base-sha", "head-sha", warn=True)
        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == "merge-base-sha"
        mock_git.pack_objects.assert_not_called()
        sm.api_client.send_git_pack_file.assert_not_called()

    def test_upload_git_data_uploads_missing_commits_without_fetch_when_marker_present(self, tmp_path) -> None:
        """With the marker present, missing commits are uploaded from local history without a fetch.

        A failed upload in a previous command retries the pack upload here; only
        the network fetch is skipped, since the history it would produce is
        already local.
        """

        from ddtrace.testing.internal.git import GitTag

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA] = "base-sha"
        sm.env_tags[GitTag.COMMIT_HEAD_SHA] = "head-sha"
        self._write_marker(tmp_path)
        sm.api_client.get_known_commits.return_value = []  # everything missing

        mock_git = self._make_mock_git(merge_base="merge-base-sha")
        mock_git.pack_objects.return_value = iter([tmp_path / "pack-1.pack"])
        sm.api_client.send_git_pack_file.return_value = 123

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        mock_git.try_all_unshallow_repository_methods.assert_not_called()
        mock_git.get_filtered_revisions.assert_called_once()
        mock_git.pack_objects.assert_called_once()
        sm.api_client.send_git_pack_file.assert_called()

    def test_upload_git_data_writes_marker_after_successful_fetch(self, tmp_path) -> None:
        """A successful unshallow fetch persists the marker for follow-up commands."""
        import json as _json

        from ddtrace.testing.internal.git import GitTag

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA] = "base-sha"
        sm.env_tags[GitTag.COMMIT_HEAD_SHA] = "head-sha"
        sm.api_client.get_known_commits.return_value = ["commit-1", "commit-2"]

        mock_git = self._make_mock_git(merge_base="merge-base-sha", try_all=True)

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        marker_path = tmp_path / ".testoptimization" / "git" / "dd-trace-py.unshallow-done"
        assert marker_path.exists()
        marker_data = _json.loads(marker_path.read_text())
        assert marker_data["head_sha"] == "head-sha"
        assert marker_data["shallow_boundary"] == ["boundary-1", "boundary-2"]

    def test_upload_git_data_does_not_write_marker_when_fetch_fails(self, tmp_path) -> None:
        """A failed fetch leaves no marker, so the next command retries it."""
        from ddtrace.testing.internal.git import GitTag

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA] = "base-sha"
        sm.env_tags[GitTag.COMMIT_HEAD_SHA] = "head-sha"
        sm.api_client.get_known_commits.return_value = ["commit-1", "commit-2"]

        mock_git = self._make_mock_git(merge_base="local-merge-base", try_all=False)

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        assert not (tmp_path / ".testoptimization" / "git" / "dd-trace-py.unshallow-done").exists()

    def test_upload_git_data_fetches_again_when_marker_head_differs(self, tmp_path) -> None:
        """A marker left by a previous CI run on a different commit does not suppress the fetch."""

        from ddtrace.testing.internal.git import GitTag

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA] = "base-sha"
        sm.env_tags[GitTag.COMMIT_HEAD_SHA] = "head-sha"
        self._write_marker(tmp_path, head_sha="previous-head-sha")
        sm.api_client.get_known_commits.return_value = ["commit-1", "commit-2"]

        mock_git = self._make_mock_git(merge_base="merge-base-sha")

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        mock_git.try_all_unshallow_repository_methods.assert_called_once()
        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == "merge-base-sha"

    def test_upload_git_data_fetches_again_when_reshallowed(self, tmp_path) -> None:
        """Same HEAD but a re-truncated history: the recorded boundary rejects the marker."""
        from ddtrace.testing.internal.git import GitTag

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA] = "base-sha"
        sm.env_tags[GitTag.COMMIT_HEAD_SHA] = "head-sha"
        # Marker recorded the boundary from the earlier fetch; the checkout was
        # re-shallowed, so the current boundary differs.
        self._write_marker(tmp_path, boundary=("old-boundary-1", "old-boundary-2"))
        sm.api_client.get_known_commits.return_value = ["commit-1", "commit-2"]

        mock_git = self._make_mock_git(merge_base="merge-base-sha", boundary=("head-sha",))

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        mock_git.try_all_unshallow_repository_methods.assert_called_once()
        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == "merge-base-sha"

    def test_upload_git_data_marker_survives_cleanup(self, tmp_path) -> None:
        """cleanup_upload_artifacts keeps the marker: its value is to outlive the session."""

        sm = self._make_sm(tmp_path, head_sha="head-sha")
        self._write_marker(tmp_path)
        # The upload sentinel (in .git/) is removed, the unshallow marker (in
        # .testoptimization/git/) is not.
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "dd-trace-py.upload-done").write_text("{}")

        sm.cleanup_upload_artifacts()

        assert not (tmp_path / ".git" / "dd-trace-py.upload-done").exists()
        assert (tmp_path / ".testoptimization" / "git" / "dd-trace-py.unshallow-done").exists()


class TestUploadLock:
    """Tests for the cross-process lock around upload_git_data."""

    def _make_sm(self, workspace_path, head_sha: t.Optional[str] = None) -> t.Any:
        from ddtrace.testing.internal.git import GitTag

        sm = SessionManager.__new__(SessionManager)
        sm.workspace_path = workspace_path
        sm._git_directory = Path(workspace_path) / ".git"
        sm.env_tags = {GitTag.COMMIT_SHA: head_sha} if head_sha else {}
        sm.api_client = Mock()
        sm.api_client.get_known_commits.return_value = []
        return sm

    def test_lock_acquired_when_no_contention(self, tmp_path) -> None:
        """Single process: lock yields True and runs the upload body."""
        (tmp_path / ".git").mkdir()
        sm = self._make_sm(tmp_path, head_sha="head-sha")

        with sm._upload_lock() as acquired:
            assert acquired is True

    def test_lock_yields_true_when_path_unavailable(self) -> None:
        """Without workspace_path there is no peer coordination possible; yield True (proceed as sole uploader)."""
        sm = SessionManager.__new__(SessionManager)
        sm.env_tags = {}

        with sm._upload_lock() as acquired:
            assert acquired is True

    def test_lock_yields_true_when_fcntl_unavailable(self, tmp_path) -> None:
        """If fcntl is unavailable (e.g. Windows), no coordination is possible; yield True (sole uploader)."""
        (tmp_path / ".git").mkdir()
        sm = self._make_sm(tmp_path, head_sha="head-sha")

        with patch("ddtrace.testing.internal.session_manager._FCNTL_AVAILABLE", False):
            with sm._upload_lock() as acquired:
                assert acquired is True

    def test_lock_yields_false_on_timeout(self, tmp_path) -> None:
        """If flock keeps raising BlockingIOError past the deadline, yield False."""
        (tmp_path / ".git").mkdir()
        sm = self._make_sm(tmp_path, head_sha="head-sha")

        # Force flock to always say "would block" and drive time forward past the deadline.
        with (
            patch("ddtrace.testing.internal.session_manager.fcntl.flock", side_effect=BlockingIOError()),
            patch("ddtrace.testing.internal.session_manager.time.monotonic", side_effect=[0.0, 9999.0]),
            patch("ddtrace.testing.internal.session_manager.time.sleep"),
        ):
            with sm._upload_lock() as acquired:
                assert acquired is False

    def test_upload_git_data_runs_under_lock(self, tmp_path) -> None:
        """upload_git_data acquires the lock and proceeds to the upload work."""
        from ddtrace.testing.internal.git import GitTag

        (tmp_path / ".git").mkdir()
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sm.api_client.get_known_commits.return_value = ["c1"]

        mock_git = Mock()
        mock_git.get_latest_commits.return_value = ["c1"]
        mock_git.is_shallow_repository.return_value = False

        with (
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git) as mock_git_cls,
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        mock_git_cls.assert_called_once()
        # Sentinel should be there now — a second call should short-circuit.
        sentinel_path = tmp_path / ".git" / "dd-trace-py.upload-done"
        assert sentinel_path.exists()
        assert sm.env_tags.get(GitTag.COMMIT_SHA) == "head-sha"

    def test_upload_git_data_rechecks_sentinel_after_lock(self, tmp_path) -> None:
        """If a peer writes the sentinel while we wait for the lock, we skip on re-check."""
        import time as _time

        from ddtrace.testing.internal.git import GitTag

        (tmp_path / ".git").mkdir()
        sm = self._make_sm(tmp_path, head_sha="head-sha")

        @contextmanager
        def fake_lock_with_peer_completion():
            # Simulate: while we waited for the lock, a peer finished and wrote the sentinel.
            (tmp_path / ".git" / "dd-trace-py.upload-done").write_text(
                _json.dumps({"head_sha": "head-sha", "timestamp": _time.time(), "merge_base_sha": "peer-mb"})
            )
            yield True

        import json as _json

        with (
            patch.object(sm, "_upload_lock", fake_lock_with_peer_completion),
            patch("ddtrace.testing.internal.session_manager.Git") as mock_git_cls,
        ):
            sm.upload_git_data()

        mock_git_cls.assert_not_called()
        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == "peer-mb"

    def test_upload_git_data_skips_when_lock_times_out(self, tmp_path) -> None:
        """If the lock times out (peer is alive and uploading), the upload is skipped.

        A timeout means a peer is alive and uploading; a crashed peer would have
        released the flock lock immediately. We bail rather than duplicate the work.
        """
        (tmp_path / ".git").mkdir()
        sm = self._make_sm(tmp_path, head_sha="head-sha")

        @contextmanager
        def no_lock():
            yield False  # timeout: live peer holds the lock

        with (
            patch.object(sm, "_upload_lock", no_lock),
            patch("ddtrace.testing.internal.session_manager.Git") as mock_git_cls,
        ):
            sm.upload_git_data()

        # Full upload skipped, but Git() was still instantiated to compute merge-base.
        mock_git_cls.assert_called_once()

    def test_upload_git_data_computes_merge_base_on_lock_timeout(self, tmp_path) -> None:
        """On lock timeout with no sentinel, merge-base is computed directly (no upload)."""
        from ddtrace.testing.internal.git import GitTag
        from tests.testing.mocks import get_mock_git_instance

        (tmp_path / ".git").mkdir()
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA] = "base"
        sm.env_tags[GitTag.COMMIT_HEAD_SHA] = "head"

        mock_git = get_mock_git_instance()
        mock_git.get_merge_base.return_value = "merge-base-sha"

        @contextmanager
        def no_lock():
            yield False

        with (
            patch.object(sm, "_upload_lock", no_lock),
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
            patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
        ):
            sm.upload_git_data()

        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == "merge-base-sha"

    def test_upload_git_data_applies_sentinel_on_lock_timeout(self, tmp_path) -> None:
        """When the lock times out but the peer wrote the sentinel while we waited, apply it."""
        import json as _json
        import time as _time

        from ddtrace.testing.internal.git import GitTag

        (tmp_path / ".git").mkdir()
        sm = self._make_sm(tmp_path, head_sha="head-sha")

        @contextmanager
        def no_lock():
            # Simulate: peer finished and wrote the sentinel just before our timeout fired.
            (tmp_path / ".git" / "dd-trace-py.upload-done").write_text(
                _json.dumps({"head_sha": "head-sha", "timestamp": _time.time(), "merge_base_sha": "peer-mb"})
            )
            yield False  # timeout: live peer holds the lock

        with (
            patch.object(sm, "_upload_lock", no_lock),
            patch("ddtrace.testing.internal.session_manager.Git") as mock_git_cls,
        ):
            sm.upload_git_data()

        mock_git_cls.assert_not_called()
        assert sm.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] == "peer-mb"

    def test_cleanup_removes_sentinel_only(self, tmp_path) -> None:
        """cleanup_upload_artifacts() deletes the sentinel but preserves the lock file.

        The lock file must not be deleted because another pytest controller
        sharing the same workspace may still rely on it for flock coordination.
        Deleting it would cause a new inode to be created on next open, breaking
        the lock for any process that still holds the old inode.
        """
        (tmp_path / ".git").mkdir()
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sentinel = tmp_path / ".git" / "dd-trace-py.upload-done"
        lock = tmp_path / ".git" / "dd-trace-py.upload.lock"
        sentinel.write_text("{}")
        lock.write_text("")

        sm.cleanup_upload_artifacts()

        assert not sentinel.exists()
        assert lock.exists(), "Lock file must be preserved to avoid split-lock-inode races"

    def test_cleanup_is_noop_when_files_absent(self, tmp_path) -> None:
        """cleanup_upload_artifacts() does not raise when files are already gone."""
        (tmp_path / ".git").mkdir()
        sm = self._make_sm(tmp_path, head_sha="head-sha")
        sm.cleanup_upload_artifacts()  # no files present — must not raise

    def test_cleanup_is_noop_without_workspace_path(self) -> None:
        """cleanup_upload_artifacts() does not raise when workspace_path is unset."""
        sm = SessionManager.__new__(SessionManager)
        sm.env_tags = {}
        sm.cleanup_upload_artifacts()  # no workspace_path — must not raise


class TestGitCoordination:
    def _manager(self, workspace, head="head-sha"):
        from ddtrace.testing.internal.git import GitTag

        sm = SessionManager.__new__(SessionManager)
        sm.workspace_path = Path(workspace)
        sm.env_tags = {GitTag.COMMIT_SHA: head}
        return sm

    def _publish(self, sm, kind, head):
        from ddtrace.testing.internal.git import GitTag

        if kind == "upload":
            sm.env_tags[GitTag.COMMIT_SHA] = head
            sm._mark_upload_done()
            return sm._upload_sentinel_path()
        git = Mock()
        git.get_commit_sha.return_value = head
        git.get_shallow_boundary.return_value = {head}
        sm._mark_unshallow_done(git)
        return sm._unshallow_done_path()

    def test_worktree_upload_state_stays_private(self, tmp_path) -> None:
        from ddtrace.testing.internal.git import Git

        metadata = tmp_path / "common.git" / "worktrees"
        first = self._manager(tmp_path / "first")
        second = self._manager(tmp_path / "second")
        with patch.object(
            Git, "get_git_path", side_effect=[metadata / "first" / "HEAD", metadata / "second" / "HEAD"]
        ) as resolve:
            assert first._upload_lock_path() == metadata / "first" / "dd-trace-py.upload.lock"
            assert first._upload_sentinel_path() == metadata / "first" / "dd-trace-py.upload-done"
            assert second._upload_lock_path() == metadata / "second" / "dd-trace-py.upload.lock"
            assert second._upload_sentinel_path() == metadata / "second" / "dd-trace-py.upload-done"
        assert resolve.call_count == 2  # Resolution is cached per session.

    @pytest.mark.parametrize("manifest, payloads", [(True, False), (False, True)])
    def test_offline_cleanup_does_not_call_git(self, tmp_path, manifest, payloads) -> None:
        sm = self._manager(tmp_path)
        offline = Mock(manifest_enabled=manifest, payload_files_enabled=payloads)
        with (
            patch("ddtrace.testing.internal.session_manager.get_offline_mode", return_value=offline),
            patch("ddtrace.testing.internal.session_manager.Git") as git,
        ):
            sm.cleanup_upload_artifacts()
        git.assert_not_called()

    @pytest.mark.parametrize("failure", ["", OSError("Git metadata unavailable")])
    def test_unknown_git_directory_disables_upload_coordination(self, tmp_path, failure) -> None:
        from ddtrace.testing.internal.git import Git

        sm = self._manager(tmp_path)
        mock_git_output = (
            patch.object(Git, "_git_output", side_effect=failure)
            if isinstance(failure, OSError)
            else patch.object(Git, "_git_output", return_value=failure)
        )
        with mock_git_output:
            assert sm._upload_sentinel_path() is None
            assert sm._upload_lock_path() is None
            with sm._upload_lock() as acquired:
                assert acquired is True

    def test_gitfile_and_symlink_use_actual_metadata(self, git_repo_empty, tmp_path) -> None:
        from ddtrace.testing.internal.git import Git

        metadata = tmp_path / "metadata"
        result = Git(cwd=git_repo_empty)._call_git(["init", "--separate-git-dir", str(metadata)])
        assert result.return_code == 0, result.stderr
        alias = tmp_path / "alias"
        alias.symlink_to(git_repo_empty, target_is_directory=True)
        sm = self._manager(alias)

        assert sm._upload_lock_path() == metadata / "dd-trace-py.upload.lock"
        assert sm._upload_sentinel_path() == metadata / "dd-trace-py.upload-done"
        with sm._upload_lock() as acquired:
            assert acquired is True
            sm._mark_upload_done()
        assert sm._read_upload_sentinel() is not None
        sm.cleanup_upload_artifacts()
        assert not sm._upload_sentinel_path().exists()
        assert sm._upload_lock_path().exists()

    @pytest.mark.skipif(sys.platform == "win32", reason="Requires POSIX file locking")
    def test_upload_lock_coordinates_processes_through_symlink(self, git_repo_empty, tmp_path) -> None:
        alias = tmp_path / "alias"
        alias.symlink_to(git_repo_empty, target_is_directory=True)
        sm = self._manager(alias)
        lock = Path(git_repo_empty) / ".git" / "dd-trace-py.upload.lock"
        code = (
            "import fcntl, sys\n"
            "with open(sys.argv[1], 'a') as lock:\n"
            "    fcntl.flock(lock, fcntl.LOCK_EX)\n"
            "    print('locked', flush=True)\n"
            "    sys.stdin.readline()\n"
        )
        with subprocess.Popen(
            [sys.executable, "-c", code, str(lock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        ) as peer:
            try:
                assert peer.stdout is not None
                assert peer.stdout.readline() == "locked\n"
                with patch("ddtrace.testing.internal.session_manager.time.monotonic", side_effect=[0, 9999]):
                    with sm._upload_lock() as acquired:
                        assert acquired is False
            finally:
                peer.communicate("release\n", timeout=10)
        assert peer.returncode == 0
        with sm._upload_lock() as acquired:
            assert acquired is True

    @pytest.mark.parametrize("kind", ["upload", "unshallow"])
    def test_overlapping_marker_writers_publish_complete_payloads(self, git_repo_empty, kind) -> None:
        import json

        first = self._manager(git_repo_empty)
        second = self._manager(git_repo_empty)
        replace = Path.replace
        temporary_paths = []

        def interleave(source, destination):
            temporary_paths.append(source)
            if len(temporary_paths) == 1:
                # Pause the first writer just before publication, and let another finish.
                self._publish(second, kind, "second")
                assert json.loads(destination.read_text())["head_sha"] == "second"
                assert source.exists(), "The second writer must not consume the first writer's temporary file"
            return replace(source, destination)

        with patch.object(Path, "replace", interleave):
            destination = self._publish(first, kind, "first")

        assert len(set(temporary_paths)) == 2
        assert json.loads(destination.read_text())["head_sha"] == "first"
        assert not list(destination.parent.glob("*.tmp"))

    @pytest.mark.parametrize("kind", ["upload", "unshallow"])
    def test_failed_publication_keeps_previous_marker_and_cleans_temporary_file(self, git_repo_empty, kind) -> None:
        import json

        sm = self._manager(git_repo_empty)
        destination = self._publish(sm, kind, "previous")
        with patch.object(Path, "replace", side_effect=OSError("publication failed")):
            self._publish(sm, kind, "new")
        assert json.loads(destination.read_text())["head_sha"] == "previous"
        assert not list(destination.parent.glob("*.tmp"))


class TestParallelInit:
    """Tests for the parallel initialisation of network calls in SessionManager.__init__."""

    def setup_method(self) -> None:
        self.session = TestSession("pytest")
        self.session.set_attributes(
            test_command="pytest --ddtrace", test_framework="pytest", test_framework_version="9.0.0"
        )

    def _make_mock_client(self, **kwargs) -> Mock:
        return mock_api_client_settings(**kwargs)

    # -------------------------------------------------------------------------
    # 1. Happy-path: all three calls are wired up in the parallel block
    # -------------------------------------------------------------------------

    def test_all_three_parallel_calls_are_made(self) -> None:
        """get_known_tests, get_test_management_properties, and upload_git_data are all invoked."""
        mock_client = self._make_mock_client(
            known_tests_enabled=True,
            test_management_enabled=True,
        )
        mock_git = Mock()
        mock_git.get_git_path.return_value = None
        mock_git.get_latest_commits.return_value = ["selected-sha"]
        mock_git.is_shallow_repository.return_value = False
        mock_git.get_filtered_revisions.return_value = []
        mock_git.pack_objects.return_value = iter([])
        with (
            patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client),
            setup_standard_mocks(),
            patch(
                "ddtrace.testing.internal.session_manager.get_env_tags", return_value={"git.commit.sha": "selected-sha"}
            ),
            patch("ddtrace.testing.internal.session_manager.Git", return_value=mock_git),
        ):
            SessionManager(self.session)

        mock_client.get_known_tests.assert_called_once()
        mock_client.get_test_management_properties.assert_called_once()
        # upload_git_data calls get_known_commits under the hood
        mock_client.get_known_commits.assert_called_once()

    def test_known_tests_skipped_when_disabled(self) -> None:
        """get_known_tests is not called when known_tests_enabled is False."""
        mock_client = self._make_mock_client(known_tests_enabled=False)
        with (
            patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client),
            setup_standard_mocks(),
        ):
            SessionManager(self.session)

        mock_client.get_known_tests.assert_not_called()

    def test_test_management_properties_skipped_when_disabled(self) -> None:
        """get_test_management_properties is not called when test_management is disabled."""
        mock_client = self._make_mock_client(test_management_enabled=False)
        with (
            patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client),
            setup_standard_mocks(),
        ):
            SessionManager(self.session)

        mock_client.get_test_management_properties.assert_not_called()

    # -------------------------------------------------------------------------
    # 2. require_git sequential chain: get_skippable_tests uses re-fetched settings
    # -------------------------------------------------------------------------

    def test_require_git_enables_itr_for_skippable_fetch(self) -> None:
        """When the re-fetched settings after git upload enable ITR, get_skippable_tests is called."""
        # First get_settings call: ITR disabled, require_git=True.
        settings_before_git = Settings(require_git=True, itr_enabled=False)
        # Second get_settings call (after upload): ITR now enabled.
        settings_after_git = Settings(require_git=False, itr_enabled=True, skipping_enabled=True)

        mock_client = Mock()
        mock_client.get_settings.side_effect = [settings_before_git, settings_after_git]
        mock_client.get_known_tests.return_value = set()
        mock_client.get_test_management_properties.return_value = {}
        mock_client.get_known_commits.return_value = []
        mock_client.send_git_pack_file.return_value = None
        mock_client.get_skippable_tests.return_value = (set(), None)
        mock_client.close.return_value = None
        mock_client.configuration_errors = {}

        with (
            patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client),
            setup_standard_mocks(),
        ):
            sm = SessionManager(self.session)

        # Skippable fetch must have been triggered by the re-fetched settings.
        mock_client.get_skippable_tests.assert_called_once()
        assert sm.settings.itr_enabled is True

    def test_require_git_disables_itr_suppresses_skippable_fetch(self) -> None:
        """When the re-fetched settings disable ITR, get_skippable_tests is NOT called."""
        settings_before_git = Settings(require_git=True, itr_enabled=True, skipping_enabled=True)
        settings_after_git = Settings(require_git=False, itr_enabled=False)

        mock_client = Mock()
        mock_client.get_settings.side_effect = [settings_before_git, settings_after_git]
        mock_client.get_known_tests.return_value = set()
        mock_client.get_test_management_properties.return_value = {}
        mock_client.get_known_commits.return_value = []
        mock_client.send_git_pack_file.return_value = None
        mock_client.get_skippable_tests.return_value = (set(), None)
        mock_client.close.return_value = None
        mock_client.configuration_errors = {}

        with (
            patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client),
            setup_standard_mocks(),
        ):
            sm = SessionManager(self.session)

        mock_client.get_skippable_tests.assert_not_called()
        assert sm.skippable_items == set()

    def test_known_tests_and_test_management_use_pre_upload_settings(self) -> None:
        """known_tests/test_management decisions must use the settings captured before the
        concurrent git-upload thread replaces self.settings, not whatever self.settings happens
        to be when each thread runs (otherwise the outcome would race on thread scheduling).
        """
        settings_before_git = Settings(require_git=True, known_tests_enabled=True)
        settings_before_git.test_management.enabled = True
        settings_after_git = Settings(require_git=False, known_tests_enabled=False)
        settings_after_git.test_management.enabled = False

        mock_client = Mock()
        mock_client.get_settings.side_effect = [settings_before_git, settings_after_git]
        mock_client.get_known_tests.return_value = set()
        mock_client.get_test_management_properties.return_value = {}
        mock_client.get_known_commits.return_value = []
        mock_client.send_git_pack_file.return_value = None
        mock_client.get_skippable_tests.return_value = (set(), None)
        mock_client.close.return_value = None
        mock_client.configuration_errors = {}

        with (
            patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client),
            setup_standard_mocks(),
        ):
            SessionManager(self.session)

        # Both decisions were made when known_tests_enabled/test_management.enabled were True,
        # regardless of the settings refetch triggered by require_git.
        mock_client.get_known_tests.assert_called_once()
        mock_client.get_test_management_properties.assert_called_once()

    # -------------------------------------------------------------------------
    # 3. Exceptions from background threads propagate to the caller
    # -------------------------------------------------------------------------

    def test_exception_in_get_known_tests_propagates(self) -> None:
        """An exception raised by get_known_tests surfaces in the main thread."""
        mock_client = self._make_mock_client(known_tests_enabled=True)
        mock_client.get_known_tests.side_effect = RuntimeError("network failure")

        with (
            patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client),
            setup_standard_mocks(),
            pytest.raises(RuntimeError, match="network failure"),
        ):
            SessionManager(self.session)

    def test_exception_in_get_test_management_properties_propagates(self) -> None:
        """An exception raised by get_test_management_properties surfaces in the main thread."""
        mock_client = self._make_mock_client(test_management_enabled=True)
        mock_client.get_test_management_properties.side_effect = RuntimeError("server error")

        with (
            patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client),
            setup_standard_mocks(),
            pytest.raises(RuntimeError, match="server error"),
        ):
            SessionManager(self.session)

    def test_exception_in_upload_git_data_propagates(self) -> None:
        """An exception raised inside the git-upload thread surfaces in the main thread."""
        mock_client = self._make_mock_client()

        with (
            patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client),
            setup_standard_mocks(),
            patch.object(SessionManager, "upload_git_data", side_effect=RuntimeError("git upload failed")),
            pytest.raises(RuntimeError, match="git upload failed"),
        ):
            SessionManager(self.session)

    # -------------------------------------------------------------------------
    # 4. atf_all_flaky mode: only test management properties, nothing else
    # -------------------------------------------------------------------------

    def test_atf_all_flaky_sets_flag_and_logs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """In ATF-all-flaky mode, atf_all_flaky_tests is True and the count is logged."""
        module_ref = ModuleRef("m")
        suite_ref = SuiteRef(module_ref, "s.py")
        flaky_test = TestRef(suite_ref, "test_flaky")
        props = {flaky_test: TestProperties(attempt_to_fix=True)}

        mock_client = self._make_mock_client(test_management_enabled=True)
        mock_client.get_test_management_properties.return_value = props

        monkeypatch.setenv("_DD_TEST_MANAGEMENT_ATF_ALL_FLAKY", "true")

        with (
            patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client),
            setup_standard_mocks(),
            patch("ddtrace.testing.internal.session_manager.log") as mock_log,
        ):
            sm = SessionManager(self.session)

        assert sm.atf_all_flaky_tests is True
        assert sm.test_properties == props
        # The count log must fire exactly once with the correct number.
        atf_log_calls = [c for c in mock_log.info.call_args_list if "attempt_to_fix" in str(c)]
        assert len(atf_log_calls) == 1
        assert "1" in str(atf_log_calls[0])

    def test_atf_all_flaky_skips_known_tests_and_skippable_but_still_uploads_git(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """In ATF-all-flaky mode, get_known_tests/get_skippable_tests are skipped, but git data is still uploaded."""
        mock_client = self._make_mock_client(test_management_enabled=True, known_tests_enabled=True)
        monkeypatch.setenv("_DD_TEST_MANAGEMENT_ATF_ALL_FLAKY", "true")

        with (
            patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client),
            setup_standard_mocks(),
            patch.object(SessionManager, "upload_git_data") as mock_upload,
        ):
            sm = SessionManager(self.session)

        mock_client.get_known_tests.assert_not_called()
        mock_client.get_skippable_tests.assert_not_called()
        mock_upload.assert_called_once()
        assert sm.known_tests == set()
        assert sm.skippable_items == set()

    def test_non_atf_all_flaky_does_not_set_flag(self) -> None:
        """Without the ATF-all-flaky env var, atf_all_flaky_tests is False."""
        mock_client = self._make_mock_client()
        with (
            patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client),
            setup_standard_mocks(),
        ):
            sm = SessionManager(self.session)

        assert sm.atf_all_flaky_tests is False

    def test_atf_all_flaky_uses_all_statuses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """In ATF-all-flaky mode, get_test_management_properties is called with all statuses."""
        mock_client = self._make_mock_client(test_management_enabled=True)
        monkeypatch.setenv("_DD_TEST_MANAGEMENT_ATF_ALL_FLAKY", "true")

        with (
            patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client),
            setup_standard_mocks(),
        ):
            SessionManager(self.session)

        mock_client.get_test_management_properties.assert_called_once_with(
            statuses=("active", "quarantined", "disabled")
        )


def test_build_real_with_mocks_restores_the_agentless_config() -> None:
    """The builder restores the exact process-wide agentless state after using its patched env.

    Re-reading the ambient environment loses runtime overrides and makes later tests depend on
    execution order.
    """
    from ddtrace.internal.settings._agentless import config as agentless_config

    expected_state = agentless_config.__dict__
    expected_values = dict(expected_state)

    session_manager_mock().build_real_with_mocks(MockDefaults.test_environment())

    assert agentless_config.__dict__ is expected_state
    assert agentless_config.__dict__ == expected_values


@pytest.mark.parametrize("raise_error", [False, True])
def test_mock_test_environment_resolves_and_restores_agentless_config(monkeypatch, raise_error) -> None:
    from ddtrace.internal.settings._agentless import config as agentless_config
    from ddtrace.testing.internal.http import BackendConnectorAgentlessSetup
    from ddtrace.testing.internal.http import BackendConnectorSetup

    # Simulate settings cached before the test's agentless environment was applied.
    monkeypatch.setattr(agentless_config, "ci_visibility", False)
    expected_state = agentless_config.__dict__
    expected_values = dict(expected_state)
    expected_env = dict(os.environ)

    with pytest.raises(RuntimeError, match="test error") if raise_error else nullcontext():
        with mock_test_environment(MockDefaults.test_environment()):
            assert os.environ["DD_CIVISIBILITY_AGENTLESS_ENABLED"] == "true"
            assert agentless_config.ci_visibility is True
            with patch(
                "ddtrace.testing.internal.http.BackendConnector", side_effect=AssertionError("unexpected network")
            ):
                assert isinstance(BackendConnectorSetup.detect_setup(), BackendConnectorAgentlessSetup)
            if raise_error:
                raise RuntimeError("test error")

    assert agentless_config.__dict__ is expected_state
    assert agentless_config.__dict__ == expected_values
    assert dict(os.environ) == expected_env


def test_checkout_root_drives_ownership_metadata_and_requests(tmp_path: Path) -> None:
    from ddtrace.testing.internal.api_client import APIClient
    from ddtrace.testing.internal.git import GitTag

    outer = tmp_path / "workflow"
    inner = outer / "tools"
    inner.mkdir(parents=True)
    (outer / "CODEOWNERS").write_text("* @outer-owner\n")
    (inner / "CODEOWNERS").write_text("* @inner-owner\n")
    tags = {
        CITag.WORKSPACE_PATH: str(outer),
        GitTag.CHECKOUT_ROOT: str(inner),
        GitTag.CHECKOUT_IS_CUSTOM: "true",
        GitTag.COMMIT_SHA: "a" * 40,
        GitTag.REPOSITORY_URL: "https://github.com/example/tools.git",
        GitTag.COMMIT_HEAD_SHA: "f" * 40,
        GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA: "e" * 40,
    }
    with (
        patch("ddtrace.testing.internal.session_manager.TestOptWriter") as writer,
        patch("ddtrace.testing.internal.session_manager.TestCoverageWriter"),
        patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
    ):
        manager = session_manager_mock().with_env_tags(tags).build_real_with_mocks()
    assert manager.workspace_path == inner
    assert manager.codeowners is not None
    assert manager.codeowners.of("test_file.py") == ["@inner-owner"]
    assert manager.env_tags[CITag.WORKSPACE_PATH] == str(outer)
    assert manager.env_tags[GitTag.COMMIT_HEAD_SHA] == "f" * 40
    # Global metadata is attached to tests, suites, modules and sessions.
    writer.return_value.add_metadata.assert_any_call("*", tags)

    connector = Mock()

    def respond(endpoint, *args, **kwargs):
        if endpoint.endswith("/test-management/tests"):
            data = {"data": {"attributes": {"modules": {}}}}
        elif endpoint.endswith("/skippable"):
            data = {"data": [], "meta": {"correlation_id": "id"}}
        else:
            data = {"data": {"attributes": {}}}
        return Mock(parsed_response=data)

    connector.post_json.side_effect = respond
    manager.connector_setup = Mock()
    manager.connector_setup.get_connector_for_subdomain.return_value = connector
    manager.telemetry_api = Mock()
    with patch("ddtrace.testing.internal.session_manager.APIClient", wraps=APIClient):
        client = manager._build_api_client()
    client.get_settings()
    client.get_skippable_tests()
    client.get_test_management_properties()
    assert connector.post_json.call_count == 3
    for request in connector.post_json.call_args_list:
        attributes = request.args[1]["data"]["attributes"]
        assert attributes["sha"] == "a" * 40
        assert attributes["repository_url"] == "https://github.com/example/tools.git"
    assert connector.post_json.call_args_list[0].args[1]["data"]["attributes"]["branch"] == ""


@pytest.mark.parametrize("workspace_kind", ["missing", "file"])
@pytest.mark.parametrize("upload_path", ["enabled", "disabled", "lock-timeout"])
def test_unavailable_ci_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workspace_kind: str, upload_path: str
) -> None:
    from ddtrace.testing.internal.git import GitTag

    workspace = tmp_path / "host-workspace"
    if workspace_kind == "file":
        workspace.write_text("not a directory")
    manager = SessionManager.__new__(SessionManager)
    manager.workspace_path = workspace
    manager.env_tags = {
        CITag.WORKSPACE_PATH: str(workspace),
        GitTag.COMMIT_SHA: "a" * 40,
        GitTag.COMMIT_HEAD_SHA: "a" * 40,
        GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA: "b" * 40,
    }
    expected_tags = manager.env_tags.copy()
    manager.api_client = Mock()
    monkeypatch.setenv("DD_CIVISIBILITY_GIT_UPLOAD_ENABLED", "false" if upload_path == "disabled" else "true")
    lock = (
        patch.object(manager, "_upload_lock", return_value=nullcontext(False))
        if upload_path == "lock-timeout"
        else nullcontext()
    )
    with (
        lock,
        patch(
            "ddtrace.testing.internal.session_manager.get_offline_mode",
            return_value=Mock(manifest_enabled=False, payload_files_enabled=False),
        ),
        patch("ddtrace.testing.internal.session_manager.TelemetryAPI"),
    ):
        manager.upload_git_data()
        manager.cleanup_upload_artifacts()
    manager.api_client.get_known_commits.assert_not_called()
    assert manager.env_tags == expected_tags
