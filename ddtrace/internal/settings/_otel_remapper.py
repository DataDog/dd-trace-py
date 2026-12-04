"""Bridge: this module *is* ``_ddtrace_internal.settings._otel_remapper``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.constants import ENV_KEY as ENV_KEY  # noqa: F401
    from _ddtrace_internal.constants import VERSION_KEY as VERSION_KEY  # noqa: F401
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import _SUPPORTED_EXPORTERS as _SUPPORTED_EXPORTERS  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import ENV_VAR_MAPPINGS as ENV_VAR_MAPPINGS  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import NO_OVERRIDE as NO_OVERRIDE  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import OTEL_EXPORTER_ENV_VARS as OTEL_EXPORTER_ENV_VARS  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import (
        OTEL_UNIFIED_TAG_MAPPINGS as OTEL_UNIFIED_TAG_MAPPINGS,  # noqa: F401
    )
    from _ddtrace_internal.settings._otel_remapper import (
        SUPPORTED_OTEL_ENV_VARS as SUPPORTED_OTEL_ENV_VARS,  # noqa: F401
    )
    from _ddtrace_internal.settings._otel_remapper import _exporter_names as _exporter_names  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import _remap_default as _remap_default  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import _remap_logs_exporter as _remap_logs_exporter  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import (
        _remap_metrics_exporter as _remap_metrics_exporter,  # noqa: F401
    )
    from _ddtrace_internal.settings._otel_remapper import _remap_otel_log_level as _remap_otel_log_level  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import (
        _remap_otel_propagators as _remap_otel_propagators,  # noqa: F401
    )
    from _ddtrace_internal.settings._otel_remapper import _remap_otel_sdk_config as _remap_otel_sdk_config  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import _remap_otel_tags as _remap_otel_tags  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import _remap_traces_exporter as _remap_traces_exporter  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import _remap_traces_sampler as _remap_traces_sampler  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import _select as _select  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import has_ignored_exporter as has_ignored_exporter  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import is_unset_exporter_list as is_unset_exporter_list  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import log as log  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import parse_otel_env as parse_otel_env  # noqa: F401
    from _ddtrace_internal.settings._otel_remapper import select_exporter as select_exporter  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.settings._otel_remapper")
