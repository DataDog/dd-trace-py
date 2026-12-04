"""Bridge: this module *is* ``_ddtrace_testing.internal.cached_file_provider``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_testing.internal.cached_file_provider import (
        CachedFileDataProvider as CachedFileDataProvider,  # noqa: F401
    )
    from _ddtrace_testing.internal.cached_file_provider import TestOptDataProvider as TestOptDataProvider  # noqa: F401
    from _ddtrace_testing.internal.cached_file_provider import _http_cache_file as _http_cache_file  # noqa: F401
    from _ddtrace_testing.internal.cached_file_provider import _read_cache_json as _read_cache_json  # noqa: F401
    from _ddtrace_testing.internal.cached_file_provider import log as log  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES as DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES,
    )  # noqa: F401
    from _ddtrace_testing.internal.constants import EMPTY_NAME as EMPTY_NAME  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        TEST_OPTIMIZATION_HTTP_CACHE_DIR as TEST_OPTIMIZATION_HTTP_CACHE_DIR,  # noqa: F401
    )
    from _ddtrace_testing.internal.constants import (
        TEST_OPTIMIZATION_KNOWN_TESTS_FILE as TEST_OPTIMIZATION_KNOWN_TESTS_FILE,
    )  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        TEST_OPTIMIZATION_SETTINGS_FILE as TEST_OPTIMIZATION_SETTINGS_FILE,  # noqa: F401
    )
    from _ddtrace_testing.internal.constants import (
        TEST_OPTIMIZATION_SKIPPABLE_TESTS_FILE as TEST_OPTIMIZATION_SKIPPABLE_TESTS_FILE,
    )  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        TEST_OPTIMIZATION_TEST_MANAGEMENT_FILE as TEST_OPTIMIZATION_TEST_MANAGEMENT_FILE,
    )  # noqa: F401
    from _ddtrace_testing.internal.constants import ITRSkippingLevel as ITRSkippingLevel  # noqa: F401
    from _ddtrace_testing.internal.settings_data import Settings as Settings  # noqa: F401
    from _ddtrace_testing.internal.settings_data import TestProperties as TestProperties  # noqa: F401
    from _ddtrace_testing.internal.telemetry import TelemetryAPI as TelemetryAPI  # noqa: F401
    from _ddtrace_testing.internal.test_data import ModuleRef as ModuleRef  # noqa: F401
    from _ddtrace_testing.internal.test_data import SuiteRef as SuiteRef  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestRef as TestRef  # noqa: F401
    from _ddtrace_testing.internal.utils import asbool as asbool  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.cached_file_provider")
