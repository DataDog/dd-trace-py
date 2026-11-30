"""OpenTelemetry wiring triggered by the tracing product.

This module belongs to the unclassified foundation zone of the package layout (see
scripts/import-analysis/layers.json): the tracing product may import it, and it may
import the OpenTelemetry product, so neither product depends on the other. The
OpenTelemetry import is deferred into the function so that processes that never create
the global tracer do not load the native extension it pulls in on Linux.
"""

from __future__ import annotations

from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from ddtrace.internal.opentelemetry.thread_context import TracerProtocol


def register_otel_thread_context(tracer: TracerProtocol) -> None:
    """Publish the global tracer's active context to the OpenTelemetry thread context.

    Called from ddtrace.trace, which creates the global tracer on import: that is the
    moment the wiring can happen. ddtrace.__init__ used to reach this through a
    module-watchdog hook registered whenever global tracer creation was opted out,
    which installed the watchdog, a process-wide import hook, in every such process.
    """
    from ddtrace.internal.opentelemetry.thread_context import register_otel_thread_context_listener

    register_otel_thread_context_listener(tracer)
