"""Bridge: this module *is* ``_ddtrace_testing.internal.api_client``, from the extracted ``ddtrace-testing`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_coverage.util import is_file_level_coverage_enabled as is_file_level_coverage_enabled  # noqa: F401
    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_internal.utils.time import StopWatch as StopWatch  # noqa: F401
    from _ddtrace_testing.internal.api_client import (
        _DEFAULT_KNOWN_TESTS_MAX_PAGES as _DEFAULT_KNOWN_TESTS_MAX_PAGES,  # noqa: F401
    )
    from _ddtrace_testing.internal.api_client import APIClient as APIClient  # noqa: F401
    from _ddtrace_testing.internal.api_client import (
        _get_known_tests_max_pages as _get_known_tests_max_pages,  # noqa: F401
    )
    from _ddtrace_testing.internal.api_client import log as log  # noqa: F401
    from _ddtrace_testing.internal.constants import EMPTY_NAME as EMPTY_NAME  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        SKIPPABLE_ITR_CODE_COVERAGE_HEADER as SKIPPABLE_ITR_CODE_COVERAGE_HEADER,
    )  # noqa: F401
    from _ddtrace_testing.internal.constants import ITRSkippingLevel as ITRSkippingLevel  # noqa: F401
    from _ddtrace_testing.internal.git import GitTag as GitTag  # noqa: F401
    from _ddtrace_testing.internal.http import BackendConnectorSetup as BackendConnectorSetup  # noqa: F401
    from _ddtrace_testing.internal.http import FileAttachment as FileAttachment  # noqa: F401
    from _ddtrace_testing.internal.http import Subdomain as Subdomain  # noqa: F401
    from _ddtrace_testing.internal.settings_data import Settings as Settings  # noqa: F401
    from _ddtrace_testing.internal.settings_data import TestProperties as TestProperties  # noqa: F401
    from _ddtrace_testing.internal.telemetry import ErrorType as ErrorType  # noqa: F401
    from _ddtrace_testing.internal.telemetry import TelemetryAPI as TelemetryAPI  # noqa: F401
    from _ddtrace_testing.internal.test_data import ModuleRef as ModuleRef  # noqa: F401
    from _ddtrace_testing.internal.test_data import SuiteRef as SuiteRef  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestRef as TestRef  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestTag as TestTag  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.api_client")
