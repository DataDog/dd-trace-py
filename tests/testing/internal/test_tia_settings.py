from contextlib import contextmanager
from dataclasses import replace
import typing as t
from unittest.mock import Mock
from unittest.mock import patch

import pytest

from ddtrace.testing.internal.session_manager import SessionManager
from ddtrace.testing.internal.test_data import TestSession as VisibilitySession
from tests.testing.mocks import mock_api_client_settings
from tests.testing.mocks import setup_standard_mocks


@contextmanager
def mock_tia_settings(backend_coverage: bool, require_git: bool) -> t.Generator[Mock, None, None]:
    mock_client = mock_api_client_settings(coverage_enabled=backend_coverage, skipping_enabled=True)
    if require_git:
        refreshed = mock_client.get_settings.return_value
        initial = replace(refreshed, require_git=True, coverage_enabled=not backend_coverage)
        mock_client.get_settings.side_effect = [initial, refreshed]
    with (
        patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client),
        setup_standard_mocks(),
    ):
        yield mock_client


def make_session() -> VisibilitySession:
    session = VisibilitySession("pytest")
    session.set_attributes(test_command="pytest --ddtrace", test_framework="pytest", test_framework_version="9.0.0")
    return session


@pytest.mark.parametrize("require_git", [False, True])
@pytest.mark.parametrize(
    "override, backend_coverage, force_coverage, expected",
    [
        (None, False, False, False),
        (None, True, False, True),
        (None, False, True, True),
        ("true", False, False, True),
        ("1", False, False, True),
        ("0", True, False, False),
        ("false", True, True, False),
        ("invalid", True, False, False),
    ],
)
def test_pytest_coverage_override(monkeypatch, override, backend_coverage, force_coverage, expected, require_git):
    if override is not None:
        monkeypatch.setenv("DD_CIVISIBILITY_CODE_COVERAGE_ENABLED", override)
    if force_coverage:
        monkeypatch.setenv("_DD_CIVISIBILITY_ITR_FORCE_ENABLE_COVERAGE", "true")

    with mock_tia_settings(backend_coverage, require_git) as mock_client:
        session_manager = SessionManager(make_session())

    assert mock_client.get_settings.call_count == (2 if require_git else 1)
    assert session_manager.settings.coverage_enabled is expected
    assert session_manager.settings.skipping_enabled is True
    mock_client.get_skippable_tests.assert_called_once()


@pytest.mark.parametrize("require_git", [False, True])
@pytest.mark.parametrize(
    "override, force_coverage, expected_coverage",
    [(None, False, False), (None, True, True), ("true", False, True), ("false", True, False)],
)
def test_pytest_tia_opt_out(monkeypatch, override, force_coverage, expected_coverage, require_git):
    monkeypatch.setenv("DD_CIVISIBILITY_ITR_ENABLED", "false")
    if override is not None:
        monkeypatch.setenv("DD_CIVISIBILITY_CODE_COVERAGE_ENABLED", override)
    if force_coverage:
        monkeypatch.setenv("_DD_CIVISIBILITY_ITR_FORCE_ENABLE_COVERAGE", "true")

    with mock_tia_settings(backend_coverage=True, require_git=require_git) as mock_client:
        session_manager = SessionManager(make_session())

    assert mock_client.get_settings.call_count == (2 if require_git else 1)
    assert session_manager.settings.coverage_enabled is expected_coverage
    assert session_manager.settings.skipping_enabled is False
    mock_client.get_skippable_tests.assert_not_called()
