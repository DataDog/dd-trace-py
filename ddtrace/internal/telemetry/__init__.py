"""Bridge: this module *is* ``_ddtrace_internal.telemetry``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_internal.settings._agent import config as agent_config  # noqa: F401
    from _ddtrace_internal.settings._core import FLEET_CONFIG as FLEET_CONFIG  # noqa: F401
    from _ddtrace_internal.settings._core import FLEET_CONFIG_IDS as FLEET_CONFIG_IDS  # noqa: F401
    from _ddtrace_internal.settings._core import LOCAL_CONFIG as LOCAL_CONFIG  # noqa: F401
    from _ddtrace_internal.settings._core import DDConfig as DDConfig  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import ENV_VAR_MAPPINGS as ENV_VAR_MAPPINGS  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import NO_OVERRIDE as NO_OVERRIDE  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import OTEL_EXPORTER_ENV_VARS as OTEL_EXPORTER_ENV_VARS  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import (
        SUPPORTED_OTEL_ENV_VARS as SUPPORTED_OTEL_ENV_VARS,  # noqa: F401
    )
    from _ddtrace_internal.settings._otel_remapper import has_ignored_exporter as has_ignored_exporter  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import is_unset_exporter_list as is_unset_exporter_list  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import parse_otel_env as parse_otel_env  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import select_exporter as select_exporter  # noqa: F401
    from _ddtrace_internal.settings.env import get_aliases as get_aliases  # noqa: F401
    from _ddtrace_internal.settings.env import is_reportable as is_reportable  # noqa: F401
    from _ddtrace_internal.settings.process_tags import process_tags_config as process_tags_config  # noqa: F401
    from _ddtrace_internal.telemetry import _hiding_otel_config as _hiding_otel_config  # noqa: F401
    from _ddtrace_internal.telemetry import _ignored_otel_exporters as _ignored_otel_exporters  # noqa: F401
    from _ddtrace_internal.telemetry import _invalid_otel_config as _invalid_otel_config  # noqa: F401
    from _ddtrace_internal.telemetry import _is_otel_env_set as _is_otel_env_set  # noqa: F401
    from _ddtrace_internal.telemetry import (
        _report_initial_configurations as _report_initial_configurations,  # noqa: F401
    )
    from _ddtrace_internal.telemetry import _unsupported_otel_config as _unsupported_otel_config  # noqa: F401
    from _ddtrace_internal.telemetry import get_config as get_config  # noqa: F401
    from _ddtrace_internal.telemetry import log as log  # noqa: F401
    from _ddtrace_internal.telemetry import report_configuration as report_configuration  # noqa: F401
    from _ddtrace_internal.telemetry import telemetry_enabled as telemetry_enabled  # noqa: F401
    from _ddtrace_internal.telemetry import telemetry_writer as telemetry_writer  # noqa: F401
    from _ddtrace_internal.telemetry import (
        validate_and_report_otel_metrics_exporter_enabled as validate_and_report_otel_metrics_exporter_enabled,
    )  # noqa: F401
    from _ddtrace_internal.telemetry import validate_otel_envs as validate_otel_envs  # noqa: F401
    from _ddtrace_internal.telemetry.constants import TELEMETRY_NAMESPACE as TELEMETRY_NAMESPACE  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import get_configurations as get_configurations  # noqa: F401
    from _ddtrace_internal.telemetry.writer import TelemetryWriter as TelemetryWriter  # noqa: F401
    from _ddtrace_internal.utils.formats import asbool as asbool  # noqa: F401
else:
    _module = import_module("_ddtrace_internal.telemetry")
    sys.modules[__name__] = _module

    from ddtrace.internal._package_bridge import alias_submodules

    alias_submodules(__name__, "_ddtrace_internal.telemetry")
