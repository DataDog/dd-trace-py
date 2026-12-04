"""Bridge: this module *is* ``_ddtrace_testing.internal.manifest``, from the extracted ``ddtrace-testing`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_testing.internal.constants import (
        SUPPORTED_MANIFEST_VERSION as SUPPORTED_MANIFEST_VERSION,  # noqa: F401
    )
    from _ddtrace_testing.internal.constants import (
        TEST_OPTIMIZATION_HTTP_CACHE_DIR as TEST_OPTIMIZATION_HTTP_CACHE_DIR,  # noqa: F401
    )
    from _ddtrace_testing.internal.constants import (
        TEST_OPTIMIZATION_KNOWN_TESTS_FILE as TEST_OPTIMIZATION_KNOWN_TESTS_FILE,
    )  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        TEST_OPTIMIZATION_MANIFEST_FILENAME as TEST_OPTIMIZATION_MANIFEST_FILENAME,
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
    from _ddtrace_testing.internal.manifest import _write_manifest_json as _write_manifest_json  # noqa: F401
    from _ddtrace_testing.internal.manifest import _write_manifest_text as _write_manifest_text  # noqa: F401
    from _ddtrace_testing.internal.manifest import (
        known_tests_manifest_response as known_tests_manifest_response,  # noqa: F401
    )
    from _ddtrace_testing.internal.manifest import manifest_file_path as manifest_file_path  # noqa: F401
    from _ddtrace_testing.internal.manifest import (
        settings_manifest_response as settings_manifest_response,  # noqa: F401
    )
    from _ddtrace_testing.internal.manifest import (
        skippable_manifest_response as skippable_manifest_response,  # noqa: F401
    )
    from _ddtrace_testing.internal.manifest import (
        test_management_manifest_response as test_management_manifest_response,
    )  # noqa: F401
    from _ddtrace_testing.internal.manifest import write_manifest_cache as write_manifest_cache  # noqa: F401
    from _ddtrace_testing.internal.settings_data import Settings as Settings  # noqa: F401
    from _ddtrace_testing.internal.settings_data import TestProperties as TestProperties  # noqa: F401
    from _ddtrace_testing.internal.test_data import SuiteRef as SuiteRef  # noqa: F401
    from _ddtrace_testing.internal.test_data import TestRef as TestRef  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.manifest")
