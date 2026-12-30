import base64
import json

import pytest

from ddtrace.internal.datastreams.botocore import get_datastreams_context


class TestGetDatastreamsContext:
    def test_sqs_to_lambda_format_with_datadog_context(self):
        """Test SQS -> Lambda format with _datadog messageAttributes."""
        trace_context = {
            "x-datadog-trace-id": "123456789",
            "x-datadog-parent-id": "987654321",
            "x-datadog-sampling-priority": "1",
        }

        lambda_record = {
            "messageId": "059f36b4-87a3-44ab-83d2-661975830a7d",
            "receiptHandle": "AQEBwJnKyrHigUMZj6rYigCgxlaS3SLy0a...",
            "body": "Test message.",
            "attributes": {
                "ApproximateReceiveCount": "1",
                "SentTimestamp": "1545082649183",
                "SenderId": "AIDAIENQZJOLO23YVJ4VO",
                "ApproximateFirstReceiveTimestamp": "1545082649185",
            },
            "messageAttributes": {
                "_datadog": {
                    "stringValue": json.dumps(trace_context),
                    "stringListValues": [],
                    "binaryListValues": [],
                    "dataType": "String",
                },
                "myAttribute": {
                    "stringValue": "myValue",
                    "stringListValues": [],
                    "binaryListValues": [],
                    "dataType": "String",
                },
            },
            "md5OfBody": "e4e68fb7bd0e697a0ae8f1bb342846b3",
            "eventSource": "aws:sqs",
            "eventSourceARN": "arn:aws:sqs:us-east-2:123456789012:my-queue",
            "awsRegion": "us-east-2",
        }

        result = get_datastreams_context(lambda_record)

        assert result is not None
        assert result == trace_context
        assert result["x-datadog-trace-id"] == "123456789"
        assert result["x-datadog-parent-id"] == "987654321"
        assert result["x-datadog-sampling-priority"] == "1"

    def test_sqs_json_body_reads_top_level_message_attributes(self):
        """SQS message with a JSON body resolves _datadog from the top-level attributes."""
        trace_context = {"dd-pathway-ctx-base64": "leP46s4u2yD00vLN0Gf00vLN0Gc="}

        message = {
            "Body": json.dumps({"tax_document_id": "5b51a91c", "process_type": "STANDARD_SOURCE", "job_type": "TAX"}),
            "MessageAttributes": {"_datadog": {"StringValue": json.dumps(trace_context), "DataType": "String"}},
        }

        assert get_datastreams_context(message) == trace_context

    def test_sqs_plain_body_reads_top_level_message_attributes(self):
        """SQS message with a non-JSON body resolves the context."""
        trace_context = {"dd-pathway-ctx-base64": "leP46s4u2yD00vLN0Gf00vLN0Gc="}

        message = {
            "Body": "Message No.0",
            "MessageAttributes": {"_datadog": {"StringValue": json.dumps(trace_context), "DataType": "String"}},
        }

        assert get_datastreams_context(message) == trace_context

    def test_sns_to_sqs_notification_reads_body_message_attributes(self):
        """SNS -> SQS (non-raw): the context lives in the JSON body's MessageAttributes."""
        trace_context = {"dd-pathway-ctx-base64": "leP46s4u2yD00vLN0Gf00vLN0Gc="}

        message = {
            "Body": json.dumps(
                {
                    "Type": "Notification",
                    "Message": "hello",
                    "MessageAttributes": {
                        "_datadog": {
                            "Type": "Binary",
                            "Value": base64.b64encode(json.dumps(trace_context).encode()).decode(),
                        }
                    },
                }
            )
        }

        assert get_datastreams_context(message) == trace_context

    def test_sns_to_sqs_notification_falls_back_when_top_level_attributes_lack_datadog(self):
        """Top-level attributes present but without _datadog still falls back to the body."""
        trace_context = {"dd-pathway-ctx-base64": "leP46s4u2yD00vLN0Gf00vLN0Gc="}

        message = {
            "MessageAttributes": {"other": {"StringValue": "value", "DataType": "String"}},
            "Body": json.dumps(
                {
                    "Type": "Notification",
                    "MessageAttributes": {
                        "_datadog": {
                            "Type": "Binary",
                            "Value": base64.b64encode(json.dumps(trace_context).encode()).decode(),
                        }
                    },
                }
            ),
        }

        assert get_datastreams_context(message) == trace_context

    def test_sns_to_sqs_raw_delivery_reads_top_level_binary_value(self):
        """SNS -> SQS raw delivery carries _datadog as a top-level BinaryValue."""
        trace_context = {"dd-pathway-ctx-base64": "leP46s4u2yD00vLN0Gf00vLN0Gc="}

        message = {
            "Body": "raw delivered body",
            "MessageAttributes": {
                "_datadog": {"BinaryValue": json.dumps(trace_context).encode(), "DataType": "Binary"}
            },
        }

        assert get_datastreams_context(message) == trace_context

    def test_no_datadog_attribute_returns_none(self):
        message = {
            "Body": json.dumps({"job_type": "TAX"}),
            "MessageAttributes": {"other": {"StringValue": "value", "DataType": "String"}},
        }

        assert get_datastreams_context(message) is None

    def test_no_message_attributes_returns_none(self):
        assert get_datastreams_context({"Body": json.dumps({"job_type": "TAX"})}) is None


@pytest.mark.subprocess(env={"DD_DATA_STREAMS_ENABLED": "true"}, err=None)
def test_sqs_receive_sets_consume_checkpoint_for_non_object_json_body_without_context():
    from ddtrace.internal.datastreams import data_streams_processor
    from ddtrace.internal.datastreams.botocore import handle_sqs_receive
    from tests.datastreams.utils import all_pathway_stat_keys

    processor = data_streams_processor()
    assert processor is not None

    bodies = {
        "queue-object": '{"a": 1}',
        "queue-array": "[1, 2, 3]",
        "queue-string": '"hello"',
        "queue-number": "42",
        "queue-null": "null",
    }
    for queue_name, body in bodies.items():
        handle_sqs_receive(
            {"QueueUrl": "https://sqs.us-east-1.amazonaws.com/123456789012/" + queue_name},
            {"Messages": [{"MessageId": "1", "Body": body}]},
        )

    edge_tags = {key[0] for key in all_pathway_stat_keys(processor)}
    missing = [
        queue_name
        for queue_name in bodies
        if ",".join(sorted(["direction:in", "topic:" + queue_name, "type:sqs"])) not in edge_tags
    ]
    assert not missing, "no consume checkpoint for queues: %s (got %s)" % (missing, sorted(edge_tags))


@pytest.mark.subprocess(env={"DD_DATA_STREAMS_ENABLED": None}, err=None)
def test_botocore_subscribers_need_data_streams():
    """Importing the module registers nothing. Data Streams registers its subscribers once, and keeps them when off."""
    import sys
    from types import ModuleType
    from unittest import mock

    from ddtrace.internal import core
    from ddtrace.internal.core.events.aws import AwsMessageSendEvent
    from ddtrace.internal.core.events.aws import AwsMessagesReceivedEvent
    import ddtrace.internal.datastreams.botocore as botocore_dsm
    from ddtrace.internal.datastreams.product import apm_tracing_rc
    from ddtrace.internal.settings._config import config

    names = (
        AwsMessageSendEvent.event_name,
        AwsMessagesReceivedEvent.event_name,
        "span.starting.aws.api_call",
        "span.starting.aws.messaging",
    )
    # botocore is imported already, so its hook runs as soon as Data Streams is enabled
    sys.modules["botocore"] = ModuleType("botocore")
    assert not any(core.has_listeners(name) for name in names)

    for enabled in (True, False, True):
        apm_tracing_rc({"data_streams_enabled": enabled}, config)
        assert all(core.has_listeners(name) for name in names)

    event = AwsMessageSendEvent(call=mock.Mock(endpoint_name="events"), message={}, carrier={})
    with mock.patch.object(botocore_dsm, "handle_eventbridge_produce") as produce:
        core.dispatch_event(event)
    produce.assert_called_once_with({}, {})


@pytest.mark.subprocess(env={"DD_DATA_STREAMS_ENABLED": None}, err=None)
def test_data_streams_adds_headers_to_messages_that_tracing_leaves_alone():
    import sys
    from types import ModuleType

    from ddtrace._trace._registration import register_subscribers
    from ddtrace._trace.aws import AwsApiCallEvent
    from ddtrace._trace.aws import AwsMessagingEvent
    from ddtrace.internal import core
    from ddtrace.internal.core.events.aws import AwsMessageSendEvent
    from ddtrace.internal.datastreams.product import apm_tracing_rc
    from ddtrace.internal.settings._config import Config
    from ddtrace.internal.settings._config import config
    from ddtrace.internal.settings.integration import IntegrationConfig

    register_subscribers()
    sys.modules["botocore"] = ModuleType("botocore")
    apm_tracing_rc({"data_streams_enabled": True}, config)

    def call(event_type, operation, params):
        return event_type(
            component="test",
            integration_config=IntegrationConfig(Config(), "test"),
            operation_name="test.command",
            agent="test",
            endpoint_name="sqs",
            operation=operation,
            params=params,
            tag_payloads=False,
            distributed_headers={},
            write_message_headers=False,
        )

    for event_type in (AwsApiCallEvent, AwsMessagingEvent):
        send = call(event_type, "SendMessage", {"QueueUrl": "https://sqs.test/1/queue"})
        with core.context_with_event(send):
            carrier = dict(send.distributed_headers)
            core.dispatch_event(AwsMessageSendEvent(call=send, message={"MessageBody": "body"}, carrier=carrier))
        assert send.write_message_headers
        assert "x-datadog-trace-id" in carrier
        assert "dd-pathway-ctx-base64" in carrier

        receive = call(event_type, "ReceiveMessage", {"QueueUrl": "https://sqs.test/1/queue"})
        with core.context_with_event(receive):
            pass
        assert "_datadog" in receive.params["MessageAttributeNames"]
