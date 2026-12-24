"""Keep the legacy import path for :mod:`_ddtrace_internal.settings._otel_remapper`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from typing import Callable as Callable
    from typing import Optional as Optional

    from _ddtrace_internal.settings._otel_remapper import _SUPPORTED_EXPORTERS as _SUPPORTED_EXPORTERS
    from _ddtrace_internal.settings._otel_remapper import ENV_VAR_MAPPINGS as ENV_VAR_MAPPINGS
    from _ddtrace_internal.settings._otel_remapper import NO_OVERRIDE as NO_OVERRIDE
    from _ddtrace_internal.settings._otel_remapper import OTEL_EXPORTER_ENV_VARS as OTEL_EXPORTER_ENV_VARS
    from _ddtrace_internal.settings._otel_remapper import OTEL_UNIFIED_TAG_MAPPINGS as OTEL_UNIFIED_TAG_MAPPINGS
    from _ddtrace_internal.settings._otel_remapper import SUPPORTED_OTEL_ENV_VARS as SUPPORTED_OTEL_ENV_VARS
    from _ddtrace_internal.settings._otel_remapper import _exporter_names as _exporter_names
    from _ddtrace_internal.settings._otel_remapper import _remap_default as _remap_default
    from _ddtrace_internal.settings._otel_remapper import _remap_logs_exporter as _remap_logs_exporter
    from _ddtrace_internal.settings._otel_remapper import _remap_metrics_exporter as _remap_metrics_exporter
    from _ddtrace_internal.settings._otel_remapper import _remap_otel_log_level as _remap_otel_log_level
    from _ddtrace_internal.settings._otel_remapper import _remap_otel_propagators as _remap_otel_propagators
    from _ddtrace_internal.settings._otel_remapper import _remap_otel_sdk_config as _remap_otel_sdk_config
    from _ddtrace_internal.settings._otel_remapper import _remap_otel_tags as _remap_otel_tags
    from _ddtrace_internal.settings._otel_remapper import _remap_traces_exporter as _remap_traces_exporter
    from _ddtrace_internal.settings._otel_remapper import _remap_traces_sampler as _remap_traces_sampler
    from _ddtrace_internal.settings._otel_remapper import _select as _select
    from _ddtrace_internal.settings._otel_remapper import has_ignored_exporter as has_ignored_exporter
    from _ddtrace_internal.settings._otel_remapper import is_unset_exporter_list as is_unset_exporter_list
    from _ddtrace_internal.settings._otel_remapper import log as log
    from _ddtrace_internal.settings._otel_remapper import parse_otel_env as parse_otel_env
    from _ddtrace_internal.settings._otel_remapper import select_exporter as select_exporter

    from ddtrace.internal.constants import ENV_KEY as ENV_KEY
    from ddtrace.internal.constants import VERSION_KEY as VERSION_KEY
    from ddtrace.internal.logger import get_logger as get_logger
    from ddtrace.internal.settings import env as env
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.settings._otel_remapper")
