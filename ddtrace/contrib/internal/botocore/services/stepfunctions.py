import json
from typing import Any

from ddtrace import config
from ddtrace._trace.aws import AwsApiCallEvent
from ddtrace.internal import core
from ddtrace.internal.logger import get_logger
from ddtrace.internal.schema import SpanDirection
from ddtrace.internal.schema import schematize_cloud_messaging_operation

from ..utils import create_api_call_event
from ..utils import make_api_call


log = get_logger(__name__)


def update_stepfunction_input(ctx: core.ExecutionContext[AwsApiCallEvent], params: Any) -> None:
    if "input" not in params or params["input"] is None:
        return

    input_obj = params["input"]

    if isinstance(input_obj, str):
        try:
            input_obj = json.loads(params["input"])
        except ValueError:
            log.warning("Input is not a valid JSON string")
            return

    if not isinstance(input_obj, dict) or "_datadog" in input_obj:
        return

    input_obj["_datadog"] = ctx.event.distributed_headers
    params["input"] = json.dumps(input_obj)


def patched_stepfunction_api_call(original_func, instance, args, kwargs: dict, function_vars: dict):
    params = function_vars["params"]
    call_name = function_vars["trace_operation"]

    should_update_input = (
        args
        and config.botocore["distributed_tracing"]
        and function_vars["operation"] in {"StartExecution", "StartSyncExecution"}
    )
    if should_update_input:
        call_name = schematize_cloud_messaging_operation(
            call_name,
            cloud_provider="aws",
            cloud_service="stepfunctions",
            direction=SpanDirection.OUTBOUND,
        )

    event = create_api_call_event(
        AwsApiCallEvent,
        instance,
        args,
        function_vars,
        operation_name=call_name,
        distributed_headers={} if should_update_input else None,
    )
    with core.context_with_event(event) as ctx:
        if should_update_input:
            update_stepfunction_input(ctx, params)
        return make_api_call(event, original_func, args, kwargs)
