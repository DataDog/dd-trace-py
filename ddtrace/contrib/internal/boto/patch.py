import inspect

from boto import __version__
import boto.connection
import wrapt

from ddtrace import config
from ddtrace._trace.aws import AwsApiCallEvent
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.ext import http
from ddtrace.internal import core
from ddtrace.internal.core.events.update import ContextUpdateEvent
from ddtrace.internal.schema import schematize_cloud_api_operation
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.settings import env
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.wrappers import unwrap


# Original boto client class
_Boto_client = boto.connection.AWSQueryConnection

AWS_QUERY_ARGS_NAME = ("operation_name", "params", "path", "verb")
AWS_AUTH_ARGS_NAME = (
    "method",
    "path",
    "headers",
    "data",
    "host",
    "auth_path",
    "sender",
)
AWS_QUERY_TRACED_ARGS = {"operation_name", "params", "path"}
AWS_AUTH_TRACED_ARGS = {"path", "data", "host"}

config._add(
    "boto",
    {
        "tag_no_params": asbool(env.get("DD_AWS_TAG_NO_PARAMS", default=False)),
    },
)


def get_version() -> str:
    return __version__


def _supported_versions() -> dict[str, str]:
    return {"boto": "*"}


def patch():
    if getattr(boto.connection, "_datadog_patch", False):
        return
    boto.connection._datadog_patch = True

    # AWSQueryConnection and AWSAuthConnection are two different classes called by
    # different services for connection.
    # For example EC2 uses AWSQueryConnection and S3 uses AWSAuthConnection
    wrapt.wrap_function_wrapper("boto.connection", "AWSQueryConnection.make_request", patched_query_request)
    wrapt.wrap_function_wrapper("boto.connection", "AWSAuthConnection.make_request", patched_auth_request)


def unpatch():
    if getattr(boto.connection, "_datadog_patch", False):
        boto.connection._datadog_patch = False
        unwrap(boto.connection.AWSQueryConnection, "make_request")
        unwrap(boto.connection.AWSAuthConnection, "make_request")


def _api_call_context(instance, endpoint_name, operation, resource, **fields):
    event = AwsApiCallEvent(
        component=config.boto.integration_name,
        integration_config=config.boto,
        operation_name=schematize_cloud_api_operation(
            f"{endpoint_name}.command", cloud_provider="aws", cloud_service=endpoint_name
        ),
        resource=resource,
        endpoint_name=endpoint_name,
        # Calls whose operation is unknown are tagged with "None".
        operation=str(operation),
        region_name=_get_instance_region_name(instance) or None,
        **fields,
    )
    ctx = core.context_with_event(event)
    # Not event.service: the span starts with the service it inherits, which gives it the version tag of that service.
    ctx.set_item("service", schematize_service_name(f"aws.{endpoint_name}"))
    return ctx


def _make_request(ctx, original_func, args, kwargs):
    # Original func returns a boto.connection.HTTPResponse object
    result = original_func(*args, **kwargs)
    core.dispatch_event(
        ContextUpdateEvent(context=ctx, tags={http.STATUS_CODE: result.status, http.METHOD: result._method})
    )
    return result


# ec2, sqs, kinesis
def patched_query_request(original_func, instance, args, kwargs):
    if not is_tracing_enabled():
        return original_func(*args, **kwargs)

    endpoint_name = instance.host.split(".")[0]
    operation_name = None
    params = None
    resource = endpoint_name
    if args:
        operation_name = args[0]
        params = get_argument_value(args, kwargs, 1, "params", True)
        resource = f"{endpoint_name}.{operation_name.lower()}"

    with _api_call_context(instance, endpoint_name, operation_name, resource, params=params) as ctx:
        return _make_request(ctx, original_func, args, kwargs)


# s3, lambda
def patched_auth_request(original_func, instance, args, kwargs):
    # Catching the name of the operation that called make_request()
    operation_name = None

    # Go up the stack until we get the first non-ddtrace module
    # DEV: For `lambda.list_functions()` this should be:
    #        - ddtrace.contrib.internal.boto.patch
    #        - wrapt.wrappers
    #        - boto.awslambda.layer1 (make_request)
    #        - boto.awslambda.layer1 (list_functions)
    # But can vary depending on Python versions; that's why we use an heuristic
    frame = inspect.currentframe().f_back
    operation_name = None
    while frame:
        if frame.f_code.co_name == "make_request":
            operation_name = frame.f_back.f_code.co_name
            break
        frame = frame.f_back

    if not is_tracing_enabled():
        return original_func(*args, **kwargs)

    endpoint_name = instance.host.split(".")[0]
    resource = endpoint_name
    if args:
        resource = f"{endpoint_name}.{args[0].lower()}"

    with _api_call_context(instance, endpoint_name, operation_name, resource) as ctx:
        return _make_request(ctx, original_func, args, kwargs)


def _get_instance_region_name(instance):
    region = getattr(instance, "region", None)

    if not region:
        return None
    if isinstance(region, str):
        return region.split(":")[1]
    else:
        return region.name
