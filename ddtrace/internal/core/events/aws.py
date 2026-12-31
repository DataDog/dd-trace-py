from dataclasses import dataclass
from typing import Any
from typing import Optional

from ddtrace.internal.core.events import Event
from ddtrace.internal.core.events import event_field


@dataclass
class AwsApiCallBaseEvent(Event):
    """AWS API call data shared by the AWS SDK integrations and the products that consume them.

    Tracing extends it with span metadata as ddtrace._trace.aws.AwsApiCallEvent.
    """

    endpoint_name: str = event_field()
    operation: Optional[str] = event_field(default=None)
    # The request parameters. Integrations and products can change them until the request is sent.
    params: Any = event_field(default=None)
    # The parsed response of a successful call.
    response: Any = event_field(default=None)

    # Whether outgoing messages carry headers. Integrations that only write headers for a product start with False,
    # and the product sets it to True before the span starts.
    write_message_headers: bool = event_field(default=True)


@dataclass
class AwsMessageSendEvent(Event):
    """An outgoing message, dispatched after trace headers were added to its carrier and before it is sent."""

    event_name = "aws.message.send"

    call: AwsApiCallBaseEvent
    # The message as it is in the request parameters, without the carrier.
    message: dict[str, Any]
    # The headers of the message. SQS and SNS batches share one carrier. For Kinesis this is the decoded data of the
    # record, which holds the headers under "_datadog".
    carrier: dict[str, Any]


@dataclass
class AwsMessagesReceivedEvent(Event):
    """The messages in call.response, dispatched before they are returned to the application."""

    event_name = "aws.messages.received"

    call: AwsApiCallBaseEvent
    # The headers of each Kinesis record, which are part of its data. None for services with message attributes.
    headers: Optional[list[Any]] = None


def request_message_header_attribute(params: dict[str, Any]) -> None:
    """Ask SQS to return the message attribute that holds the headers, which it leaves out by default."""
    if "MessageAttributeNames" not in params:
        params.update({"MessageAttributeNames": ["_datadog"]})
    elif "_datadog" not in params["MessageAttributeNames"]:
        params.update({"MessageAttributeNames": list(params["MessageAttributeNames"]) + ["_datadog"]})
