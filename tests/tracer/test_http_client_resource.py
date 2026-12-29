import pytest

from ddtrace._trace.http_client_resource import client_resource_name
from ddtrace._trace.http_client_resource import quantize_path


@pytest.mark.parametrize(
    "path,expected",
    [
        ("", "/"),
        ("/", "/"),
        ("/users", "/users"),
        ("/users/123", "/users/*"),
        ("/users/123/orders/abc-def_GHI", "/users/*/orders/abc-def_GHI"),
        # API versions are kept; other segments with digits are not.
        ("/v2/users/42", "/v2/users/*"),
        ("/v2abc/v/v1.0", "/*/v/*"),
        ("/files/report.pdf", "/files/*"),
        ("/users/john.doe@example.com", "/users/*"),
        ("/a//b/", "/a//b/"),
        ("users/1", "/users/*"),
        # Segments are percent-decoded on their own.
        ("/a%62c/d", "/abc/d"),
        ("/files/a%2Fb", "/files/*"),
        ("/%C3%A9t%C3%A9", "/*"),
        ("/%zz", "/*"),
        ("/%2525", "/*"),
    ],
)
def test_quantize_path(path, expected):
    assert quantize_path(path) == expected


@pytest.mark.parametrize(
    "method,target,expected",
    [
        ("GET", "/users/123?token=secret", "GET /users/*"),
        ("get", "/users/123#section", "GET /users/*"),
        ("POST", "http://example.com:8080/v1/orders/9", "POST /v1/orders/*"),
        ("GET", "HTTPS://example.com", "GET /"),
        ("GET", "https://example.com?x=1", "GET /"),
        ("GET", "http+docker://localhost/v1.41/containers/json", "GET /*/containers/json"),
        ("GET", "http+unix://%2Fvar%2Frun%2Fdocker.sock/v1.41/info", "GET /*/info"),
        ("OPTIONS", "*", "OPTIONS *"),
        ("CONNECT", "example.com:443", None),
        ("GET", None, None),
        ("GET", b"/users/1", None),
        (None, "/users/1", None),
        ("", "/users/1", None),
    ],
)
def test_client_resource_name(method, target, expected):
    assert client_resource_name(method, target) == expected
