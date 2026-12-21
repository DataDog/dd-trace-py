"""Tracing-owned activation for manually instrumented integrations."""

from ddtrace._trace._registration import register_subscribers


# Manual instrumentation does not run the product manager, including when global tracer
# creation is deferred, so every tracing bundle activates with this package. Error
# notifications and web request spans are part of manual tracing.
register_subscribers()
