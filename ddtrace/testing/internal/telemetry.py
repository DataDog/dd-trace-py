"""Bridge: this module *is* ``_ddtrace_testing.internal.telemetry``, from the extracted ``ddtrace-testing`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from enum import Enum as Enum  # noqa: F401

    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.telemetry import telemetry_writer as telemetry_writer  # noqa: F401
    from _ddtrace_internal.telemetry.constants import TELEMETRY_NAMESPACE as TELEMETRY_NAMESPACE  # noqa: F401
    from _ddtrace_testing.internal._protocols import (
        BackendConnectorSetupProtocol as BackendConnectorSetupProtocol,  # noqa: F401
    )
    from _ddtrace_testing.internal._protocols import TestRunProtocol as TestRunProtocol  # noqa: F401
    from _ddtrace_testing.internal.constants import ITRSkippingLevel as ITRSkippingLevel  # noqa: F401
    from _ddtrace_testing.internal.settings_data import Settings as Settings  # noqa: F401
    from _ddtrace_testing.internal.telemetry import CIVISIBILITY as CIVISIBILITY  # noqa: F401
    from _ddtrace_testing.internal.telemetry import ErrorType as ErrorType  # noqa: F401
    from _ddtrace_testing.internal.telemetry import EventType as EventType  # noqa: F401
    from _ddtrace_testing.internal.telemetry import GitTelemetry as GitTelemetry  # noqa: F401
    from _ddtrace_testing.internal.telemetry import PayloadFileTelemetryAPI as PayloadFileTelemetryAPI  # noqa: F401
    from _ddtrace_testing.internal.telemetry import TelemetryAPI as TelemetryAPI  # noqa: F401
    from _ddtrace_testing.internal.telemetry import (
        TelemetryAPIRequestMetrics as TelemetryAPIRequestMetrics,  # noqa: F401
    )
    from _ddtrace_testing.internal.telemetry import log as log  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.telemetry")
