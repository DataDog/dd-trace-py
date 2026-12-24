"""Keep the legacy import path for :mod:`_ddtrace_internal.telemetry.inputs`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from importlib.metadata import EntryPoint as EntryPoint
    from typing import Any as Any
    from typing import Callable as Callable
    from typing import Iterable as Iterable
    from typing import NamedTuple as NamedTuple
    from typing import Optional as Optional

    from _ddtrace_internal.telemetry.inputs import _GROUP as _GROUP
    from _ddtrace_internal.telemetry.inputs import _NO_PROVIDER as _NO_PROVIDER
    from _ddtrace_internal.telemetry.inputs import _UNKNOWN_LIBRARY as _UNKNOWN_LIBRARY
    from _ddtrace_internal.telemetry.inputs import (
        DEFAULT_ENDPOINT_COLLECTION_LIMIT as DEFAULT_ENDPOINT_COLLECTION_LIMIT,
    )
    from _ddtrace_internal.telemetry.inputs import Library as Library
    from _ddtrace_internal.telemetry.inputs import _find_library_provider as _find_library_provider
    from _ddtrace_internal.telemetry.inputs import _get_provider as _get_provider
    from _ddtrace_internal.telemetry.inputs import _library_provider as _library_provider
    from _ddtrace_internal.telemetry.inputs import _Provider as _Provider
    from _ddtrace_internal.telemetry.inputs import _provider as _provider
    from _ddtrace_internal.telemetry.inputs import dependency_metadata_enabled as dependency_metadata_enabled
    from _ddtrace_internal.telemetry.inputs import endpoint_collection_enabled as endpoint_collection_enabled
    from _ddtrace_internal.telemetry.inputs import endpoint_collection_limit as endpoint_collection_limit
    from _ddtrace_internal.telemetry.inputs import get_configurations as get_configurations
    from _ddtrace_internal.telemetry.inputs import get_integration as get_integration
    from _ddtrace_internal.telemetry.inputs import get_library as get_library
    from _ddtrace_internal.telemetry.inputs import is_library_code as is_library_code
    from _ddtrace_internal.telemetry.inputs import load_attribution as load_attribution
    from _ddtrace_internal.telemetry.inputs import log as log

    from ddtrace.internal.logger import get_logger as get_logger
    from ddtrace.internal.utils.entry_points import first_party_entry_points as first_party_entry_points
    from ddtrace.internal.utils.semver import pep440_to_semver as pep440_to_semver
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.inputs")
