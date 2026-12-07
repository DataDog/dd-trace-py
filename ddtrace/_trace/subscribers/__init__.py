"""Tracing-owned activation for manually instrumented integrations."""

from wrapt.importer import when_imported

from ddtrace._trace._registration import MANUAL_SUBSCRIBER_BUNDLES
from ddtrace._trace._registration import RAY_SUBSCRIBERS
from ddtrace._trace._registration import SPAN_EXCEPTION_SUBSCRIBERS
from ddtrace._trace._registration import register_subscribers


# Preserve manual instrumentation when global tracer creation is deferred.
# The existing initialization hook and product startup activate the remaining bundles.
register_subscribers(MANUAL_SUBSCRIBER_BUNDLES)


# Ray's subscribers import SDK helpers. Wait for the integration module instead
# of loading the optional SDK during tracing startup or manual initialization.
when_imported("ddtrace.contrib.internal.ray.patch")(lambda _: RAY_SUBSCRIBERS.register())


# OpenAI reports errors before request completion, including with deferred tracer initialization.
# Keep tracing responsible for activation, and retain the listener for streams that outlive unpatch.
when_imported("ddtrace.contrib.internal.openai.patch")(lambda _: SPAN_EXCEPTION_SUBSCRIBERS.register())
