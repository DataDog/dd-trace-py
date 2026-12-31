from typing import Any
from typing import Callable
from typing import Optional
from typing import cast

from ddtrace import config
from ddtrace._trace.aws import AwsApiCallEvent
from ddtrace._trace.span import Span
from ddtrace._trace.utils_botocore.aws_payload_tagging import AWSPayloadTagging
from ddtrace.constants import _SPAN_MEASURED_KEY
from ddtrace.constants import SPAN_KIND
from ddtrace.ext import SpanKind
from ddtrace.ext import aws
from ddtrace.ext import http
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.serverless import in_aws_lambda
from ddtrace.internal.utils.formats import deep_getattr


_PAYLOAD_TAGGER = AWSPayloadTagging()

SERVICE_MAP = {
    "eventbridge": "events",
    "events": "events",
    "sqs": "sqs",
    "sns": "sns",
    "kinesis": "kinesis",
    "dynamodb": "dynamodb",
    "dynamodbdocument": "dynamodb",
}


# Helper to build AWS hostname from service, region and parameters
def _derive_peer_hostname(service: str, region: str, params: Optional[dict[str, Any]] = None) -> Optional[str]:
    """Return hostname for given AWS service according to Datadog peer hostname rules.

    Only returns hostnames for specific AWS services:
        - eventbridge/events -> events.<region>.amazonaws.com
        - sqs               -> sqs.<region>.amazonaws.com
        - sns               -> sns.<region>.amazonaws.com
        - kinesis           -> kinesis.<region>.amazonaws.com
        - dynamodb          -> dynamodb.<region>.amazonaws.com
        - s3                -> <bucket>.s3.<region>.amazonaws.com (if Bucket param present)
                              s3.<region>.amazonaws.com          (otherwise)

    Other services return ``None``.
    """

    if not region:
        return None

    aws_service = service.lower()

    if aws_service == "s3":
        bucket = params.get("Bucket") if params else None
        return f"{bucket}.s3.{region}.amazonaws.com" if bucket else f"s3.{region}.amazonaws.com"

    mapped = SERVICE_MAP.get(aws_service)

    return f"{mapped}.{region}.amazonaws.com" if mapped else None


def set_aws_request_tags(span: Span, event: AwsApiCallEvent) -> None:
    endpoint_name = event.endpoint_name
    params = event.params
    region_name = event.region_name

    span._set_attribute(aws.AGENT, event.integration_config.integration_name)
    if event.operation is not None:
        span._set_attribute(aws.OPERATION, event.operation)
    if region_name is not None:
        span._set_attribute(aws.AWSREGION, region_name)
        span._set_attribute(aws.REGION, region_name)
        span._set_attribute(aws.PARTITION, aws.get_aws_partition(region_name))

        # Derive peer hostname only in serverless environments to avoid
        # unnecessary tag noise in traditional hosts/containers.
        if in_aws_lambda():
            hostname = _derive_peer_hostname(endpoint_name, region_name, params)
            if hostname:
                span._set_attribute("peer.service", hostname)

    if params and not event.integration_config.get("tag_no_params"):
        aws._add_api_param_span_tags(span, endpoint_name, params)

    if event.integration_config.get("payload_tagging_request") and endpoint_name in event.integration_config.get(
        "payload_tagging_services", ()
    ):
        _PAYLOAD_TAGGER.expand_payload_as_tags(span, params, "aws.request.body")


def set_aws_response_tags(span: Span, event: AwsApiCallEvent, response: dict[str, Any]) -> Optional[int]:
    """Tag the metadata of a response, and return its status code if it has one."""
    if not response or not response.get("ResponseMetadata"):
        return None
    response_meta = response["ResponseMetadata"]

    if event.integration_config.get("payload_tagging_response") and event.endpoint_name in event.integration_config.get(
        "payload_tagging_services", ()
    ):
        _PAYLOAD_TAGGER.expand_payload_as_tags(span, response_meta, "aws.response.body")

    status_code: Optional[int] = response_meta.get("HTTPStatusCode")
    if status_code is not None:
        span._set_attribute(http.STATUS_CODE, status_code)

        # Mark this span as an error if requested
        if event.is_error_code is not None and event.is_error_code(int(status_code)):
            span.error = 1

    if "RetryAttempts" in response_meta:
        span.set_tag("retry_attempts", response_meta["RetryAttempts"])

    if "RequestId" in response_meta:
        span._set_attribute("aws.requestid", response_meta["RequestId"])

    headers = response_meta.get("HTTPHeaders")
    if isinstance(headers, dict) and headers.get("x-amz-id-2"):
        span._set_attribute("aws.requestid2", headers["x-amz-id-2"])

    return status_code


def set_botocore_patched_api_call_span_tags(
    span: Span,
    instance: Any,
    args: tuple[Any, ...],
    params: dict[str, Any],
    endpoint_name: str,
    operation: Optional[str],
) -> None:
    span._set_attribute(COMPONENT, config.botocore.integration_name)
    # set span.kind to the type of request being performed
    span._set_attribute(SPAN_KIND, SpanKind.CLIENT)
    span._set_attribute(_SPAN_MEASURED_KEY, 1)

    if args:
        # DEV: join is the fastest way of concatenating strings that is compatible
        # across Python versions (see
        # https://stackoverflow.com/questions/1316887/what-is-the-most-efficient-string-concatenation-method-in-python)
        span.resource = ".".join((endpoint_name, cast(str, operation).lower()))
        span.set_tag("aws_service", endpoint_name)

        if params and not config.botocore["tag_no_params"]:
            aws._add_api_param_span_tags(span, endpoint_name, params)

        if config.botocore["payload_tagging_request"] and endpoint_name in config.botocore.get(
            "payload_tagging_services"
        ):
            _PAYLOAD_TAGGER.expand_payload_as_tags(span, params, "aws.request.body")

    else:
        span.resource = endpoint_name

    region_name = deep_getattr(instance, "meta.region_name")

    span._set_attribute("aws.agent", "botocore")
    if operation is not None:
        span._set_attribute("aws.operation", operation)
    if region_name is not None:
        span._set_attribute("aws.region", region_name)
        span._set_attribute("region", region_name)
        span._set_attribute("aws.partition", aws.get_aws_partition(region_name))

        # Derive peer hostname only in serverless environments to avoid
        # unnecessary tag noise in traditional hosts/containers.
        if in_aws_lambda():
            hostname = _derive_peer_hostname(endpoint_name, region_name, params)
            if hostname:
                span._set_attribute("peer.service", hostname)


def set_botocore_response_metadata_tags(
    span: Span, result: dict[str, Any], is_error_code_fn: Optional[Callable[[int], bool]] = None
) -> None:
    if not result or not result.get("ResponseMetadata"):
        return
    response_meta = result["ResponseMetadata"]

    if config.botocore["payload_tagging_response"] and span.get_tag("aws_service") in config.botocore.get(
        "payload_tagging_services"
    ):
        _PAYLOAD_TAGGER.expand_payload_as_tags(span, response_meta, "aws.response.body")

    if "HTTPStatusCode" in response_meta:
        status_code = response_meta["HTTPStatusCode"]
        span._set_attribute(http.STATUS_CODE, status_code)

        # Mark this span as an error if requested
        if is_error_code_fn is not None and is_error_code_fn(int(status_code)):
            span.error = 1

    if "RetryAttempts" in response_meta:
        span.set_tag("retry_attempts", response_meta["RetryAttempts"])

    if "RequestId" in response_meta:
        span._set_attribute("aws.requestid", response_meta["RequestId"])
