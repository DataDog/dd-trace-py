"""Bridge: this module *is* ``_ddtrace_testing.internal.session_manager``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from concurrent.futures import ThreadPoolExecutor as ThreadPoolExecutor  # noqa: F401
    from functools import cached_property as cached_property  # noqa: F401
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_internal.codeowners import Codeowners as Codeowners  # noqa: F401
    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_internal.utils.paths import relative_parts as relative_parts  # noqa: F401
    from _ddtrace_internal.utils.paths import relative_path as relative_path  # noqa: F401
    from _ddtrace_testing.internal.api_client import APIClient as APIClient  # noqa: F401
    from _ddtrace_testing.internal.cached_file_provider import (
        CachedFileDataProvider as CachedFileDataProvider,  # noqa: F401
    )
    from _ddtrace_testing.internal.cached_file_provider import TestOptDataProvider as TestOptDataProvider  # noqa: F401
    from _ddtrace_testing.internal.ci import CITag as CITag  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        DD_CIVISIBILITY_GIT_UNSHALLOW_ENABLED as DD_CIVISIBILITY_GIT_UNSHALLOW_ENABLED,
    )  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        DD_CIVISIBILITY_GIT_UPLOAD_ENABLED as DD_CIVISIBILITY_GIT_UPLOAD_ENABLED,
    )  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        DD_TEST_OPTIMIZATION_MANIFEST_FILE as DD_TEST_OPTIMIZATION_MANIFEST_FILE,
    )  # noqa: F401
    from _ddtrace_testing.internal.constants import DEFAULT_SERVICE_NAME as DEFAULT_SERVICE_NAME  # noqa: F401
    from _ddtrace_testing.internal.constants import TEST_OPTIMIZATION_DIR as TEST_OPTIMIZATION_DIR  # noqa: F401
    from _ddtrace_testing.internal.constants import TEST_OPTIMIZATION_GIT_DIR as TEST_OPTIMIZATION_GIT_DIR  # noqa: F401
    from _ddtrace_testing.internal.constants import ITRSkippingLevel as ITRSkippingLevel  # noqa: F401
    from _ddtrace_testing.internal.dynamic_atr_retries import (
        DynamicATRRetriesHandler as DynamicATRRetriesHandler,  # noqa: F401
    )
    from _ddtrace_testing.internal.dynamic_atr_retries import get_retries_buckets as get_retries_buckets  # noqa: F401
    from _ddtrace_testing.internal.dynamic_atr_retries import (
        is_dynamic_retries_enabled as is_dynamic_retries_enabled,  # noqa: F401
    )
    from _ddtrace_testing.internal.env_tags import get_env_tags as get_env_tags  # noqa: F401
    from _ddtrace_testing.internal.env_tags import get_git_operation_tags as get_git_operation_tags  # noqa: F401
    from _ddtrace_testing.internal.git import Git as Git  # noqa: F401
    from _ddtrace_testing.internal.git import GitTag as GitTag  # noqa: F401
    from _ddtrace_testing.internal.http import BackendConnectorSetup as BackendConnectorSetup  # noqa: F401
    from _ddtrace_testing.internal.http import NoOpBackendConnectorSetup as NoOpBackendConnectorSetup  # noqa: F401
    from _ddtrace_testing.internal.offline_mode import get_offline_mode as get_offline_mode  # noqa: F401
    from _ddtrace_testing.internal.platform import get_platform_tags as get_platform_tags  # noqa: F401
    from _ddtrace_testing.internal.retry_handlers import AttemptToFixHandler as AttemptToFixHandler  # noqa: F401
    from _ddtrace_testing.internal.retry_handlers import AutoTestRetriesHandler as AutoTestRetriesHandler  # noqa: F401
    from _ddtrace_testing.internal.retry_handlers import (
        EarlyFlakeDetectionHandler as EarlyFlakeDetectionHandler,  # noqa: F401
    )
    from _ddtrace_testing.internal.retry_handlers import RetryHandler as RetryHandler  # noqa: F401
    from _ddtrace_testing.internal.session_manager import _FCNTL_AVAILABLE as _FCNTL_AVAILABLE  # noqa: F401
    from _ddtrace_testing.internal.session_manager import (
        _UNSHALLOW_DONE_FILENAME as _UNSHALLOW_DONE_FILENAME,  # noqa: F401
    )
    from _ddtrace_testing.internal.session_manager import _UPLOAD_LOCK_FILENAME as _UPLOAD_LOCK_FILENAME  # noqa: F401
    from _ddtrace_testing.internal.session_manager import (
        _UPLOAD_LOCK_RETRY_INTERVAL_SECONDS as _UPLOAD_LOCK_RETRY_INTERVAL_SECONDS,
    )  # noqa: F401
    from _ddtrace_testing.internal.session_manager import (
        _UPLOAD_LOCK_TIMEOUT_SECONDS as _UPLOAD_LOCK_TIMEOUT_SECONDS,  # noqa: F401
    )
    from _ddtrace_testing.internal.session_manager import (
        _UPLOAD_SENTINEL_FILENAME as _UPLOAD_SENTINEL_FILENAME,  # noqa: F401
    )
    from _ddtrace_testing.internal.session_manager import (
        _UPLOAD_SENTINEL_TTL_SECONDS as _UPLOAD_SENTINEL_TTL_SECONDS,  # noqa: F401
    )
    from _ddtrace_testing.internal.session_manager import SessionManager as SessionManager  # noqa: F401
    from _ddtrace_testing.internal.session_manager import (
        _get_service_name_from_git_repo as _get_service_name_from_git_repo,
    )  # noqa: F401
    from _ddtrace_testing.internal.session_manager import _parse_line_number as _parse_line_number  # noqa: F401
    from _ddtrace_testing.internal.session_manager import _write_json_atomic as _write_json_atomic  # noqa: F401
    from _ddtrace_testing.internal.session_manager import log as log  # noqa: F401
    from _ddtrace_testing.internal.settings_data import TestProperties as TestProperties  # noqa: F401
    from _ddtrace_testing.internal.telemetry import PayloadFileTelemetryAPI as PayloadFileTelemetryAPI  # noqa: F401
    from _ddtrace_testing.internal.telemetry import TelemetryAPI as TelemetryAPI  # noqa: F401
    from _ddtrace_testing.internal.test_data import ModuleRef as ModuleRef  # noqa: F401
    from _ddtrace_testing.internal.test_data import SuiteRef as SuiteRef  # noqa: F401
    from _ddtrace_testing.internal.test_data import Test as Test  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestModule as TestModule  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestRef as TestRef  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestSession as TestSession  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestSuite as TestSuite  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestTag as TestTag  # noqa: F401
    from _ddtrace_testing.internal.utils import asbool as asbool  # noqa: F401
    from _ddtrace_testing.internal.writer import PayloadFileCoverageWriter as PayloadFileCoverageWriter  # noqa: F401
    from _ddtrace_testing.internal.writer import PayloadFileTestOptWriter as PayloadFileTestOptWriter  # noqa: F401
    from _ddtrace_testing.internal.writer import TestCoverageWriter as TestCoverageWriter  # noqa: F401
    from _ddtrace_testing.internal.writer import TestOptWriter as TestOptWriter  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.session_manager")
