from typing import Any

from ddtrace.contrib._events.messaging import MessagingConsumeEvent
from ddtrace.internal import core
from ddtrace.internal.settings._config import Config
from ddtrace.internal.settings.integration import IntegrationConfig
from ddtrace.trace import tracer
from tests.utils import TracerSpanContainer


FIRST = {"x-datadog-trace-id": "12", "x-datadog-parent-id": b"34"}
SECOND = {"x-datadog-trace-id": "56", "x-datadog-parent-id": "78"}


def _event(distributed_tracing: bool = True, **fields: Any) -> MessagingConsumeEvent:
    integration_config = IntegrationConfig(Config(), "test")
    integration_config["distributed_tracing_enabled"] = distributed_tracing
    return MessagingConsumeEvent(
        component="test", integration_config=integration_config, messaging_operation="test.consume", **fields
    )


def test_first_message_is_the_parent(test_spans: TracerSpanContainer) -> None:
    with tracer.trace("local") as local:
        with core.context_with_event(_event(message_headers=[FIRST, SECOND])):
            pass
        assert tracer.current_span() is local

    consume = next(span for span in test_spans.pop() if span.name == "test.consume")
    assert (consume.trace_id, consume.parent_id) == (12, 34)
    assert consume._get_links() == []


def test_messages_are_span_links(test_spans: TracerSpanContainer) -> None:
    event = _event(message_headers=[FIRST], propagation_as_span_links=True)
    with core.context_with_event(event):
        event.message_headers.append(SECOND)

    (consume,) = test_spans.pop()
    assert consume.parent_id is None
    assert [(link.trace_id, link.span_id) for link in consume._get_links()] == [(12, 34), (56, 78)]


def test_headers_are_ignored_without_distributed_tracing(test_spans: TracerSpanContainer) -> None:
    with core.context_with_event(_event(distributed_tracing=False, message_headers=[FIRST])):
        pass

    (consume,) = test_spans.pop()
    assert consume.parent_id is None
