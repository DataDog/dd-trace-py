"""Bridge: this module *is* ``_ddtrace_internal.telemetry.dependency``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from dataclasses import dataclass as dataclass  # noqa: F401
    from dataclasses import field as field  # noqa: F401

    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.telemetry.dependency import DependencyEntry as DependencyEntry  # noqa: F401
    from _ddtrace_internal.telemetry.dependency import ReachabilityMetadata as ReachabilityMetadata  # noqa: F401
    from _ddtrace_internal.telemetry.dependency import (
        attach_reachability_metadata as attach_reachability_metadata,  # noqa: F401
    )
    from _ddtrace_internal.telemetry.dependency import log as log  # noqa: F401
    from _ddtrace_internal.telemetry.dependency import register_cve_metadata as register_cve_metadata  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.dependency")
