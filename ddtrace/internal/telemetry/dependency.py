"""Keep the legacy import path for :mod:`_ddtrace_internal.telemetry.dependency`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from dataclasses import dataclass as dataclass
    from dataclasses import field as field
    import json as json
    from typing import Any as Any
    from typing import Optional as Optional

    from _ddtrace_internal.telemetry.dependency import DependencyEntry as DependencyEntry
    from _ddtrace_internal.telemetry.dependency import ReachabilityMetadata as ReachabilityMetadata
    from _ddtrace_internal.telemetry.dependency import attach_reachability_metadata as attach_reachability_metadata
    from _ddtrace_internal.telemetry.dependency import log as log
    from _ddtrace_internal.telemetry.dependency import register_cve_metadata as register_cve_metadata

    from ddtrace.internal.logger import get_logger as get_logger
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.dependency")
