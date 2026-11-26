from unittest import mock

import pytest

from ddtrace.appsec._contrib.httpx import subscribers
from ddtrace.contrib._events.http_client import HttpClientRequestEvent
from ddtrace.internal import core


def _request_context(response, analyze_body):
    event = HttpClientRequestEvent(
        http_operation="http.request",
        service=None,
        component="httpx",
        integration_config={},
        request_method="GET",
        request_headers={},
        request_url="https://example.test/",
        query="",
    )
    event.set_response(response)
    ctx = core.ExecutionContext(event.event_name, event=event)
    ctx.set_item(subscribers.APPSEC_SSRF_ANALYZE_BODY_KEY, analyze_body)
    return ctx


@pytest.mark.parametrize("analyze_body", [False, True])
def test_response_body_is_parsed_only_when_analysis_is_selected(analyze_body):
    response = mock.Mock(status_code=200, reason="OK", headers={})
    response.json.return_value = {"response": "body"}
    ctx = _request_context(response, analyze_body)

    with (
        mock.patch.object(subscribers, "get_rasp_capability", return_value=True),
        mock.patch.object(subscribers, "call_waf_callback") as call_waf_callback,
    ):
        subscribers.AppSecHttpxRequestContextSubscriber.on_ended(ctx, (None, None, None))

    assert response.json.call_count == int(analyze_body)
    addresses = call_waf_callback.call_args.args[0]
    if analyze_body:
        assert addresses["DOWN_RES_BODY"] == {"response": "body"}
    else:
        assert "DOWN_RES_BODY" not in addresses


def test_final_response_header_names_are_lowercased():
    response = mock.Mock(status_code=200, reason="OK", headers={"Content-Type": "application/json", "X-Custom": "v"})
    ctx = _request_context(response, analyze_body=False)

    with (
        mock.patch.object(subscribers, "get_rasp_capability", return_value=True),
        mock.patch.object(subscribers, "call_waf_callback") as call_waf_callback,
    ):
        subscribers.AppSecHttpxRequestContextSubscriber.on_ended(ctx, (None, None, None))

    addresses = call_waf_callback.call_args.args[0]
    assert addresses["DOWN_RES_HEADERS"] == {"content-type": "application/json", "x-custom": "v"}


def _send_context(request_headers, response_headers=None, status_code=None):
    event = mock.Mock(
        request_url="https://example.test/",
        request_method="GET",
        request_headers=request_headers,
        request_body=None,
        response_headers=response_headers,
        response_status_code=status_code,
    )
    ctx = mock.Mock(event=event)
    ctx.find_item.return_value = False
    return ctx


def test_request_header_names_are_lowercased():
    ctx = _send_context({"X-Request-Header": "request", "Content-Type": "text/plain"})

    with (
        mock.patch.object(subscribers, "get_rasp_capability", return_value=True),
        mock.patch.object(subscribers, "_get_asm_context", return_value=mock.Mock(downstream_requests=0)),
        mock.patch.object(subscribers, "get_blocked", return_value=None),
        mock.patch.object(subscribers, "call_waf_callback") as call_waf_callback,
    ):
        subscribers.AppSecHttpxSingleRequestContextSubscriber.on_started(ctx)

    addresses = call_waf_callback.call_args.args[0]
    assert addresses["DOWN_REQ_HEADERS"] == {"x-request-header": "request", "content-type": "text/plain"}


def test_redirect_response_header_names_are_lowercased():
    ctx = _send_context({}, response_headers={"Location": "/target", "Content-Length": "0"}, status_code=302)

    with (
        mock.patch.object(subscribers, "get_rasp_capability", return_value=True),
        mock.patch.object(subscribers, "call_waf_callback") as call_waf_callback,
    ):
        subscribers.AppSecHttpxSingleRequestContextSubscriber.on_ended(ctx, (None, None, None))

    call_waf_callback.assert_called_once_with(
        {"DOWN_RES_STATUS": "302", "DOWN_RES_HEADERS": {"location": "/target", "content-length": "0"}},
        rule_type=subscribers.EXPLOIT_PREVENTION.TYPE.SSRF_RES,
    )
