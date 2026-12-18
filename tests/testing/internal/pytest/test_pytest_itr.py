from __future__ import annotations

from dataclasses import replace
import sys
import typing as t
from unittest.mock import Mock
from unittest.mock import patch

from _pytest.pytester import Pytester
import pytest

from ddtrace.internal.coverage.coverage_lines import CoverageLines
from ddtrace.internal.native import TimedOutError
from ddtrace.testing.internal.api_client import APIClient
from ddtrace.testing.internal.constants import ITRSkippingLevel
from ddtrace.testing.internal.git import GitTag
from ddtrace.testing.internal.http import BackendConnector
from ddtrace.testing.internal.test_data import ModuleRef
from ddtrace.testing.internal.test_data import SuiteRef
from ddtrace.testing.internal.test_data import TestRef
from ddtrace.testing.internal.writer import TestCoverageWriter
from tests.testing.mocks import EventCapture
from tests.testing.mocks import mock_api_client_settings
from tests.testing.mocks import setup_standard_mocks


COVERAGE_UPLOAD_ENABLED_ENV = "DD_CIVISIBILITY_CODE_COVERAGE_REPORT_UPLOAD_ENABLED"


class TestITR:
    @pytest.fixture(autouse=True)
    def isolate_coverage_upload_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Unset coverage upload env var so tests are not affected by external environment."""
        monkeypatch.delenv(COVERAGE_UPLOAD_ENABLED_ENV, raising=False)

    def test_itr_one_skipped_test(self, pytester: Pytester) -> None:
        """Test that IntelligentTestRunner skips tests marked as skippable."""
        # Create a test file with multiple tests
        pytester.makepyfile(
            test_foo="""
            def test_should_be_skipped():
                '''A test that should be skipped by ITR.'''
                assert False

            def test_should_run():
                '''A test that should run normally.'''
                assert True
        """
        )

        skippable_items: set[t.Union[TestRef, SuiteRef]] = {
            # Mark one test as skippable.
            TestRef(SuiteRef(ModuleRef(""), "test_foo.py"), "test_should_be_skipped"),
        }

        with (
            patch(
                "ddtrace.testing.internal.session_manager.APIClient",
                return_value=mock_api_client_settings(skipping_enabled=True, skippable_items=skippable_items),
            ),
            setup_standard_mocks(),
        ):
            with EventCapture.capture() as event_capture:
                result = pytester.inline_run("--ddtrace", "-v", "-s")

        # Check that tests completed successfully
        assert result.ret == 0  # Exit code 0 indicates success

        # Verify outcomes: one test skipped by ITR, one test passed
        result.assertoutcome(passed=1, skipped=1)

        # There should be events for 2 tests, 1 suite, 1 module, 1 session
        assert len(list(event_capture.events())) == 5

        # Check that test events have the correct tags.
        skipped_test = event_capture.event_by_test_name("test_should_be_skipped")
        assert skipped_test["content"]["meta"]["test.status"] == "skip"
        assert skipped_test["content"]["meta"]["test.skipped_by_itr"] == "true"
        assert skipped_test["content"]["meta"]["test.skip_reason"] == "Skipped by Datadog Intelligent Test Runner"

        passed_test = event_capture.event_by_test_name("test_should_run")
        assert passed_test["content"]["meta"]["test.status"] == "pass"
        assert passed_test["content"]["meta"].get("test.skipped_by_itr") is None
        assert passed_test["content"]["meta"].get("test.skip_reason") is None

        # Check that session event has the correct tags.
        [session] = event_capture.events_by_type("test_session_end")
        assert session["content"]["meta"]["test.itr.tests_skipping.enabled"] == "true"
        assert session["content"]["meta"]["test.itr.tests_skipping.tests_skipped"] == "true"
        assert session["content"]["meta"]["_dd.ci.itr.tests_skipped"] == "true"
        assert session["content"]["meta"]["test.itr.tests_skipping.type"] == "test"
        assert session["content"]["metrics"]["test.itr.tests_skipping.count"] == 1

        [suite] = event_capture.events_by_type("test_suite_end")
        assert suite["content"]["metrics"]["test.itr.tests_skipping.count"] == 1
        assert suite["content"]["meta"]["_dd.ci.itr.tests_skipped"] == "true"

    def test_itr_timeout_runs_full_suite(self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
        pytester.makepyfile(
            test_foo="""
            def test_first():
                assert True

            def test_second():
                assert True
            """
        )
        monkeypatch.setenv("GITLAB_CI", "true")
        clock = Mock()
        clock.perf_counter.return_value = 100.0

        def advance(seconds: float) -> None:
            clock.perf_counter.return_value += seconds

        clock.sleep.side_effect = advance

        def time_out(path: str, *, timeout_ms: int, **_kwargs: t.Any) -> t.NoReturn:
            assert path == "/api/v2/ci/tests/skippable"
            advance(timeout_ms / 1000)
            raise TimedOutError("simulated lookup timeout")

        native_client = Mock()
        native_client.post.side_effect = time_out
        monkeypatch.setattr("ddtrace.testing.internal.http.HTTPClient", Mock(return_value=native_client))
        monkeypatch.setattr("ddtrace.testing.internal.api_client.time", clock)
        monkeypatch.setattr("ddtrace.testing.internal.http.time", clock)
        monkeypatch.setattr("ddtrace.testing.internal.http.random", Mock(uniform=Mock(return_value=1.0)))
        connector = BackendConnector(url="http://localhost:8126", timeout_seconds=2.0)
        api_client = APIClient(
            service="dd-trace-py",
            env="test",
            env_tags={
                GitTag.REPOSITORY_URL: "https://github.com/DataDog/dd-trace-py.git",
                GitTag.COMMIT_SHA: "abcd1234",
            },
            itr_skipping_level=ITRSkippingLevel.TEST,
            configurations={},
            connector_setup=Mock(get_connector_for_subdomain=Mock(return_value=connector)),
            telemetry_api=Mock(),
        )
        configured_client = mock_api_client_settings(skipping_enabled=True)
        configured_client.get_skippable_tests.side_effect = api_client.get_skippable_tests
        configured_client.configuration_errors = api_client.configuration_errors

        with (
            patch("ddtrace.testing.internal.session_manager.APIClient", return_value=configured_client),
            setup_standard_mocks(),
            EventCapture.capture() as event_capture,
        ):
            result = pytester.inline_run("--ddtrace", "-v")

        assert [attempt.kwargs["timeout_ms"] for attempt in native_client.post.call_args_list] == [10000, 4000]
        clock.sleep.assert_called_once_with(1.0)
        assert clock.perf_counter.return_value == 115.0
        assert result.ret == 0
        result.assertoutcome(passed=2, skipped=0)
        [session] = event_capture.events_by_type("test_session_end")
        assert session["content"]["meta"]["test.itr.tests_skipping.enabled"] == "true"

    def test_itr_disabled(self, pytester: Pytester) -> None:
        """Test that IntelligentTestRunner does not skip tests when ITR is disabled."""
        # Create a test file with multiple tests
        pytester.makepyfile(
            test_foo="""
            def test_should_be_skipped():
                '''A test that should be skipped by ITR.'''
                assert False

            def test_should_run():
                '''A test that should run normally.'''
                assert True
        """
        )

        skippable_items: set[t.Union[TestRef, SuiteRef]] = {
            # Mark one test as skippable.
            TestRef(SuiteRef(ModuleRef(""), "test_foo.py"), "test_should_be_skipped"),
        }

        with (
            patch(
                "ddtrace.testing.internal.session_manager.APIClient",
                return_value=mock_api_client_settings(skipping_enabled=False, skippable_items=skippable_items),
            ),
            setup_standard_mocks(),
        ):
            with EventCapture.capture() as event_capture:
                result = pytester.inline_run("--ddtrace", "-v", "-s")

        # Check that tests completed with failure (1 test failed).
        assert result.ret == 1

        # Verify outcomes: one test failed (not skipped by ITR), one test passed
        result.assertoutcome(passed=1, failed=1)

        # There should be events for 2 tests, 1 suite, 1 module, 1 session
        assert len(list(event_capture.events())) == 5

        # Check that test events have the correct tags.
        skipped_test = event_capture.event_by_test_name("test_should_be_skipped")
        assert skipped_test["content"]["meta"]["test.status"] == "fail"
        assert skipped_test["content"]["meta"].get("test.skipped_by_itr") is None
        assert skipped_test["content"]["meta"].get("test.skip_reason") is None

        passed_test = event_capture.event_by_test_name("test_should_run")
        assert passed_test["content"]["meta"]["test.status"] == "pass"
        assert passed_test["content"]["meta"].get("test.skipped_by_itr") is None
        assert passed_test["content"]["meta"].get("test.skip_reason") is None

        # Check that session event has the correct tags.
        [session] = event_capture.events_by_type("test_session_end")
        assert session["content"]["meta"]["test.itr.tests_skipping.enabled"] == "false"
        assert session["content"]["meta"].get("test.itr.tests_skipping.tests_skipped") is None
        assert session["content"]["meta"].get("_dd.ci.itr.tests_skipped") is None
        assert session["content"]["meta"].get("test.itr.tests_skipping.type") is None
        assert session["content"]["metrics"].get("test.itr.tests_skipping.count") is None

        [suite] = event_capture.events_by_type("test_suite_end")
        assert "test.itr.tests_skipping.count" not in suite["content"]["metrics"]
        assert "_dd.ci.itr.tests_skipped" not in suite["content"]["meta"]

    def test_itr_unskippable_not_emitted_when_skipping_disabled(self, pytester: Pytester) -> None:
        """Regression: unskippable tag and telemetry must not be emitted when ITR skipping is disabled."""
        pytester.makepyfile(
            test_foo="""
            import pytest

            @pytest.mark.skipif(False, reason='datadog_itr_unskippable')
            def test_has_unskippable_marker():
                '''Has datadog_itr_unskippable marker but skipping is disabled.'''
                assert True
        """
        )

        skippable_items: set[t.Union[TestRef, SuiteRef]] = {
            TestRef(SuiteRef(ModuleRef(""), "test_foo.py"), "test_has_unskippable_marker"),
        }

        with (
            patch(
                "ddtrace.testing.internal.session_manager.APIClient",
                return_value=mock_api_client_settings(skipping_enabled=False, skippable_items=skippable_items),
            ),
            setup_standard_mocks(),
        ):
            with EventCapture.capture() as event_capture:
                result = pytester.inline_run("--ddtrace", "-v", "-s")

        assert result.ret == 0
        result.assertoutcome(passed=1)

        test_event = event_capture.event_by_test_name("test_has_unskippable_marker")
        assert test_event["content"]["meta"]["test.status"] == "pass"
        # Must NOT have unskippable tag when skipping is disabled (avoids inflating itr_unskippable telemetry).
        assert test_event["content"]["meta"].get("test.itr.unskippable") is None
        assert test_event["content"]["meta"].get("test.itr.forced_run") is None

    def test_itr_unskippable_not_emitted_when_test_not_in_skippable_list(self, pytester: Pytester) -> None:
        """Regression: unskippable tag and telemetry must not be emitted when the test is not in skippable_items.

        Even with skipping_enabled=True, we only mark unskippable when is_skippable_test(test_ref) is True (test or
        suite in skippable_items). If the test is not in the list, we must not emit itr_unskippable.
        """
        pytester.makepyfile(
            test_foo="""
            import pytest

            @pytest.mark.skipif(False, reason='datadog_itr_unskippable')
            def test_has_unskippable_marker_but_not_skippable():
                '''Has unskippable marker but not in skippable_items (e.g. new test).'''
                assert True
        """
        )

        # Skipping is enabled but this test is NOT in skippable_items (e.g. new test not in ITR response).
        skippable_items: set[t.Union[TestRef, SuiteRef]] = set()

        with (
            patch(
                "ddtrace.testing.internal.session_manager.APIClient",
                return_value=mock_api_client_settings(skipping_enabled=True, skippable_items=skippable_items),
            ),
            setup_standard_mocks(),
        ):
            with EventCapture.capture() as event_capture:
                result = pytester.inline_run("--ddtrace", "-v", "-s")

        assert result.ret == 0
        result.assertoutcome(passed=1)

        test_event = event_capture.event_by_test_name("test_has_unskippable_marker_but_not_skippable")
        assert test_event["content"]["meta"]["test.status"] == "pass"
        # Must NOT have unskippable when test is not in skippable_items (is_skippable_test returns False).
        assert test_event["content"]["meta"].get("test.itr.unskippable") is None
        assert test_event["content"]["meta"].get("test.itr.forced_run") is None

    def test_itr_one_unskippable_test(self, pytester: Pytester) -> None:
        """Test that IntelligentTestRunner skips tests marked as skippable."""
        # Create a test file with multiple tests
        pytester.makepyfile(
            test_foo="""
            import pytest

            def test_should_be_skipped():
                '''A test that should be skipped by ITR.'''
                assert False

            @pytest.mark.skipif(False, reason='datadog_itr_unskippable')
            def test_unskippable():
                '''A test that should NOT be skipped by ITR due to being unskippable.'''
                assert False

            def test_should_run():
                '''A test that should run normally.'''
                assert True
        """
        )

        skippable_items: set[t.Union[TestRef, SuiteRef]] = {
            # Mark one test as skippable.
            TestRef(SuiteRef(ModuleRef(""), "test_foo.py"), "test_should_be_skipped"),
            TestRef(SuiteRef(ModuleRef(""), "test_foo.py"), "test_unskippable"),
        }

        with (
            patch(
                "ddtrace.testing.internal.session_manager.APIClient",
                return_value=mock_api_client_settings(skipping_enabled=True, skippable_items=skippable_items),
            ),
            setup_standard_mocks(),
        ):
            with EventCapture.capture() as event_capture:
                result = pytester.inline_run("--ddtrace", "-v", "-s")

        # Check that tests completed with failure (1 test failed).
        assert result.ret == 1

        # Verify outcomes: one test skipped by ITR, one failed (not skipped), one test passed
        result.assertoutcome(passed=1, failed=1, skipped=1)

        # There should be events for 3 tests, 1 suite, 1 module, 1 session
        assert len(list(event_capture.events())) == 6

        # Check that test events have the correct tags.
        skipped_test = event_capture.event_by_test_name("test_should_be_skipped")
        assert skipped_test["content"]["meta"]["test.status"] == "skip"
        assert skipped_test["content"]["meta"]["test.skipped_by_itr"] == "true"
        assert skipped_test["content"]["meta"]["test.skip_reason"] == "Skipped by Datadog Intelligent Test Runner"

        unskippable_test = event_capture.event_by_test_name("test_unskippable")
        assert unskippable_test["content"]["meta"]["test.status"] == "fail"
        assert unskippable_test["content"]["meta"].get("test.skipped_by_itr") is None
        assert unskippable_test["content"]["meta"].get("test.skip_reason") is None
        assert unskippable_test["content"]["meta"].get("test.itr.unskippable") == "true"
        assert unskippable_test["content"]["meta"].get("test.itr.forced_run") == "true"

        passed_test = event_capture.event_by_test_name("test_should_run")
        assert passed_test["content"]["meta"]["test.status"] == "pass"
        assert passed_test["content"]["meta"].get("test.skipped_by_itr") is None
        assert passed_test["content"]["meta"].get("test.skip_reason") is None

        # Check that session event has the correct tags.
        [session] = event_capture.events_by_type("test_session_end")
        assert session["content"]["meta"]["test.itr.tests_skipping.enabled"] == "true"
        assert session["content"]["meta"]["test.itr.tests_skipping.tests_skipped"] == "true"
        assert session["content"]["meta"]["_dd.ci.itr.tests_skipped"] == "true"
        assert session["content"]["meta"]["test.itr.tests_skipping.type"] == "test"
        assert session["content"]["metrics"]["test.itr.tests_skipping.count"] == 1

    @pytest.mark.skipif("slipcover" in sys.modules, reason="slipcover is incompatible with ITR code coverage")
    @pytest.mark.skipif(sys.version_info >= (3, 14), reason="ITR code coverage currently not supported in Python 3.14")
    def test_itr_code_coverage_enabled(self, pytester: Pytester) -> None:
        pytester.makepyfile(
            lib_constants="""
            ANSWER = 42
            """,
            test_foo="""
            from lib_constants import ANSWER

            def test_answer():
                assert ANSWER == 42
            """,
        )
        with (
            patch(
                "ddtrace.testing.internal.session_manager.APIClient",
                return_value=mock_api_client_settings(coverage_enabled=True),
            ),
            setup_standard_mocks(),
        ):
            with patch.object(TestCoverageWriter, "put_event") as put_event_mock:
                pytester.inline_run("--ddtrace", "-v", "-s")

        coverage_events = [args[0] for args, kwargs in put_event_mock.call_args_list]
        covered_files = set(f["filename"] for f in coverage_events[0]["files"])
        assert covered_files == {"/test_foo.py", "/lib_constants.py"}

        # File-level coverage is the default on Python 3.12+: every file reports only the line-0 sentinel.
        file_level_bitmap = bytes(CoverageLines.from_list([0]).to_bytes())
        bitmaps = {f["filename"]: bytes(f["bitmap"]) for f in coverage_events[0]["files"]}
        if sys.version_info >= (3, 12):
            assert all(bitmap == file_level_bitmap for bitmap in bitmaps.values())
        else:
            assert bitmaps["/test_foo.py"] != file_level_bitmap

    @pytest.mark.parametrize("skip_all", [False, True])
    def test_itr_suite_level_emits_skip_events(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch, skip_all: bool
    ) -> None:
        """Suite-level ITR: ignored file gets a test_suite_end with status=skip, no test events inside."""
        pytester.makepyfile(
            test_skippable="""
            def test_inside_skipped_suite():
                assert False  # would fail if it ran
            """,
            test_running="""
            def test_passes():
                assert True
            """,
        )

        skippable_items: set[t.Union[TestRef, SuiteRef]] = {
            SuiteRef(ModuleRef(""), "test_skippable.py"),
        }
        if skip_all:
            skippable_items.add(SuiteRef(ModuleRef(""), "test_running.py"))

        monkeypatch.setenv("_DD_CIVISIBILITY_ITR_SUITE_MODE", "1")

        with (
            patch(
                "ddtrace.testing.internal.session_manager.APIClient",
                return_value=mock_api_client_settings(skipping_enabled=True, skippable_items=skippable_items),
            ),
            setup_standard_mocks(workspace_path=str(pytester.path)),
        ):
            with EventCapture.capture() as event_capture:
                result = pytester.inline_run("--ddtrace", "-v", "-s")

        assert result.ret == 0
        running_tests = 0 if skip_all else 1
        result.assertoutcome(passed=running_tests)
        assert len(list(event_capture.events_by_type("test"))) == running_tests

        all_events = list(event_capture.events())
        # 2 suites + 1 module + 1 session, plus any test that was not skipped before collection.
        assert len(all_events) == 4 + running_tests

        suite_events = list(event_capture.events_by_type("test_suite_end"))
        assert len(suite_events) == 2

        skipped_suite = next(e for e in suite_events if e["content"]["meta"]["test.suite"] == "test_skippable.py")
        assert skipped_suite["content"]["meta"]["test.status"] == "skip"
        assert skipped_suite["content"]["meta"]["test.skipped_by_itr"] == "true"
        assert skipped_suite["content"]["metrics"]["test.itr.tests_skipping.count"] == 1
        assert skipped_suite["content"]["meta"]["_dd.ci.itr.tests_skipped"] == "true"

        running_suite = next(e for e in suite_events if e["content"]["meta"]["test.suite"] == "test_running.py")
        assert running_suite["content"]["meta"]["test.status"] == ("skip" if skip_all else "pass")
        assert running_suite["content"]["meta"].get("test.skipped_by_itr") == ("true" if skip_all else None)
        assert running_suite["content"]["metrics"]["test.itr.tests_skipping.count"] == (1 if skip_all else 0)
        assert running_suite["content"]["meta"]["_dd.ci.itr.tests_skipped"] == ("true" if skip_all else "false")

        [session] = event_capture.events_by_type("test_session_end")
        assert session["content"]["meta"]["test.status"] == ("skip" if skip_all else "pass")
        assert session["content"]["meta"]["test.itr.tests_skipping.type"] == "suite"
        assert session["content"]["metrics"]["test.itr.tests_skipping.count"] == (2 if skip_all else 1)
        assert session["content"]["meta"]["test.itr.tests_skipping.tests_skipped"] == "true"
        assert session["content"]["meta"]["_dd.ci.itr.tests_skipped"] == "true"

    def test_itr_suite_level_unskippable_file_runs_normally(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Suite-level ITR: a file with datadog_itr_unskippable is NOT ignored and its tests run."""
        pytester.makepyfile(
            test_unskippable="""
            import pytest

            @pytest.mark.skipif(False, reason='datadog_itr_unskippable')
            def test_forced_run():
                assert True

            def test_sibling_also_runs():
                assert False
            """,
        )

        skippable_items: set[t.Union[TestRef, SuiteRef]] = {
            SuiteRef(ModuleRef(""), "test_unskippable.py"),
        }

        monkeypatch.setenv("_DD_CIVISIBILITY_ITR_SUITE_MODE", "1")

        with (
            patch(
                "ddtrace.testing.internal.session_manager.APIClient",
                return_value=mock_api_client_settings(skipping_enabled=True, skippable_items=skippable_items),
            ),
            setup_standard_mocks(workspace_path=str(pytester.path)),
        ):
            with EventCapture.capture() as event_capture:
                result = pytester.inline_run("--ddtrace", "-v", "-s")

        assert result.ret == 1
        # The unskippable file was not ignored, and the whole suite ran instead of skipping siblings test-by-test.
        result.assertoutcome(passed=1, failed=1)

        # test event present (file was collected, not ignored)
        test_event = event_capture.event_by_test_name("test_forced_run")
        assert test_event["content"]["meta"]["test.status"] == "pass"
        assert test_event["content"]["meta"]["test.itr.unskippable"] == "true"
        assert test_event["content"]["meta"]["test.itr.forced_run"] == "true"

        sibling_event = event_capture.event_by_test_name("test_sibling_also_runs")
        assert sibling_event["content"]["meta"]["test.status"] == "fail"
        assert sibling_event["content"]["meta"]["test.itr.forced_run"] == "true"
        assert sibling_event["content"]["meta"].get("test.skipped_by_itr") is None

        # No ITR-skip events emitted (the suite ran, it wasn't skipped)
        [session] = event_capture.events_by_type("test_session_end")
        assert session["content"]["metrics"].get("test.itr.tests_skipping.count") == 0
        assert session["content"]["meta"].get("test.itr.tests_skipping.tests_skipped") == "false"

    @pytest.mark.skipif("slipcover" in sys.modules, reason="slipcover is incompatible with ITR code coverage")
    @pytest.mark.skipif(sys.version_info >= (3, 14), reason="ITR code coverage currently not supported in Python 3.14")
    def test_itr_suite_level_coverage_uses_suite_coverage(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Suite mode: coverage events carry test_suite_id but no span_id."""
        pytester.makepyfile(
            lib_answer="""
            ANSWER = 42
            """,
            test_foo="""
            from lib_answer import ANSWER

            def test_answer():
                assert ANSWER == 42
            """,
        )

        monkeypatch.setenv("_DD_CIVISIBILITY_ITR_SUITE_MODE", "1")

        with (
            patch(
                "ddtrace.testing.internal.session_manager.APIClient",
                return_value=mock_api_client_settings(coverage_enabled=True),
            ),
            setup_standard_mocks(workspace_path=str(pytester.path)),
        ):
            with patch.object(TestCoverageWriter, "put_event") as put_event_mock:
                pytester.inline_run("--ddtrace", "-v", "-s")

        coverage_events = [args[0] for args, kwargs in put_event_mock.call_args_list]
        assert len(coverage_events) == 1
        event = coverage_events[0]
        # Suite-level coverage has test_suite_id but no span_id.
        assert "test_suite_id" in event
        assert "span_id" not in event
        assert "test_session_id" in event

    @pytest.mark.skipif("slipcover" in sys.modules, reason="slipcover is incompatible with ITR code coverage")
    @pytest.mark.skipif(sys.version_info >= (3, 14), reason="ITR code coverage currently not supported in Python 3.14")
    def test_itr_code_coverage_disabled(self, pytester: Pytester) -> None:
        pytester.makepyfile(
            lib_constants="""
            ANSWER = 42
            """,
            test_foo="""
            from lib_constants import ANSWER

            def test_answer():
                assert ANSWER == 42
            """,
        )
        with (
            patch(
                "ddtrace.testing.internal.session_manager.APIClient",
                return_value=mock_api_client_settings(coverage_enabled=False),
            ),
            setup_standard_mocks(),
        ):
            with patch.object(TestCoverageWriter, "put_event") as put_event_mock:
                pytester.inline_run("--ddtrace", "-v", "-s")

        coverage_events = [args[0] for args, kwargs in put_event_mock.call_args_list]
        assert coverage_events == []

    @pytest.mark.parametrize("require_git", [False, True])
    @pytest.mark.parametrize("force_coverage", [False, True])
    def test_itr_opt_out_keeps_test_visibility(
        self, pytester: Pytester, monkeypatch: pytest.MonkeyPatch, force_coverage: bool, require_git: bool
    ) -> None:
        pytester.makepyfile(test_opt_out="def test_ok(): pass")
        monkeypatch.setenv("DD_CIVISIBILITY_ITR_ENABLED", "false")
        if force_coverage:
            monkeypatch.setenv("_DD_CIVISIBILITY_ITR_FORCE_ENABLE_COVERAGE", "true")
        mock_client = mock_api_client_settings(coverage_enabled=not force_coverage, skipping_enabled=True)
        if require_git:
            refreshed = mock_client.get_settings.return_value
            mock_client.get_settings.side_effect = [replace(refreshed, require_git=True), refreshed]

        with (
            patch("ddtrace.testing.internal.session_manager.APIClient", return_value=mock_client),
            setup_standard_mocks(workspace_path=str(pytester.path)),
            patch("ddtrace.testing.internal.pytest.plugin.setup_coverage_collection") as setup_coverage,
            EventCapture.capture() as event_capture,
        ):
            result = pytester.inline_run("--ddtrace")

        result.assertoutcome(passed=1)
        assert mock_client.get_settings.call_count == (2 if require_git else 1)
        assert setup_coverage.call_count == int(force_coverage)
        mock_client.get_skippable_tests.assert_not_called()
        assert event_capture.event_by_test_name("test_ok")["content"]["meta"]["test.status"] == "pass"
        [session] = event_capture.events_by_type("test_session_end")
        assert session["content"]["meta"]["test.itr.tests_skipping.enabled"] == "false"

    def test_itr_coverage_enabled_with_coverage_report_upload(self, pytester: Pytester) -> None:
        """Regression test: setup_coverage_collection() must be called when coverage_enabled=True
        even when coverage_report_upload_enabled=True.

        Both mechanisms can run simultaneously because CollectInContext.__enter__ dynamically
        detects other sys.monitoring tools and disables the DISABLE optimisation + restart_events()
        to avoid corrupting their state.
        """
        pytester.makepyfile(test_placeholder="def test_ok(): pass")

        setup_coverage_calls: list[bool] = []

        with (
            patch(
                "ddtrace.testing.internal.session_manager.APIClient",
                return_value=mock_api_client_settings(
                    coverage_enabled=True,
                    coverage_report_upload_enabled=True,
                ),
            ),
            setup_standard_mocks(),
            patch(
                "ddtrace.testing.internal.pytest.plugin.setup_coverage_collection",
                side_effect=lambda **kwargs: setup_coverage_calls.append(True),
            ),
        ):
            pytester.inline_run("--ddtrace", "-v", "-s")

        assert len(setup_coverage_calls) == 1, (
            "setup_coverage_collection() must be called when coverage_enabled=True "
            "even when coverage_report_upload_enabled=True; "
            f"was called {len(setup_coverage_calls)} time(s)"
        )
