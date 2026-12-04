"""Tracing-owned activation for manually instrumented integrations."""

from ddtrace._trace._registration import MANUAL_SUBSCRIBER_BUNDLES
from ddtrace._trace._registration import register_subscribers
from ddtrace.internal.settings import env


# Preserve manual instrumentation when global tracer creation is deferred.
# Product startup owns the web and exception bundles in that mode.
register_subscribers(MANUAL_SUBSCRIBER_BUNDLES)

if env.get("_DD_GLOBAL_TRACER_INIT", "true").lower() in ("1", "true"):
    # Manual instrumentation does not run the product manager, so activate the
    # remaining bundles here, as this package loads together with integrations.
    # Registering directly keeps bare tracer imports lightweight without an
    # import hook on `import ddtrace`.
    register_subscribers()
