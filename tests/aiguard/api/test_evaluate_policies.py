"""AIGuardClient._evaluate_policies: the policy evaluation of one target, such as an MCP server connection."""

import json
import logging
from unittest.mock import Mock
from unittest.mock import patch

import pytest

from ddtrace import config
from ddtrace.aiguard import AIGuardAbortError
from ddtrace.aiguard import AIGuardClientError
from ddtrace.aiguard import MCPPolicyTarget
from ddtrace.aiguard import Options
from ddtrace.aiguard import middleware
from ddtrace.aiguard._api_client import AIGuardClient
from ddtrace.aiguard._api_client import _agent_route
from ddtrace.aiguard._api_client import _AgentTransport
from ddtrace.aiguard._api_client import _TransportResponse
from ddtrace.aiguard._constants import AI_GUARD
from ddtrace.aiguard.middleware import AIGuardMiddleware
from ddtrace.aiguard.middleware import register_middleware
from ddtrace.constants import USER_KEEP
from ddtrace.ext import http
from ddtrace.ext import net
from ddtrace.internal import core
from ddtrace.internal.native import ConnectionFailedError
from ddtrace.internal.native import HttpClientError
from ddtrace.internal.native import HttpIoError
from ddtrace.internal.native import InvalidConfigError
from ddtrace.internal.native import TimedOutError
from ddtrace.internal.settings._agent import config as agent_config
from tests.aiguard.utils import find_ai_guard_span
from tests.aiguard.utils import mock_evaluate_policies_response
from tests.aiguard.utils import mock_evaluate_response


EXECUTE_REQUEST = "ddtrace.aiguard._api_client.AIGuardClient._execute_request"
ADD_COUNT_METRIC = "ddtrace.internal.telemetry.telemetry_writer.add_count_metric"
TARGET = MCPPolicyTarget(transport="sse", name="atlassian", url="https://mcp.example.com")
# TARGET as the request sends it.
SENT_TARGET = {
    "type": "mcp_server",
    "mcp_server": {
        "operation": "connect",
        "managed_by": "client",
        "name": "atlassian",
        "url": "https://mcp.example.com",
        "transport": "sse",
    },
}
AUTO = (("source", AI_GUARD.SOURCE_AUTO), ("integration", AI_GUARD.INTEGRATION_OPENAI_AGENTS))
SDK = (("source", AI_GUARD.SOURCE_SDK), ("integration", AI_GUARD.INTEGRATION_NONE))
# The requests metric ends with the endpoint of the request.
POLICY_TYPE = (("type", AI_GUARD.REQUEST_TYPE_POLICY),)
META = {"service": config.service, "env": config.env}
# A valid top-level verdict, for the responses whose results are malformed.
_ALLOWED = {"action": "ALLOW", "is_blocking_enabled": True}


def _response(status=200, body=None, json_error=None):
    response = Mock()
    response.status = status
    if json_error is not None:
        response.get_json.side_effect = json_error
    else:
        response.get_json.return_value = body
    return _TransportResponse(response)


def _results(*results, **attributes):
    return _response(body={"data": {"attributes": {**attributes, "results": list(results)}}})


def _decision(evaluation):
    return evaluation.action, evaluation._get_policies_reason_str()


def _metrics(add_count_metric, metric):
    return [args[3] for args, _ in add_count_metric.call_args_list if args[1] == metric]


def _evaluate_auto(client):
    return client._evaluate_policies(
        TARGET, Options(block=True), source=AI_GUARD.SOURCE_AUTO, integration=AI_GUARD.INTEGRATION_OPENAI_AGENTS
    )


@patch(EXECUTE_REQUEST)
def test_request_is_the_rfc_payload_sent_to_the_policies_endpoint(mock_execute_request, ai_guard_client):
    mock_execute_request.return_value = mock_evaluate_policies_response("ALLOW")

    ai_guard_client._evaluate_policies(TARGET)

    # One target per request and the meta of evaluate with the default profile; never the /evaluate endpoint.
    mock_execute_request.assert_called_once_with(
        "https://api.example.com/ai-guard/policies/evaluate",
        {"data": {"attributes": {"targets": [SENT_TARGET], "meta": {**META, "profile": "custom_agents"}}}},
    )
    # Only this request has the profile: evaluate keeps sending its meta without it.
    mock_execute_request.return_value = mock_evaluate_response("ALLOW")
    ai_guard_client.evaluate([{"role": "user", "content": "hello"}])
    assert mock_execute_request.call_args.args[1]["data"]["attributes"]["meta"] == META


@pytest.mark.parametrize(
    "target,expected",
    [
        pytest.param(
            MCPPolicyTarget(transport="stdio", command="uvx", args=["mcp-server-fetch"]),
            {
                "operation": "connect",
                "managed_by": "client",
                "transport": "stdio",
                "command": "uvx",
                "args": ["mcp-server-fetch"],
            },
            id="local server",
        ),
        pytest.param(
            MCPPolicyTarget(transport="unknown", name="docs", managed_by="provider"),
            {"operation": "connect", "managed_by": "provider", "transport": "unknown", "name": "docs"},
            id="provider-managed server",
        ),
    ],
)
@patch(EXECUTE_REQUEST)
def test_mcp_target_sends_the_fields_that_are_set(mock_execute_request, ai_guard_client, target, expected):
    mock_execute_request.return_value = mock_evaluate_policies_response("ALLOW")

    ai_guard_client._evaluate_policies(target)

    attributes = mock_execute_request.call_args.args[1]["data"]["attributes"]
    assert attributes["targets"] == [{"type": "mcp_server", "mcp_server": expected}]


@pytest.mark.parametrize(
    "response,blocked",
    [
        pytest.param(
            _results(
                {"action": "DENY", "reason": "MCP server denied by policy"},
                action="DENY",
                is_blocking_enabled=True,
            ),
            True,
            id="top-level setting",
        ),
        pytest.param(
            _results(
                {"action": "DENY", "reason": "MCP server denied by policy", "is_blocking_enabled": True},
                action="DENY",
            ),
            False,
            id="setting inside the result",
        ),
    ],
)
@patch(EXECUTE_REQUEST)
def test_blocking_setting_is_read_from_the_top_level(mock_execute_request, ai_guard_client, response, blocked):
    mock_execute_request.return_value = response

    if blocked:
        with pytest.raises(AIGuardAbortError) as exc_info:
            ai_guard_client._evaluate_policies(TARGET, Options(block=True))
        assert (exc_info.value.action, exc_info.value.reason) == ("DENY", "MCP server denied by policy")
    else:
        evaluation = ai_guard_client._evaluate_policies(TARGET, Options(block=True))
        assert _decision(evaluation) == ("DENY", "MCP server denied by policy")


@pytest.mark.parametrize(
    "global_action,result_action,blocked",
    [
        pytest.param("DENY", "ALLOW", True, id="global deny"),
        pytest.param("ALLOW", "DENY", False, id="global allow"),
    ],
)
@patch(EXECUTE_REQUEST)
def test_global_action_decides_not_the_result(
    mock_execute_request, ai_guard_client, test_spans, global_action, result_action, blocked
):
    """The backend combines the results into the global action, so the tracer never reads a result to decide."""
    mock_execute_request.return_value = _results(
        {"action": result_action}, action=global_action, is_blocking_enabled=True
    )

    if blocked:
        with pytest.raises(AIGuardAbortError) as exc_info:
            ai_guard_client._evaluate_policies(TARGET, Options(block=True))
        assert exc_info.value.action == global_action
    else:
        assert ai_guard_client._evaluate_policies(TARGET, Options(block=True)).action == global_action
    assert find_ai_guard_span(test_spans).get_tag(AI_GUARD.ACTION_TAG) == global_action


@pytest.mark.parametrize(
    "action,remote_block,local_block,blocked",
    [
        ("ALLOW", True, True, False),
        ("DENY", True, True, True),
        ("ABORT", True, True, True),
        ("DENY", False, True, False),
        ("ABORT", True, False, False),
    ],
)
@patch(ADD_COUNT_METRIC)
@patch(EXECUTE_REQUEST)
def test_block_needs_the_remote_and_the_local_settings(
    mock_execute_request, add_count_metric, ai_guard_client, test_spans, action, remote_block, local_block, blocked
):
    mock_execute_request.return_value = mock_evaluate_policies_response(action, reason="By policy", block=remote_block)

    if blocked:
        with pytest.raises(AIGuardAbortError) as exc_info:
            ai_guard_client._evaluate_policies(TARGET, Options(block=local_block))
        assert (exc_info.value.action, exc_info.value.reason) == (action, "By policy")
    else:
        evaluation = ai_guard_client._evaluate_policies(TARGET, Options(block=local_block))
        assert _decision(evaluation) == (action, "By policy")

    span = find_ai_guard_span(test_spans)
    assert span.get_tag(AI_GUARD.ACTION_TAG) == action
    assert span.get_tag(AI_GUARD.BLOCKED_TAG) == ("true" if blocked else None)
    block_tag = "true" if blocked else "false"
    # Like evaluate, without the redacted tag: a policy evaluation never redacts.
    assert _metrics(add_count_metric, AI_GUARD.REQUESTS_METRIC) == [
        (("action", action), ("block", block_tag), ("error", "false"), ("skipped", "false")) + SDK + POLICY_TYPE
    ]
    assert _metrics(add_count_metric, AI_GUARD.ERROR_METRIC) == []


@patch(EXECUTE_REQUEST)
def test_missing_remote_blocking_setting_does_not_block(mock_execute_request, ai_guard_client):
    mock_execute_request.return_value = _results({"action": "DENY"}, action="DENY")

    assert ai_guard_client._evaluate_policies(TARGET).action == "DENY"


@patch(EXECUTE_REQUEST)
def test_span_identifies_the_connection_evaluation(mock_execute_request, ai_guard_client, tracer, test_spans):
    args = ["mcp-server-fetch"]
    target = MCPPolicyTarget(transport="stdio", command="uvx", args=args)
    mock_execute_request.return_value = mock_evaluate_policies_response(
        "DENY", reason="MCP server denied by policy", policy={"id": "policy_123", "version": "42"}
    )

    with tracer.trace("agent"):
        with pytest.raises(AIGuardAbortError):
            ai_guard_client._evaluate_policies(
                target, Options(block=True), source=AI_GUARD.SOURCE_AUTO, integration=AI_GUARD.INTEGRATION_OPENAI_AGENTS
            )
    args.append("changed after the evaluation")

    (span,) = [span for span in test_spans.spans if span.name == AI_GUARD.RESOURCE_TYPE]
    assert {key: value for key, value in span.get_tags().items() if key.startswith("ai_guard.")} == {
        AI_GUARD.TARGET_TAG: "mcp_server",
        AI_GUARD.REQUESTS_TYPE: "policy",
        AI_GUARD.SOURCE_TAG: "auto",
        AI_GUARD.INTEGRATION_TAG: "openai_agents",
        AI_GUARD.ACTION_TAG: "DENY",
        AI_GUARD.REASON_TAG: "MCP server denied by policy",
        AI_GUARD.BLOCKED_TAG: "true",
        AI_GUARD.POLICY_ID_TAG: "policy_123",
        AI_GUARD.POLICY_VERSION_TAG: "42",
    }
    # The meta-struct reports the target as sent, not as changed later.
    assert span._get_struct_tag(AI_GUARD.STRUCT) == {
        "targets": [
            {
                "type": "mcp_server",
                "mcp_server": {
                    "operation": "connect",
                    "managed_by": "client",
                    "transport": "stdio",
                    "command": "uvx",
                    "args": ["mcp-server-fetch"],
                },
            }
        ]
    }


@pytest.mark.parametrize(
    "policy,expected",
    [
        pytest.param({"id": "policy_123", "version": "42"}, {"id": "policy_123", "version": "42"}, id="strings"),
        pytest.param({"id": 123, "version": 7}, {"id": "123", "version": "7"}, id="integers"),
        pytest.param({"id": "policy_123"}, {"id": "policy_123"}, id="id only"),
        pytest.param({"id": True, "version": None, "extra": "x"}, None, id="other types"),
        pytest.param({"id": "", "version": ""}, None, id="empty strings"),
        pytest.param({"id": 0, "version": ""}, {"id": "0"}, id="integer zero"),
        pytest.param({"id": {"nested": 1}, "version": 4.2}, None, id="objects and floats"),
        pytest.param("policy_123", None, id="not an object"),
        pytest.param(None, None, id="absent"),
    ],
)
@patch(EXECUTE_REQUEST)
def test_policy_is_reported_when_the_service_identifies_it(
    mock_execute_request, ai_guard_client, test_spans, policy, expected
):
    mock_execute_request.return_value = _results({"action": "ALLOW", "policy": policy}, action="ALLOW")

    evaluation = ai_guard_client._evaluate_policies(TARGET)

    expected = expected or {}
    assert [(policy.id, policy.version) for policy in evaluation.policies] == [
        (expected.get("id"), expected.get("version"))
    ]
    span = find_ai_guard_span(test_spans)
    assert span.get_tag(AI_GUARD.POLICY_ID_TAG) == expected.get("id")
    assert span.get_tag(AI_GUARD.POLICY_VERSION_TAG) == expected.get("version")


@pytest.mark.parametrize(
    "transport_error,error_type",
    [
        (ConnectionFailedError("refused"), AI_GUARD.ERROR_CONNECTION),
        (TimedOutError("too slow"), AI_GUARD.ERROR_TIMEOUT),
        (InvalidConfigError("bad url"), AI_GUARD.ERROR_INVALID_CONFIG),
        (HttpIoError("broken pipe"), AI_GUARD.ERROR_NETWORK),
        (HttpClientError("something else"), AI_GUARD.ERROR_CLIENT),
        (ValueError("bug in our code"), AI_GUARD.ERROR_INTERNAL),
    ],
)
@patch(ADD_COUNT_METRIC)
@patch(EXECUTE_REQUEST)
def test_transport_failures_are_classified_as_in_evaluate(
    mock_execute_request, add_count_metric, ai_guard_client, test_spans, transport_error, error_type
):
    mock_execute_request.side_effect = transport_error

    with pytest.raises(AIGuardClientError) as exc_info:
        _evaluate_auto(ai_guard_client)

    # Never chained, as in evaluate: the transport failure can quote the endpoint.
    assert exc_info.value.__cause__ is None and exc_info.value.__context__ is None
    assert _metrics(add_count_metric, AI_GUARD.REQUESTS_METRIC) == [
        (("error", "true"), ("skipped", "false")) + AUTO + POLICY_TYPE
    ]
    assert _metrics(add_count_metric, AI_GUARD.ERROR_METRIC) == [(("type", error_type),) + AUTO]
    _assert_failed_span(test_spans)


@pytest.mark.parametrize(
    "response,error_type,http_status",
    [
        pytest.param(_response(500, {"errors": [{"title": "boom"}]}), AI_GUARD.ERROR_BAD_STATUS, "500", id="500"),
        pytest.param(_response(503, None), AI_GUARD.ERROR_BAD_STATUS, "503", id="503 without body"),
        pytest.param(_response(418, {}), AI_GUARD.ERROR_BAD_STATUS, AI_GUARD.STATUS_OTHER, id="undeclared status"),
        pytest.param(
            _response(502, json_error=ValueError("not json")), AI_GUARD.ERROR_BAD_STATUS, "502", id="502 not json"
        ),
        pytest.param(
            _response(200, json_error=ValueError("not json")), AI_GUARD.ERROR_BAD_RESPONSE, None, id="not json"
        ),
        pytest.param(_response(200, {"unexpected": "body"}), AI_GUARD.ERROR_BAD_RESPONSE, None, id="no attributes"),
        pytest.param(_response(200, ["not", "an", "object"]), AI_GUARD.ERROR_BAD_RESPONSE, None, id="body list"),
        pytest.param(
            _response(200, {"data": {"attributes": "DENY"}}),
            AI_GUARD.ERROR_BAD_RESPONSE,
            None,
            id="attributes not an object",
        ),
        pytest.param(
            _results({"action": "DENY"}, action="GO_TO_SLEEP"), AI_GUARD.ERROR_BAD_RESPONSE, None, id="bad action"
        ),
        pytest.param(
            _results({"action": "DENY"}, action=["DENY"]), AI_GUARD.ERROR_BAD_RESPONSE, None, id="list action"
        ),
        # The action of the result does not stand in for a missing global action.
        pytest.param(_results({"action": "DENY"}), AI_GUARD.ERROR_BAD_RESPONSE, None, id="no global action"),
    ],
)
@patch(ADD_COUNT_METRIC)
@patch(EXECUTE_REQUEST)
def test_failed_evaluations_are_never_reported_as_allow(
    mock_execute_request, add_count_metric, ai_guard_client, test_spans, response, error_type, http_status
):
    mock_execute_request.return_value = response

    with pytest.raises(AIGuardClientError):
        _evaluate_auto(ai_guard_client)

    assert _metrics(add_count_metric, AI_GUARD.REQUESTS_METRIC) == [
        (("error", "true"), ("skipped", "false")) + AUTO + POLICY_TYPE
    ]
    extra = (("http_status", http_status),) if http_status else ()
    assert _metrics(add_count_metric, AI_GUARD.ERROR_METRIC) == [(("type", error_type),) + AUTO + extra]
    _assert_failed_span(test_spans)


def _assert_failed_span(test_spans):
    span = find_ai_guard_span(test_spans)
    assert span.error == 1
    assert span.get_tag(AI_GUARD.TARGET_TAG) == "mcp_server"
    for tag in (AI_GUARD.ACTION_TAG, AI_GUARD.REASON_TAG, AI_GUARD.BLOCKED_TAG):
        assert span.get_tag(tag) is None


@patch(EXECUTE_REQUEST)
def test_transport_failure_does_not_report_the_endpoint(mock_execute_request, ai_guard_client):
    mock_execute_request.side_effect = ConnectionFailedError(
        f"cannot reach {ai_guard_client._endpoint}/policies/evaluate"
    )

    with pytest.raises(AIGuardClientError) as exc_info:
        ai_guard_client._evaluate_policies(TARGET)

    assert ai_guard_client._endpoint not in str(exc_info.value)
    assert "<endpoint>" in str(exc_info.value)


@patch(EXECUTE_REQUEST)
def test_malformed_verdict_error_does_not_quote_the_response(mock_execute_request, ai_guard_client):
    # Results carry free-form reasons, which must not reach span errors and logs through the message.
    mock_execute_request.return_value = _results({"action": "DENY", "reason": "do not quote me"})

    with pytest.raises(AIGuardClientError) as exc_info:
        ai_guard_client._evaluate_policies(TARGET)

    assert "do not quote me" not in str(exc_info.value)


@pytest.mark.parametrize(
    "response,action",
    [
        pytest.param(_response(200, {"data": {"attributes": _ALLOWED}}), "ALLOW", id="no results"),
        pytest.param(_results(**_ALLOWED), "ALLOW", id="empty results"),
        pytest.param(
            _response(200, {"data": {"attributes": {**_ALLOWED, "results": {"action": "DENY"}}}}),
            "ALLOW",
            id="results not a list",
        ),
        pytest.param(_results("not a result", **_ALLOWED), "ALLOW", id="result not an object"),
        pytest.param(_results({"action": "UNKNOWN"}, **_ALLOWED), "ALLOW", id="unknown result action"),
        pytest.param(_results(action="DENY", is_blocking_enabled=False), "DENY", id="deny without results"),
    ],
)
@patch(EXECUTE_REQUEST)
def test_the_results_never_change_the_decision(mock_execute_request, ai_guard_client, response, action):
    """The global action decides alone: the results only describe the policies, so they cannot fail it."""
    mock_execute_request.return_value = response

    evaluation = ai_guard_client._evaluate_policies(TARGET)

    assert evaluation.action == action


@patch(EXECUTE_REQUEST)
def test_every_policy_is_reported(mock_execute_request, ai_guard_client, test_spans):
    mock_execute_request.return_value = _results(
        {"action": "DENY", "reason": "Unknown server", "policy": {"id": "policy_1", "version": "3"}},
        {"action": "DENY", "reason": "", "policy": {"id": "policy_2"}},
        {"action": "ALLOW", "reason": "Trusted host", "policy": {"id": "policy_3", "version": 7}},
        action="DENY",
        is_blocking_enabled=True,
    )

    with pytest.raises(AIGuardAbortError) as exc_info:
        ai_guard_client._evaluate_policies(TARGET, Options(block=True))

    # A policy without a reason adds nothing to the joined reasons.
    assert exc_info.value.reason == "Unknown server, Trusted host"
    span = find_ai_guard_span(test_spans)
    assert span.get_tag(AI_GUARD.REASON_TAG) == "Unknown server, Trusted host"
    assert span.get_tag(AI_GUARD.POLICY_ID_TAG) == "policy_1,policy_2,policy_3"
    assert span.get_tag(AI_GUARD.POLICY_VERSION_TAG) == "3,7"


@patch(EXECUTE_REQUEST)
def test_failures_log_at_debug_only(mock_execute_request, ai_guard_client, caplog):
    mock_execute_request.side_effect = ConnectionFailedError("refused")

    with caplog.at_level("DEBUG", logger="ddtrace"):
        with pytest.raises(AIGuardClientError):
            ai_guard_client._evaluate_policies(TARGET)

    assert f"AI Guard policy evaluation failed ({AI_GUARD.ERROR_CONNECTION})" in caplog.text
    aiguard_records = [record for record in caplog.records if record.name.startswith("ddtrace.aiguard")]
    assert aiguard_records and all(record.levelno == logging.DEBUG for record in aiguard_records)


@patch(EXECUTE_REQUEST)
def test_root_span_is_kept_and_marked(mock_execute_request, ai_guard_client, tracer, test_spans):
    mock_execute_request.return_value = mock_evaluate_policies_response("ALLOW")

    with tracer.trace("agent") as root_span:
        ai_guard_client._evaluate_policies(TARGET)

    assert root_span.context.sampling_priority == USER_KEEP
    assert root_span.get_tag(AI_GUARD.EVENT_TAG) == "true"


@patch(EXECUTE_REQUEST)
def test_request_tags_reach_the_root_and_ai_guard_spans(mock_execute_request, ai_guard_client, tracer, test_spans):
    mock_execute_request.return_value = mock_evaluate_policies_response("DENY")

    with core.context_with_data("test.request"):
        with tracer.trace("web.request") as root_span:
            root_span.set_tag("http.useragent", "test-agent/1.0")
            core.set_item(AI_GUARD.CLIENT_IP_CORE_KEY, ("8.8.8.8", "10.0.0.1"))
            with pytest.raises(AIGuardAbortError):
                ai_guard_client._evaluate_policies(TARGET)
            # The stashed IPs are used once, so a later evaluation cannot inherit them.
            assert core.find_item(AI_GUARD.CLIENT_IP_CORE_KEY) is None

    assert root_span.get_tag(http.CLIENT_IP) == "8.8.8.8"
    assert root_span.get_tag(net.CLIENT_IP) == "10.0.0.1"
    (span,) = [span for span in test_spans.spans if span.name == AI_GUARD.RESOURCE_TYPE]
    assert span.get_tag(f"{AI_GUARD.TAG}.http.useragent") == "test-agent/1.0"


@pytest.mark.parametrize("flag", ["false", "true", 1, None])
@patch(ADD_COUNT_METRIC)
@patch(EXECUTE_REQUEST)
def test_non_boolean_blocking_flag_is_a_bad_response(
    mock_execute_request, add_count_metric, ai_guard_client, test_spans, flag
):
    mock_execute_request.return_value = _results({"action": "DENY"}, action="DENY", is_blocking_enabled=flag)

    with pytest.raises(AIGuardClientError, match="non-boolean is_blocking_enabled"):
        ai_guard_client._evaluate_policies(TARGET)

    (span,) = [span for span in test_spans.spans if span.name == AI_GUARD.RESOURCE_TYPE]
    assert span.get_tag(AI_GUARD.ACTION_TAG) is None
    assert span.get_tag(AI_GUARD.BLOCKED_TAG) is None
    error_metrics = [c.args for c in add_count_metric.call_args_list if c.args[1] == AI_GUARD.ERROR_METRIC]
    assert [dict(args[3])["type"] for args in error_metrics] == [AI_GUARD.ERROR_BAD_RESPONSE]


@patch(EXECUTE_REQUEST)
def test_without_a_tracer_nothing_is_sent(mock_execute_request, ai_guard_client):
    with patch("ddtrace.aiguard._api_client.core") as core_mock:
        core_mock.root.get_item.return_value = None
        with pytest.raises(AIGuardClientError, match="requires the global tracer"):
            ai_guard_client._evaluate_policies(TARGET)

    mock_execute_request.assert_not_called()


class _Recorder(AIGuardMiddleware):
    def __init__(self):
        self.calls = []

    def should_evaluate(self, context):
        self.calls.append("should_evaluate")
        return False

    def pre_evaluate(self, context):
        self.calls.append("pre_evaluate")

    def post_evaluate(self, context):
        self.calls.append("post_evaluate")


@patch(EXECUTE_REQUEST)
def test_middlewares_do_not_run_for_policy_evaluations(mock_execute_request, ai_guard_client):
    """The middleware contract is about messages, so a policy evaluation does not call the hooks."""
    mock_execute_request.return_value = mock_evaluate_policies_response("DENY", block=True)
    recorder = _Recorder()
    register_middleware(recorder)
    try:
        with pytest.raises(AIGuardAbortError):
            ai_guard_client._evaluate_policies(TARGET)
    finally:
        middleware._MIDDLEWARES.remove(recorder)

    assert recorder.calls == []
    mock_execute_request.assert_called_once()


def _agent_response(status, body, headers=None):
    response = Mock(status=status, read=lambda: body)
    response.getheader = lambda name: (headers or {}).get(name)
    return response


@pytest.fixture
def agent_connection():
    with patch("ddtrace.aiguard._api_client.HTTPConnection") as connection:
        yield connection


def test_agent_path_sends_policies_to_the_proxy_route(agent_connection, tracer):
    agent_connection.return_value.getresponse.return_value = _agent_response(
        200, b'{"data": {"attributes": {"action": "ALLOW", "results": [{"action": "ALLOW"}]}}}'
    )
    client = AIGuardClient(transport=_AgentTransport(base_url="http://agent:8126"))

    assert client._evaluate_policies(TARGET).action == "ALLOW"

    agent_connection.assert_called_once()
    assert agent_connection.call_args.args[0] == "http://agent:8126"
    method, path, body, headers = agent_connection.return_value.request.call_args.args
    assert (method, path) == ("POST", "/ai_guard/proxy/api/v2/ai-guard/policies/evaluate")
    # The encoder writes an object that it does not know as a string, so the target must reach it as a dict.
    assert json.loads(body)["data"]["attributes"]["targets"] == [SENT_TARGET]
    assert "DD-API-KEY" not in headers
    assert "DD-APPLICATION-KEY" not in headers


def test_agent_path_without_a_route_sends_nothing(agent_connection, tracer):
    client = AIGuardClient(transport=_AgentTransport())
    with (
        patch("ddtrace.internal.agent.info", return_value={"endpoints": []}),
        patch.object(agent_config, "trace_agent_url", "http://agent:8126"),
        pytest.raises(AIGuardClientError, match="does not advertise"),
    ):
        client._evaluate_policies(TARGET)

    agent_connection.assert_not_called()
    _agent_route.reset()


@pytest.mark.parametrize("status", [401, 403])
def test_agent_path_credential_errors_name_the_agent(agent_connection, tracer, status):
    agent_connection.return_value.getresponse.return_value = _agent_response(
        status, b'{"errors": ["forbidden"]}', {AI_GUARD.AGENT_VERSION_HEADER: "7.79.0"}
    )
    client = AIGuardClient(transport=_AgentTransport(base_url="http://agent:8126"))

    with pytest.raises(AIGuardClientError, match="Agent's credentials") as raised:
        client._evaluate_policies(TARGET)

    assert raised.value.status == status
