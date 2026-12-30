"""Keep the legacy import path for :mod:`_ddtrace_internal.telemetry`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import typing as t  # noqa: F401

    from _ddtrace_internal.telemetry import _hiding_otel_config as _hiding_otel_config
    from _ddtrace_internal.telemetry import _ignored_otel_exporters as _ignored_otel_exporters
    from _ddtrace_internal.telemetry import _invalid_otel_config as _invalid_otel_config
    from _ddtrace_internal.telemetry import _is_otel_env_set as _is_otel_env_set
    from _ddtrace_internal.telemetry import _report_initial_configurations as _report_initial_configurations
    from _ddtrace_internal.telemetry import _unsupported_otel_config as _unsupported_otel_config
    from _ddtrace_internal.telemetry import get_config as get_config
    from _ddtrace_internal.telemetry import initialize as initialize
    from _ddtrace_internal.telemetry import log as log
    from _ddtrace_internal.telemetry import report_configuration as report_configuration
    from _ddtrace_internal.telemetry import telemetry_enabled as telemetry_enabled
    from _ddtrace_internal.telemetry import telemetry_writer as telemetry_writer
    from _ddtrace_internal.telemetry import (
        validate_and_report_otel_metrics_exporter_enabled as validate_and_report_otel_metrics_exporter_enabled,
    )
    from _ddtrace_internal.telemetry import validate_otel_envs as validate_otel_envs
    from _ddtrace_internal.telemetry.writer import TelemetryWriter as TelemetryWriter

    from ddtrace.internal.logger import get_logger as get_logger
    from ddtrace.internal.settings import env as env
    from ddtrace.internal.settings._agent import config as agent_config  # noqa: F401
    from ddtrace.internal.settings._core import FLEET_CONFIG as FLEET_CONFIG
    from ddtrace.internal.settings._core import FLEET_CONFIG_IDS as FLEET_CONFIG_IDS
    from ddtrace.internal.settings._core import LOCAL_CONFIG as LOCAL_CONFIG
    from ddtrace.internal.settings._core import DDConfig as DDConfig
    from ddtrace.internal.settings._otel_remapper import ENV_VAR_MAPPINGS as ENV_VAR_MAPPINGS
    from ddtrace.internal.settings._otel_remapper import NO_OVERRIDE as NO_OVERRIDE
    from ddtrace.internal.settings._otel_remapper import OTEL_EXPORTER_ENV_VARS as OTEL_EXPORTER_ENV_VARS
    from ddtrace.internal.settings._otel_remapper import SUPPORTED_OTEL_ENV_VARS as SUPPORTED_OTEL_ENV_VARS
    from ddtrace.internal.settings._otel_remapper import has_ignored_exporter as has_ignored_exporter
    from ddtrace.internal.settings._otel_remapper import is_unset_exporter_list as is_unset_exporter_list
    from ddtrace.internal.settings._otel_remapper import parse_otel_env as parse_otel_env
    from ddtrace.internal.settings._otel_remapper import select_exporter as select_exporter
    from ddtrace.internal.settings.env import get_aliases as get_aliases
    from ddtrace.internal.settings.env import is_reportable as is_reportable
    from ddtrace.internal.settings.process_tags import process_tags_config as process_tags_config
    from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE as TELEMETRY_NAMESPACE
    from ddtrace.internal.telemetry.inputs import get_configurations as get_configurations
    from ddtrace.internal.utils.formats import asbool as asbool
else:
    from ddtrace.internal._wave2_aliases import install_telemetry_aliases

    install_telemetry_aliases()
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry")
