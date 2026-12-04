"""Bridge: this module *is* ``_ddtrace_testing.internal.pytest._discovery``.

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
    from _ddtrace_internal.utils.paths import relative_parts as relative_parts  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        DD_TEST_OPTIMIZATION_DISCOVERY_ENABLED as DD_TEST_OPTIMIZATION_DISCOVERY_ENABLED,
    )  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        DD_TEST_OPTIMIZATION_DISCOVERY_FILE as DD_TEST_OPTIMIZATION_DISCOVERY_FILE,
    )  # noqa: F401
    from _ddtrace_testing.internal.git import get_workspace_path as get_workspace_path  # noqa: F401
    from _ddtrace_testing.internal.pytest._discovery import _COLLECTION_ERRORS as _COLLECTION_ERRORS  # noqa: F401
    from _ddtrace_testing.internal.pytest._discovery import (
        _COLLECTION_ERRORS_EXIT_CODE as _COLLECTION_ERRORS_EXIT_CODE,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest._discovery import _DEFAULT_OUTPUT_PATH as _DEFAULT_OUTPUT_PATH  # noqa: F401
    from _ddtrace_testing.internal.pytest._discovery import _get_output_path as _get_output_path  # noqa: F401
    from _ddtrace_testing.internal.pytest._discovery import (
        _get_suite_source_file as _get_suite_source_file,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest._discovery import _is_item_skipped as _is_item_skipped  # noqa: F401
    from _ddtrace_testing.internal.pytest._discovery import (
        is_discovery_mode_enabled as is_discovery_mode_enabled,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest._discovery import log as log  # noqa: F401
    from _ddtrace_testing.internal.pytest._discovery import (
        pytest_collection_finish as pytest_collection_finish,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest._discovery import pytest_collectreport as pytest_collectreport  # noqa: F401
    from _ddtrace_testing.internal.pytest.utils import (
        _get_test_parameters_json as _get_test_parameters_json,  # noqa: F401
    )
    from _ddtrace_testing.internal.pytest.utils import item_to_test_ref as item_to_test_ref  # noqa: F401
    from _ddtrace_testing.internal.utils import asbool as asbool  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.pytest._discovery")
