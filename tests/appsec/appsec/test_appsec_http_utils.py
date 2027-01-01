from http.client import parse_headers
from io import BytesIO

import pytest

from ddtrace.appsec import _http_utils
from ddtrace.appsec._asm_request_context import get_waf_address
from ddtrace.appsec._constants import SPAN_DATA_NAMES
from ddtrace.appsec._contrib import aws_lambda
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from tests.appsec.utils import asm_context


@pytest.mark.parametrize(
    "input_headers, expected",
    [
        ({"Host": "Example.COM"}, {"host": "Example.COM"}),
        (
            {"X-Custom-None": "", "Content-Type": "application/json", "X-Custom-Spacing ": " trim spaces  "},
            {"x-custom-none": "", "content-type": "application/json", "x-custom-spacing": "trim spaces"},
        ),
        (
            {"Content-Length": 42, "Multi-Value": ["one", "two"]},
            {"content-length": "42", "multi-value": "['one', 'two']"},
        ),
    ],
)
def test_normalize_headers(input_headers, expected):
    result = _http_utils.normalize_headers(input_headers)
    assert result == expected


@pytest.mark.parametrize(
    "headers, body, is_body_base64, expected_output",
    [
        # Body is None
        ({}, None, False, None),
        # Base64 encoded body - application/json
        (
            {"content-type": "application/json"},
            "eyJrZXkiOiAidmFsdWUifQ==",
            True,
            {"key": "value"},
        ),
        # Base64 decoding failure - application/json
        (
            {"content-type": "application/json"},
            "invalid_base64_string",
            True,
            None,
        ),
        # JSON content types
        ({"content-type": "application/json"}, '{"key": "value"}', False, {"key": "value"}),
        ({"content-type": "application/vnd.api+json"}, '{"key": "value"}', False, {"key": "value"}),
        ({"content-type": "text/json"}, '{"key": "value"}', False, {"key": "value"}),
        # Form urlencoded
        (
            {"content-type": "application/x-www-form-urlencoded"},
            "key=value&key2=value2",
            False,
            {"key": ["value"], "key2": ["value2"]},
        ),
        # XML content types
        ({"content-type": "application/xml"}, "<root><key>value</key></root>", False, {"root": {"key": "value"}}),
        ({"content-type": "text/xml"}, "<root><key>value</key></root>", False, {"root": {"key": "value"}}),
        # Text plain
        ({"content-type": "text/plain"}, "simple text body", False, None),
        # Unsupported content type
        ({"content-type": "application/octet-stream"}, "binary data", False, None),
        # No content type provided
        ({}, "some body", False, None),
        # Invalid JSON
        ({"content-type": "application/json"}, "not a valid json string", False, None),
        # Invalid XML
        ({"content-type": "application/xml"}, "<root><key>value</missing_key></root>", False, None),
        # Multipart form data
        (
            {"content-type": "multipart/form-data; boundary=boundary"},
            (
                "--boundary\r\n"
                'Content-Disposition: form-data; name="formPart"\r\n'
                "content-type: application/x-www-form-urlencoded\r\n"
                "\r\n"
                "key=value\r\n"
                "--boundary--"
            ),
            False,
            {"formPart": {"key": ["value"]}},  # Mocked return value for parse_form_multipart
        ),
        # Invalid base64 encoded body (decoding fails)
        (
            {"content-type": "application/xml"},
            "invalid_base64_and_invalid_xml",
            True,
            None,
        ),
        # content-type may legally carry parameters (e.g. charset)
        ({"content-type": "application/json; charset=utf-8"}, '{"key": "value"}', False, {"key": "value"}),
        ({"content-type": "application/json;charset=utf-8"}, '{"key": "value"}', False, {"key": "value"}),
        ({"content-type": "  application/json ; charset=utf-8 "}, '{"key": "value"}', False, {"key": "value"}),
        (
            {"content-type": "application/x-www-form-urlencoded; charset=utf-8"},
            "key=value",
            False,
            {"key": ["value"]},
        ),
        (
            {"content-type": "application/xml; charset=utf-8"},
            "<root><key>value</key></root>",
            False,
            {"root": {"key": "value"}},
        ),
    ],
)
def test_parse_http_body(headers, body, is_body_base64, expected_output, mocker):
    result = _http_utils.parse_http_body(headers, body, is_body_base64)
    assert result == expected_output


@pytest.mark.parametrize(
    "header, expected",
    [
        ("sessionid=abc123; csrftoken=xyz789", {"sessionid": "abc123", "csrftoken": "xyz789"}),
        ("", {}),
        ("session=abc; a@b=1", {"session": "abc", "a@b": "1"}),
        ("flag; session=abc", {"": "flag", "session": "abc"}),
        ('prefs={"theme":"dark"}; session=abc', {"prefs": '{"theme":"dark"}', "session": "abc"}),
        ("name=é; session=abc", {"name": "é", "session": "abc"}),
        ('quoted="a b\\073c"; session=abc', {"quoted": "a b;c", "session": "abc"}),
        ('open="abc; session=abc', {"open": '"abc', "session": "abc"}),
        ("a=1; a=2", {"a": ["1", "2"]}),
    ],
)
def test_parse_cookie_header(header, expected):
    assert _http_utils.parse_cookie_header(header) == expected


@pytest.mark.parametrize(
    "headers, multi_value_headers, expected",
    [
        ({"X-One": " 1 "}, None, {"x-one": "1"}),
        ({"X-One": "1", "X-Two": "2"}, {"X-One": ["1"], "X-Two": ["1", " 2 "]}, {"x-one": "1", "x-two": ["1", "2"]}),
        ({"X-Two": "1, 2"}, {"X-Two": ["1", "2"]}, {"x-two": ["1", "2"]}),
        ({"X-One": "1", "X-Two": "2"}, {"X-One": None, "X-Two": []}, {"x-one": "1", "x-two": "2"}),
        ({"Cookie": "a=1", "cookie": "b=2"}, None, {"cookie": ["a=1", "b=2"]}),
        ({"X-None": None}, {"X-Mixed": ["1", None]}, {"x-none": "None", "x-mixed": ["1", "None"]}),
    ],
)
def test_normalize_lambda_request_headers(headers, multi_value_headers, expected):
    assert _http_utils.normalize_lambda_request_headers(headers, multi_value_headers) == expected


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"CONTENT-TYPE": "application/json; charset=utf-8"}, "application/json; charset=utf-8"),
        ({b"Content-Type": b"application/json"}, "application/json"),
        (parse_headers(BytesIO(b"Content-Type: application/json\r\n\r\n")), "application/json"),
        ({"Accept": "application/json"}, None),
        (None, None),
    ],
)
def test_get_content_type(headers, expected):
    assert _http_utils.get_content_type(headers) == expected


@pytest.mark.parametrize("name", ["content-length", "Content-Length"])
@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"accept": "*/*", "CONTENT-LENGTH": "12"}, "12"),
        ({b"content-Length": b"12"}, "12"),
        ({"content-length": 12}, None),
        ({"accept": "*/*"}, None),
        (None, None),
    ],
)
def test_get_header(headers, name, expected):
    assert _http_utils.get_header(headers, name) == expected


LAMBDA_CONFIG = {
    "_asm_enabled": True,
    "_asm_processed_span_types": {SpanTypes.SERVERLESS},
    "_asm_http_span_types": {SpanTypes.SERVERLESS},
}


@pytest.fixture
def lambda_listeners():
    if not core.has_listeners("aws_lambda.start_request"):
        aws_lambda.listen()


def test_lambda_request_with_invalid_cookie_name_is_inspected(tracer, lambda_listeners):
    with asm_context(tracer=tracer, span_type=SpanTypes.SERVERLESS, config=LAMBDA_CONFIG) as span:
        core.dispatch(
            "aws_lambda.start_request",
            (span, {"Cookie": "session=abc; a@b=1"}, "1.2.3.4", None, False, "/", "/", "GET", {}, None),
        )
        assert get_waf_address(SPAN_DATA_NAMES.REQUEST_COOKIES) == {"session": "abc", "a@b": "1"}
        assert get_waf_address(SPAN_DATA_NAMES.REQUEST_METHOD) == "GET"


def test_lambda_repeated_request_headers_are_inspected_separately(tracer, lambda_listeners):
    multi_value_headers = {
        "Content-Type": ["text/plain", "application/json"],
        "Cookie": ["session=1; a=1", "session=2"],
        "User-Agent": ["first", "second"],
        "Accept": ["*/*"],
    }
    headers = {name: values[-1] for name, values in multi_value_headers.items()}
    with asm_context(tracer=tracer, span_type=SpanTypes.SERVERLESS, config=LAMBDA_CONFIG) as span:
        core.set_item(aws_lambda.MULTI_VALUE_HEADERS_ITEM, multi_value_headers)
        core.dispatch(
            "aws_lambda.start_request",
            (span, headers, "1.2.3.4", '{"key": "value"}', False, "/", "/", "POST", {}, None),
        )
        waf_headers = get_waf_address(SPAN_DATA_NAMES.REQUEST_HEADERS_NO_COOKIES)
        assert waf_headers["user-agent"] == ["first", "second"]
        assert waf_headers["accept"] == "*/*"
        assert get_waf_address(SPAN_DATA_NAMES.REQUEST_COOKIES) == {"session": ["1", "2"], "a": "1"}
        assert get_waf_address(SPAN_DATA_NAMES.REQUEST_BODY) == {"key": "value"}
        assert core.find_item(aws_lambda.MULTI_VALUE_HEADERS_ITEM) is None


def test_lambda_response_with_invalid_cookie_name_is_inspected(tracer, lambda_listeners):
    with asm_context(tracer=tracer, span_type=SpanTypes.SERVERLESS, config=LAMBDA_CONFIG) as span:
        core.dispatch("aws_lambda.start_response", (span, "200", {"Set-Cookie": "a@b=1; Path=/"}))
        assert get_waf_address(SPAN_DATA_NAMES.RESPONSE_STATUS) == "200"
