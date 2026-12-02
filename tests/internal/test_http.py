import os
import re
from unittest import mock
from urllib import parse

import pytest

from ddtrace.internal.settings._config import DD_TRACE_OBFUSCATION_QUERY_STRING_REGEXP_DEFAULT
from ddtrace.internal.utils.http import normalize_header_name
from ddtrace.internal.utils.http import redact_url
from ddtrace.internal.utils.http import strip_query_string


def _url_fixtures():
    filename = os.path.join(os.path.dirname(__file__), "fixtures", "urls.txt")
    with open(filename) as fp:
        for line in fp:
            yield line.strip()


class TestHeaderNameNormalization:
    def test_name_is_trimmed(self):
        assert normalize_header_name("   content-type   ") == "content-type"

    def test_name_is_lowered(self):
        assert normalize_header_name("Content-Type") == "content-type"

    def test_none_does_not_raise_exception(self):
        assert normalize_header_name(None) is None

    def test_empty_does_not_raise_exception(self):
        assert normalize_header_name("") == ""


@pytest.mark.parametrize("url", _url_fixtures())
def test_strip_query_string(url):
    parsed_url = parse.urlparse(url)
    assert strip_query_string(url) == parse.urlunparse(
        (
            parsed_url.scheme,
            parsed_url.netloc,
            parsed_url.path,
            parsed_url.params,
            None,
            parsed_url.fragment,
        )
    )


@pytest.mark.parametrize("url", _url_fixtures())
def test_redact_url_not_redacts_without_param(url):
    res = redact_url(url, re.compile(b"\\@"), None)
    expected_result = url if isinstance(res, str) else url.encode("utf-8")
    assert res == expected_result


@pytest.mark.parametrize("url", _url_fixtures())
def test_redact_url_not_redacts_with_param(url):
    parsed_url = parse.urlparse(url)
    assert redact_url(url, re.compile(b"\\*"), "query_string") == parse.urlunparse(
        (
            parsed_url.scheme,
            parsed_url.netloc,
            parsed_url.path,
            parsed_url.params,
            "query_string",
            parsed_url.fragment,
        )
    ).encode("utf-8")


@pytest.mark.parametrize(
    "url, regex, query_string, expected",
    (
        ("://?&?", re.compile(b"\\?"), None, b"://?&<redacted>"),
        ("://?&?", re.compile(b"\\?"), None, b"://?&<redacted>"),
        ("://?x", re.compile(b"x"), None, b"://?<redacted>"),
        ("://x", re.compile(b"x"), "x", b"://x?<redacted>"),
        ("://y", re.compile(b"x"), "x", b"://y?<redacted>"),
        (
            "://?jwt=eyJa.eyJb&eyJa.eyJb&x=%22eyJa.eyJb",
            None,
            None,
            b"://?jwt=<redacted>&<redacted>&x=%22<redacted>",
        ),
        ("://x", None, "eyJa.eyJb", b"://x?<redacted>"),
        ("://?x=%3DeyJa%3D.eyJb%3D.signature", None, None, b"://?x=%3D<redacted>"),
        (
            "://?x=abceyJa.eyJb&x=-eyJa.eyJb&heyJude.eyJoe",
            None,
            None,
            b"://?x=abceyJa.eyJb&x=-eyJa.eyJb&heyJude.eyJoe",
        ),
        ("://?password=secret&b=2", re.compile(rb"(password)=([^&]+)"), None, b"://?<redacted>&b=2"),
        ("://?password=secret&b=2", re.compile(rb"(?P<secret>password=[^&]+)"), None, b"://?<redacted>&b=2"),
    ),
)
def test_redact_url_does_redact(url, regex, query_string, expected):
    preserve_delimiter = regex is None
    regex = regex or re.compile(DD_TRACE_OBFUSCATION_QUERY_STRING_REGEXP_DEFAULT.encode("ascii"))
    assert redact_url(url, regex, query_string, preserve_delimiter=preserve_delimiter) == expected


@pytest.mark.parametrize(
    "url,query_string",
    [
        ("http://127.0.0.1:8000/items/42", None),
        ("http://127.0.0.1:8000/items/42", ""),
        ("http://127.0.0.1:8000/items/42#section", None),
        (b"http://127.0.0.1:8000/items/42", None),
        (b"http://127.0.0.1:8000/items/42", ""),
    ],
)
def test_redact_url_skips_urlparse_for_queryless_urls(url, query_string):
    pattern = re.compile(rb"password=[^&]+")
    with mock.patch("ddtrace.internal.utils.http.parse.urlparse") as mock_urlparse:
        assert redact_url(url, pattern, query_string) is url
    mock_urlparse.assert_not_called()


@pytest.mark.parametrize(
    "url,query_string,expected",
    [
        ("http://127.0.0.1:8000/items?", None, "http://127.0.0.1:8000/items?"),
        (b"http://127.0.0.1:8000/items?", None, b"http://127.0.0.1:8000/items?"),
        ("http://127.0.0.1:8000/items?password=secret", None, b"http://127.0.0.1:8000/items?<redacted>"),
        (b"http://127.0.0.1:8000/items?password=secret", None, b"http://127.0.0.1:8000/items?<redacted>"),
        ("http://127.0.0.1:8000/items", "password=secret", b"http://127.0.0.1:8000/items?<redacted>"),
        (b"http://127.0.0.1:8000/items", "password=secret", b"http://127.0.0.1:8000/items?<redacted>"),
    ],
)
def test_redact_url_handles_queries_and_bytes_urls(url, query_string, expected):
    pattern = re.compile(rb"password=[^&]+")
    assert redact_url(url, pattern, query_string) == expected
