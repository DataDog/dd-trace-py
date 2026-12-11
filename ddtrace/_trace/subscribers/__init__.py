"""Tracing-owned activation for manually instrumented integrations."""

from ddtrace._trace._registration import MANUAL_SUBSCRIBER_BUNDLES
from ddtrace._trace._registration import WEB_FRAMEWORK_SUBSCRIBERS
from ddtrace._trace._registration import register_subscribers
from ddtrace.internal.settings import env
from ddtrace.internal.utils.formats import asbool


# Preserve manual instrumentation when global tracer creation is deferred.
# Error notifications are part of manual tracing.
register_subscribers(MANUAL_SUBSCRIBER_BUNDLES)

if asbool(env.get("_DD_GLOBAL_TRACER_INIT", "true")):
    # Manual instrumentation does not run the product manager, so the
    # remaining bundles activate with this package and its integrations.
    register_subscribers()
else:
    # WSGI requests create and finish their spans through the web bundle, so it
    # activates without product startup.
    register_subscribers((WEB_FRAMEWORK_SUBSCRIBERS,))
