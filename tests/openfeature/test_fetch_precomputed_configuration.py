from datetime import datetime
import json
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs
from urllib.parse import urlsplit

from openfeature.evaluation_context import EvaluationContext
import pytest

from ddtrace.internal.native import TimedOutError
from ddtrace.internal.openfeature import _fetch_precomputed
from ddtrace.openfeature import ConfigurationFetchError
from ddtrace.openfeature import configuration_to_string
from ddtrace.openfeature import fetch_precomputed_configuration
from ddtrace.openfeature import get_precomputed_context


_WIRE = json.loads((Path(__file__).parent / "fixtures" / "portable-precomputed.json").read_text())
_CAPABILITY = "assignment-encoding-flag-key-256-v1"


def fingerprint(capabilities):
    return json.dumps({"version": 1, "sdk": {"name": "browser", "version": "2.4.0"}, "capabilities": capabilities})


@pytest.fixture
def transport(monkeypatch):
    headers = {"content-type": "application/vnd.api+json; charset=utf-8", "etag": "fixture-etag"}
    response = Mock(status_code=200)
    response.header.side_effect = lambda key: headers.get(key.lower())
    response.body.return_value = _WIRE["precomputed"]["response"].encode()
    client = Mock()
    client.return_value.post.return_value = response
    monkeypatch.setattr(_fetch_precomputed, "HTTPClient", client)
    return client, response, headers


def fetch(**kwargs):
    return fetch_precomputed_configuration(
        **{
            "distribution_channel": "client",
            "client_token": "private-token",
            "env": "production",
            "context": EvaluationContext(
                targeting_key="precomputed-user", attributes={"plan": "pro", "platform": "python"}
            ),
            **kwargs,
        }
    )


def test_request_contract_and_bound_response_metadata(transport):
    client, _, _ = transport
    config = fetch(application_id="application", client_fingerprint=fingerprint([_CAPABILITY, "private-unknown"]))
    assert client.call_args.args == ("https://preview.ff-cdn.datadoghq.com",)
    assert client.call_args.kwargs["max_retries"] == 0
    assert client.call_args.kwargs["timeout_ms"] == 5000
    call = client.return_value.post.call_args
    assert urlsplit(call.args[0]).path == "/precompute-assignments"
    assert parse_qs(urlsplit(call.args[0]).query) == {"dd_env": ["production"]}
    headers = dict(call.kwargs["headers"])
    assert headers["dd-client-token"] == "private-token"
    assert headers["dd-application-id"] == "application"
    assert "X-DD-FEATURE-FLAGS-CAPABILITIES" not in headers
    assert "dd-api-key" not in headers
    attributes = json.loads(call.kwargs["body"])["data"]["attributes"]
    assert attributes["subject"]["targeting_key"] == "precomputed-user"
    assert attributes["subject"]["targeting_attributes"]["plan"] == "pro"
    assert attributes["source"]["sdk_name"] == "python"
    assert "evaluation_options" not in attributes
    assert b"private" not in call.kwargs["body"]
    assert config.rules is None
    assert config.precomputed.etag == "fixture-etag"
    assert get_precomputed_context(config).targeting_key == "precomputed-user"


def test_input_context_is_detached_and_assignment_token_is_never_sent(transport):
    client, _, _ = transport
    context = EvaluationContext(
        targeting_key="user", attributes={"nested": {"values": [1, False]}, "dd_assignment_token": "private-token"}
    )
    response = client.return_value.post.return_value

    def mutate(*args, **kwargs):
        context.attributes["nested"]["values"].append("changed")
        return response

    client.return_value.post.side_effect = mutate
    config = fetch(context=context)
    assert get_precomputed_context(config).attributes == {"nested": {"values": [1, False]}}
    body = client.return_value.post.call_args.kwargs["body"]
    assert b"private-token" not in body
    assert b"dd_assignment_token" not in body
    assert "changed" not in configuration_to_string(config)


def test_fetched_at_is_captured_before_request_and_body(transport, monkeypatch):
    client, response, _ = transport
    clock = Mock(return_value=1)
    monkeypatch.setattr(_fetch_precomputed.time, "time", clock)

    def request(*args, **kwargs):
        clock.return_value = 2
        return response

    def body():
        clock.return_value = 3
        return _WIRE["precomputed"]["response"].encode()

    client.return_value.post.side_effect = request
    response.body.side_effect = body
    assert fetch().precomputed.fetched_at == 1000


@pytest.mark.parametrize(
    "selection, expected",
    [
        (
            {"tags": [" b", "a", "a"], "key_patterns": ["checkout-*"]},
            {"tags": ["a", "b"], "key_patterns": ["checkout-*"]},
        ),
        ({"tags": "private-invalid"}, None),
        ({"tags": [str(index) for index in range(32)]}, None),
    ],
)
def test_selection_and_diagnostics(transport, selection, expected):
    client, _, headers = transport
    headers["dd-flag-selection-ignored"] = "true"
    logger = Mock()
    fetch(flag_selection=selection, logger=logger)
    attributes = json.loads(client.return_value.post.call_args.kwargs["body"])["data"]["attributes"]
    assert attributes.get("flag_selection") == expected
    assert logger.warning.call_count == 1


@pytest.mark.parametrize(
    "options",
    [
        {"distribution_channel": "server"},
        {"api_key": "private-key"},
        {"client_token": "private\r\ntoken"},
        {"application_id": "\nprivate"},
        {"site": "private.example"},
        {"timeout_ms": True},
        {"timeout_ms": 0},
        {"env": ""},
        {"env": "\ud800"},
        {"client_fingerprint": "private-invalid"},
        {"client_fingerprint": fingerprint([1])},
        {"client_fingerprint": fingerprint("capability")},
        {"context": EvaluationContext(attributes={"date": datetime(2026, 1, 1)})},
        {"context": EvaluationContext(attributes={"number": float("inf")})},
        {"context": EvaluationContext(attributes={"nested": [9007199254740993]})},
        {"context": EvaluationContext(attributes={"targetingKey": "private-user"})},
        {"experimentation_opt_out_mode": "private-invalid"},
    ],
)
def test_invalid_options_make_no_request_and_do_not_leak_input(transport, options):
    client, _, _ = transport
    with pytest.raises(ConfigurationFetchError) as raised:
        fetch(**options)
    assert raised.value.code == "invalid_options"
    assert "private" not in str(raised.value)
    assert raised.value.__context__ is None
    client.assert_not_called()


@pytest.mark.parametrize("status", [202, 204, 301, 302, 307, 401, 403, 429, 500])
def test_http_errors_include_status_and_do_not_read_body(transport, status):
    _, response, _ = transport
    response.status_code = status
    with pytest.raises(ConfigurationFetchError) as raised:
        fetch()
    assert raised.value.code == "http"
    assert raised.value.status == status
    response.body.assert_not_called()


@pytest.mark.parametrize(
    "at_body, error, code",
    [
        (False, RuntimeError("private request"), "transport"),
        (True, RuntimeError("private body"), "transport"),
        (False, TimedOutError("private timeout"), "timeout"),
        (True, TimedOutError("private timeout"), "timeout"),
    ],
)
def test_request_and_body_failures_are_sanitized(transport, at_body, error, code):
    client, response, _ = transport
    (response.body if at_body else client.return_value.post).side_effect = error
    with pytest.raises(ConfigurationFetchError) as raised:
        fetch()
    assert raised.value.code == code
    assert "private" not in str(raised.value)
    assert raised.value.__context__ is None


@pytest.mark.parametrize(
    "body, content_type, code",
    [
        (b"private-not-json", "application/json", "decode"),
        (b"", "application/json", "decode"),
        (b"\xff", "application/json", "decode"),
        (b"{}", "application/json", "decode"),
        (b"private-html", "text/html", "invalid_response"),
    ],
)
def test_invalid_response_is_sanitized(transport, body, content_type, code):
    _, response, headers = transport
    response.body.return_value = body
    headers["content-type"] = content_type
    with pytest.raises(ConfigurationFetchError) as raised:
        fetch()
    assert raised.value.code == code
    assert "private" not in str(raised.value)


@pytest.mark.parametrize("advertised", [False, True])
def test_encoded_response_requires_target_support(transport, advertised):
    _, response, _ = transport
    data = json.loads(_WIRE["precomputed"]["response"])
    attributes = data["data"]["attributes"]
    attributes.update(obfuscated=True, obfuscation={"scheme": "flag-key-sha256-v1", "salt": "00" * 16}, flags={})
    response.body.return_value = json.dumps(data).encode()
    if advertised:
        assert fetch(client_fingerprint=fingerprint([_CAPABILITY])).precomputed is not None
    else:
        with pytest.raises(ConfigurationFetchError, match="not advertised"):
            fetch()


@pytest.mark.parametrize("mode", ["disabled", "immediate", "future_experiments_only"])
def test_opt_out_policy_is_sent_and_response_acknowledgement_is_required(transport, mode):
    client, response, _ = transport
    timestamp = "2026-01-01T00:00:00.123456789Z"
    context = EvaluationContext(targeting_key="user", attributes={"dd_experimentation_opt_out_at": timestamp})
    data = json.loads(_WIRE["precomputed"]["response"])
    if mode == "immediate":
        acknowledgement = {"experimentation_opt_out": True}
    elif mode == "future_experiments_only":
        acknowledgement = {
            "experimentation_opt_out_mode": mode,
            "dd_experimentation_opt_out_at": "2025-12-31T19:00:00.1234567890-05:00",
        }
    else:
        acknowledgement = {}
    data["data"]["attributes"]["evaluation_options"] = acknowledgement
    response.body.return_value = json.dumps(data).encode()
    assert fetch(context=context, experimentation_opt_out_mode=mode).precomputed is not None
    attributes = json.loads(client.return_value.post.call_args.kwargs["body"])["data"]["attributes"]
    assert attributes.get("evaluation_options") == (
        None if mode == "disabled" else {"experimentation_opt_out_mode": mode}
    )
    data["data"]["attributes"]["evaluation_options"] = {} if mode != "disabled" else {"experimentation_opt_out": True}
    response.body.return_value = json.dumps(data).encode()
    with pytest.raises(ConfigurationFetchError, match="acknowledge"):
        fetch(context=context, experimentation_opt_out_mode=mode)


def test_null_immediate_acknowledgement_is_not_treated_as_absent(transport):
    _, response, _ = transport
    data = json.loads(_WIRE["precomputed"]["response"])
    data["data"]["attributes"]["evaluation_options"] = {
        "experimentation_opt_out": True,
        "experimentation_opt_out_mode": None,
    }
    response.body.return_value = json.dumps(data).encode()
    with pytest.raises(ConfigurationFetchError, match="acknowledge"):
        fetch(
            context=EvaluationContext(attributes={"dd_experimentation_opt_out_at": "2026-01-01T00:00:00Z"}),
            experimentation_opt_out_mode="immediate",
        )


@pytest.mark.parametrize(
    "timestamp, acknowledgement",
    [
        ("0000-01-01T00:00:00Z", "0000-01-01T00:00:00Z"),
        ("0000-03-01T00:00:00.1234567899Z", "0000-02-29T19:00:00.123456789-05:00"),
        ("9999-12-31T23:59:59Z", "9999-12-31T23:59:59Z"),
    ],
)
def test_future_acknowledgement_uses_the_portable_timestamp_range(transport, timestamp, acknowledgement):
    _, response, _ = transport
    data = json.loads(_WIRE["precomputed"]["response"])
    data["data"]["attributes"]["evaluation_options"] = {
        "experimentation_opt_out_mode": "future_experiments_only",
        "dd_experimentation_opt_out_at": acknowledgement,
    }
    response.body.return_value = json.dumps(data).encode()
    assert (
        fetch(
            context=EvaluationContext(attributes={"dd_experimentation_opt_out_at": timestamp}),
            experimentation_opt_out_mode="future_experiments_only",
        ).precomputed
        is not None
    )


@pytest.mark.parametrize("timestamp", ["0000-01-01T00:00:00+00:01", "9999-12-31T23:59:59-00:01"])
def test_utc_normalization_cannot_escape_the_portable_year_range(transport, timestamp):
    client, _, _ = transport
    with pytest.raises(ConfigurationFetchError) as raised:
        fetch(
            context=EvaluationContext(attributes={"dd_experimentation_opt_out_at": timestamp}),
            experimentation_opt_out_mode="future_experiments_only",
        )
    assert raised.value.code == "invalid_options"
    client.assert_not_called()


def test_exact_binary64_context_integers_remain_supported(transport):
    config = fetch(context=EvaluationContext(attributes={"integer": 2**60}))
    assert get_precomputed_context(config).attributes == {"integer": 2**60}
