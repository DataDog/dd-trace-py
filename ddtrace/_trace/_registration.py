"""Lazy subscriber declarations owned by tracing initialization and product startup."""

import sys

from ddtrace.internal import core
from ddtrace.internal.core.subscriber import SubscriberBundle
from ddtrace.internal.settings._config import config
from ddtrace.internal.settings._database_monitoring import DBM_INJECTION_MODES
from ddtrace.internal.settings._database_monitoring import dbm_config
from ddtrace.internal.settings._database_monitoring import refresh_dbm_config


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


# Database Monitoring comments every database integration's queries, so tracing activates it from DBM's own config,
# at startup and whenever an integration is patched, rather than each integration doing so. Like the other tracing
# bundles, DBM stays activated for the life of the process; unpatching does not remove it.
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
    LLM_SUBSCRIBERS,
    MOLTEN_SUBSCRIBERS,
    AWS_DURABLE_SUBSCRIBERS,
)


subscriber_bundles = (WEB_FRAMEWORK_SUBSCRIBERS, *MANUAL_SUBSCRIBER_BUNDLES)


def _activate_dbm_if_enabled() -> None:
    if dbm_config.propagation_mode in DBM_INJECTION_MODES:
        DATABASE_MONITORING_SUBSCRIBERS.register()


# Set once a database integration has been patched; DBM's settings are not re-read after that.
_dbm_settings_final = False


def _on_integration_patched(integration_name: str) -> None:
    global _dbm_settings_final

    if _dbm_settings_final:
        return
    # Database integrations declare a query adapter, so other patches leave DBM's settings alone.
    integration_config = config._integration_configs.get(integration_name)
    if integration_config is None or integration_config.get("_query_adapter") is None:
        return
    refresh_dbm_config()
    _activate_dbm_if_enabled()
    # Set last, so a concurrent database patch that returns early finds DBM already activated.
    _dbm_settings_final = True


def register_subscribers(bundles: tuple[SubscriberBundle, ...] = subscriber_bundles) -> None:
    """Activate tracing listeners for manual initialization and product startup."""
    for bundle in bundles:
        bundle.register()

    _activate_dbm_if_enabled()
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
