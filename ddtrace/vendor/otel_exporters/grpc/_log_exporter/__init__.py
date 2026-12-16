# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
"""
Deprecated alias of :mod:`ddtrace.vendor.otel_exporters.grpc.log_exporter`.

.. deprecated:: 1.46.0
    This module will be removed in a future release. Use
    :mod:`ddtrace.vendor.otel_exporters.grpc.log_exporter` instead.
"""

import warnings

from ddtrace.vendor.otel_exporters.grpc.log_exporter import (
    OTLPLogExporter,
)

warnings.warn(
    "The ddtrace.vendor.otel_exporters.grpc._log_exporter module is deprecated since version 1.46.0 "
    "and will be removed in a future release. "
    "Use ddtrace.vendor.otel_exporters.grpc.log_exporter instead.",
    DeprecationWarning,
    stacklevel=2,
)

__all__ = [
    "OTLPLogExporter",
]
