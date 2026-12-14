import pytest

from ddtrace.appsec._asm_request_context import Block_config
from ddtrace.appsec._asm_request_context import set_blocked
from ddtrace.appsec._contrib.aws_lambda import listen
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from tests.appsec.utils import asm_context


CONFIG_ASM = {
    "_asm_enabled": True,
    "_asm_processed_span_types": {SpanTypes.WEB, SpanTypes.SERVERLESS},
    "_asm_http_span_types": {SpanTypes.WEB, SpanTypes.SERVERLESS},
}
CONFIG_ASM_DISABLED = {
    "_asm_enabled": False,
    "_asm_processed_span_types": {SpanTypes.WEB, SpanTypes.SERVERLESS},
    "_asm_http_span_types": {SpanTypes.WEB, SpanTypes.SERVERLESS},
}


@pytest.fixture(autouse=True)
def _register_aws_lambda_listeners():
    if not core.has_listeners("aws_lambda.set_response_content_length"):
        listen()


def test_lambda_response_synthesizes_content_length_without_mutating_caller_headers(tracer):
    raw_headers = {"Content-Type": "text/plain", "Content-Language": "en-US"}
    with asm_context(tracer=tracer, span_type=SpanTypes.SERVERLESS, config=CONFIG_ASM) as span:
        core.dispatch("aws_lambda.start_response", (span, "200", raw_headers))
        core.dispatch("aws_lambda.set_response_content_length", ("OK", False))
        core.dispatch("aws_lambda.parse_body", ("OK",))

    assert span.get_tag("http.response.headers.content-type") == "text/plain"
    assert span.get_tag("http.response.headers.content-language") == "en-US"
    assert span.get_tag("http.response.headers.content-length") == "2"
    assert "content-length" not in raw_headers
    assert "Content-Length" not in raw_headers


@pytest.mark.parametrize(
    "body, is_base64, expected_tag",
    [
        ("héllo", False, "6"),
        ("", False, "0"),
        (None, False, None),
        ("\ud800", False, None),
        ("aGk=", True, "2"),
        ("invalid_base64_string", True, None),
        ({"message": "hello"}, False, None),
    ],
)
def test_lambda_response_body_variants(tracer, body, is_base64, expected_tag):
    with asm_context(tracer=tracer, span_type=SpanTypes.SERVERLESS, config=CONFIG_ASM) as span:
        core.dispatch("aws_lambda.start_response", (span, "200", {"Content-Type": "text/plain"}))
        core.dispatch("aws_lambda.set_response_content_length", (body, is_base64))

    assert span.get_tag("http.response.headers.content-length") == expected_tag


def test_lambda_response_preserves_explicit_content_length(tracer):
    with asm_context(tracer=tracer, span_type=SpanTypes.SERVERLESS, config=CONFIG_ASM) as span:
        core.dispatch(
            "aws_lambda.start_response",
            (span, "200", {"Content-Type": "text/plain", "Content-Length": "42"}),
        )
        core.dispatch("aws_lambda.set_response_content_length", ("OK", False))

    assert span.get_tag("http.response.headers.content-length") == "42"


def test_lambda_response_blocked_skips_content_length_synthesis(tracer):
    with asm_context(tracer=tracer, span_type=SpanTypes.SERVERLESS, config=CONFIG_ASM) as span:
        core.dispatch("aws_lambda.start_response", (span, "200", {"Content-Type": "text/plain"}))
        set_blocked(Block_config(status_code=403, type="auto"))
        core.dispatch("aws_lambda.set_response_content_length", ("OK", False))

    assert span.get_tag("http.response.headers.content-length") is None


def test_lambda_parse_body_alone_does_not_synthesize_content_length(tracer):
    with asm_context(tracer=tracer, span_type=SpanTypes.SERVERLESS, config=CONFIG_ASM) as span:
        core.dispatch("aws_lambda.start_response", (span, "200", {"content-type": "application/json"}))
        core.dispatch("aws_lambda.parse_body", ("Hello, world!",))

    assert span.get_tag("http.response.headers.content-length") is None


def test_lambda_response_asm_disabled(tracer):
    with asm_context(tracer=tracer, span_type=SpanTypes.SERVERLESS, config=CONFIG_ASM_DISABLED) as span:
        core.dispatch("aws_lambda.start_response", (span, "200", {"Content-Type": "text/plain"}))
        core.dispatch("aws_lambda.set_response_content_length", ("OK", False))

    assert span.get_tag("http.response.headers.content-length") is None


def test_lambda_response_non_http_span_type(tracer):
    with asm_context(tracer=tracer, span_type=SpanTypes.SQL, config=CONFIG_ASM) as span:
        core.dispatch("aws_lambda.start_response", (span, "200", {"Content-Type": "text/plain"}))
        core.dispatch("aws_lambda.set_response_content_length", ("OK", False))

    assert span.get_tag("http.response.headers.content-length") is None


def test_lambda_set_response_content_length_without_start_response(tracer):
    with asm_context(tracer=tracer, span_type=SpanTypes.SERVERLESS, config=CONFIG_ASM) as span:
        core.dispatch("aws_lambda.set_response_content_length", ("OK", False))

    assert span.get_tag("http.response.headers.content-length") is None
