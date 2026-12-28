import atexit
from concurrent.futures import ThreadPoolExecutor
import contextlib
from functools import cached_property
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
import typing as t

from ddtrace.internal.logger import logger_name


try:
    import fcntl

    _FCNTL_AVAILABLE = True
except ImportError:  # pragma: no cover — Windows / restricted environments
    _FCNTL_AVAILABLE = False

from ddtrace.internal.settings import env
from ddtrace.internal.utils.paths import relative_parts
from ddtrace.internal.utils.paths import relative_path
from ddtrace.testing.internal.api_client import APIClient
from ddtrace.testing.internal.cached_file_provider import CachedFileDataProvider
from ddtrace.testing.internal.cached_file_provider import TestOptDataProvider
from ddtrace.testing.internal.ci import CITag
from ddtrace.testing.internal.constants import DD_CIVISIBILITY_GIT_UNSHALLOW_ENABLED
from ddtrace.testing.internal.constants import DD_CIVISIBILITY_GIT_UPLOAD_ENABLED
from ddtrace.testing.internal.constants import DD_TEST_OPTIMIZATION_MANIFEST_FILE
from ddtrace.testing.internal.constants import DEFAULT_SERVICE_NAME
from ddtrace.testing.internal.constants import TEST_OPTIMIZATION_DIR
from ddtrace.testing.internal.constants import TEST_OPTIMIZATION_GIT_DIR
from ddtrace.testing.internal.constants import XDIST_SKIPPABLE_TESTS_FALLBACK
from ddtrace.testing.internal.constants import ITRSkippingLevel
from ddtrace.testing.internal.dynamic_atr_retries import DynamicATRRetriesHandler
from ddtrace.testing.internal.dynamic_atr_retries import get_retries_buckets
from ddtrace.testing.internal.dynamic_atr_retries import is_dynamic_retries_enabled
from ddtrace.testing.internal.env_tags import get_env_tags
from ddtrace.testing.internal.env_tags import get_git_operation_tags
from ddtrace.testing.internal.git import Git
from ddtrace.testing.internal.git import GitTag
from ddtrace.testing.internal.http import BackendConnectorSetup
from ddtrace.testing.internal.http import NoOpBackendConnectorSetup
from ddtrace.testing.internal.offline_mode import get_offline_mode
from ddtrace.testing.internal.platform import get_platform_tags
from ddtrace.testing.internal.platform import get_runtime_tags_overrides
from ddtrace.testing.internal.retry_handlers import AttemptToFixHandler
from ddtrace.testing.internal.retry_handlers import AutoTestRetriesHandler
from ddtrace.testing.internal.retry_handlers import EarlyFlakeDetectionHandler
from ddtrace.testing.internal.retry_handlers import RetryHandler
from ddtrace.testing.internal.settings_data import TestProperties
from ddtrace.testing.internal.telemetry import PayloadFileTelemetryAPI
from ddtrace.testing.internal.telemetry import TelemetryAPI
from ddtrace.testing.internal.test_data import ModuleRef
from ddtrace.testing.internal.test_data import SuiteRef
from ddtrace.testing.internal.test_data import Test
from ddtrace.testing.internal.test_data import TestModule
from ddtrace.testing.internal.test_data import TestRef
from ddtrace.testing.internal.test_data import TestSession
from ddtrace.testing.internal.test_data import TestSuite
from ddtrace.testing.internal.test_data import TestTag
from ddtrace.testing.internal.tracer_api import Codeowners
from ddtrace.testing.internal.utils import asbool
from ddtrace.testing.internal.writer import PayloadFileCoverageWriter
from ddtrace.testing.internal.writer import PayloadFileTestOptWriter
from ddtrace.testing.internal.writer import TestCoverageWriter
from ddtrace.testing.internal.writer import TestOptWriter


log = logging.getLogger(logger_name(__name__))


# Sentinel written after a successful upload_git_data() so sibling xdist workers
# can skip re-running the same git probe + pack-objects + upload work.
_UPLOAD_SENTINEL_FILENAME = "dd-trace-py.upload-done"
_UPLOAD_SENTINEL_TTL_SECONDS = 300

# Cross-process lock so concurrent xdist workers don't all race into the same
# upload work; the holder writes the sentinel, peers see it on lock release.
_UPLOAD_LOCK_FILENAME = "dd-trace-py.upload.lock"
_UPLOAD_LOCK_TIMEOUT_SECONDS = 60.0
_UPLOAD_LOCK_RETRY_INTERVAL_SECONDS = 0.5

# Marker written after a successful unshallow fetch (git fetch --shallow-since
# --update-shallow) so that follow-up pytest commands sharing the same checkout
# do not fetch again. The fetch usually leaves .git/shallow in place (it
# only moves the shallow boundary back), so later sessions still see a shallow
# repository and would repeat the network round-trip even though a second fetch
# reproduces exactly the history the first one already downloaded.
# The marker is keyed to the repository's local HEAD (git rev-parse HEAD, not
# the CI-provider commit SHA) and to the shallow boundary the fetch produced
# (the boundary commits recorded in .git/shallow). It is honored only when
# both still match, so a checkout that was re-shallowed at the same commit
# (e.g. a git fetch --depth=1 during a CI re-checkout), a merge checkout whose
# history was re-shallowed on one side while deepened on the other (HEAD and
# even the reachable commit count can be unchanged or larger while ancestry
# needed for the merge-base is gone), or a .testoptimization directory restored
# into a fresh shallow clone is detected and re-fetched. There is deliberately
# no TTL and no cleanup: a later CI run either has a fresh clone (marker
# absent), a different HEAD or a different shallow boundary (marker mismatch),
# and a rerun on the same HEAD over a persistent workspace can safely skip
# because an identical shallow boundary still bounds the locally present
# history.
_UNSHALLOW_DONE_FILENAME = "dd-trace-py.unshallow-done"


def _write_json_atomic(path: Path, payload: dict[str, t.Any]) -> None:
    """Publish JSON using a private temporary file on the destination filesystem."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp: t.Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False
        ) as output:
            tmp = Path(output.name)
            json.dump(payload, output)
        # Close before replacing so publication also works on Windows.
        tmp.replace(path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _parse_line_number(value: str) -> t.Optional[int]:
    """Return the integer value of a source line tag, or None if it is not numeric."""
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


class SessionManager:
    def __init__(self, session: TestSession, *, skippable_tests_timeout_seconds: t.Optional[float] = None) -> None:
        self.skippable_tests_timeout_seconds = skippable_tests_timeout_seconds
        offline = get_offline_mode()
        # NoOp connector only in Bazel payload-files mode: the hermetic sandbox has no
        # network access and all output goes to files. In ddtest manifest mode the
        # manifest file is present but the network IS available, so we use the real
        # connector to submit spans to the backend.
        if offline.payload_files_enabled:
            self.connector_setup: BackendConnectorSetup = NoOpBackendConnectorSetup()
        else:
            self.connector_setup = BackendConnectorSetup.detect_setup()

        telemetry_output_dir = offline.payload_output_dir("telemetry")
        if telemetry_output_dir is not None:
            self.telemetry_api: TelemetryAPI = PayloadFileTelemetryAPI(
                connector_setup=self.connector_setup, output_dir=telemetry_output_dir
            )
        else:
            self.telemetry_api = TelemetryAPI(connector_setup=self.connector_setup)

        self.env_tags = get_env_tags()
        self._git_tags = get_git_operation_tags(self.env_tags)
        if workspace_path := self.env_tags.get(GitTag.CHECKOUT_ROOT) or self.env_tags.get(CITag.WORKSPACE_PATH):
            self.workspace_path = Path(workspace_path)
        else:
            self.workspace_path = Path.cwd()

        self.runtime_tags_overrides = get_runtime_tags_overrides()
        self.platform_tags = get_platform_tags(self.runtime_tags_overrides)
        self.collected_tests: set[TestRef] = set()
        self.skippable_items: set[t.Union[SuiteRef, TestRef]] = set()
        self.itr_correlation_id: t.Optional[str] = None
        suite_mode_env = env.get("_DD_CIVISIBILITY_ITR_SUITE_MODE")
        if suite_mode_env is not None:
            self.itr_skipping_level = ITRSkippingLevel.SUITE if asbool(suite_mode_env) else ITRSkippingLevel.TEST
        else:
            self.itr_skipping_level = ITRSkippingLevel.TEST

        self.is_user_provided_service: bool

        dd_service = env.get("DD_SERVICE")
        if dd_service:
            self.is_user_provided_service = True
            self.service = dd_service
        else:
            self.is_user_provided_service = False
            self.service = _get_service_name_from_git_repo(self.env_tags) or DEFAULT_SERVICE_NAME

        self.is_auto_injected = bool(env.get("DD_CIVISIBILITY_AUTO_INSTRUMENTATION_PROVIDER", ""))

        maybe_env = env.get("_CI_DD_ENV", env.get("DD_ENV", None))
        if maybe_env is None:
            self.env = self.connector_setup.default_env()
        else:
            self.env = maybe_env

        # Parse these once. When dynamic ATR is disabled, normal ATR stays on its existing path.
        self._dynamic_retries_enabled = is_dynamic_retries_enabled()
        self._dynamic_retries_buckets = get_retries_buckets() if self._dynamic_retries_enabled else None

        self.api_client: TestOptDataProvider
        # Set only when reads come from a manifest but coverage reports must still be uploaded over HTTP.
        self.coverage_upload_client: t.Optional[TestOptDataProvider] = None
        if offline.manifest_enabled:
            if offline.test_optimization_dir is None:  # pragma: no cover — invariant: always set with manifest_enabled
                raise RuntimeError("manifest_enabled is True but test_optimization_dir is None")
            log.debug(
                "Test Optimization SessionManager using manifest data provider: pid=%s worker=%s dir=%s",
                os.getpid(),
                env.get("PYTEST_XDIST_WORKER"),
                offline.test_optimization_dir,
            )
            self.api_client = CachedFileDataProvider(
                test_optimization_dir=offline.test_optimization_dir,
                itr_skipping_level=self.itr_skipping_level,
                telemetry_api=self.telemetry_api,
            )
            # Reads come from the manifest, but coverage reports still go over HTTP. This is the intended
            # design, not a workaround: the intake merges the coverage reports of a session, so every process that ran
            # tests is expected to upload its own (see TestOptPlugin.pytest_sessionfinish).
            # CachedFileDataProvider cannot upload — manifest mode used to imply Bazel's payload-files mode, where
            # there is no network, and that is exactly the assumption an xdist worker reusing its controller's cache
            # breaks. Payload-files mode keeps no client: there, coverage is written to files and there is nowhere to
            # upload to.
            if not offline.payload_files_enabled:
                self.coverage_upload_client = self._build_api_client()
        else:
            log.debug(
                "Test Optimization SessionManager using online API data provider: pid=%s worker=%s manifest_env=%r",
                os.getpid(),
                env.get("PYTEST_XDIST_WORKER"),
                env.get(DD_TEST_OPTIMIZATION_MANIFEST_FILE),
            )
            self.api_client = self._build_api_client()
        self.settings = self.api_client.get_settings()
        self.override_settings_with_env_vars()

        self.show_settings()

        # Fetch known tests, test management properties, and upload git data in parallel.
        # These are independent network calls that can safely run concurrently:
        # - BackendConnector is threading.local, so each thread gets its own connection.
        # - configuration_errors writes use non-overlapping keys per method.
        # In ATF-all-flaky mode only test management properties are needed: known tests and
        # skippable items play no role, so those network calls are skipped. Git data is still
        # uploaded, since it is required to populate git metadata regardless of ATF mode.
        self.atf_all_flaky_tests: bool = asbool(env.get("_DD_TEST_MANAGEMENT_ATF_ALL_FLAKY", "false"))

        # Snapshot the settings-derived flags read by the OTHER two threads before starting the
        # concurrent fetches below: _upload_git_and_fetch_skippable() may replace self.settings
        # (when require_git is enabled), and _fetch_known_tests/_fetch_test_management_properties
        # must see a consistent, deterministic value rather than racing on when that replacement
        # happens. This doesn't apply to the itr_enabled check below, which runs sequentially,
        # in-thread, after the possible refetch — it is meant to observe the refetched settings.
        known_tests_enabled = self.settings.known_tests_enabled and not self.atf_all_flaky_tests
        test_management_enabled = self.settings.test_management.enabled

        def _fetch_known_tests() -> set[TestRef]:
            return self.api_client.get_known_tests() if known_tests_enabled else set()

        def _fetch_test_management_properties() -> dict[TestRef, TestProperties]:
            if self.atf_all_flaky_tests:
                return self.api_client.get_test_management_properties(statuses=("active", "quarantined", "disabled"))
            return self.api_client.get_test_management_properties() if test_management_enabled else {}

        def _upload_git_and_fetch_skippable() -> tuple[set[t.Union[SuiteRef, TestRef]], t.Optional[str]]:
            self.upload_git_data()
            if self.settings.require_git:
                # Fetch settings again after uploading git data, as it may change ITR settings.
                self.settings = self.api_client.get_settings()
                self.override_settings_with_env_vars()
            if self.atf_all_flaky_tests or not self.settings.itr_enabled:
                return set(), None
            fallback_owner = os.environ.get(XDIST_SKIPPABLE_TESTS_FALLBACK)
            if fallback_owner == str(os.getppid()) and os.environ.get("PYTEST_XDIST_WORKER"):
                return set(), None
            return self.api_client.get_skippable_tests()

        with ThreadPoolExecutor(max_workers=3) as executor:
            known_tests_future = executor.submit(_fetch_known_tests)
            tm_properties_future = executor.submit(_fetch_test_management_properties)
            skippable_future = executor.submit(_upload_git_and_fetch_skippable)

            self.known_tests = known_tests_future.result()
            self.test_properties: dict[TestRef, TestProperties] = tm_properties_future.result()
            self.skippable_items, self.itr_correlation_id = skippable_future.result()

        if self.atf_all_flaky_tests:
            log.info(
                "ATF-all-flaky mode: %d flaky tests will run with attempt_to_fix, all others will be omitted",
                len(self.test_properties),
            )

        # Snapshot configuration errors before closing the client.
        self.configuration_errors = dict(self.api_client.configuration_errors)

        self.api_client.close()
        if self.coverage_upload_client is not None:
            # Reconnects on demand, like api_client does for coverage uploads at session end.
            self.coverage_upload_client.close()

        # Retry handlers must be set up after collection phase for EFD faulty session logic to work.
        self.retry_handlers: list[RetryHandler] = []

        tests_output_dir = offline.payload_output_dir("tests")
        if tests_output_dir is not None:
            self.writer: TestOptWriter = PayloadFileTestOptWriter(
                connector_setup=self.connector_setup, output_dir=tests_output_dir
            )
        else:
            self.writer = TestOptWriter(connector_setup=self.connector_setup)

        coverage_output_dir = offline.payload_output_dir("coverage")
        if coverage_output_dir is not None:
            self.coverage_writer: TestCoverageWriter = PayloadFileCoverageWriter(
                connector_setup=self.connector_setup, output_dir=coverage_output_dir
            )
        else:
            self.coverage_writer = TestCoverageWriter(connector_setup=self.connector_setup)
        self.session = session
        self.session.set_service(self.service)
        self.session.set_itr_attributes(
            itr_enabled=self.settings.itr_enabled,
            skipping_enabled=self.settings.skipping_enabled,
            skipping_level=self.itr_skipping_level,
        )
        self.session.itr_correlation_id = self.itr_correlation_id

        # Propagate configuration errors to the session event and all child events.
        if self.configuration_errors:
            self.session.configuration_errors = self.configuration_errors
            self.session.set_tags(self.configuration_errors)

        self.writer.add_metadata("*", self.env_tags)
        self.writer.add_metadata("*", self.platform_tags)
        self.writer.add_metadata(
            "*",
            {
                TestTag.TEST_COMMAND: self.session.test_command,
                TestTag.TEST_FRAMEWORK: self.session.test_framework,
                TestTag.TEST_FRAMEWORK_VERSION: self.session.test_framework_version,
                TestTag.TEST_SESSION_NAME: self._get_test_session_name(),
                TestTag.COMPONENT: self.session.test_framework,
                TestTag.ENV: self.env,
                # Ensure service.name is present in metadata["*"] so the uploader
                # does not overwrite it with values from the Bazel context.json.
                "service.name": self.service,
            },
        )

        self.codeowners: t.Optional[Codeowners] = None

        try:
            self.codeowners = Codeowners(cwd=str(self.workspace_path))
        except ValueError:
            log.warning("CODEOWNERS file is not available")
        except Exception:
            log.warning("Failed to load CODEOWNERS", exc_info=True)

    def finish_collection(self) -> None:
        self.setup_retry_handlers()
        self.collected_tests.clear()

    def setup_retry_handlers(self) -> None:
        if self.settings.test_management.enabled:
            self.retry_handlers.append(AttemptToFixHandler(self.settings))

        if self.settings.early_flake_detection.enabled:
            if self.known_tests:
                # TODO: handle parametrized tests specially. Currently each parametrized version is counted as a
                # separate test.
                new_tests = self.collected_tests - self.known_tests
                total_tests = len(new_tests) + len(self.known_tests)
                new_tests_percentage = len(new_tests) / total_tests * 100
                is_faulty_session = (
                    len(new_tests) > self.settings.early_flake_detection.faulty_session_threshold
                    and new_tests_percentage > self.settings.early_flake_detection.faulty_session_threshold
                )
                if is_faulty_session:
                    log.debug("Not enabling Early Flake Detection: too many new tests")
                    self.session.set_early_flake_detection_abort_reason("faulty")
                else:
                    self.retry_handlers.append(EarlyFlakeDetectionHandler(self.settings))
            else:
                log.debug("Not enabling Early Flake Detection: no known tests")

        if self.settings.auto_test_retries.enabled:
            if self._dynamic_retries_enabled:
                self.retry_handlers.append(DynamicATRRetriesHandler(self.settings, self._dynamic_retries_buckets))
                self.telemetry_api.record_dynamic_atr_retries(self._dynamic_retries_buckets is not None)
            else:
                self.retry_handlers.append(AutoTestRetriesHandler(self.settings))

    def start(self) -> None:
        self.writer.start()
        self.coverage_writer.start()
        atexit.register(self.finish)

    def _build_api_client(self) -> APIClient:
        return APIClient(
            service=self.service,
            env=self.env,
            env_tags=self._git_tags,
            itr_skipping_level=self.itr_skipping_level,
            configurations=self.platform_tags,
            connector_setup=self.connector_setup,
            telemetry_api=self.telemetry_api,
            skippable_tests_timeout_seconds=self.skippable_tests_timeout_seconds,
        )

    def upload_coverage_report(
        self, coverage_report_bytes: bytes, coverage_format: str, tags: t.Optional[dict[str, str]] = None
    ) -> bool:
        """
        Upload a coverage report to Datadog CI Intake.

        This creates a temporary API client connection to upload the coverage report.

        Under xdist every process that ran tests uploads its own partial report; the intake merges them per session.

        Args:
            coverage_report_bytes: The coverage report content (will be gzipped by the API client)
            coverage_format: The format of the report (lcov, cobertura, jacoco, clover, opencover, simplecov)
            tags: Optional additional tags to include in the event

        Returns:
            True if upload succeeded, False otherwise
        """
        client = self.coverage_upload_client or self.api_client
        try:
            result = client.upload_coverage_report(coverage_report_bytes, coverage_format, tags)
            return result

        except Exception as e:
            log.warning("Error uploading coverage report: %s", e)
            return False

    def finish(self) -> None:
        # Avoid being called again by atexit if we've already been called by the pytest plugin.
        atexit.unregister(self.finish)

        # Start writer shutdown in background, so both can do it at the same time.
        self.writer.signal_finish()
        self.coverage_writer.signal_finish()

        # Telemetry API is based on ddtrace, we don't have fine-grained control over the background process.
        self.telemetry_api.finish()

        # Wait for the writer threads to finish.
        self.writer.wait_finish()
        self.coverage_writer.wait_finish()

    def discover_test(
        self,
        test_ref: TestRef,
        on_new_module: t.Callable[[TestModule], None],
        on_new_suite: t.Callable[[TestSuite], None],
        on_new_test: t.Callable[[Test], None],
    ) -> tuple[TestModule, TestSuite, Test]:
        """
        Return the module, suite and test objects for a given test reference, creating them if necessary.

        When a new module, suite or test is discovered, the corresponding `on_new_*` callback is invoked. This can be
        used to perform test framework specific initialization (such as setting pathnames from data colleced by the
        framework).
        """
        test_module, created = self.session.get_or_create_child(test_ref.suite.module.name)
        if created:
            if self.configuration_errors:
                test_module.set_tags(self.configuration_errors)
            try:
                on_new_module(test_module)
            except Exception:
                log.warning("Error during discovery of module %s", test_module)

        test_suite, created = test_module.get_or_create_child(test_ref.suite.name)
        if created:
            if self.configuration_errors:
                test_suite.set_tags(self.configuration_errors)
            try:
                on_new_suite(test_suite)
            except Exception:
                log.warning("Error during discovery of suite %s", test_suite)

        test, created = test_suite.get_or_create_child(test_ref.name)
        if created:
            try:
                is_new = not test.has_parameters() and len(self.known_tests) > 0 and test_ref not in self.known_tests

                test_properties = self.test_properties.get(test_ref) or TestProperties()
                test.set_attributes(
                    is_new=is_new,
                    is_quarantined=test_properties.quarantined,
                    is_disabled=test_properties.disabled,
                    is_attempt_to_fix=test_properties.attempt_to_fix,
                )
                on_new_test(test)
                self._set_codeowners(test)
            except Exception:
                log.warning("Error during discovery of test %s", test)

        return test_module, test_suite, test

    def get_test(self, test_ref: TestRef) -> t.Optional[Test]:
        module = self.session.children.get(test_ref.suite.module.name)
        if not module:
            return None

        suite = module.children.get(test_ref.suite.name)
        if not suite:
            return None

        test = suite.children.get(test_ref.name)
        if not test:
            return None

        return test

    def _set_codeowners(self, test: Test) -> None:
        if not self.codeowners:
            return

        source_file = test.get_source_file()
        if not source_file:
            log.debug("Could not get source file for test %s", test)
            return

        repo_relative_path = relative_path(Path(source_file), self.workspace_path)
        if repo_relative_path is None:
            log.debug("Could not get repo relative path for %r", source_file)
            repo_relative_path = source_file

        codeowners = self.codeowners.of(repo_relative_path)
        test.set_codeowners(codeowners)

    def _set_suite_source_location(self, suite: TestSuite) -> None:
        """Set test.source.file and test.source.start on a suite span.

        In pytest every suite maps to a single source file, so we only set these tags when all
        tests in the suite share the same file.  The start line is the minimum across all tests
        (i.e. the first test in the file); when no test carries a start line we fall back to 1
        so the UI can still link to the top of the file.
        """
        source_files = {sf for test in suite.children.values() if (sf := test.get_source_file())}
        if len(source_files) != 1:
            return

        (source_file,) = source_files
        suite.tags[TestTag.SOURCE_FILE] = source_file

        start_lines = [
            v
            for test in suite.children.values()
            if TestTag.SOURCE_START in test.tags
            if (v := _parse_line_number(test.tags[TestTag.SOURCE_START])) is not None
        ]
        suite.tags[TestTag.SOURCE_START] = str(min(start_lines)) if start_lines else "1"

        end_lines = [
            v
            for test in suite.children.values()
            if TestTag.SOURCE_END in test.tags
            if (v := _parse_line_number(test.tags[TestTag.SOURCE_END])) is not None
        ]
        if end_lines:
            suite.tags[TestTag.SOURCE_END] = str(max(end_lines))

    def _get_test_session_name(self) -> str:
        if session_name := env.get("DD_TEST_SESSION_NAME"):
            return session_name

        if job_name := self.env_tags.get(CITag.JOB_NAME):
            return f"{job_name}-{self.session.test_command}"

        return self.session.test_command

    @cached_property
    def _git_directory(self) -> t.Optional[Path]:
        """Resolve the worktree-private Git directory once for upload coordination."""
        # Offline sessions must not invoke Git, including during cleanup.
        offline = get_offline_mode()
        if offline.manifest_enabled or offline.payload_files_enabled:
            return None
        workspace = getattr(self, "workspace_path", None)
        if workspace is None:
            return None
        try:
            head = Git(cwd=str(workspace)).get_git_path("HEAD")
        except RuntimeError:
            return None
        return head.parent if head is not None else None

    def _upload_sentinel_path(self) -> t.Optional[Path]:
        """Return the path to the upload-completion sentinel, or None if unavailable.

        The sentinel is private to this checkout, including when .git is a file
        pointing to metadata outside the workspace.
        """
        directory = self._git_directory
        return directory / _UPLOAD_SENTINEL_FILENAME if directory is not None else None

    def _read_upload_sentinel(self) -> t.Optional[dict[str, t.Any]]:
        """Return the sentinel payload if it is fresh and matches our HEAD, else None.

        Matches require the sentinel to be present, well-formed JSON, written within
        the last ``_UPLOAD_SENTINEL_TTL_SECONDS`` seconds, and to reference the same
        commit SHA we are about to upload for. Anything else is treated as no match,
        so the worker falls through to the normal upload path.
        """
        env_tags = getattr(self, "env_tags", None) or {}
        head_sha = env_tags.get(GitTag.COMMIT_SHA)
        if not head_sha:
            return None
        sentinel = self._upload_sentinel_path()
        if sentinel is None:
            return None
        try:
            data = json.loads(sentinel.read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("head_sha") != head_sha:
            return None
        timestamp = data.get("timestamp")
        if not isinstance(timestamp, (int, float)):
            return None
        if time.time() - timestamp > _UPLOAD_SENTINEL_TTL_SECONDS:
            return None
        return data

    def _apply_upload_sentinel(self, data: dict[str, t.Any]) -> None:
        """Recover state from a sibling worker's sentinel into our own env_tags.

        Currently this carries the PR merge-base SHA: a worker that skips its own
        ``upload_git_data`` would otherwise never call ``_update_pr_merge_base``, so
        its events would be missing ``git.pull_request.base_branch_sha``.
        Pre-existing values (e.g. user-supplied env vars) take precedence.
        """
        merge_base = data.get("merge_base_sha")
        if isinstance(merge_base, str) and merge_base and not self.env_tags.get(GitTag.PULL_REQUEST_BASE_BRANCH_SHA):
            self.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] = merge_base

    def _mark_upload_done(self) -> None:
        """Persist a sentinel so sibling xdist workers can skip upload_git_data."""
        env_tags = getattr(self, "env_tags", None) or {}
        head_sha = env_tags.get(GitTag.COMMIT_SHA)
        if not head_sha:
            return
        sentinel = self._upload_sentinel_path()
        if sentinel is None:
            return
        payload_data: dict[str, t.Any] = {"head_sha": head_sha, "timestamp": time.time()}
        merge_base = env_tags.get(GitTag.PULL_REQUEST_BASE_BRANCH_SHA)
        if merge_base:
            payload_data["merge_base_sha"] = merge_base
        try:
            _write_json_atomic(sentinel, payload_data)
        except OSError as e:
            log.debug("Could not write git upload sentinel %s: %s", sentinel, e)

    def _unshallow_done_path(self) -> t.Optional[Path]:
        """Return the checkout's persistent fetch marker path, or None if unavailable."""
        workspace_path = getattr(self, "workspace_path", None)
        if workspace_path is None:
            return None
        return Path(workspace_path) / TEST_OPTIMIZATION_DIR / TEST_OPTIMIZATION_GIT_DIR / _UNSHALLOW_DONE_FILENAME

    def _read_unshallow_done(self, git: Git) -> bool:
        """Return whether a previous fetch's selection, HEAD and shallow boundary still match.

        An explicit SHA change needs a new fetch even when the local HEAD is unchanged.
        Any boundary change invalidates the marker, including re-shallowing one
        parent of a merge while deepening another. Unknown or malformed state is
        a cache miss; the marker has no TTL because it describes local Git history.
        """
        marker = self._unshallow_done_path()
        if marker is None:
            return False
        try:
            data = json.loads(marker.read_text())
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict):
            return False
        head_sha = git.get_commit_sha()
        if not isinstance(head_sha, str) or not head_sha or data.get("head_sha") != head_sha:
            return False
        selected_sha = (getattr(self, "env_tags", None) or {}).get(GitTag.COMMIT_SHA) or head_sha
        if data.get("selected_sha", data.get("head_sha")) != selected_sha:
            return False
        boundary = git.get_shallow_boundary()
        # Compare the canonical JSON list directly: malformed nested values must
        # be a cache miss rather than raising when converted to a set.
        return boundary is not None and data.get("shallow_boundary") == sorted(boundary)

    def _mark_unshallow_done(self, git: Git) -> None:
        """Persist the unshallow-done marker so follow-up sessions skip the fetch."""
        head_sha = git.get_commit_sha()
        if not isinstance(head_sha, str) or not head_sha:
            return
        boundary = git.get_shallow_boundary()
        if boundary is None:
            return
        marker = self._unshallow_done_path()
        if marker is None:
            return
        try:
            _write_json_atomic(
                marker,
                {
                    "head_sha": head_sha,
                    "selected_sha": (getattr(self, "env_tags", None) or {}).get(GitTag.COMMIT_SHA) or head_sha,
                    "shallow_boundary": sorted(boundary),
                    "timestamp": time.time(),
                },
            )
        except OSError as e:
            log.debug("Could not write unshallow-done marker %s: %s", marker, e)

    def _upload_lock_path(self) -> t.Optional[Path]:
        """Return the path to the cross-process upload lock, or None if unavailable."""
        directory = self._git_directory
        return directory / _UPLOAD_LOCK_FILENAME if directory is not None else None

    def cleanup_upload_artifacts(self) -> None:
        """Delete the upload sentinel in this checkout's Git metadata directory.

        Safe to call once the session is finishing — by that point all workers
        have already run upload_git_data() during their __init__, so the sentinel
        is no longer needed. Should be called only from the controller
        process (not xdist workers) so we don't race with a slow-starting peer.

        The lock file (dd-trace-py.upload.lock) is intentionally not
        removed. If multiple pytest controllers share the same workspace
        (e.g. a CI matrix that reuses a checkout), deleting the lock file while
        another controller's worker still holds an flock on it causes the next
        opener to get a new inode. Locks on the old and new inodes are
        independent, so two workers can each believe they hold the exclusive
        lock and unshallow concurrently — reintroducing the very race the lock
        is meant to prevent. The lock file is a zero-byte placeholder; leaving
        it in .git/ is harmless.

        The unshallow-done marker (``.testoptimization/git/dd-trace-py.unshallow-done``)
        is never touched by this cleanup: unlike the upload sentinel, its value
        is precisely to outlive this pytest process, so the next pytest command
        run against the same checkout in the CI instance can skip the unshallow
        fetch.
        """
        sentinel = self._upload_sentinel_path()
        if sentinel is not None:
            try:
                sentinel.unlink(missing_ok=True)
            except OSError as e:
                log.debug("Could not remove upload sentinel %s: %s", sentinel, e)

    @contextlib.contextmanager
    def _upload_lock(self) -> t.Generator[bool, None, None]:
        """Acquire a cross-process exclusive lock around upload_git_data.

        Yields ``True`` if this process is the elected uploader. This covers
        two cases: the lock was acquired successfully, or lock infrastructure
        is unavailable (no fcntl, no writable ``.git/`` directory, flock error)
        — in those cases no coordination is possible so we proceed as sole uploader.

        Yields ``False`` only when the lock timeout is exceeded, meaning a peer
        process is alive and actively holding the lock. Crashed processes release
        flock locks immediately on fd close, so timeout == live peer uploading.
        The caller should skip the upload in that case.

        **Windows note**: ``fcntl`` is not available on Windows, so this lock is
        a no-op there (always yields ``True``). Cross-worker coordination on
        Windows relies solely on the upload sentinel file: workers that arrive
        after the first successful upload see the sentinel and skip. Workers that
        all start simultaneously may each attempt an upload, but the backend
        deduplicates commits so duplicate uploads are wasteful but not incorrect.
        If full coordination on Windows becomes necessary, replacing this with a
        ``filelock``-based implementation would be the cleanest path.
        """
        if not _FCNTL_AVAILABLE:
            yield True
            return

        lock_path = self._upload_lock_path()
        if lock_path is None:
            yield True
            return

        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            log.debug("Could not create directory for upload lock %s: %s", lock_path, e)
            yield True
            return

        try:
            lock_file = open(lock_path, "w")
        except OSError as e:
            log.debug("Could not open upload lock %s: %s", lock_path, e)
            yield True
            return

        try:
            deadline = time.monotonic() + _UPLOAD_LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        log.debug(
                            "Upload lock timeout after %ss, skipping upload (peer is uploading)",
                            _UPLOAD_LOCK_TIMEOUT_SECONDS,
                        )
                        yield False
                        return
                    time.sleep(_UPLOAD_LOCK_RETRY_INTERVAL_SECONDS)
                except OSError as e:
                    log.debug("flock on %s failed: %s", lock_path, e)
                    yield True
                    return
            try:
                yield True
            finally:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            lock_file.close()

    def _update_pr_merge_base(self, git: Git, quiet: bool = False) -> str:
        """Compute PULL_REQUEST_BASE_BRANCH_SHA via git merge-base if not already set.

        Returns the merge-base stored by this call, or an empty string when nothing
        was computed (already set, missing SHAs, or the merge-base command failed).

        Called from upload_git_data() before and after any unshallowing. The first
        attempt uses the local history only, and on shallow clones its result is
        provisional: git treats shallow boundary commits as roots, so merge-base
        can return an older ancestor while the true merge-base is hidden behind a
        truncated parent. It is therefore only a fallback for when the fetch fails,
        and it is replaced by a recomputation after a successful fetch. quiet=True
        keeps the expected local failure on shallow clones at debug level; the
        post-fetch retry keeps the default warning.
        """
        if self.env_tags.get(GitTag.PULL_REQUEST_BASE_BRANCH_SHA):
            return ""
        tags = getattr(self, "_git_tags", self.env_tags)
        base_sha = tags.get(GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA)
        head_sha = tags.get(GitTag.COMMIT_HEAD_SHA)
        if base_sha and head_sha:
            if merge_base := git.get_merge_base(base_sha, head_sha, warn=not quiet):
                self.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA] = merge_base
                return merge_base
        return ""

    def _pr_merge_base_missing(self) -> bool:
        """Return True when the PR merge-base is computable (both SHAs set) but not resolved.

        Only a preexisting value (e.g. user-supplied DD_GIT_PULL_REQUEST_BASE_BRANCH_SHA)
        counts as resolved. A merge-base computed from a shallow graph does not: git
        treats shallow boundary commits as roots, so it may be an older ancestor while
        the true merge-base is hidden. Callers must therefore capture this before any
        local computation, whose stored value would make it return False.
        """
        return not self.env_tags.get(GitTag.PULL_REQUEST_BASE_BRANCH_SHA) and all(
            getattr(self, "_git_tags", self.env_tags).get(tag)
            for tag in (GitTag.PULL_REQUEST_BASE_BRANCH_HEAD_SHA, GitTag.COMMIT_HEAD_SHA)
        )

    def upload_git_data(self) -> None:
        # NOTE: In manifest mode (Bazel sandbox), git commands are unavailable
        # and the external tool has already uploaded git pack data before the sandbox
        # was created. Skip unconditionally to avoid subprocess failures.
        offline = get_offline_mode()
        if offline.manifest_enabled or offline.payload_files_enabled:
            log.debug("Skipping git data upload in offline/payload-files mode")
            return

        # Kill switch: skip the entire git metadata upload (search_commits, unshallow
        # fetch, and packfile upload). Use this to upload git metadata once per
        # pipeline (e.g. via `datadog-ci git-metadata upload` in a single job) instead
        # of once per test job. The PR merge-base is still computed from local
        # history when possible — a single local git command with no network I/O.
        if not asbool(env.get(DD_CIVISIBILITY_GIT_UPLOAD_ENABLED, "true")):
            log.debug("Git metadata upload disabled by %s, skipping", DD_CIVISIBILITY_GIT_UPLOAD_ENABLED)
            try:
                git = Git(cwd=str(self.workspace_path))
                # Best-effort: no fetch will ever run on this path, so a local
                # failure on a shallow clone is expected and stays quiet; a
                # failure on a non-shallow repo keeps the warning.
                self._update_pr_merge_base(git, quiet=git.is_shallow_repository())
            except RuntimeError:
                log.debug("git binary unavailable, skipping merge-base computation")
            return

        # Fast path: a sibling worker already uploaded for this HEAD.
        if (sentinel_data := self._read_upload_sentinel()) is not None:
            log.debug("Git data upload already completed by another worker for this HEAD, skipping")
            self._apply_upload_sentinel(sentinel_data)
            return

        # Cross-process lock: only one xdist worker per workspace runs the upload at a time.
        with self._upload_lock() as lock_acquired:
            if not lock_acquired:
                # Timed out — a peer is alive and still uploading (crashed processes
                # release flock locks immediately on fd close).
                if (sentinel_data := self._read_upload_sentinel()) is not None:
                    # Peer finished just before our timeout fired — recover merge-base.
                    self._apply_upload_sentinel(sentinel_data)
                else:
                    # Peer is still uploading; sentinel not yet written. Compute the
                    # merge-base directly so this worker's events aren't missing
                    # git.pull_request.base_branch_sha. This is a single git command
                    # (no upload, no lock needed).
                    try:
                        self._update_pr_merge_base(Git(cwd=str(self.workspace_path)))
                    except RuntimeError:
                        log.debug("git binary unavailable, skipping merge-base computation on lock timeout")
                return
            # Re-check the sentinel: a peer may have finished while we waited for the lock.
            if (sentinel_data := self._read_upload_sentinel()) is not None:
                log.debug("Git data upload completed by peer while waiting for lock, skipping")
                self._apply_upload_sentinel(sentinel_data)
                return
            self._do_upload_git_data()

    def _do_upload_git_data(self) -> None:
        """Run the actual upload flow; the caller should already hold the upload lock."""
        commit_sha = (getattr(self, "env_tags", None) or {}).get(GitTag.COMMIT_SHA)
        if not commit_sha:
            log.debug("No selected Git commit, skipping metadata upload")
            return
        # Missing `git` in minimal containers should not abort pytest startup.
        try:
            git = Git(cwd=str(self.workspace_path))
        except RuntimeError:
            log.warning("Error calling git binary, skipping metadata upload")
            if TelemetryAPI._instance is not None:
                TelemetryAPI.get().record_git_missing()
            return

        latest_commits = git.get_latest_commits(commit_sha=commit_sha)
        if commit_sha and not latest_commits:
            log.warning("Selected Git commit is unavailable, skipping metadata upload")
            return
        backend_commits = self.api_client.get_known_commits(latest_commits)
        if backend_commits is None:
            log.warning("search_commits failed, aborting git metadata upload")
            TelemetryAPI.get().record_git_pack_data(0, 0)
            return

        commits_not_in_backend = list(set(latest_commits) - set(backend_commits))

        is_shallow = git.is_shallow_repository() and git.get_git_version() >= (2, 27, 0)
        # Whether a previous pytest command in this CI instance already ran the
        # unshallow fetch for this HEAD: the local graph is then already the
        # post-fetch one, and re-running the fetch would only repeat the same
        # network round-trip (the fetch moves the shallow boundary but usually
        # leaves .git/shallow in place, so the repo still reports as shallow).
        # Only consulted on shallow repositories: a non-shallow repository
        # never fetches, so the marker is irrelevant there.
        already_unshallowed = is_shallow and self._read_unshallow_done(git)
        # Whether the PR merge-base still needs resolving, captured before the
        # local attempt below: a shallow-graph result is provisional and does not
        # resolve it (see _update_pr_merge_base).
        merge_base_needed = self._pr_merge_base_missing()

        # Attempt the merge-base from the local history first. On non-shallow
        # repositories — and on shallow clones a previous session in this CI
        # instance already deepened — this is authoritative. On a shallow clone
        # that has not been deepened yet it is at best a provisional value kept
        # only as a fallback for when the fetch below fails; a successful fetch
        # replaces it with a recomputation over the extended history. Failing
        # locally on a not-yet-deepened shallow clone is expected, so that
        # attempt stays quiet (debug level).
        local_merge_base = self._update_pr_merge_base(git, quiet=is_shallow and not already_unshallowed)

        # Only unshallow when there is work that needs the extra history and no
        # earlier session in this CI instance already did it: commits missing
        # from the backend, or a PR merge-base that is not resolved by a
        # preexisting (user-supplied) value. When the backend already knows
        # every commit and the merge-base is resolved (or not applicable), the
        # fetch is skipped entirely, matching the behavior of the other CI
        # Visibility tracers. When the unshallow-done marker matches our HEAD,
        # the fetch is skipped for the same reason: it already ran and would
        # only reproduce the history that is already local.
        if is_shallow and not already_unshallowed:
            if commits_not_in_backend or merge_base_needed:
                unshallow_enabled = asbool(env.get(DD_CIVISIBILITY_GIT_UNSHALLOW_ENABLED, "true"))
                if unshallow_enabled:
                    log.debug("Shallow repository detected on git > 2.27 detected, unshallowing")
                    unshallow_successful = git.try_all_unshallow_repository_methods(commit_sha=commit_sha)
                else:
                    log.debug("Git unshallow disabled by %s", DD_CIVISIBILITY_GIT_UNSHALLOW_ENABLED)
                    unshallow_successful = False
                if unshallow_successful:
                    self._mark_unshallow_done(git)
                    # Recompute the merge-base over the extended history. The local
                    # attempt above ran on the truncated shallow graph and may have
                    # returned an older ancestor than the true merge-base, so replace
                    # the value it stored (user-supplied values are never cleared).
                    if local_merge_base and (
                        self.env_tags.get(GitTag.PULL_REQUEST_BASE_BRANCH_SHA) == local_merge_base
                    ):
                        del self.env_tags[GitTag.PULL_REQUEST_BASE_BRANCH_SHA]
                    self._update_pr_merge_base(git)

                    if commits_not_in_backend:
                        log.debug(
                            "Unshallow successful, getting latest commits from backend based on unshallowed commits"
                        )
                        latest_commits = git.get_latest_commits(commit_sha=commit_sha)
                        backend_commits = self.api_client.get_known_commits(latest_commits)
                        if backend_commits is None:
                            log.warning("search_commits failed after unshallow, aborting git metadata upload")
                            TelemetryAPI.get().record_git_pack_data(0, 0)
                            return

                        commits_not_in_backend = list(set(latest_commits) - set(backend_commits))
                elif commits_not_in_backend and unshallow_enabled:
                    log.warning("Failed to unshallow repository, continuing to send pack data")

        if not commits_not_in_backend:
            log.debug("All latest commits found in backend, skipping metadata upload")
            self._mark_upload_done()
            return

        revisions_to_send = git.get_filtered_revisions(
            excluded_commits=backend_commits, included_commits=commits_not_in_backend, commit_sha=commit_sha
        )

        uploaded_files = 0
        failed_files = 0
        uploaded_bytes = 0

        for packfile in git.pack_objects(revisions_to_send):
            nbytes = self.api_client.send_git_pack_file(packfile)
            if nbytes is not None:
                uploaded_bytes += nbytes
                uploaded_files += 1
            else:
                failed_files += 1

        TelemetryAPI.get().record_git_pack_data(uploaded_files, uploaded_bytes)
        # Only write the sentinel when every packfile succeeded. Partial success
        # (some packfiles sent, others failed) must not suppress peer retries —
        # the missing packs would never be uploaded if we did.
        if failed_files > 0:
            log.debug("%d packfile(s) failed to upload; leaving sentinel unset so peers can retry", failed_files)
        elif uploaded_files > 0:
            self._mark_upload_done()
        else:
            log.debug("No packfiles uploaded successfully; leaving sentinel unset so peers can retry")

    def is_skippable_test(self, test_ref: TestRef) -> bool:
        if not self.settings.skipping_enabled:
            return False

        return test_ref in self.skippable_items or test_ref.suite in self.skippable_items

    def is_skippable_suite_path(self, collection_path: Path, root_path: t.Optional[Path] = None) -> bool:
        """Return True if the entire suite (file) at collection_path is ITR-skippable.

        Only meaningful in suite-skipping mode; always returns False in test-skipping mode since
        skippable_items then contains TestRefs, not SuiteRefs.

        ``root_path`` should be pytest's rootdir so that the module/suite derivation matches
        ``item_to_test_ref`` (which works from nodeids, themselves relative to rootdir).  When
        *None* we fall back to ``workspace_path`` for backwards-compatibility.
        """
        if not self.settings.skipping_enabled:
            return False
        if self.itr_skipping_level != ITRSkippingLevel.SUITE:
            return False
        base = root_path or self.workspace_path
        relative = relative_parts(collection_path, base)
        if relative is None:
            return False
        # Mirror the module/suite decomposition used by item_to_test_ref / nodeid_to_names:
        # everything up to the last path component becomes the dot-separated module name,
        # and the filename itself is the suite name.
        module_name = ".".join(relative[:-1])
        # No components means collection_path is base itself, whose name is "".
        suite_ref = SuiteRef(ModuleRef(module_name), relative[-1] if relative else "")
        if suite_ref not in self.skippable_items:
            return False
        # Do not skip suites that contain attempt-to-fix tests — those must run regardless of ITR.
        for test_ref, props in self.test_properties.items():
            if test_ref.suite == suite_ref and props.attempt_to_fix:
                return False
        return True

    def has_codeowners(self) -> bool:
        return self.codeowners is not None

    def override_settings_with_env_vars(self) -> None:
        itr_enabled_env = env.get("DD_CIVISIBILITY_ITR_ENABLED")
        itr_disabled = itr_enabled_env is not None and not asbool(itr_enabled_env)

        # Kill switches.
        # These variables default to true, and if explicitly given a false value, disable a feature.
        coverage_override = env.get("DD_CIVISIBILITY_CODE_COVERAGE_ENABLED")
        ITR_FORCE_ENABLE_COVERAGE = asbool(env.get("_DD_CIVISIBILITY_ITR_FORCE_ENABLE_COVERAGE", "false"))
        if coverage_override is not None:
            self.settings.coverage_enabled = asbool(coverage_override)
            log.debug(
                "TIA code coverage collection is set to %s by environment variable", self.settings.coverage_enabled
            )
        elif ITR_FORCE_ENABLE_COVERAGE:
            log.debug("TIA code coverage collection is enabled by environment variable")
            self.settings.coverage_enabled = True
        elif itr_disabled:
            log.debug("TIA code coverage collection is disabled by the Test Impact Analysis opt-out")
            self.settings.coverage_enabled = False

        if not asbool(env.get("DD_CIVISIBILITY_EARLY_FLAKE_DETECTION_ENABLED", "true")):
            log.debug("Early Flake Detection is disabled by environment variable")
            self.settings.early_flake_detection.enabled = False

        if not asbool(env.get("DD_CIVISIBILITY_FLAKY_RETRY_ENABLED", "true")):
            log.debug("Auto Test Retries is disabled by environment variable")
            self.settings.auto_test_retries.enabled = False

        if not asbool(env.get("DD_TEST_MANAGEMENT_ENABLED", "true")):
            log.debug("Test Management is disabled by environment variable")
            self.settings.test_management.enabled = False

        if asbool(env.get("_DD_TEST_MANAGEMENT_ATF_ALL_FLAKY", "false")):
            log.debug("ATF-all-flaky mode enabled: forcing Test Management on")
            self.settings.test_management.enabled = True

        _coverage_upload_env = env.get("DD_CIVISIBILITY_CODE_COVERAGE_REPORT_UPLOAD_ENABLED", "")
        if _coverage_upload_env.lower() in ("false", "0"):
            log.debug("Coverage report upload is disabled by environment variable")
            self.settings.coverage_report_upload_enabled = False
        elif asbool(_coverage_upload_env):
            log.debug("Code coverage report upload is enabled by environment variable")
            self.settings.coverage_report_upload_enabled = True

        # "Reverse" kill switches.
        # These variables default to false, and if explicitly given a true value, disable a feature.
        ITR_PREVENT_TEST_SKIPPING = asbool(env.get("_DD_CIVISIBILITY_ITR_PREVENT_TEST_SKIPPING", "false"))
        if ITR_PREVENT_TEST_SKIPPING:
            log.debug("TIA test skipping is disabled by environment variable")
            self.settings.skipping_enabled = False

        # Other overrides.
        # These variables default to false, and if explicitly given a true value, enable a feature.

        # If ITR is explicitly enabled via env var but the backend did not return skipping_enabled (e.g. because the
        # service has not yet built up enough test history), and we are not in coverage-only mode
        # (_DD_CIVISIBILITY_ITR_PREVENT_TEST_SKIPPING / _DD_CIVISIBILITY_ITR_FORCE_ENABLE_COVERAGE), force skipping on
        # so that tests are actually skipped once the skippable list is populated.

        if itr_disabled:
            log.debug("Test Impact Analysis test skipping is disabled by environment variable")
            self.settings.itr_enabled = False
            self.settings.skipping_enabled = False
        elif itr_enabled_env is not None and self.service == "dd-trace-py":
            log.warning("Test Impact Analysis is ENABLED by environment variable")
            self.settings.itr_enabled = True

            if not ITR_PREVENT_TEST_SKIPPING and not ITR_FORCE_ENABLE_COVERAGE:
                if not self.settings.skipping_enabled:
                    log.warning(
                        "TIA test skipping was NOT enabled by the backend but DD_CIVISIBILITY_ITR_ENABLED is set; "
                        "forcing skipping_enabled=True"
                    )
                self.settings.skipping_enabled = True

    def show_settings(self) -> None:
        log.info("Service: %s (env: %s)", self.service, self.env)
        log.info(
            "Test Optimization settings: Test Impact Analysis: %s, test skipping: %s, coverage collection: %s",
            self.settings.itr_enabled,
            self.settings.skipping_enabled,
            self.settings.coverage_enabled,
        )
        log.info(
            "Test Optimization settings: Early Flake Detection enabled: %s", self.settings.early_flake_detection.enabled
        )
        log.info("Test Optimization settings: Known Tests enabled: %s", self.settings.known_tests_enabled)
        log.info("Test Optimization settings: Auto Test Retries enabled: %s", self.settings.auto_test_retries.enabled)
        log.info(
            "Test Optimization settings: Coverage Report Upload enabled: %s",
            self.settings.coverage_report_upload_enabled,
        )


def _get_service_name_from_git_repo(env_tags: dict[str, str]) -> t.Optional[str]:
    repo_name = env_tags.get(GitTag.REPOSITORY_URL)
    if repo_name and (m := re.match(r"^.*/([^/]+)(?:.git)/?", repo_name)):
        return m.group(1).lower()
    else:
        return None
