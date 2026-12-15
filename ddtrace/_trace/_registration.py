"""Lazy subscriber declarations owned by tracing initialization and product startup."""

import sys

from ddtrace.internal import core
from ddtrace.internal.core.subscriber import SubscriberBundle
from ddtrace.internal.settings import env
from ddtrace.internal.settings._core import FLEET_CONFIG
from ddtrace.internal.settings._core import LOCAL_CONFIG


WEB_FRAMEWORK_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace._trace.subscribers.web_framework",
    subscribers=("WebFrameworkRequestSubscriber",),
)
SPAN_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace._trace.subscribers._base",
    subscribers=("TracingSubscriber",),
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


# Database Monitoring comments every database integration's queries, so tracing activates it once rather than each
# integration doing so. When propagation is not yet enabled at tracing start, the decision is repeated on the first
# database operation, so a mode set after startup (by an application sitecustomize, or by the application before it
# queries) still applies. DBM's module, and its validated config, load only when propagation is enabled; any other
# value of DD_DBM_PROPAGATION_MODE, including an invalid one, leaves DBM off without failing anything.
# Like the other tracing bundles, DBM stays activated for the life of the process; unpatching does not remove it.
_DBM_INJECTION_MODES = frozenset(("full", "service", "dynamic_service"))
# DB-API operations start their context before preparing the query, so DBM is listening by the time the first query
# is prepared. pymongo has no earlier event: when the mode is set only after startup, the command that triggers
# activation is not commented. The listener uses its own result name so it never replaces the result pymongo reads.
_DBM_ACTIVATION_EVENTS = ("context.started.database.operation", "pymongo.execute")


def _dbm_propagation_mode() -> str:
    # The DBM config's sources, in DDConfig's order of precedence (fleet stable config, environment, local stable
    # config), read without importing the config.
    for source in (FLEET_CONFIG, env, LOCAL_CONFIG):
        mode = source.get("DD_DBM_PROPAGATION_MODE")
        if mode is not None:
            return mode
    return "disabled"


DATABASE_MONITORING_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace.propagation._database_monitoring",
    subscribers=("DatabaseMonitoringSubscriber",),
)


def _activate_dbm_on_first_operation(*_args: object) -> None:
    for event_name in _DBM_ACTIVATION_EVENTS:
        core.reset_listeners(event_name, _activate_dbm_on_first_operation)
    if _dbm_propagation_mode() in _DBM_INJECTION_MODES:
        DATABASE_MONITORING_SUBSCRIBERS.register()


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


def register_subscribers(bundles: tuple[SubscriberBundle, ...] = subscriber_bundles) -> None:
    """Activate tracing listeners for manual initialization and product startup."""
    for bundle in bundles:
        bundle.register()

    if _dbm_propagation_mode() in _DBM_INJECTION_MODES:
        DATABASE_MONITORING_SUBSCRIBERS.register()
    else:
        for event_name in _DBM_ACTIVATION_EVENTS:
            core.on(event_name, _activate_dbm_on_first_operation, "dbm_activation")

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
