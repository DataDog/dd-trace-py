"""Subscriber declarations owned by Data Streams, which registers them when the client they are for is imported."""

from ddtrace.internal.core.subscriber import SubscriberBundle


# Never unregistered: remote config can turn Data Streams off and on, and the subscribers do nothing while it is off.
BOTOCORE_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace.internal.datastreams.botocore",
    subscribers=("AwsMessageSendSubscriber", "AwsMessagesReceivedSubscriber", "AwsApiCallSubscriber"),
)

# By the names of required_module_to_integration
INTEGRATION_SUBSCRIBERS = {"botocore": BOTOCORE_SUBSCRIBERS}
