"""Producer tracing shared by the Azure Event Hubs and Service Bus clients, sync and async."""

from collections.abc import Callable
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from typing import Optional

from ddtrace._trace.events import TracingEvent
from ddtrace.contrib._events.messaging import MessagingProducerEvent
from ddtrace.contrib.internal.trace_utils import distributed_tracing_enabled
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.trace_utils import ext_service
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from ddtrace.internal.settings.integration import IntegrationConfig
from ddtrace.internal.utils import get_argument_value


# Where a producer method sends to: the resource (entity name) and the fully qualified namespace.
# None leaves the call untraced.
Target = Callable[[Any], Optional[tuple[str, Optional[str]]]]


@dataclass(frozen=True)
class AzureMessaging:
    """What differs between the Azure messaging client libraries."""

    config: IntegrationConfig
    # The azure_eventhubs or azure_servicebus ext module.
    ext: Any
    message: type[Any]
    amqp_message: type[Any]
    batch: type[Any]
    # The attribute of a batch that holds its messages.
    batch_messages: str
    # The attribute of a message that holds its application properties.
    properties_attr: Callable[[Any], str]

    def _carrier(self, message: Any) -> Any:
        if isinstance(message, self.amqp_message):
            return message.application_properties
        return message._message.application_properties

    def _message_id(self, message: Any) -> Optional[str]:
        if not isinstance(message, self.amqp_message):
            return message.message_id  # type: ignore[no-any-return]
        message_id = getattr(message.properties, "message_id", None)
        # Stringify bytes and UUIDs, strip strings, and map empty strings to None.
        return (str(message_id).strip() or None) if message_id else None

    def _add_headers(self, messages: list[Any], headers: dict[str, str]) -> None:
        for message in messages:
            # Leave anything else for the library to accept or reject.
            if isinstance(message, (self.message, self.amqp_message)):
                attr = self.properties_attr(message)
                if not getattr(message, attr):
                    setattr(message, attr, {})
                getattr(message, attr).update(headers)

    @contextmanager
    def producer_context(
        self, operation: str, resource: str, namespace: Optional[str], message: Any
    ) -> Generator[None, None, None]:
        """Open the span of a call that sends or adds message, which can be one message, a list or a batch."""
        operation_name = f"{self.ext.CLOUD}.{self.ext.SERVICE}.{operation}"
        service = ext_service(None, self.config)
        if message is None:
            event: TracingEvent = TracingEvent.create(
                component=self.config.integration_name,
                integration_config=self.config,
                operation_name=operation_name,
                span_type=SpanTypes.WORKER,
                span_kind="",
                service=service,
                resource=resource,
                measured=False,
            )
            with core.context_with_event(event):
                yield
            return

        message_id: Optional[str] = None
        batch_count: Optional[str] = None
        # The messages that get the propagation headers.
        messages: list[Any] = []
        # Stays empty when propagation is disabled.
        headers: dict[str, str] = {}
        link_carriers: list[Any] = []
        if isinstance(message, (self.message, self.amqp_message)):
            message_id = self._message_id(message)
            messages = [message]
        elif isinstance(message, self.batch):
            batched = getattr(message, self.batch_messages)
            batch_count = str(len(batched))
            if distributed_tracing_enabled(self.config):
                link_carriers = [self._carrier(m) for m in batched]
        elif isinstance(message, list):
            batch_count = str(len(message))
            if message and isinstance(message[0], (self.message, self.amqp_message)):
                messages = message

        with core.context_with_event(
            MessagingProducerEvent(
                component=self.config.integration_name,
                integration_config=self.config,
                messaging_operation=operation_name,
                service=service,
                resource=resource,
                measured=False,
                messaging_system=self.ext.SERVICE,
                destination=resource,
                messaging_op=operation,
                message_id=message_id,
                batch_count=batch_count,
                target_name=namespace,
                # An injection makes the sampling decision, so only sends that carry the headers ask for one.
                distributed_headers=headers if messages else None,
                link_carriers=link_carriers,
            )
        ):
            if headers:
                self._add_headers(messages, headers)
            yield

    def producer_wrapper(self, operation: str, message_arg: str, target: Target) -> Callable[..., Any]:
        def wrapper(wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
            resolved = target(instance) if is_tracing_enabled() else None
            if resolved is None:
                return wrapped(*args, **kwargs)
            with self.producer_context(operation, *resolved, get_argument_value(args, kwargs, 0, message_arg, True)):
                return wrapped(*args, **kwargs)

        return wrapper

    def producer_wrapper_async(self, operation: str, message_arg: str, target: Target) -> Callable[..., Any]:
        async def wrapper(
            wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
        ) -> Any:
            resolved = target(instance) if is_tracing_enabled() else None
            if resolved is None:
                return await wrapped(*args, **kwargs)
            with self.producer_context(operation, *resolved, get_argument_value(args, kwargs, 0, message_arg, True)):
                return await wrapped(*args, **kwargs)

        return wrapper


def create_batch_wrapper(config: IntegrationConfig, annotate: Callable[[Any, Any], None]) -> Callable[..., Any]:
    """Wrap a method that creates a batch, to record on the batch where it sends to."""

    def wrapper(wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        if not is_tracing_enabled() or not config.batch_links:
            return wrapped(*args, **kwargs)
        batch = wrapped(*args, **kwargs)
        annotate(batch, instance)
        return batch

    return wrapper


def create_batch_wrapper_async(config: IntegrationConfig, annotate: Callable[[Any, Any], None]) -> Callable[..., Any]:
    async def wrapper(wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        if not is_tracing_enabled() or not config.batch_links:
            return await wrapped(*args, **kwargs)
        batch = await wrapped(*args, **kwargs)
        annotate(batch, instance)
        return batch

    return wrapper
