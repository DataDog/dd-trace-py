# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
"""
Deprecated alias of :mod:`ddtrace.vendor.otel_exporters.http.log_exporter`.

.. deprecated:: 1.46.0
    This module will be removed in a future release. Use
    :mod:`ddtrace.vendor.otel_exporters.http.log_exporter` instead.
"""

import warnings

from ddtrace.vendor.otel_exporters.http.log_exporter import (
    DEFAULT_COMPRESSION,
    DEFAULT_ENDPOINT,
    DEFAULT_LOGS_EXPORT_PATH,
    DEFAULT_TIMEOUT,
    OTLPLogExporter,
)

warnings.warn(
    "The ddtrace.vendor.otel_exporters.http._log_exporter module is deprecated since version 1.46.0 "
    "and will be removed in a future release. "
    "Use ddtrace.vendor.otel_exporters.http.log_exporter instead.",
    DeprecationWarning,
    stacklevel=2,
)

__all__ = [
    "DEFAULT_COMPRESSION",
    "DEFAULT_ENDPOINT",
    "DEFAULT_LOGS_EXPORT_PATH",
    "DEFAULT_TIMEOUT",
    "OTLPLogExporter",
]
