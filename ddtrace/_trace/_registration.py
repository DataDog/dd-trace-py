"""Lazy subscriber declarations owned by tracing initialization and product startup."""

import sys

from ddtrace.internal import core
from ddtrace.internal.core.subscriber import SubscriberBundle
from ddtrace.internal.settings._database_monitoring import DBM_INJECTION_MODES
from ddtrace.internal.settings._database_monitoring import dbm_config
from ddtrace.internal.settings._database_monitoring import warn_if_mode_set_after_startup


WEB_FRAMEWORK_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace._trace.subscribers.web_framework",
    subscribers=(
        "WebFrameworkRequestSubscriber",
        "WebFrameworkResponseStartedSubscriber",
    ),
)
SPAN_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace._trace.subscribers._base",
    subscribers=("TracingSubscriber", "SpanContextTagExclusionSubscriber", "SpanContextSnapshotSubscriber"),
)
HTTP_CLIENT_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace._trace.subscribers.http_client",
    subscribers=("HttpClientTracingSubscriber",),
)
DATABASE_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace._trace.subscribers.database",
    subscribers=("DatabaseTracingSubscriber",),
)
MESSAGING_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace._trace.subscribers.messaging",
    subscribers=("MessagingProduceSubscriber", "MessagingConsumeSubscriber"),
)
KAFKA_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace._trace.subscribers.kafka",
    subscribers=("KafkaProduceSubscriber", "KafkaConsumeSubscriber"),
)
RABBITMQ_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace._trace.subscribers.rabbitmq",
    subscribers=("RabbitMQProduceSubscriber", "RabbitMQConsumeSubscriber"),
)
LLM_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace._trace.subscribers.llm",
    subscribers=("LlmTracingSubscriber",),
)
MOLTEN_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace._trace.subscribers.molten",
    subscribers=("MoltenRouteSubscriber",),
)
AWS_DURABLE_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace._trace.subscribers.aws_durable",
    subscribers=("AwsDurableExecuteSubscriber", "AwsDurableInvokeSubscriber", "AwsDurableOperationSubscriber"),
)


# Ray subscribers depend on its optional SDK and are activated only once the
# integration's patch module has loaded its configuration and dependencies.
RAY_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace._trace.subscribers.ray",
    subscribers=(
        "RayJobStartSubscriber",
        "RayExecutionSubscriber",
        "RayCoreAPITracingSubscriber",
        "RaySubmissionSubscriber",
        "RayContextInjectionSubscriber",
    ),
)


# Database Monitoring comments every database integration's queries, so tracing activates it once, from DBM's own
# config, rather than each integration doing so. Like the other tracing bundles, DBM stays activated for the life of
# the process; unpatching does not remove it.
DATABASE_MONITORING_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace.propagation._database_monitoring",
    subscribers=("DatabaseMonitoringSubscriber",),
)


SPAN_EXCEPTION_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace._trace.subscribers._base",
    subscribers=("SpanExceptionSubscriber",),
)


MANUAL_SUBSCRIBER_BUNDLES = (
    SPAN_EXCEPTION_SUBSCRIBERS,
    SPAN_SUBSCRIBERS,
    HTTP_CLIENT_SUBSCRIBERS,
    DATABASE_SUBSCRIBERS,
    MESSAGING_SUBSCRIBERS,
    KAFKA_SUBSCRIBERS,
    RABBITMQ_SUBSCRIBERS,
    LLM_SUBSCRIBERS,
    MOLTEN_SUBSCRIBERS,
    AWS_DURABLE_SUBSCRIBERS,
)


subscriber_bundles = (WEB_FRAMEWORK_SUBSCRIBERS, *MANUAL_SUBSCRIBER_BUNDLES)


def _on_integration_patched(integration_name: str) -> None:
    warn_if_mode_set_after_startup()


def register_subscribers(bundles: tuple[SubscriberBundle, ...] = subscriber_bundles) -> None:
    """Activate tracing listeners for manual initialization and product startup."""
    for bundle in bundles:
        bundle.register()

    if dbm_config.propagation_mode in DBM_INJECTION_MODES:
        DATABASE_MONITORING_SUBSCRIBERS.register()
    # DBM's settings are read once, at startup; a later patch only reports a mode set in code since then.
    core.on("integration.patched", _on_integration_patched)

    # Restore SDK-dependent listeners only after the patch module finishes loading.
    # Modules appear in sys.modules before their SDK imports and configuration complete.
    ray_patch_name = "ddtrace.contrib.internal.ray.patch"
    ray_patch = sys.modules.get(ray_patch_name)
    if (
        ray_patch is not None
        and not getattr(ray_patch.__spec__, "_initializing", False)
        and sys.modules.get(ray_patch_name) is ray_patch
    ):
        RAY_SUBSCRIBERS.register()
