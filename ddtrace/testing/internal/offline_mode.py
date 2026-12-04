"""Bridge: this module *is* ``_ddtrace_testing.internal.offline_mode``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        DD_TEST_OPTIMIZATION_MANIFEST_FILE as DD_TEST_OPTIMIZATION_MANIFEST_FILE,
    )  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES as DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES,
    )  # noqa: F401
    from _ddtrace_testing.internal.constants import (
        SUPPORTED_MANIFEST_VERSION as SUPPORTED_MANIFEST_VERSION,  # noqa: F401
    )
    from _ddtrace_testing.internal.constants import (
        TEST_UNDECLARED_OUTPUTS_DIR as TEST_UNDECLARED_OUTPUTS_DIR,  # noqa: F401
    )
    from _ddtrace_testing.internal.constants import XDIST_MANIFEST_DIR_PREFIX as XDIST_MANIFEST_DIR_PREFIX  # noqa: F401
    from _ddtrace_testing.internal.offline_mode import OfflineMode as OfflineMode  # noqa: F401
    from _ddtrace_testing.internal.offline_mode import _offline_mode as _offline_mode  # noqa: F401
    from _ddtrace_testing.internal.offline_mode import _parse_manifest_version as _parse_manifest_version  # noqa: F401
    from _ddtrace_testing.internal.offline_mode import _payload_file_counter as _payload_file_counter  # noqa: F401
    from _ddtrace_testing.internal.offline_mode import _validate_manifest as _validate_manifest  # noqa: F401
    from _ddtrace_testing.internal.offline_mode import get_offline_mode as get_offline_mode  # noqa: F401
    from _ddtrace_testing.internal.offline_mode import log as log  # noqa: F401
    from _ddtrace_testing.internal.offline_mode import reset_offline_mode as reset_offline_mode  # noqa: F401
    from _ddtrace_testing.internal.offline_mode import resolve_rlocation as resolve_rlocation  # noqa: F401
    from _ddtrace_testing.internal.offline_mode import write_payload_file as write_payload_file  # noqa: F401
    from _ddtrace_testing.internal.utils import asbool as asbool  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.offline_mode")
