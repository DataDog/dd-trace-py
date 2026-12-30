from types import ModuleType
from typing import Any
from typing import Callable
from typing import Optional

import azure.eventhub as azure_eventhub
from azure.eventhub import EventData
from azure.eventhub import EventDataBatch
import azure.eventhub.aio as azure_eventhub_aio
from azure.eventhub.amqp import AmqpAnnotatedMessage
from wrapt import wrap_function_wrapper as _w

from ddtrace import config
from ddtrace.contrib.internal.azure_messaging import AzureMessaging
from ddtrace.contrib.internal.azure_messaging import create_batch_wrapper
from ddtrace.contrib.internal.azure_messaging import create_batch_wrapper_async
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import unwrap as _u
from ddtrace.ext import azure_eventhubs as azure_eventhubsx
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.telemetry import get_config as _get_config
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils.formats import asbool


config._add(
    "azure_eventhubs",
    dict(
        _default_service=schematize_service_name("azure_eventhubs"),
        distributed_tracing=asbool(_get_config("DD_AZURE_EVENTHUBS_DISTRIBUTED_TRACING", default=True)),
        batch_links=asbool(_get_config("DD_TRACE_AZURE_EVENTHUBS_BATCH_LINKS_ENABLED", default=True)),
    ),
)


_EVENTHUBS = AzureMessaging(
    config=config.azure_eventhubs,
    ext=azure_eventhubsx,
    message=EventData,
    amqp_message=AmqpAnnotatedMessage,
    batch=EventDataBatch,
    batch_messages="_internal_events",
    properties_attr=lambda message: "properties" if isinstance(message, EventData) else "application_properties",
)


def get_version() -> str:
    return getattr(azure_eventhub, "__version__", "")


def _supported_versions() -> dict[str, str]:
    return {"azure.eventhub": ">=5.12.0"}


def patch() -> None:
    for azure_eventhubs_module in (azure_eventhub, azure_eventhub_aio):
        _patch(azure_eventhubs_module)


def _patch(azure_eventhubs_module: ModuleType) -> None:
    """
    Patch `azure.eventhub` modules for tracing
    """
    # Check to see if we have patched module yet or not
    if getattr(azure_eventhubs_module, "_datadog_patch", False):
        return
    setattr(azure_eventhubs_module, "_datadog_patch", True)

    if azure_eventhubs_module.__name__ == "azure.eventhub.aio":
        _w("azure.eventhub.aio", "EventHubProducerClient.__init__", _patched_producer_init)
        _w("azure.eventhub.aio", "EventHubProducerClient.create_batch", _patched_create_batch_async)
        _w("azure.eventhub.aio", "EventHubProducerClient.send_event", _patched_send_event_async)
        _w("azure.eventhub.aio", "EventHubProducerClient.send_batch", _patched_send_batch_async)
        _w("azure.eventhub.aio", "EventHubProducerClient._buffered_send_event", _patched_send_event_async)
        _w("azure.eventhub.aio", "EventHubProducerClient._buffered_send_batch", _patched_send_batch_async)
    else:
        _w("azure.eventhub", "EventDataBatch.add", _patched_add)
        _w("azure.eventhub", "EventHubProducerClient.__init__", _patched_producer_init)
        _w("azure.eventhub", "EventHubProducerClient.create_batch", _patched_create_batch)
        _w("azure.eventhub", "EventHubProducerClient.send_event", _patched_send_event)
        _w("azure.eventhub", "EventHubProducerClient.send_batch", _patched_send_batch)
        _w("azure.eventhub", "EventHubProducerClient._buffered_send_event", _patched_send_event)
        _w("azure.eventhub", "EventHubProducerClient._buffered_send_batch", _patched_send_batch)


def _patched_producer_init(
    wrapped: Callable[..., Any],
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    if not is_tracing_enabled():
        return wrapped(*args, **kwargs)

    instance._dd_fully_qualified_namespace = get_argument_value(args, kwargs, 0, "fully_qualified_namespace", True)

    return wrapped(*args, **kwargs)


def _client_target(client: Any) -> tuple[str, Optional[str]]:
    # A client created while tracing was off has no namespace.
    return client.eventhub_name, getattr(client, "_dd_fully_qualified_namespace", None)


def _batch_target(batch: Any) -> Optional[tuple[str, str]]:
    eventhub_name = getattr(batch, "_dd_eventhub_name", None)
    namespace = getattr(batch, "_dd_fully_qualified_namespace", None)
    # A producer client in buffered mode creates batches without create_batch, which leaves these attributes unset.
    if not config.azure_eventhubs.batch_links or not eventhub_name or not namespace:
        return None
    return eventhub_name, namespace


def _annotate_batch(batch: Any, client: Any) -> None:
    batch._dd_eventhub_name, batch._dd_fully_qualified_namespace = _client_target(client)


_patched_create_batch = create_batch_wrapper(config.azure_eventhubs, _annotate_batch)
_patched_create_batch_async = create_batch_wrapper_async(config.azure_eventhubs, _annotate_batch)
_patched_add = _EVENTHUBS.producer_wrapper(azure_eventhubsx.CREATE, "event_data", _batch_target)
_patched_send_event = _EVENTHUBS.producer_wrapper(azure_eventhubsx.SEND, "event_data", _client_target)
_patched_send_event_async = _EVENTHUBS.producer_wrapper_async(azure_eventhubsx.SEND, "event_data", _client_target)
_patched_send_batch = _EVENTHUBS.producer_wrapper(azure_eventhubsx.SEND, "event_data_batch", _client_target)
_patched_send_batch_async = _EVENTHUBS.producer_wrapper_async(azure_eventhubsx.SEND, "event_data_batch", _client_target)


def unpatch() -> None:
    for azure_eventhubs_module in (azure_eventhub, azure_eventhub_aio):
        _unpatch(azure_eventhubs_module)


def _unpatch(azure_eventhubs_module: ModuleType) -> None:
    if not getattr(azure_eventhubs_module, "_datadog_patch", False):
        return
    setattr(azure_eventhubs_module, "_datadog_patch", False)

    _u(azure_eventhubs_module.EventHubProducerClient, "__init__")
    _u(azure_eventhubs_module.EventHubProducerClient, "create_batch")
    _u(azure_eventhubs_module.EventHubProducerClient, "send_event")
    _u(azure_eventhubs_module.EventHubProducerClient, "send_batch")
    _u(azure_eventhubs_module.EventHubProducerClient, "_buffered_send_event")
    _u(azure_eventhubs_module.EventHubProducerClient, "_buffered_send_batch")

    if azure_eventhubs_module.__name__ == "azure.eventhub":
        _u(azure_eventhubs_module.EventDataBatch, "add")
