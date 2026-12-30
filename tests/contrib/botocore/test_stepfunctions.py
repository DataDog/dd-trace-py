import json

from ddtrace import config
from ddtrace._trace.aws import AwsApiCallEvent
from ddtrace.contrib.internal.botocore.services.stepfunctions import update_stepfunction_input
from ddtrace.internal import core


def _api_call_event(params):
    return AwsApiCallEvent(
        component="botocore",
        integration_config=config.botocore,
        operation_name="states.command",
        service="aws.states",
        agent="botocore",
        endpoint_name="states",
        operation="StartExecution",
        params=params,
        distributed_headers={},
    )


def test_update_stepfunction_input():
    params = {
        "stateMachineArn": "arn:aws:states:us-east-1:425362996713:stateMachine:agocs_inner_state_machine",
        "input": "{}",
    }
    with core.context_with_event(_api_call_event(params)) as ctx:
        update_stepfunction_input(ctx, params)
        assert params["input"]
        input_obj = json.loads(params["input"])
        assert "_datadog" in input_obj
        assert "x-datadog-trace-id" in input_obj["_datadog"]
        assert "x-datadog-parent-id" in input_obj["_datadog"]
        assert "x-datadog-tags" in input_obj["_datadog"]
        assert "_dd.p.tid" in input_obj["_datadog"]["x-datadog-tags"]


def test_update_stepfunction_input_does_not_mutate_non_dict_input():
    params = {
        "stateMachineArn": "arn:aws:states:us-east-1:425362996713:stateMachine:agocs_inner_state_machine",
        "input": "hello",
    }
    with core.context_with_event(_api_call_event(params)) as ctx:
        update_stepfunction_input(ctx, params)
        assert params["input"]
        assert params["input"] == "hello"

    params = {
        "stateMachineArn": "arn:aws:states:us-east-1:425362996713:stateMachine:agocs_inner_state_machine",
        "input": "[1, 2, 3]",
    }
    with core.context_with_event(_api_call_event(params)) as ctx:
        update_stepfunction_input(ctx, params)
        assert params["input"]
        assert params["input"] == "[1, 2, 3]"
