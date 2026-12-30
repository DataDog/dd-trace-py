from typing import Any

import pytest

from ddtrace._trace.aws import AwsApiCallEvent
from ddtrace._trace.aws import AwsMessagingEvent
from ddtrace.internal import core
from ddtrace.internal.constants import _PROPAGATION_BEHAVIOR_RESTART
from ddtrace.internal.settings._config import Config
from ddtrace.internal.settings.integration import IntegrationConfig
from tests.utils import TracerSpanContainer
from tests.utils import override_global_config


class ClientError(Exception):
    pass


def _event(event_type: type[AwsApiCallEvent] = AwsApiCallEvent, **fields: Any) -> AwsApiCallEvent:
    return event_type(
        component="test",
        integration_config=IntegrationConfig(Config(), "test"),
        operation_name="test.command",
        agent="test",
        endpoint_name="sqs",
        operation="SendMessage",
        tag_payloads=False,
        **fields,
    )


def test_headers_carry_the_span(test_spans: TracerSpanContainer) -> None:
    event = _event(distributed_headers={})
    with core.context_with_event(event):
        pass

    (span,) = test_spans.pop()
    assert event.distributed_headers is not None
    assert event.distributed_headers["x-datadog-parent-id"] == str(span.span_id)


def test_no_headers_when_messages_do_not_carry_them(test_spans: TracerSpanContainer) -> None:
    event = _event(distributed_headers={}, write_message_headers=False)
    with core.context_with_event(event):
        pass

    assert event.distributed_headers == {}


@pytest.mark.parametrize("status_code, error", [(404, 0), (500, 1)])
def test_status_code_decides_whether_an_exception_is_an_error(
    test_spans: TracerSpanContainer, status_code: int, error: int
) -> None:
    event = _event(is_error_code=lambda code: code >= 500)
    with pytest.raises(ClientError):
        with core.context_with_event(event):
            event.error_response = {"ResponseMetadata": {"HTTPStatusCode": status_code}}
            raise ClientError()

    (span,) = test_spans.pop()
    assert span.get_tag("http.status_code") == str(status_code)
    assert span.error == error


def test_message_headers_name_the_parent(test_spans: TracerSpanContainer) -> None:
    headers = {"x-datadog-trace-id": "12", "x-datadog-parent-id": "34"}
    with core.context_with_event(_event(AwsMessagingEvent, message_headers=headers)):
        pass

    (span,) = test_spans.pop()
    assert (span.trace_id, span.parent_id) == (12, 34)


def test_message_headers_set_while_the_span_starts_name_the_parent(test_spans: TracerSpanContainer) -> None:
    def set_headers(ctx: core.ExecutionContext[AwsMessagingEvent]) -> None:
        ctx.event.message_headers = {"x-datadog-trace-id": "12", "x-datadog-parent-id": "34"}

    starting = f"span.starting.{AwsMessagingEvent.event_name}"
    core.on(starting, set_headers)
    try:
        with core.context_with_event(_event(AwsMessagingEvent)):
            pass
    finally:
        core.reset_listeners(starting, set_headers)

    (span,) = test_spans.pop()
    assert (span.trace_id, span.parent_id) == (12, 34)


def test_restarted_trace_drops_the_link(test_spans: TracerSpanContainer) -> None:
    """AWS spans only take a parent from messages. Other messaging integrations keep the link of a restarted trace."""
    headers = {"x-datadog-trace-id": "12", "x-datadog-parent-id": "34"}
    with override_global_config({"_propagation_behavior_extract": _PROPAGATION_BEHAVIOR_RESTART}):
        with core.context_with_event(_event(AwsMessagingEvent, message_headers=headers)):
            pass

    (span,) = test_spans.pop()
    assert span.trace_id != 12
    assert span.parent_id is None
    assert span._get_links() == []
