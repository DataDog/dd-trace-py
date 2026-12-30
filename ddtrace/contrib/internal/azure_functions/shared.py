from collections.abc import Coroutine
import functools
import inspect
import json
import time
from typing import Any
from typing import Callable
from typing import Optional
from typing import Union

import azure.functions as azure_functions

from ddtrace import config
from ddtrace._trace.function import FunctionInvocationEvent
from ddtrace.contrib.internal.trace_utils import int_service
from ddtrace.ext import SpanKind
from ddtrace.ext import azure_eventhubs as azure_eventhubsx
from ddtrace.ext import azure_servicebus as azure_servicebusx
from ddtrace.internal import core
from ddtrace.internal.schema import schematize_cloud_faas_operation

from ._worker import get_current_invocation_carrier


_EXECUTION_STARTED_EVENT_TYPE = 0
# Numeric value serialized by Azure for HistoryEventType.ORCHESTRATOR_COMPLETED.
_ORCHESTRATOR_COMPLETED_EVENT_TYPE = 13
_DD_FUNCTION_WRAPPED_ATTR = "__datadog_azure_functions_wrapped__"


def _invocation_event(function_name: str, trigger: str, span_kind: str = SpanKind.INTERNAL, **fields: Any) -> Any:
    return FunctionInvocationEvent(
        component=config.azure_functions.integration_name,
        integration_config=config.azure_functions,
        operation_name=schematize_cloud_faas_operation(
            "azure.functions.invoke", cloud_provider="azure", cloud_service="functions"
        ),
        service=int_service(None, config.azure_functions),
        trigger=trigger,
        function_name=function_name,
        span_kind=span_kind,
        **fields,
    )


def _message_trigger_event(
    function_name: str,
    trigger: str,
    ext: Any,
    destination: Optional[str],
    namespace: Optional[str],
    message_id: Optional[str],
    batch_count: Optional[str],
    link_carriers: Any,
) -> Any:
    return _invocation_event(
        function_name,
        trigger,
        SpanKind.CONSUMER,
        messaging_system=ext.SERVICE,
        messaging_op=ext.RECEIVE,
        destination=destination,
        target_name=namespace,
        message_id=message_id,
        batch_count=batch_count,
        link_carriers=link_carriers,
    )


def _get_invocation_carrier() -> Optional[dict[str, str]]:
    if not config.azure_functions.get("distributed_tracing", True):
        return None
    return get_current_invocation_carrier()


def _get_orchestration_data(
    args: tuple[Any, ...], kwargs: dict[str, Any], trigger_arg_name: str
) -> Optional[dict[str, Any]]:
    orchestration_context = kwargs.get(trigger_arg_name)
    if orchestration_context is None and args:
        orchestration_context = args[0]

    body = getattr(orchestration_context, "body", orchestration_context)
    try:
        orchestration_data = json.loads(body) if isinstance(body, (str, bytes, bytearray)) else body
    except (TypeError, ValueError):
        return None
    return orchestration_data if isinstance(orchestration_data, dict) else None


def _get_orchestration_carriers(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    trigger_arg_name: str,
    orchestration_data: Optional[dict[str, Any]] = None,
) -> list[dict[str, str]]:
    """The W3C carriers that can hold the parent of an orchestration, in order of preference."""
    if not config.azure_functions.get("distributed_tracing", True):
        return []
    invocation_carrier = get_current_invocation_carrier()
    carriers = [invocation_carrier] if invocation_carrier is not None else []

    if orchestration_data is None:
        orchestration_data = _get_orchestration_data(args, kwargs, trigger_arg_name)
    history = orchestration_data.get("history") if orchestration_data is not None else None
    if not isinstance(history, list):
        return carriers

    # AIDEV-NOTE: The Azure Python worker can omit trace_context for an
    # orchestration invocation. Durable persists the same W3C parent on the
    # ExecutionStarted history event, so use it as the authoritative fallback.
    for event in history:
        if not isinstance(event, dict) or event.get("EventType") != _EXECUTION_STARTED_EVENT_TYPE:
            continue
        parent = event.get("ParentTraceContext") or event.get("parentTraceContext")
        if not isinstance(parent, dict):
            return carriers
        traceparent = parent.get("TraceParent") or parent.get("traceParent")
        if not isinstance(traceparent, str) or not traceparent:
            return carriers
        carrier = {"traceparent": traceparent}
        tracestate = parent.get("TraceState") or parent.get("traceState")
        if isinstance(tracestate, str) and tracestate:
            carrier["tracestate"] = tracestate
        return [*carriers, carrier]
    return carriers


def wrap_function_with_tracing(
    func: Callable[..., Any],
    make_event: Callable[[Any], Any],
    on_return: Optional[Callable[[Any, Any], None]] = None,
) -> Union[Callable[..., Any], Callable[..., Coroutine[Any, Any, Any]]]:
    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            with core.context_with_event(make_event(kwargs)) as ctx:
                res = None
                try:
                    res = await func(*args, **kwargs)
                    return res
                finally:
                    if on_return:
                        on_return(ctx.event, res)

        return async_wrapper

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with core.context_with_event(make_event(kwargs)) as ctx:
            res = None
            try:
                res = func(*args, **kwargs)
                return res
            finally:
                if on_return:
                    on_return(ctx.event, res)

    return wrapper


def wrap_durable_trigger(func, function_name, trigger_type):
    def make_event(kwargs):
        carrier = _get_invocation_carrier()
        return _invocation_event(function_name, trigger_type, parent_carriers=[] if carrier is None else [carrier])

    return wrap_function_with_tracing(func, make_event)


def _has_previous_orchestration_activation(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    trigger_arg_name: str,
    orchestration_data: Optional[dict[str, Any]] = None,
) -> bool:
    # AIDEV-NOTE: isReplaying changes while one activation is evaluated. A completed
    # orchestration episode in history reliably identifies a later host activation.
    if orchestration_data is None:
        orchestration_data = _get_orchestration_data(args, kwargs, trigger_arg_name)
    history = orchestration_data.get("history") if orchestration_data is not None else None
    if not isinstance(history, list):
        return False

    return any(
        isinstance(event, dict) and event.get("EventType") == _ORCHESTRATOR_COMPLETED_EVENT_TYPE for event in history
    )


def wrap_orchestration_trigger(
    func: Callable[..., Any], function_name: str, trigger_arg_name: str
) -> Callable[..., Any]:
    def orchestration_event(
        args: tuple[Any, ...], kwargs: dict[str, Any], orchestration_data: Optional[dict[str, Any]]
    ) -> Any:
        carriers = _get_orchestration_carriers(args, kwargs, trigger_arg_name, orchestration_data)
        return _invocation_event(function_name, "Orchestration", SpanKind.SERVER, parent_carriers=carriers)

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        orchestration_data = _get_orchestration_data(args, kwargs, trigger_arg_name)
        if not _has_previous_orchestration_activation(args, kwargs, trigger_arg_name, orchestration_data):
            with core.context_with_event(orchestration_event(args, kwargs, orchestration_data)):
                return func(*args, **kwargs)

        start_ns = time.time_ns()
        try:
            return func(*args, **kwargs)
        except BaseException:
            event = orchestration_event(args, kwargs, orchestration_data)
            event.start_ns = start_ns
            with core.context_with_event(event):
                raise

    return wrapper


def wrap_http_trigger(func, function_name, trigger_arg_name):
    def make_event(kwargs):
        req = kwargs.get(trigger_arg_name)
        return _invocation_event(
            function_name,
            "Http",
            SpanKind.SERVER,
            request_headers=req.headers,
            http_request=req,
        )

    def on_return(event, res):
        event.http_response = res

    return wrap_function_with_tracing(func, make_event, on_return)


def wrap_timer_trigger(func, function_name):
    return wrap_function_with_tracing(func, lambda kwargs: _invocation_event(function_name, "Timer"))


def wrap_service_bus_trigger(func, function_name, trigger_arg_name, trigger_details):
    def make_event(kwargs):
        entity_name = trigger_details.get("topicName") or trigger_details.get("queueName")
        cardinality = trigger_details.get("cardinality")
        msg_arg_value = kwargs.get(trigger_arg_name)
        namespace = message_id = batch_count = None
        messages = []

        if (
            cardinality == azure_functions.Cardinality.MANY
            and isinstance(msg_arg_value, list)
            and msg_arg_value
            and isinstance(msg_arg_value[0], azure_functions.ServiceBusMessage)
        ):
            batch_count = str(len(msg_arg_value))
            namespace = getattr(msg_arg_value[0], "metadata", {}).get("Client", {}).get("FullyQualifiedNamespace")
            messages = msg_arg_value
        elif isinstance(msg_arg_value, azure_functions.ServiceBusMessage):
            namespace = getattr(msg_arg_value, "metadata", {}).get("Client", {}).get("FullyQualifiedNamespace")
            message_id = msg_arg_value.message_id
            messages = [msg_arg_value]

        # Old versions of azure.functions have no application_properties, so read them for propagation only.
        distributed_tracing = config.azure_functions.distributed_tracing
        carriers = [message.application_properties for message in messages] if distributed_tracing else []

        return _message_trigger_event(
            function_name, "ServiceBus", azure_servicebusx, entity_name, namespace, message_id, batch_count, carriers
        )

    return wrap_function_with_tracing(func, make_event)


def wrap_event_hubs_trigger(func, function_name, trigger_arg_name, trigger_details):
    def make_event(kwargs):
        entity_name = trigger_details.get("eventHubName")
        cardinality = trigger_details.get("cardinality")
        msg_arg_value = kwargs.get(trigger_arg_name)
        namespace = message_id = batch_count = None
        carriers = []

        if (
            cardinality == azure_functions.Cardinality.MANY
            and isinstance(msg_arg_value, list)
            and msg_arg_value
            and isinstance(msg_arg_value[0], azure_functions.EventHubEvent)
        ):
            batch_count = str(len(msg_arg_value))
            metadata = getattr(msg_arg_value[0], "metadata", {})
            namespace = metadata.get("PartitionContext", {}).get("FullyQualifiedNamespace")
            carriers = metadata.get("PropertiesArray", [])
        elif isinstance(msg_arg_value, azure_functions.EventHubEvent):
            metadata = getattr(msg_arg_value, "metadata", {})
            namespace = metadata.get("PartitionContext", {}).get("FullyQualifiedNamespace")
            message_id = metadata.get("SystemProperties", {}).get("message-id")
            carriers = [metadata.get("Properties", {})]

        return _message_trigger_event(
            function_name, "EventHubs", azure_eventhubsx, entity_name, namespace, message_id, batch_count, carriers
        )

    return wrap_function_with_tracing(func, make_event)


def wrap_cosmos_trigger(func, function_name):
    return wrap_function_with_tracing(func, lambda kwargs: _invocation_event(function_name, "CosmosDB"))


def patched_get_functions(wrapped, instance, args, kwargs):
    functions = wrapped(*args, **kwargs)

    for function in functions:
        trigger = function.get_trigger()
        if not trigger:
            continue

        trigger_type = trigger.get_binding_name()
        trigger_details = trigger.get_dict_repr()
        trigger_arg_name = trigger.name

        function_name = function.get_function_name()
        func = function.get_user_function()

        # AIDEV-NOTE: Azure can discover the same Function objects repeatedly.
        # Wrapping the previously assigned handler again creates duplicate spans.
        if getattr(func, _DD_FUNCTION_WRAPPED_ATTR, False):
            continue

        wrapped_func = None

        if trigger_type == "httpTrigger":
            wrapped_func = wrap_http_trigger(func, function_name, trigger_arg_name)
        elif trigger_type == "timerTrigger":
            wrapped_func = wrap_timer_trigger(func, function_name)
        elif trigger_type == "serviceBusTrigger":
            wrapped_func = wrap_service_bus_trigger(func, function_name, trigger_arg_name, trigger_details)
        elif trigger_type == "eventHubTrigger":
            wrapped_func = wrap_event_hubs_trigger(func, function_name, trigger_arg_name, trigger_details)
        elif trigger_type == "activityTrigger":
            wrapped_func = wrap_durable_trigger(func, function_name, "Activity")
        elif trigger_type == "entityTrigger":
            wrapped_func = wrap_durable_trigger(func, function_name, "Entity")
        elif trigger_type == "cosmosDBTrigger":
            wrapped_func = wrap_cosmos_trigger(func, function_name)
        elif trigger_type == "orchestrationTrigger":
            wrapped_func = wrap_orchestration_trigger(func, function_name, trigger_arg_name)

        if wrapped_func is not None:
            setattr(wrapped_func, _DD_FUNCTION_WRAPPED_ATTR, True)
            function._func = wrapped_func

    return functions
