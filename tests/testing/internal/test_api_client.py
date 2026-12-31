import json
import logging
from pathlib import Path
import typing as t
from unittest.mock import Mock
from unittest.mock import call
from unittest.mock import patch
import uuid

import pytest

from ddtrace.internal.test_visibility.coverage_report_utils import _get_code_coverage_flags
from ddtrace.testing.internal.api_client import APIClient
from ddtrace.testing.internal.ci import CITag
from ddtrace.testing.internal.constants import ITRSkippingLevel
from ddtrace.testing.internal.git import GitTag
from ddtrace.testing.internal.http import BackendResult
from ddtrace.testing.internal.http import FileAttachment
from ddtrace.testing.internal.logging import testing_logger
from ddtrace.testing.internal.settings_data import TestProperties
from ddtrace.testing.internal.telemetry import ErrorType
from ddtrace.testing.internal.test_data import ModuleRef
from ddtrace.testing.internal.test_data import SuiteRef
from ddtrace.testing.internal.test_data import TestRef
from ddtrace.testing.internal.test_data import TestTag
from tests.testing.mocks import mock_backend_connector


@pytest.fixture
def reset_code_coverage_flags_cache():
    _get_code_coverage_flags.cache_clear()
    yield
    _get_code_coverage_flags.cache_clear()


@pytest.fixture(scope="module", autouse=True)
def override_testing_logger():
    # This is needed for the caplog fixture to work correctly, if previous tests have caused
    # `ddtrace.testing.internal.logging.setup_logging()` to be called.
    testing_logger.propagate = True


class TestAPIClientGetSettings:
    @pytest.mark.parametrize(
        "git_ref,expected_branch",
        [
            ({GitTag.BRANCH: "some-branch"}, "some-branch"),
            ({GitTag.TAG: "v1.0"}, "v1.0"),
        ],
    )
    @pytest.mark.parametrize(
        "efd_enabled, atr_enabled, test_management_enabled, attempt_to_fix_retries, "
        "known_tests_enabled, coverage_enabled, skipping_enabled, require_git, itr_enabled",
        [
            (True, True, True, 30, True, True, True, True, True),
            (False, False, False, 40, False, False, False, False, False),
            (True, False, True, 50, True, False, True, False, True),
        ],
    )
    def test_get_settings(
        self,
        mock_telemetry: Mock,
        git_ref: dict[str, str],
        expected_branch: str,
        efd_enabled: bool,
        atr_enabled: bool,
        test_management_enabled: bool,
        attempt_to_fix_retries: int,
        known_tests_enabled: bool,
        coverage_enabled: bool,
        skipping_enabled: bool,
        require_git: bool,
        itr_enabled: bool,
    ) -> None:
        mock_connector = (
            mock_backend_connector()
            .with_post_json_response(
                endpoint="/api/v2/libraries/tests/services/setting",
                response_data={
                    "data": {
                        "attributes": {
                            "code_coverage": coverage_enabled,
                            "coverage_report_upload_enabled": False,
                            "di_enabled": False,
                            "early_flake_detection": {
                                "enabled": efd_enabled,
                                "faulty_session_threshold": 30,
                                "slow_test_retries": {"10s": 5, "30s": 3, "5m": 2, "5s": 10},
                            },
                            "flaky_test_retries_enabled": atr_enabled,
                            "impacted_tests_enabled": False,
                            "itr_enabled": itr_enabled,
                            "known_tests_enabled": known_tests_enabled,
                            "require_git": require_git,
                            "test_management": {
                                "attempt_to_fix_retries": attempt_to_fix_retries,
                                "enabled": test_management_enabled,
                            },
                            "tests_skipping": skipping_enabled,
                        },
                        "id": "00000000-0000-0000-0000-000000000000",
                        "type": "ci_app_tracers_test_service_settings",
                    }
                },
            )
            .build()
        )
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                **git_ref,
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            settings = api_client.get_settings()

        assert mock_connector.post_json.call_args_list == [
            call(
                "/api/v2/libraries/tests/services/setting",
                {
                    "data": {
                        "id": "00000000-0000-0000-0000-000000000000",
                        "type": "ci_app_test_service_libraries_settings",
                        "attributes": {
                            "test_level": "test",
                            "service": "some-service",
                            "env": "some-env",
                            "repository_url": "http://github.com/DataDog/some-repo.git",
                            "sha": "abcd1234",
                            "branch": expected_branch,
                            "configurations": {"os.platform": "Linux"},
                        },
                    }
                },
                telemetry=mock_telemetry.with_request_metric_names.return_value,
            )
        ]

        assert settings.early_flake_detection.enabled == efd_enabled
        assert settings.auto_test_retries.enabled == atr_enabled
        assert settings.test_management.enabled == test_management_enabled
        assert settings.test_management.attempt_to_fix_retries == attempt_to_fix_retries
        assert settings.known_tests_enabled == known_tests_enabled
        assert settings.coverage_enabled == coverage_enabled
        assert settings.skipping_enabled == skipping_enabled
        assert settings.require_git == require_git
        assert settings.itr_enabled == itr_enabled

    def test_get_settings_missing_git_data(self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture) -> None:
        mock_connector = mock_backend_connector().build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={},
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                settings = api_client.get_settings()

        assert "Git info not available" in caplog.text
        assert mock_connector.post_json.call_args_list == []

        assert settings.early_flake_detection.enabled is False
        assert settings.auto_test_retries.enabled is False
        assert settings.test_management.enabled is False
        assert settings.test_management.attempt_to_fix_retries == 20
        assert settings.known_tests_enabled is False
        assert settings.coverage_enabled is False
        assert settings.skipping_enabled is False
        assert settings.require_git is False
        assert settings.itr_enabled is False

        assert api_client.configuration_errors == {TestTag.LIBRARY_CONFIGURATION_ERROR_SETTINGS: "true"}

        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == [
            call(ErrorType.UNKNOWN)
        ]

    @pytest.mark.parametrize(
        "git_ref",
        [
            {},
            {GitTag.BRANCH: ""},
            {GitTag.BRANCH: "", GitTag.TAG: ""},
        ],
    )
    def test_get_settings_missing_branch_skips_request(
        self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture, git_ref: dict[str, str]
    ) -> None:
        mock_connector = mock_backend_connector().build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                **git_ref,
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with caplog.at_level(level=logging.WARNING, logger="ddtrace.testing"):
            settings = api_client.get_settings()

        assert "Git branch not available, skipping settings request" in caplog.text
        assert mock_connector.post_json.call_args_list == []

        assert settings.early_flake_detection.enabled is False
        assert settings.auto_test_retries.enabled is False
        assert settings.test_management.enabled is False
        assert settings.test_management.attempt_to_fix_retries == 20
        assert settings.known_tests_enabled is False
        assert settings.coverage_enabled is False
        assert settings.skipping_enabled is False
        assert settings.require_git is False
        assert settings.itr_enabled is False

        assert api_client.configuration_errors == {TestTag.LIBRARY_CONFIGURATION_ERROR_SETTINGS: "true"}
        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == [
            call(ErrorType.UNKNOWN)
        ]

    def test_get_settings_fail_http_request(self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture) -> None:
        mock_connector = Mock()
        mock_connector.post_json.return_value = BackendResult(
            error_type=ErrorType.UNKNOWN, error_description="No can do"
        )
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                settings = api_client.get_settings()

        assert "Error getting settings from API: No can do" in caplog.text

        assert settings.early_flake_detection.enabled is False
        assert settings.auto_test_retries.enabled is False
        assert settings.test_management.enabled is False
        assert settings.test_management.attempt_to_fix_retries == 20
        assert settings.known_tests_enabled is False
        assert settings.coverage_enabled is False
        assert settings.skipping_enabled is False
        assert settings.require_git is False
        assert settings.itr_enabled is False

        assert api_client.configuration_errors == {TestTag.LIBRARY_CONFIGURATION_ERROR_SETTINGS: "true"}

        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == []

    def test_get_settings_errors_in_response(self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture) -> None:
        mock_connector = (
            mock_backend_connector().with_post_json_response(
                endpoint="/api/v2/libraries/tests/services/setting", response_data={"errors": "Weird stuff"}
            )
        ).build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                settings = api_client.get_settings()

        assert "Error getting settings from API" in caplog.text
        assert "'data'" in caplog.text

        assert settings.early_flake_detection.enabled is False
        assert settings.auto_test_retries.enabled is False
        assert settings.test_management.enabled is False
        assert settings.test_management.attempt_to_fix_retries == 20
        assert settings.known_tests_enabled is False
        assert settings.coverage_enabled is False
        assert settings.skipping_enabled is False
        assert settings.require_git is False
        assert settings.itr_enabled is False

        assert api_client.configuration_errors == {TestTag.LIBRARY_CONFIGURATION_ERROR_SETTINGS: "true"}

        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == [
            call(ErrorType.BAD_JSON)
        ]

    def test_get_settings_no_error_on_success(self, mock_telemetry: Mock) -> None:
        mock_connector = (
            mock_backend_connector()
            .with_post_json_response(
                endpoint="/api/v2/libraries/tests/services/setting",
                response_data={
                    "data": {
                        "attributes": {
                            "code_coverage": False,
                            "coverage_report_upload_enabled": False,
                            "di_enabled": False,
                            "early_flake_detection": {
                                "enabled": False,
                                "faulty_session_threshold": 30,
                                "slow_test_retries": {"10s": 5, "30s": 3, "5m": 2, "5s": 10},
                            },
                            "flaky_test_retries_enabled": False,
                            "impacted_tests_enabled": False,
                            "itr_enabled": False,
                            "known_tests_enabled": False,
                            "require_git": False,
                            "test_management": {"attempt_to_fix_retries": 20, "enabled": False},
                            "tests_skipping": False,
                        },
                        "id": "00000000-0000-0000-0000-000000000000",
                        "type": "ci_app_tracers_test_service_settings",
                    }
                },
            )
            .build()
        )
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={"os.platform": "Linux"},
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            api_client.get_settings()

        assert api_client.configuration_errors == {}


class TestAPIClientGetKnownTests:
    def test_get_known_tests(self, mock_telemetry: Mock) -> None:
        mock_connector = (
            mock_backend_connector().with_post_json_response(
                endpoint="/api/v2/ci/libraries/tests",
                response_data={
                    "data": {
                        "attributes": {
                            "tests": {
                                "some-module": {
                                    "test_simple.py": ["test_01", "test_02"],
                                    "test_second.py": ["test_01", "test_02", "test_03"],
                                }
                            }
                        },
                        "id": "F4Go_FYpcB0",
                        "type": "ci_app_libraries_tests",
                    }
                },
            )
        ).build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            known_tests = api_client.get_known_tests()

        assert mock_connector.post_json.call_args_list == [
            call(
                "/api/v2/ci/libraries/tests",
                {
                    "data": {
                        "id": "00000000-0000-0000-0000-000000000000",
                        "type": "ci_app_libraries_tests_request",
                        "attributes": {
                            "service": "some-service",
                            "env": "some-env",
                            "repository_url": "http://github.com/DataDog/some-repo.git",
                            "configurations": {"os.platform": "Linux"},
                            "page_info": {},
                        },
                    }
                },
                telemetry=mock_telemetry.with_request_metric_names.return_value,
            )
        ]

        assert known_tests == {
            TestRef(SuiteRef(ModuleRef("some-module"), "test_simple.py"), "test_01"),
            TestRef(SuiteRef(ModuleRef("some-module"), "test_simple.py"), "test_02"),
            TestRef(SuiteRef(ModuleRef("some-module"), "test_second.py"), "test_01"),
            TestRef(SuiteRef(ModuleRef("some-module"), "test_second.py"), "test_02"),
            TestRef(SuiteRef(ModuleRef("some-module"), "test_second.py"), "test_03"),
        }

        mock_telemetry.record_known_tests_pages_fetched.assert_called_once_with(1)
        assert mock_telemetry.record_known_tests_total_fetch_ms.call_count == 1
        assert mock_telemetry.record_known_tests_total_request_ms.call_count == 1

    def test_get_known_tests_pagination_sends_page_info_correctly(self, mock_telemetry: Mock) -> None:
        """First page sends empty page_info; second page sends only page_state."""
        page1_response = {
            "data": {
                "attributes": {
                    "tests": {"mod1": {"suite1.py": ["test_a"]}},
                    "page_info": {"has_next": True, "cursor": "cursor-page-1"},
                },
                "id": "F4Go_FYpcB0",
                "type": "ci_app_libraries_tests",
            }
        }
        page2_response = {
            "data": {
                "attributes": {
                    "tests": {"mod2": {"suite2.py": ["test_b"]}},
                },
                "id": "F4Go_FYpcB0",
                "type": "ci_app_libraries_tests",
            }
        }
        mock_connector = mock_backend_connector().build()
        mock_connector.post_json.side_effect = [
            BackendResult(response=Mock(status=200), parsed_response=page1_response),
            BackendResult(response=Mock(status=200), parsed_response=page2_response),
        ]
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="svc",
            env="env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/org/repo.git",
                GitTag.COMMIT_SHA: "sha",
                GitTag.BRANCH: "main",
                GitTag.COMMIT_MESSAGE: "msg",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={"os.platform": "Linux"},
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            known_tests = api_client.get_known_tests()

        assert len(mock_connector.post_json.call_args_list) == 2
        assert mock_connector.post_json.call_args_list[0][0][1]["data"]["attributes"]["page_info"] == {}
        assert mock_connector.post_json.call_args_list[1][0][1]["data"]["attributes"]["page_info"] == {
            "page_state": "cursor-page-1"
        }
        assert known_tests == {
            TestRef(SuiteRef(ModuleRef("mod1"), "suite1.py"), "test_a"),
            TestRef(SuiteRef(ModuleRef("mod2"), "suite2.py"), "test_b"),
        }

        mock_telemetry.record_known_tests_pages_fetched.assert_called_once_with(2)
        assert mock_telemetry.record_known_tests_total_fetch_ms.call_count == 1
        assert mock_telemetry.record_known_tests_total_request_ms.call_count == 1
        # Total fetch time should be >= sum of request times
        total_fetch_ms = mock_telemetry.record_known_tests_total_fetch_ms.call_args_list[0][0][0]
        total_request_ms = mock_telemetry.record_known_tests_total_request_ms.call_args_list[0][0][0]
        assert total_fetch_ms >= total_request_ms

    @pytest.mark.parametrize("fail_second_page", [False, True])
    def test_pagination_metrics_measure_page_calls_and_discard_partial_fetches(
        self, mock_telemetry: Mock, fail_second_page: bool
    ) -> None:
        first_page = BackendResult(
            parsed_response={
                "data": {
                    "attributes": {
                        "tests": {"mod": {"suite": ["test"]}},
                        "page_info": {"has_next": True, "cursor": "next"},
                    }
                }
            }
        )
        second_page = BackendResult(parsed_response={"data": {"attributes": {"tests": {"mod": {"suite": ["test"]}}}}})
        connector = Mock()
        connector.post_json.side_effect = [first_page, TimeoutError() if fail_second_page else second_page]
        setup = Mock()
        setup.get_connector_for_subdomain.return_value = connector
        client = APIClient(
            "svc", "env", {GitTag.REPOSITORY_URL: "repo"}, ITRSkippingLevel.TEST, {}, setup, mock_telemetry
        )
        watches = [Mock(elapsed=Mock(return_value=seconds)) for seconds in [10.0, 1.25, 2.5]]

        with patch("ddtrace.testing.internal.api_client.StopWatch", side_effect=watches):
            result = client.get_known_tests()

        assert connector.post_json.call_count == 2
        if fail_second_page:
            assert result == set()
            mock_telemetry.record_known_tests_pages_fetched.assert_not_called()
            mock_telemetry.record_known_tests_total_fetch_ms.assert_not_called()
            mock_telemetry.record_known_tests_total_request_ms.assert_not_called()
        else:
            assert result == {TestRef(SuiteRef(ModuleRef("mod"), "suite"), "test")}
            mock_telemetry.record_known_tests_pages_fetched.assert_called_once_with(2)
            mock_telemetry.record_known_tests_total_fetch_ms.assert_called_once_with(10000.0)
            mock_telemetry.record_known_tests_total_request_ms.assert_called_once_with(3750.0)
            mock_telemetry.record_known_tests_count.assert_called_once_with(1)

    def test_get_known_tests_max_pages_limit_bails_and_disables_known_tests(
        self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """
        When _DD_CIVISIBILITY_KNOWN_TESTS_MAX_PAGES=2, only 2 requests are made;
        we log and return empty set (disable known tests).
        """
        monkeypatch.setenv("_DD_CIVISIBILITY_KNOWN_TESTS_MAX_PAGES", "2")

        page1_response = {
            "data": {
                "attributes": {
                    "tests": {"mod1": {"suite1.py": ["test_one"]}},
                    "page_info": {"has_next": True, "cursor": "cursor-1"},
                },
                "id": "F4Go_FYpcB0",
                "type": "ci_app_libraries_tests",
            }
        }
        page2_response = {
            "data": {
                "attributes": {
                    "tests": {"mod2": {"suite2.py": ["test_two"]}},
                    "page_info": {"has_next": True, "cursor": "cursor-2"},
                },
                "id": "F4Go_FYpcB0",
                "type": "ci_app_libraries_tests",
            }
        }
        page3_response = {
            "data": {
                "attributes": {
                    "tests": {"mod3": {"suite3.py": ["test_three"]}},
                },
                "id": "F4Go_FYpcB0",
                "type": "ci_app_libraries_tests",
            }
        }
        mock_connector = mock_backend_connector().build()
        mock_connector.post_json.side_effect = [
            BackendResult(response=Mock(status=200), parsed_response=page1_response),
            BackendResult(response=Mock(status=200), parsed_response=page2_response),
            BackendResult(response=Mock(status=200), parsed_response=page3_response),
        ]
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="svc",
            env="env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/org/repo.git",
                GitTag.COMMIT_SHA: "sha",
                GitTag.BRANCH: "main",
                GitTag.COMMIT_MESSAGE: "msg",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={"os.platform": "Linux"},
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.WARNING, logger="ddtrace.testing"):
                known_tests = api_client.get_known_tests()

        assert mock_connector.post_json.call_count == 2, "should stop after max_pages=2, not request page 3"
        assert "Known tests pagination exceeded max pages: 2" in caplog.text
        assert known_tests == set()
        assert api_client.configuration_errors == {TestTag.LIBRARY_CONFIGURATION_ERROR_KNOWN_TESTS: "true"}

        mock_telemetry.record_known_tests_pages_fetched.assert_not_called()
        mock_telemetry.record_known_tests_total_fetch_ms.assert_not_called()
        mock_telemetry.record_known_tests_total_request_ms.assert_not_called()

    def test_get_known_tests_max_pages_zero_uses_default(
        self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Non-positive _DD_CIVISIBILITY_KNOWN_TESTS_MAX_PAGES is invalid; we use default and fetch normally."""
        monkeypatch.setenv("_DD_CIVISIBILITY_KNOWN_TESTS_MAX_PAGES", "0")
        mock_connector = (
            mock_backend_connector().with_post_json_response(
                endpoint="/api/v2/ci/libraries/tests",
                response_data={
                    "data": {
                        "attributes": {"tests": {"m": {"s.py": ["t"]}}},
                        "id": "F4Go_FYpcB0",
                        "type": "ci_app_libraries_tests",
                    }
                },
            )
        ).build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector
        api_client = APIClient(
            service="svc",
            env="env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/org/repo.git",
                GitTag.COMMIT_SHA: "sha",
                GitTag.BRANCH: "main",
                GitTag.COMMIT_MESSAGE: "msg",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={"os.platform": "Linux"},
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )
        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.WARNING, logger="ddtrace.testing"):
                known_tests = api_client.get_known_tests()
        assert "_DD_CIVISIBILITY_KNOWN_TESTS_MAX_PAGES must be positive" in caplog.text
        assert known_tests == {TestRef(SuiteRef(ModuleRef("m"), "s.py"), "t")}

    def test_get_known_tests_page_info_non_dict_returns_empty_and_records_error(
        self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Malformed page_info (non-dict) is handled: we return empty set and record BAD_JSON."""
        mock_connector = (
            mock_backend_connector().with_post_json_response(
                endpoint="/api/v2/ci/libraries/tests",
                response_data={
                    "data": {
                        "attributes": {
                            "tests": {"m": {"s.py": ["t"]}},
                            "page_info": "not-a-dict",
                        },
                        "id": "F4Go_FYpcB0",
                        "type": "ci_app_libraries_tests",
                    }
                },
            )
        ).build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector
        api_client = APIClient(
            service="svc",
            env="env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/org/repo.git",
                GitTag.COMMIT_SHA: "sha",
                GitTag.BRANCH: "main",
                GitTag.COMMIT_MESSAGE: "msg",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={"os.platform": "Linux"},
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )
        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.WARNING, logger="ddtrace.testing"):
                known_tests = api_client.get_known_tests()
        assert "page_info is not a dict" in caplog.text
        assert known_tests == set()
        assert api_client.configuration_errors == {TestTag.LIBRARY_CONFIGURATION_ERROR_KNOWN_TESTS: "true"}
        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == [
            call(ErrorType.BAD_JSON)
        ]

        mock_telemetry.record_known_tests_pages_fetched.assert_not_called()
        mock_telemetry.record_known_tests_total_fetch_ms.assert_not_called()
        mock_telemetry.record_known_tests_total_request_ms.assert_not_called()

    def test_get_known_tests_missing_git_data(self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture) -> None:
        mock_connector = mock_backend_connector().build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={},
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                known_tests = api_client.get_known_tests()

        assert "Git info not available" in caplog.text
        assert mock_connector.post_json.call_args_list == []

        assert known_tests == set()
        assert api_client.configuration_errors == {TestTag.LIBRARY_CONFIGURATION_ERROR_KNOWN_TESTS: "true"}

        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == [
            call(ErrorType.UNKNOWN)
        ]

        mock_telemetry.record_known_tests_pages_fetched.assert_not_called()
        mock_telemetry.record_known_tests_total_fetch_ms.assert_not_called()
        mock_telemetry.record_known_tests_total_request_ms.assert_not_called()

    def test_get_known_tests_fail_http_request(self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture) -> None:
        mock_connector = Mock()
        mock_connector.post_json.return_value = BackendResult(
            error_type=ErrorType.UNKNOWN, error_description="No can do"
        )
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                known_tests = api_client.get_known_tests()

        assert "Error getting known tests from API: No can do" in caplog.text

        assert known_tests == set()
        assert api_client.configuration_errors == {TestTag.LIBRARY_CONFIGURATION_ERROR_KNOWN_TESTS: "true"}
        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == []

        mock_telemetry.record_known_tests_pages_fetched.assert_not_called()
        mock_telemetry.record_known_tests_total_fetch_ms.assert_not_called()
        mock_telemetry.record_known_tests_total_request_ms.assert_not_called()

    def test_get_known_tests_errors_in_response(self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture) -> None:
        mock_connector = (
            mock_backend_connector().with_post_json_response(
                endpoint="/api/v2/ci/libraries/tests", response_data={"errors": "Weird stuff"}
            )
        ).build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                known_tests = api_client.get_known_tests()

        assert "Error getting known tests from API" in caplog.text

        assert known_tests == set()
        assert api_client.configuration_errors == {TestTag.LIBRARY_CONFIGURATION_ERROR_KNOWN_TESTS: "true"}

        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == [
            call(ErrorType.BAD_JSON)
        ]

        mock_telemetry.record_known_tests_pages_fetched.assert_not_called()
        mock_telemetry.record_known_tests_total_fetch_ms.assert_not_called()
        mock_telemetry.record_known_tests_total_request_ms.assert_not_called()


class TestAPIClientGetTestManagementTests:
    RESPONSE_DATA = {
        "data": {
            "attributes": {
                "modules": {
                    "some_module": {
                        "suites": {
                            "first.py": {
                                "tests": {
                                    "test_01": {
                                        "properties": {
                                            "attempt_to_fix": False,
                                            "disabled": False,
                                            "quarantined": True,
                                        }
                                    }
                                }
                            },
                            "second.py": {
                                "tests": {
                                    "test_02": {
                                        "properties": {
                                            "attempt_to_fix": False,
                                            "disabled": True,
                                            "quarantined": False,
                                        }
                                    }
                                }
                            },
                        }
                    }
                }
            },
            "id": "e7e4d0b95cb68806",
            "type": "ci_app_libraries_tests",
        }
    }

    @pytest.mark.parametrize("commit_message", [None, "", "I am a commit"])
    def test_get_test_management_tests(self, mock_telemetry: Mock, commit_message: t.Optional[str]) -> None:
        mock_connector = (
            mock_backend_connector().with_post_json_response(
                endpoint="/api/v2/test/libraries/test-management/tests",
                response_data=self.RESPONSE_DATA,
            )
        ).build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        env_tags = {
            GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
            GitTag.COMMIT_SHA: "abcd1234",
            GitTag.BRANCH: "some-branch",
        }
        attributes = {
            "repository_url": "http://github.com/DataDog/some-repo.git",
            "sha": "abcd1234",
        }
        if commit_message is not None:
            env_tags[GitTag.COMMIT_MESSAGE] = commit_message
            attributes["commit_message"] = commit_message

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags=env_tags,
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            properties = api_client.get_test_management_properties()

        assert mock_connector.post_json.call_args_list == [
            call(
                "/api/v2/test/libraries/test-management/tests",
                {
                    "data": {
                        "id": "00000000-0000-0000-0000-000000000000",
                        "type": "ci_app_libraries_tests_request",
                        "attributes": attributes,
                    }
                },
                telemetry=mock_telemetry.with_request_metric_names.return_value,
            )
        ]

        assert properties == {
            TestRef(SuiteRef(ModuleRef("some_module"), "first.py"), "test_01"): TestProperties(
                quarantined=True, disabled=False, attempt_to_fix=False
            ),
            TestRef(SuiteRef(ModuleRef("some_module"), "second.py"), "test_02"): TestProperties(
                quarantined=False, disabled=True, attempt_to_fix=False
            ),
        }

    def test_get_test_management_tests_use_head_commit_data_if_available(self, mock_telemetry: Mock) -> None:
        mock_connector = (
            mock_backend_connector().with_post_json_response(
                endpoint="/api/v2/test/libraries/test-management/tests",
                response_data=self.RESPONSE_DATA,
            )
        ).build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
                GitTag.COMMIT_HEAD_SHA: "8ead8ead",
                GitTag.COMMIT_HEAD_MESSAGE: "I am the head commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            properties = api_client.get_test_management_properties()

        assert mock_connector.post_json.call_args_list == [
            call(
                "/api/v2/test/libraries/test-management/tests",
                {
                    "data": {
                        "id": "00000000-0000-0000-0000-000000000000",
                        "type": "ci_app_libraries_tests_request",
                        "attributes": {
                            "repository_url": "http://github.com/DataDog/some-repo.git",
                            "commit_message": "I am the head commit",
                            "sha": "8ead8ead",
                        },
                    }
                },
                telemetry=mock_telemetry.with_request_metric_names.return_value,
            )
        ]

        assert properties == {
            TestRef(SuiteRef(ModuleRef("some_module"), "first.py"), "test_01"): TestProperties(
                quarantined=True, disabled=False, attempt_to_fix=False
            ),
            TestRef(SuiteRef(ModuleRef("some_module"), "second.py"), "test_02"): TestProperties(
                quarantined=False, disabled=True, attempt_to_fix=False
            ),
        }

    def test_get_test_management_properties_missing_git_data(
        self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        mock_connector = mock_backend_connector().build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={},
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                properties = api_client.get_test_management_properties()

        assert "Git info not available" in caplog.text
        assert mock_connector.post_json.call_args_list == []

        assert properties == {}
        assert api_client.configuration_errors == {TestTag.LIBRARY_CONFIGURATION_ERROR_TEST_MANAGEMENT_TESTS: "true"}

        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == [
            call(ErrorType.UNKNOWN)
        ]

    def test_get_test_management_properties_fail_http_request(
        self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        mock_connector = Mock()
        mock_connector.post_json.return_value = BackendResult(
            error_type=ErrorType.UNKNOWN, error_description="No can do"
        )
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                properties = api_client.get_test_management_properties()

        assert "Error getting Test Management properties from API" in caplog.text

        assert properties == {}
        assert api_client.configuration_errors == {TestTag.LIBRARY_CONFIGURATION_ERROR_TEST_MANAGEMENT_TESTS: "true"}
        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == []

    def test_get_test_management_tests_errors_in_response(
        self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        mock_connector = (
            mock_backend_connector().with_post_json_response(
                endpoint="/api/v2/test/libraries/test-management/tests", response_data={"errors": "Weird stuff"}
            )
        ).build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                properties = api_client.get_test_management_properties()

        assert "Failed to parse Test Management tests data from API" in caplog.text
        assert "'data'" in caplog.text

        assert properties == {}
        assert api_client.configuration_errors == {TestTag.LIBRARY_CONFIGURATION_ERROR_TEST_MANAGEMENT_TESTS: "true"}

        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == [
            call(ErrorType.BAD_JSON)
        ]

    def test_get_test_management_tests_with_statuses_sends_statuses_not_commit(self, mock_telemetry: Mock) -> None:
        """ATF-all-flaky mode: request uses statuses instead of commit_message/sha, all tests get attempt_to_fix=True."""  # noqa: E501
        mock_connector = (
            mock_backend_connector().with_post_json_response(
                endpoint="/api/v2/test/libraries/test-management/tests",
                response_data=self.RESPONSE_DATA,
            )
        ).build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            properties = api_client.get_test_management_properties(statuses=("active", "quarantined", "disabled"))

        # Request must send statuses and omit commit_message/sha
        assert mock_connector.post_json.call_args_list == [
            call(
                "/api/v2/test/libraries/test-management/tests",
                {
                    "data": {
                        "id": "00000000-0000-0000-0000-000000000000",
                        "type": "ci_app_libraries_tests_request",
                        "attributes": {
                            "repository_url": "http://github.com/DataDog/some-repo.git",
                            "statuses": ["active", "quarantined", "disabled"],
                        },
                    }
                },
                telemetry=mock_telemetry.with_request_metric_names.return_value,
            )
        ]

        # All returned tests must have attempt_to_fix=True regardless of the backend value
        assert properties == {
            TestRef(SuiteRef(ModuleRef("some_module"), "first.py"), "test_01"): TestProperties(
                quarantined=True, disabled=False, attempt_to_fix=True
            ),
            TestRef(SuiteRef(ModuleRef("some_module"), "second.py"), "test_02"): TestProperties(
                quarantined=False, disabled=True, attempt_to_fix=True
            ),
        }

    def test_get_test_management_tests_with_statuses_does_not_require_commit_data(self, mock_telemetry: Mock) -> None:
        """ATF-all-flaky mode: statuses path skips commit_message/sha lookup so missing git data is not an error."""
        mock_connector = (
            mock_backend_connector().with_post_json_response(
                endpoint="/api/v2/test/libraries/test-management/tests",
                response_data=self.RESPONSE_DATA,
            )
        ).build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                # Only repository_url is needed; commit SHA/message are absent
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            properties = api_client.get_test_management_properties(statuses=("active", "quarantined", "disabled"))

        # No error, request was made
        assert mock_connector.post_json.called
        assert api_client.configuration_errors == {}
        assert len(properties) == 2


class TestAPIClientGetKnownCommits:
    def test_get_known_commits(self, mock_telemetry: Mock) -> None:
        mock_connector = (
            mock_backend_connector().with_post_json_response(
                endpoint="/api/v2/git/repository/search_commits",
                response_data={"data": [{"id": "abcd0123", "type": "commit"}, {"id": "dcba4321", "type": "commit"}]},
            )
        ).build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            commits = api_client.get_known_commits(latest_commits=["0000abcd", "1111abcd"])

        assert mock_connector.post_json.call_args_list == [
            call(
                "/api/v2/git/repository/search_commits",
                {
                    "meta": {"repository_url": "http://github.com/DataDog/some-repo.git"},
                    "data": [{"id": "0000abcd", "type": "commit"}, {"id": "1111abcd", "type": "commit"}],
                },
                telemetry=mock_telemetry.with_request_metric_names.return_value,
            )
        ]

        assert commits == ["abcd0123", "dcba4321"]

    def test_get_known_commits_missing_git_data(self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture) -> None:
        mock_connector = mock_backend_connector().build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={},
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                commits = api_client.get_known_commits(latest_commits=["0000abcd", "1111abcd"])

        assert "Git info not available" in caplog.text
        assert mock_connector.post_json.call_args_list == []

        assert commits is None

        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == [
            call(ErrorType.UNKNOWN)
        ]

    def test_get_known_commits_fail_http_request(self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture) -> None:
        mock_connector = Mock()
        mock_connector.post_json.return_value = BackendResult(
            error_type=ErrorType.UNKNOWN, error_description="No can do"
        )
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                commits = api_client.get_known_commits(latest_commits=["0000abcd", "1111abcd"])

        assert "Error getting known commits from API" in caplog.text

        assert commits is None
        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == []

    def test_get_known_commits_errors_in_response(self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture) -> None:
        mock_connector = (
            mock_backend_connector().with_post_json_response(
                endpoint="/api/v2/git/repository/search_commits", response_data={"errors": "Weird stuff"}
            )
        ).build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                commits = api_client.get_known_commits(latest_commits=["0000abcd", "1111abcd"])

        assert "Failed to parse search_commits data" in caplog.text
        assert "'data'" in caplog.text

        assert commits is None

        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == [
            call(ErrorType.BAD_JSON)
        ]


class TestAPIClientGetSkippableTests:
    @pytest.mark.parametrize(
        "file_level_coverage,expected_headers",
        [
            (False, None),
            (True, {"X-Datadog-ITR-Code-Coverage": "false"}),
        ],
    )
    def test_get_skippable_tests(
        self,
        mock_telemetry: Mock,
        monkeypatch: pytest.MonkeyPatch,
        file_level_coverage: bool,
        expected_headers: t.Optional[dict[str, str]],
    ) -> None:
        monkeypatch.setattr(
            "ddtrace.testing.internal.api_client.is_file_level_coverage_enabled", lambda: file_level_coverage
        )

        mock_connector = (
            mock_backend_connector().with_post_json_response(
                endpoint="/api/v2/ci/tests/skippable",
                response_data={
                    "data": [
                        {
                            "attributes": {
                                "configurations": {"test.bundle": "tests"},
                                "name": "test_01",
                                "suite": "test_simple.py",
                            },
                            "id": "b64c9cec67b328f2",
                            "type": "test",
                        },
                        {
                            "attributes": {
                                "configurations": {"test.bundle": "tests"},
                                "name": "test_02",
                                "suite": "test_second.py",
                            },
                            "id": "87197af576c002b3",
                            "type": "test",
                        },
                    ],
                    "meta": {
                        "correlation_id": "8ac307ca693b2ffd365ab2c3b47cb555",
                        "coverage": {
                            "tests/test_second.py": "AAABpAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
                            "tests/test_simple.py": "XYAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
                        },
                    },
                },
            )
        ).build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            skippable_tests, correlation_id = api_client.get_skippable_tests()

        assert mock_connector.post_json.call_args_list == [
            call(
                "/api/v2/ci/tests/skippable",
                {
                    "data": {
                        "id": "00000000-0000-0000-0000-000000000000",
                        "type": "test_params",
                        "attributes": {
                            "service": "some-service",
                            "env": "some-env",
                            "repository_url": "http://github.com/DataDog/some-repo.git",
                            "sha": "abcd1234",
                            "configurations": {"os.platform": "Linux"},
                            "test_level": "test",
                        },
                    }
                },
                headers=expected_headers,
                telemetry=mock_telemetry.with_request_metric_names.return_value,
                deadline=None,
            )
        ]

        assert skippable_tests == {
            TestRef(SuiteRef(ModuleRef("tests"), "test_simple.py"), "test_01"),
            TestRef(SuiteRef(ModuleRef("tests"), "test_second.py"), "test_02"),
        }
        assert correlation_id == "8ac307ca693b2ffd365ab2c3b47cb555"

    def test_get_skippable_tests_missing_git_data(self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture) -> None:
        mock_connector = mock_backend_connector().build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={},
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                skippable_tests, correlation_id = api_client.get_skippable_tests()

        assert "Git info not available" in caplog.text
        assert mock_connector.post_json.call_args_list == []

        assert skippable_tests == set()
        assert correlation_id is None
        assert api_client.configuration_errors == {TestTag.LIBRARY_CONFIGURATION_ERROR_SKIPPABLE_TESTS: "true"}

        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == [
            call(ErrorType.UNKNOWN)
        ]

    def test_get_skippable_tests_fail_http_request(
        self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        mock_connector = Mock()
        mock_connector.post_json.return_value = BackendResult(
            error_type=ErrorType.UNKNOWN, error_description="No can do"
        )
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                skippable_tests, correlation_id = api_client.get_skippable_tests()

        assert "Error getting skippable tests from API" in caplog.text

        assert skippable_tests == set()
        assert correlation_id is None
        assert api_client.configuration_errors == {TestTag.LIBRARY_CONFIGURATION_ERROR_SKIPPABLE_TESTS: "true"}

        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == []

    def test_get_skippable_tests_errors_in_response(
        self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        mock_connector = (
            mock_backend_connector().with_post_json_response(
                endpoint="/api/v2/ci/tests/skippable", response_data={"errors": "Weird stuff"}
            )
        ).build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                skippable_tests, correlation_id = api_client.get_skippable_tests()

        assert "Failed to parse skippable tests data" in caplog.text
        assert "'data'" in caplog.text

        assert skippable_tests == set()
        assert correlation_id is None
        assert api_client.configuration_errors == {TestTag.LIBRARY_CONFIGURATION_ERROR_SKIPPABLE_TESTS: "true"}

        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == [
            call(ErrorType.BAD_JSON)
        ]


@pytest.fixture
def packfile(tmpdir: t.Any) -> t.Generator[Path, None, None]:
    path = Path(str(tmpdir)) / "file.pack"
    path.write_text("twelve bytes")
    yield path


class TestAPIClientSendGitPackfile:
    def test_send_git_pack_file(self, mock_telemetry: Mock, packfile: Path) -> None:
        mock_connector = Mock()
        mock_connector.post_files.return_value = BackendResult(response=Mock(status=200))

        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            api_client.send_git_pack_file(packfile)

        assert mock_connector.post_files.call_args_list == [
            call(
                "/api/v2/git/repository/packfile",
                files=[
                    FileAttachment(
                        name="pushedSha",
                        filename=None,
                        content_type="application/json",
                        data=json.dumps(
                            {
                                "data": {"id": "abcd1234", "type": "commit"},
                                "meta": {"repository_url": "http://github.com/DataDog/some-repo.git"},
                            }
                        ).encode("utf-8"),
                    ),
                    FileAttachment(
                        name="packfile",
                        filename="file.pack",
                        content_type="application/octet-stream",
                        data=b"twelve bytes",
                    ),
                ],
                send_gzip=False,
                telemetry=mock_telemetry.with_request_metric_names.return_value,
            )
        ]

    def test_send_git_pack_file_missing_git_data(
        self,
        mock_telemetry: Mock,
        caplog: pytest.LogCaptureFixture,
        packfile: Path,
    ) -> None:
        mock_connector = mock_backend_connector().build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={},
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                api_client.send_git_pack_file(packfile)

        assert "Git info not available" in caplog.text

        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == [
            call(ErrorType.UNKNOWN)
        ]

    def test_send_git_pack_file_fail_http_request(
        self,
        mock_telemetry: Mock,
        caplog: pytest.LogCaptureFixture,
        packfile: Path,
    ) -> None:
        mock_connector = Mock()
        mock_connector.post_files.return_value = BackendResult(
            error_type=ErrorType.UNKNOWN, error_description="No can do"
        )
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                api_client.send_git_pack_file(packfile)

        assert "Failed to upload Git pack data" in caplog.text

        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == []

    def test_send_git_pack_file_errors_in_reading(
        self,
        mock_telemetry: Mock,
        caplog: pytest.LogCaptureFixture,
        tmpdir: t.Any,
    ) -> None:
        mock_connector = (
            mock_backend_connector().with_post_json_response(
                endpoint="/api/v2/ci/tests/skippable", response_data={"errors": "Weird stuff"}
            )
        ).build()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with patch("uuid.uuid4", return_value=uuid.UUID("00000000-0000-0000-0000-000000000000")):
            with caplog.at_level(level=logging.INFO, logger="ddtrace.testing"):
                api_client.send_git_pack_file(Path(tmpdir) / "non_existent_file.pack")

        assert "Error sending Git pack data" in caplog.text

        assert mock_telemetry.with_request_metric_names.return_value.record_error.call_args_list == [
            call(ErrorType.UNKNOWN)
        ]


# Mock post_files to trigger telemetry recording like the real implementation does
def mock_post_files_with_telemetry(*args, **kwargs):
    telemetry = kwargs.get("telemetry")
    if telemetry:
        telemetry.record_request(
            seconds=0.1,
            response_bytes=100,
            compressed_response=False,
            error=None,
        )
    return BackendResult(response=Mock(status=200), response_length=100)


# Mock post_files to trigger telemetry recording with error
def mock_post_files_with_error(*args, **kwargs):
    telemetry = kwargs.get("telemetry")
    if telemetry:
        telemetry.record_request(
            seconds=0.1,
            response_bytes=0,
            compressed_response=False,
            error=ErrorType.UNKNOWN,
        )
    return BackendResult(error_type=ErrorType.UNKNOWN, error_description="Connection timeout")


class TestAPIClientUploadCoverageReport:
    """Tests for coverage report upload functionality."""

    def test_upload_coverage_report_success(
        self,
        mock_telemetry: Mock,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
        reset_code_coverage_flags_cache,
    ) -> None:
        """Test successful coverage report upload."""
        monkeypatch.setenv("DD_CODE_COVERAGE_FLAGS", "type:unit-tests,jvm-21")

        mock_connector = Mock()

        mock_connector.post_files.side_effect = mock_post_files_with_telemetry

        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                GitTag.BRANCH: "some-branch",
                GitTag.COMMIT_MESSAGE: "I am a commit",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={
                "os.platform": "Linux",
            },
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        # Create a simple LCOV report
        coverage_report = b"SF:test.py\nDA:1,1\nLF:1\nLH:1\nend_of_record\n"

        with caplog.at_level(level=logging.DEBUG, logger="ddtrace.testing"):
            api_client.upload_coverage_report(coverage_report, coverage_format="lcov")

        # Verify post_files was called
        assert mock_connector.post_files.call_count == 1
        call_args = mock_connector.post_files.call_args

        # Verify endpoint
        assert call_args[0][0] == "/api/v2/cicovreprt"

        # Verify files structure
        files = call_args[1]["files"]
        assert len(files) == 2

        # Verify coverage file
        coverage_file = files[0]
        assert coverage_file.name == "coverage"
        assert coverage_file.filename == "coverage.lcov.gz"
        assert coverage_file.content_type == "application/gzip"
        # Data should be gzipped
        assert coverage_file.data[:2] == b"\x1f\x8b"  # Gzip magic number

        # Verify event file
        event_file = files[1]
        assert event_file.name == "event"
        assert event_file.filename == "event.json"
        assert event_file.content_type == "application/json"

        # Parse event JSON
        event_data = json.loads(event_file.data.decode("utf-8"))
        assert event_data["type"] == "coverage_report"
        assert event_data["format"] == "lcov"
        assert "timestamp" in event_data
        assert event_data["git.repository_url"] == "http://github.com/DataDog/some-repo.git"
        assert event_data["git.commit.sha"] == "abcd1234"
        assert event_data["git.branch"] == "some-branch"
        assert event_data["report.flags"] == ["type:unit-tests", "jvm-21"]

        # Verify success message was logged
        assert "Successfully uploaded coverage report" in caplog.text

        # Verify telemetry was recorded
        assert mock_telemetry.with_request_metric_names.return_value.record_request.called

    def test_upload_coverage_report_with_ci_tags(self, mock_telemetry: Mock) -> None:
        """Test coverage report upload includes CI tags."""

        mock_connector = Mock()
        mock_connector.post_files.return_value = BackendResult(response=Mock(status=200))

        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                CITag.PROVIDER_NAME: "github",
                CITag.PIPELINE_ID: "123456",
                CITag.WORKSPACE_PATH: "/workspace",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={},
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        coverage_report = b"SF:test.py\nDA:1,1\nLF:1\nLH:1\nend_of_record\n"
        api_client.upload_coverage_report(coverage_report, coverage_format="lcov")

        # Verify CI tags were included in event
        files = mock_connector.post_files.call_args[1]["files"]
        event_file = files[1]
        event_data = json.loads(event_file.data.decode("utf-8"))

        assert event_data["ci.provider.name"] == "github"
        assert event_data["ci.pipeline.id"] == "123456"
        assert event_data["ci.workspace_path"] == "/workspace"

    def test_upload_coverage_report_with_pr_number_tag(self, mock_telemetry: Mock) -> None:
        """Test coverage report upload preserves pr.* tags."""

        mock_connector = Mock()
        mock_connector.post_files.return_value = BackendResult(response=Mock(status=200))

        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
                "pr.number": "42",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={},
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        coverage_report = b"SF:test.py\nDA:1,1\nLF:1\nLH:1\nend_of_record\n"
        api_client.upload_coverage_report(coverage_report, coverage_format="lcov")

        files = mock_connector.post_files.call_args[1]["files"]
        event_file = files[1]
        event_data = json.loads(event_file.data.decode("utf-8"))

        assert event_data["pr.number"] == "42"

    def test_upload_coverage_report_empty_report(self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture) -> None:
        """Test uploading an empty coverage report."""
        mock_connector = Mock()
        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={},
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        with caplog.at_level(level=logging.WARNING, logger="ddtrace.testing"):
            api_client.upload_coverage_report(b"", coverage_format="lcov")

        # Should not attempt to upload empty report
        assert "Coverage report is empty, skipping upload" in caplog.text
        assert mock_connector.post_files.call_count == 0

    def test_upload_coverage_report_fail_http_request(
        self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Test coverage report upload with HTTP error."""
        mock_connector = Mock()

        mock_connector.post_files.side_effect = mock_post_files_with_error

        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={
                GitTag.REPOSITORY_URL: "http://github.com/DataDog/some-repo.git",
                GitTag.COMMIT_SHA: "abcd1234",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={},
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        coverage_report = b"SF:test.py\nDA:1,1\nLF:1\nLH:1\nend_of_record\n"

        with caplog.at_level(level=logging.WARNING, logger="ddtrace.testing"):
            api_client.upload_coverage_report(coverage_report, coverage_format="lcov")

        assert "Failed to upload coverage report" in caplog.text
        assert "Connection timeout" in caplog.text

    def test_upload_coverage_report_missing_git_data(
        self, mock_telemetry: Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Test coverage report upload without git data."""
        mock_connector = Mock()
        mock_connector.post_files.side_effect = mock_post_files_with_telemetry

        mock_connector_setup = Mock()
        mock_connector_setup.get_connector_for_subdomain.return_value = mock_connector

        api_client = APIClient(
            service="some-service",
            env="some-env",
            env_tags={},  # No git data
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={},
            connector_setup=mock_connector_setup,
            telemetry_api=mock_telemetry,
        )

        coverage_report = b"SF:test.py\nDA:1,1\nLF:1\nLH:1\nend_of_record\n"

        with caplog.at_level(level=logging.WARNING, logger="ddtrace.testing"):
            api_client.upload_coverage_report(coverage_report, coverage_format="lcov")

        # Should warn but still attempt upload
        assert "Git repository URL not available" in caplog.text
        # Connector should still be called
        assert mock_connector.post_files.call_count == 1
