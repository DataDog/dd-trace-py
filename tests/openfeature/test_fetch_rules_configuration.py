import base64
import json
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import pytest

from ddtrace.internal.openfeature import _fetch_rules
from ddtrace.openfeature import ConfigurationFetchError
from ddtrace.openfeature import fetch_rules_configuration


@pytest.fixture
def transport(monkeypatch):
    wire = json.loads((Path(__file__).parent / "fixtures" / "portable-rules.json").read_text())["initial"]
    response = Mock(status_code=200)
    response.header.side_effect = lambda name: {"content-type": "application/protobuf", "etag": "fixture-etag"}.get(
        name
    )
    response.body.return_value = base64.b64decode(wire["rules"]["response"])
    client = Mock()
    client.return_value.get.return_value = response
    monkeypatch.setattr(_fetch_rules, "HTTPClient", client)
    return client, response


@pytest.mark.parametrize(
    "channel, credential, header",
    [
        ("server", {"api_key": "private-key"}, "dd-api-key"),
        ("client", {"client_token": "private-token"}, "dd-client-token"),
    ],
)
def test_fetch_channels_and_retrieval_metadata(transport, channel, credential, header):
    client, _ = transport
    config = fetch_rules_configuration(env="production", distribution_channel=channel, **credential)
    assert config.rules is not None
    assert config.rules.etag == "fixture-etag"
    assert config.rules.fetched_at > 0
    assert client.call_args.args == ("https://ufc-" + channel + ".ff-cdn.datadoghq.com",)
    assert client.call_args.kwargs["max_retries"] == 0
    path = client.return_value.get.call_args.args[0]
    assert parse_qs(urlsplit(path).query) == {"dd_env": ["production"]}
    headers = dict(client.return_value.get.call_args.kwargs["headers"])
    assert headers[header] == next(iter(credential.values()))
    assert ("dd-client-token" if channel == "server" else "dd-api-key") not in headers


def test_selection_is_trimmed_deduplicated_and_sorted(transport):
    client, _ = transport
    fetch_rules_configuration(
        env="prod", api_key="key", flag_selection={"tags": [" b", "a", "a", "\u0085a"], "key_patterns": ["checkout-*"]}
    )
    query = parse_qs(urlsplit(client.return_value.get.call_args.args[0]).query)
    assert query["selected_flag_tags"] == ["a", "b"]
    assert query["selected_flag_key_patterns"] == ["checkout-*"]


def test_selection_url_overflow_drops_the_entire_selection(transport):
    client, _ = transport
    logger = Mock()
    values = [str(index).zfill(2) + "x" * 198 for index in range(31)]
    fetch_rules_configuration(
        env="prod", api_key="key", flag_selection={"tags": values, "key_patterns": values}, logger=logger
    )
    assert parse_qs(urlsplit(client.return_value.get.call_args.args[0]).query) == {"dd_env": ["prod"]}
    logger.warning.assert_called_once()
    assert logger.warning.call_args.args[1] == "url_too_long"


def test_application_logger_errors_are_not_suppressed(transport):
    client, _ = transport
    logger = Mock()
    logger.warning.side_effect = RuntimeError("application logger failed")
    with pytest.raises(RuntimeError, match="application logger failed"):
        fetch_rules_configuration(env="prod", api_key="key", flag_selection={"tags": "invalid"}, logger=logger)
    client.assert_not_called()


@pytest.mark.parametrize(
    "selection",
    [{"tags": "private"}, {"tags": ["x" * 201]}, {"tags": [str(n) for n in range(32)]}, {"tags": ["\ud800"]}],
)
def test_invalid_selection_is_dropped_with_diagnostics(transport, selection):
    client, _ = transport
    logger = Mock()
    fetch_rules_configuration(env="prod", api_key="key", flag_selection=selection, logger=logger)
    assert parse_qs(urlsplit(client.return_value.get.call_args.args[0]).query) == {"dd_env": ["prod"]}
    logger.warning.assert_called_once()


@pytest.mark.parametrize(
    "options",
    [
        {"api_key": ""},
        {"api_key": "private\r\nkey"},
        {"api_key": "key", "client_token": "token"},
        {"api_key": "key", "site": "private.example.com"},
        {"api_key": "key", "timeout_ms": True},
    ],
)
def test_invalid_options_do_not_create_transport(transport, options):
    client, _ = transport
    with pytest.raises(ConfigurationFetchError) as raised:
        fetch_rules_configuration(env="prod", **options)
    assert raised.value.code == "invalid_options"
    assert "private" not in str(raised.value)
    client.assert_not_called()


@pytest.mark.parametrize("status", [301, 304, 403, 500])
def test_http_errors_do_not_follow_redirects_or_retry(transport, status):
    client, response = transport
    response.status_code = status
    with pytest.raises(ConfigurationFetchError) as raised:
        fetch_rules_configuration(env="prod", api_key="key")
    assert raised.value.code == "http"
    assert raised.value.status == status
    assert client.return_value.get.call_count == 1
    response.body.assert_not_called()


def test_transport_errors_do_not_retain_private_exception(transport):
    client, _ = transport
    client.return_value.get.side_effect = ValueError("private-key https://private.example.com")
    with pytest.raises(ConfigurationFetchError) as raised:
        fetch_rules_configuration(env="prod", api_key="key")
    assert raised.value.code == "transport"
    assert raised.value.__context__ is None
    assert "private" not in str(raised.value)


def test_timeout_is_distinct_and_carries_no_raw_exception(transport):
    client, _ = transport
    client.return_value.get.side_effect = _fetch_rules.TimedOutError("private transport detail")
    with pytest.raises(ConfigurationFetchError) as raised:
        fetch_rules_configuration(env="prod", api_key="key", timeout_ms=25)
    assert raised.value.code == "timeout"
    assert raised.value.__context__ is None
    assert client.call_args.kwargs["timeout_ms"] == 25


def test_fetched_at_is_captured_before_transport(transport, monkeypatch):
    client, response = transport
    monkeypatch.setattr(_fetch_rules.time, "time", lambda: 10)

    def complete(*args, **kwargs):
        monkeypatch.setattr(_fetch_rules.time, "time", lambda: 20)
        return response

    client.return_value.get.side_effect = complete
    result = fetch_rules_configuration(env="prod", api_key="key")
    assert result.rules.fetched_at == 10000


def test_server_ignored_selection_is_reported_without_echoing_header(transport):
    _, response = transport
    headers = {"content-type": "application/protobuf", "DD-Flag-Selection-Ignored": "private server detail"}
    response.header.side_effect = headers.get
    logger = Mock()
    result = fetch_rules_configuration(env="prod", api_key="key", flag_selection={"tags": ["checkout"]}, logger=logger)
    assert result.rules is not None
    assert "private" not in str(logger.warning.call_args)
    logger.warning.assert_called_once()


@pytest.mark.parametrize(
    "body,content_type,code",
    [
        (b"", "application/protobuf", "invalid_response"),
        (b"private", "text/html", "invalid_response"),
        (b"\x0a", "application/protobuf", "decode"),
    ],
)
def test_bad_response_is_sanitized(transport, body, content_type, code):
    _, response = transport
    response.body.return_value = body
    response.header.side_effect = lambda name: content_type if name == "content-type" else None
    with pytest.raises(ConfigurationFetchError) as raised:
        fetch_rules_configuration(env="prod", api_key="key")
    assert raised.value.code == code
    assert "private" not in str(raised.value)
