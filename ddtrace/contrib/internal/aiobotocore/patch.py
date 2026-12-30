import aiobotocore.client
import wrapt

from ddtrace import config
from ddtrace._trace.aws import AwsApiCallEvent
from ddtrace._trace.aws import AwsMessagingEvent
from ddtrace._trace.events import ServiceMode

# _http_propagation_suppressed is the shared seam telling the
# aiohttp-layer subscriber to skip its own injection during AWS calls; _wrapped_api_call
# is one of its two permitted setters. See the ownership contract on its
# definition in ddtrace/_trace/subscribers/http_client.py.
from ddtrace._trace.subscribers.http_client import _http_propagation_suppressed

# Shared with botocore; this integration registers its own owner-gated
# wrapper via _ensure_before_sign_handler. See botocore/patch.py for the contract.
from ddtrace.contrib.internal.botocore.patch import _ensure_before_sign_handler
from ddtrace.contrib.internal.botocore.patch import _inject_trace_headers_handler
from ddtrace.contrib.internal.botocore.patch import _remove_before_sign_handler
from ddtrace.contrib.internal.botocore.patch import _service_disabled_in_progress
from ddtrace.contrib.internal.botocore.services.kinesis import read_received_records
from ddtrace.contrib.internal.botocore.services.kinesis import update_records
from ddtrace.contrib.internal.botocore.services.sqs import read_received_messages
from ddtrace.contrib.internal.botocore.services.sqs import update_messages
from ddtrace.contrib.internal.botocore.utils import create_api_call_event
from ddtrace.contrib.internal.trace_utils import ext_service
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import unwrap
from ddtrace.internal import core
from ddtrace.internal.logger import get_logger
from ddtrace.internal.schema import schematize_cloud_api_operation
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.settings import env
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.formats import deep_getattr


log = get_logger(__name__)

aiobotocore_version_str = getattr(aiobotocore, "__version__", "")

_SEND_OPERATIONS = {
    "sqs": {"SendMessage", "SendMessageBatch"},
    "sns": {"Publish", "PublishBatch"},
    "kinesis": {"PutRecord", "PutRecords"},
}
_RECEIVE_OPERATIONS = {"sqs": {"ReceiveMessage"}, "kinesis": {"GetRecords"}}

config._add(
    "aiobotocore",
    {
        "tag_no_params": asbool(env.get("DD_AWS_TAG_NO_PARAMS", default=False)),
    },
)


def get_version() -> str:
    return aiobotocore_version_str


def _supported_versions() -> dict[str, str]:
    return {"aiobotocore": ">=1.0.0", "botocore": ">=1.15.32"}


def _aiobotocore_before_sign_handler(request, **kwargs):
    """Before-sign handler for aiobotocore clients; gates on aiobotocore's own
    patch state (see ``_botocore_before_sign_handler`` for the rationale).
    """
    if not getattr(aiobotocore.client, "_datadog_patch", False):
        return
    _inject_trace_headers_handler(request, **kwargs)


def patch():
    if getattr(aiobotocore.client, "_datadog_patch", False):
        return
    aiobotocore.client._datadog_patch = True

    wrapt.wrap_function_wrapper("aiobotocore.client", "AioBaseClient._make_api_call", _wrapped_api_call)


def unpatch():
    if getattr(aiobotocore.client, "_datadog_patch", False):
        aiobotocore.client._datadog_patch = False
        unwrap(aiobotocore.client.AioBaseClient, "_make_api_call")
        # The before-sign handler is registered per-client on its own emitter
        # (see _ensure_before_sign_handler in botocore.patch); it self-gates on
        # patch state, so any retained registration goes inert after unpatch.


def _create_api_call_event(instance, args, kwargs, endpoint_name):
    operation = get_argument_value(args, kwargs, 0, "operation_name", True)
    params = get_argument_value(args, kwargs, 1, "api_params", True)
    function_vars = {
        "endpoint_name": endpoint_name,
        "operation": operation,
        "params": params,
        "trace_operation": schematize_cloud_api_operation(
            f"{endpoint_name}.command", cloud_provider="aws", cloud_service=endpoint_name
        ),
    }

    # An explicit integration service (service or service_name) is used as-is; otherwise match botocore's
    # ``aws.<endpoint>`` rather than falling back to DD_SERVICE.
    service = ext_service(None, config.aiobotocore)
    if service is None:
        service = schematize_service_name(f"aws.{endpoint_name}")

    is_send = params and operation in _SEND_OPERATIONS.get(endpoint_name, ())
    return create_api_call_event(
        AwsMessagingEvent if endpoint_name in ("sqs", "kinesis") else AwsApiCallEvent,
        instance,
        args or kwargs,
        function_vars,
        component=config.aiobotocore.integration_name,
        integration_config=config.aiobotocore,
        service=service,
        service_mode=ServiceMode.RESOLVE_AFTER_START,
        agent="aiobotocore",
        tag_params=not config.aiobotocore["tag_no_params"],
        tag_payloads=False,
        add_span_pointers=False,
        is_error_code=lambda status_code: 500 <= status_code < 600,
        # Trace headers alone are not written to messages, only together with those of a product that asks for them.
        write_message_headers=False,
        distributed_headers={} if is_send and config.botocore["distributed_tracing"] else None,
    )


def _read_incoming_messages(event):
    if event.operation == "ReceiveMessage":
        read_received_messages(event)
    elif event.params.get("StreamARN") or event.params.get("StreamName"):
        read_received_records(event)


async def _call_with_message_headers(event, original_func, args, kwargs):
    """Call the client and put the response on the event, with the headers that products ask for in the messages."""
    has_message_headers = event.write_message_headers and event.params

    if has_message_headers and event.operation in _SEND_OPERATIONS.get(event.endpoint_name, ()):
        try:
            if event.endpoint_name == "kinesis":
                update_records(event)
            elif event.distributed_headers is not None:
                update_messages(event)
        except Exception:
            log.debug("Unable to add headers to messages for %s", event.resource, exc_info=True)

    event.response = await original_func(*args, **kwargs)

    if has_message_headers and event.operation in _RECEIVE_OPERATIONS.get(event.endpoint_name, ()):
        try:
            _read_incoming_messages(event)
        except Exception:
            log.debug("Unable to read message headers for %s", event.resource, exc_info=True)


async def _wrapped_api_call(original_func, instance, args, kwargs):
    if not is_tracing_enabled():
        return await original_func(*args, **kwargs)

    endpoint_name = deep_getattr(instance, "_endpoint._endpoint_prefix")

    # Service disabled via DD_TRACE_AWS_SDK_<SERVICE>_ENABLED=false: no span and no propagation headers.
    if endpoint_name in config.botocore["disabled_services"]:
        _remove_before_sign_handler(instance)
        token = _http_propagation_suppressed.set(True)
        disabled_token = _service_disabled_in_progress.set(True)
        try:
            return await original_func(*args, **kwargs)
        finally:
            _service_disabled_in_progress.reset(disabled_token)
            _http_propagation_suppressed.reset(token)

    event = _create_api_call_event(instance, args, kwargs, endpoint_name)
    with core.context_with_event(event):
        # Suppress the aiohttp-layer injection for this AWS call (aiobotocore
        # sends through aiohttp, whose subscriber would otherwise re-inject AFTER
        # SigV4 signing and break strict-signature endpoints). Same three cases as
        # botocore.patched_api_call: distributed_tracing off -> suppress (opt-out,
        # no headers anywhere); on + handler registered -> suppress; on +
        # registration failed -> do NOT suppress, fall back to aiohttp injection.
        token = None
        if not config.botocore["distributed_tracing"]:
            token = _http_propagation_suppressed.set(True)
        elif _ensure_before_sign_handler(instance, _aiobotocore_before_sign_handler):
            token = _http_propagation_suppressed.set(True)
        try:
            await _call_with_message_headers(event, original_func, args, kwargs)
        finally:
            if token is not None:
                _http_propagation_suppressed.reset(token)
        return event.response
