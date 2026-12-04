"""Bridge: this module *is* ``_ddtrace_internal.telemetry.inputs``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from importlib.metadata import EntryPoint as EntryPoint  # noqa: F401

    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import _GROUP as _GROUP  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import _NO_PROVIDER as _NO_PROVIDER  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import _UNKNOWN_LIBRARY as _UNKNOWN_LIBRARY  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import (
        DEFAULT_ENDPOINT_COLLECTION_LIMIT as DEFAULT_ENDPOINT_COLLECTION_LIMIT,
    )  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import Library as Library  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import _find_library_provider as _find_library_provider  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import _get_provider as _get_provider  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import _library_provider as _library_provider  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import _Provider as _Provider  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import _provider as _provider  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import (
        dependency_metadata_enabled as dependency_metadata_enabled,  # noqa: F401
    )
    from _ddtrace_internal.telemetry.inputs import (
        endpoint_collection_enabled as endpoint_collection_enabled,  # noqa: F401
    )
    from _ddtrace_internal.telemetry.inputs import endpoint_collection_limit as endpoint_collection_limit  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import get_configurations as get_configurations  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import get_integration as get_integration  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import get_library as get_library  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import is_library_code as is_library_code  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import load_attribution as load_attribution  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import log as log  # noqa: F401
    from _ddtrace_internal.utils.entry_points import first_party_entry_points as first_party_entry_points  # noqa: F401
    from _ddtrace_internal.utils.semver import pep440_to_semver as pep440_to_semver  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.inputs")
