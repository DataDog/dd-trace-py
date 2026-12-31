from typing import Any
from typing import Callable
from typing import Optional
from typing import cast

# 3p
import kombu
import wrapt

from ddtrace import config

# project
from ddtrace.contrib._events.messaging import MessagingConsumeEvent
from ddtrace.contrib._events.messaging import MessagingProducerEvent
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.ext import kombu as kombux
from ddtrace.internal import core
from ddtrace.internal.core.events.update import ContextUpdateEvent
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.schema.span_attribute_schema import SpanDirection
from ddtrace.internal.settings import env
from ddtrace.internal.span_bus import span_from_context
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.wrappers import unwrap

from .constants import DEFAULT_SERVICE
from .utils import HEADER_POS
from .utils import extract_conn_tags
from .utils import get_body_length_from_args
from .utils import get_exchange_from_args
from .utils import get_routing_key_from_args


def get_version() -> str:
    return str(kombu.__version__)


# kombu default settings

config._add(
    "kombu",
    {
        "distributed_tracing_enabled": asbool(env.get("DD_KOMBU_DISTRIBUTED_TRACING", default=True)),
        "service_name": config.service or env.get("DD_KOMBU_SERVICE", default=DEFAULT_SERVICE),
    },
)


def _supported_versions() -> dict[str, str]:
    return {"kombu": ">=4.6.6"}


def patch() -> None:
    """Patch the instrumented methods

    This duplicated doesn't look nice. The nicer alternative is to use an ObjectProxy on top
    of Kombu. However, it means that any "import kombu.Connection" won't be instrumented.
    """
    if getattr(kombu, "_datadog_patch", False):
        return
    kombu._datadog_patch = True

    _w = wrapt.wrap_function_wrapper
    # We wrap the _publish method because the publish method:
    # *  defines defaults in its kwargs
    # *  potentially overrides kwargs with values from self
    # *  extracts/normalizes things like exchange
    _w("kombu", "Producer._publish", traced_publish)
    _w("kombu", "Consumer.receive", traced_receive)

    kombu.messaging.Producer._datadog_service = schematize_service_name(
        None if config.service else config.kombu.service or DEFAULT_SERVICE
    )
    kombu.messaging.Consumer._datadog_service = schematize_service_name(
        config.kombu.service or config.kombu["service_name"]
    )


def unpatch() -> None:
    if getattr(kombu, "_datadog_patch", False):
        kombu._datadog_patch = False
        unwrap(kombu.Producer, "_publish")
        unwrap(kombu.Consumer, "receive")


#
# tracing functions
#


def _get_service(instance: Any) -> Optional[str]:
    # Used instances retain their service when unpatching and repatching changes the class default.
    service: Optional[str] = instance.__dict__.setdefault("_datadog_service", instance._datadog_service)
    return service


def traced_receive(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    service = _get_service(instance)
    if not is_tracing_enabled():
        return func(*args, **kwargs)

    # Signature only takes 2 args: (body, message)
    message: Any = get_argument_value(args, kwargs, 1, "message")
    exchange = message.delivery_info["exchange"]

    event = MessagingConsumeEvent(
        messaging_operation=kombux.RECEIVE_NAME,
        provider="kombu",
        direction=SpanDirection.PROCESSING,
        request_headers=message.headers,
        activate_distributed_headers=True,
        component=config.kombu.integration_name,
        integration_config=config.kombu,
        service=service,
        resource=exchange,
        tags={
            kombux.EXCHANGE: exchange,
            kombux.ROUTING_KEY: message.delivery_info["routing_key"],
            **extract_conn_tags(message.channel.connection),
        },
    )

    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        try:
            result = func(*args, **kwargs)
            core.dispatch("kombu.amqp.receive.post", (instance, message, span))
            return result
        finally:
            # At the end too, so that the tags replace values that user code set.
            core.dispatch_event(ContextUpdateEvent(context=ctx, tags={**event.tags}))


def traced_publish(func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    service = _get_service(instance)
    if not is_tracing_enabled():
        return func(*args, **kwargs)

    exchange_name = get_exchange_from_args(args)
    event = MessagingProducerEvent(
        messaging_operation=kombux.PUBLISH_NAME,
        provider="kombu",
        distributed_headers=args[HEADER_POS],
        component=config.kombu.integration_name,
        integration_config=config.kombu,
        service=service,
        resource=exchange_name,
        tags={
            kombux.EXCHANGE: exchange_name,
            kombux.ROUTING_KEY: get_routing_key_from_args(args),
            **extract_conn_tags(instance.channel.connection),
        },
    )
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        try:
            # Has to happen after trace injection for actual payload size
            # Messaging subscribers accept numeric metrics alongside string tags.
            cast(dict[str, Any], event.tags)[kombux.BODY_LEN] = get_body_length_from_args(args)

            core.dispatch("kombu.amqp.publish.pre", (args, kwargs, span))
            return func(*args, **kwargs)
        finally:
            # At the end too, so that the tags replace values that user code set.
            core.dispatch_event(ContextUpdateEvent(context=ctx, tags={**event.tags}))
