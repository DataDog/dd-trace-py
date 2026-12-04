import gzip
import os
from types import SimpleNamespace
import zlib

import pytest

from ddtrace.internal.constants import BLOCKED_RESPONSE_HTML
from ddtrace.internal.constants import BLOCKED_RESPONSE_JSON
import ddtrace.internal.utils.http as utils
from tests.utils import override_env
from tests.utils import override_global_config


SECID: str = "[security_response_id]"
BLOCK_ID: str = "012038019238-123213"


@pytest.fixture(autouse=True)
def reset_template_caches():
    utils._HTML_BLOCKED_TEMPLATE_CACHE = None
    utils._JSON_BLOCKED_TEMPLATE_CACHE = None
    try:
        yield
    finally:
        utils._HTML_BLOCKED_TEMPLATE_CACHE = None
        utils._JSON_BLOCKED_TEMPLATE_CACHE = None


def test_get_blocked_template_no_env_var_html():
    with override_env(dict(DD_APPSEC_HTTP_BLOCKED_TEMPLATE_HTML="", DD_APPSEC_HTTP_BLOCKED_TEMPLATE_JSON="")):
        assert utils._get_blocked_template("text/html", BLOCK_ID) == utils._format_template(
            BLOCKED_RESPONSE_HTML, BLOCK_ID
        )


def test_get_blocked_template_no_env_var_json():
    with override_env(dict(DD_APPSEC_HTTP_BLOCKED_TEMPLATE_HTML="", DD_APPSEC_HTTP_BLOCKED_TEMPLATE_JSON="")):
        assert utils._get_blocked_template("other", BLOCK_ID) == utils._format_template(BLOCKED_RESPONSE_JSON, BLOCK_ID)
        assert utils._get_blocked_template("application/json", BLOCK_ID) == utils._format_template(
            BLOCKED_RESPONSE_JSON, BLOCK_ID
        )
        assert utils._get_blocked_template("", BLOCK_ID) == utils._format_template(BLOCKED_RESPONSE_JSON, BLOCK_ID)
        assert utils._get_blocked_template(None, BLOCK_ID) == utils._format_template(BLOCKED_RESPONSE_JSON, BLOCK_ID)


def test_get_blocked_template_user_file_missing_html():
    with override_env(dict(DD_APPSEC_HTTP_BLOCKED_TEMPLATE_HTML="missing.html")):
        assert utils._get_blocked_template("text/html", BLOCK_ID) == utils._format_template(
            BLOCKED_RESPONSE_HTML, BLOCK_ID
        )
        assert utils._get_blocked_template("", BLOCK_ID) == utils._format_template(BLOCKED_RESPONSE_JSON, BLOCK_ID)
        assert utils._get_blocked_template("application/json", BLOCK_ID) == utils._format_template(
            BLOCKED_RESPONSE_JSON, BLOCK_ID
        )


def test_get_blocked_template_user_file_missing_json():
    with override_env(dict(DD_APPSEC_HTTP_BLOCKED_TEMPLATE_JSON="missing.json")):
        assert utils._get_blocked_template("", BLOCK_ID) == utils._format_template(BLOCKED_RESPONSE_JSON, BLOCK_ID)
        assert utils._get_blocked_template("application/json", BLOCK_ID) == utils._format_template(
            BLOCKED_RESPONSE_JSON, BLOCK_ID
        )
        assert utils._get_blocked_template("text/html", BLOCK_ID) == utils._format_template(
            BLOCKED_RESPONSE_HTML, BLOCK_ID
        )


def test_get_blocked_template_user_file_exists_html():
    template_path = os.path.join(os.path.dirname(__file__), "blocking_template_html.html")
    with override_env(dict(DD_APPSEC_HTTP_BLOCKED_TEMPLATE_HTML=template_path)):
        with open(template_path) as test_template_html:
            html_content = test_template_html.read()
        assert utils._get_blocked_template("text/html", BLOCK_ID) == html_content
        assert utils._get_blocked_template("", BLOCK_ID) == utils._format_template(BLOCKED_RESPONSE_JSON, BLOCK_ID)
        assert utils._get_blocked_template("application/json", BLOCK_ID) == utils._format_template(
            BLOCKED_RESPONSE_JSON, BLOCK_ID
        )


def test_get_blocked_template_user_file_exists_json():
    template_path = os.path.join(os.path.dirname(__file__), "blocking_template_json.json")
    with override_env(dict(DD_APPSEC_HTTP_BLOCKED_TEMPLATE_JSON=template_path)):
        with open(template_path) as test_template_json:
            json_content = utils._format_template(test_template_json.read(), BLOCK_ID)
        assert utils._get_blocked_template("", BLOCK_ID) == json_content
        assert utils._get_blocked_template("application/json", BLOCK_ID) == json_content
        assert utils._get_blocked_template("text/html", BLOCK_ID) == utils._format_template(
            BLOCKED_RESPONSE_HTML, BLOCK_ID
        )


def test_block_config_get_existing_attribute():
    """
    Test that get() returns existing attribute values.

    Regression test for PR #15042 which changed Block_config from dict to class,
    breaking Lambda integration that expects .get() method for dictionary-like access.
    """
    from ddtrace.appsec._utils import Block_config

    config = Block_config(status_code=403, type="auto", grpc_status_code=10)

    assert config.get("status_code") == 403
    assert config.get("type") == "auto"
    assert config.get("grpc_status_code") == 10


def test_block_config_get_nonexistent_attribute_default_none():
    """Test that get() returns None for nonexistent attributes when no default is provided."""
    from ddtrace.appsec._utils import Block_config

    config = Block_config()

    assert config.get("nonexistent_field") is None
    assert config.get("missing_attribute") is None


def test_block_config_get_nonexistent_attribute_with_custom_default():
    """Test that get() returns custom default for nonexistent attributes."""
    from ddtrace.appsec._utils import Block_config

    config = Block_config()

    assert config.get("nonexistent_field", "default_value") == "default_value"
    assert config.get("missing_attribute", 123) == 123
    assert config.get("another_missing", False) is False


def test_block_config_get_all_standard_attributes():
    """Test that get() works for all standard Block_config attributes."""
    from ddtrace.appsec._utils import Block_config

    config = Block_config(
        type="json",
        status_code=404,
        grpc_status_code=5,
        security_response_id="custom-block-id",
        location="/custom/location",
    )

    # Test all standard attributes
    assert config.get("block_id") == "custom-block-id"
    assert config.get("status_code") == 404
    assert config.get("grpc_status_code") == 5
    assert config.get("type") == "json"
    assert config.get("content_type") == "application/json"
    # Location should have the security_response_id replaced
    assert "/custom/location" in config.get("location")


def test_block_config_get_method_lambda_compatibility():
    """
    Test Lambda integration compatibility scenario.

    This simulates the actual error from Lambda where code expects
    dictionary-like access: block_config.get("key", default)

    Reproduces the error:
    AttributeError: 'Block_config' object has no attribute 'get'
    """
    from ddtrace.appsec._utils import Block_config

    # Simulate Lambda's get_asm_blocked_response usage
    block_config = Block_config(
        type="auto",
        status_code=403,
        grpc_status_code=10,
        security_response_id="block-001",
    )

    # Lambda code does things like: block_config.get("status_code", 403)
    status = block_config.get("status_code", 403)
    assert status == 403

    # Lambda code might check for optional fields
    custom_field = block_config.get("custom_field", "default")
    assert custom_field == "default"

    # Verify block_id is accessible
    block_id = block_config.get("block_id")
    assert block_id == "block-001"


def test_block_config_get_preserves_attribute_access():
    """Test that adding get() doesn't break normal attribute access."""
    from ddtrace.appsec._utils import Block_config

    config = Block_config(status_code=500, type="html")

    # Normal attribute access should still work
    assert config.status_code == 500
    assert config.type == "html"

    # get() method should return the same values
    assert config.get("status_code") == 500
    assert config.get("type") == "html"

    # Both access methods should return identical values
    assert config.status_code == config.get("status_code")
    assert config.type == config.get("type")


@pytest.mark.parametrize("login_field", ("", "email", "missing"))
@pytest.mark.parametrize("name_field", ("", "name"))
def test_user_info_retriever_preserves_id_and_stringifies_extra_values(login_field, name_field):
    from ddtrace.appsec._utils import _UserInfoRetriever

    retriever = _UserInfoRetriever(SimpleNamespace(pk=1, username=2, email=3, name=4))

    with override_global_config(dict(_user_model_login_field=login_field, _user_model_name_field=name_field)):
        assert retriever.get_user_info(login=True, email=True, name=True) == (
            3 if login_field == "email" else 1,
            {"login": "3" if login_field == "email" else "2", "email": "3", "name": "4"},
        )


@pytest.mark.parametrize(
    "content_type,body,expected",
    [
        ("application/json", b'{"a": 1}', {"a": 1}),
        ("Application/JSON; charset=utf-8", b'{"a": 1}', {"a": 1}),
        ("APPLICATION/VND.API+JSON", b'{"a": 1}', {"a": 1}),
        ("text/xml", b"<a>1</a>", {"a": "1"}),
        ("Text/XML", b"<a>1</a>", {"a": "1"}),
    ],
)
def test_parse_response_body_matches_content_type_case_insensitively(content_type, body, expected):
    from ddtrace.appsec._utils import parse_response_body

    assert parse_response_body(body, {"Content-Type": content_type}) == expected


_JSON_BODY = b'{"email": "john@example.com"}'


def _deflate(data, wbits):
    compressor = zlib.compressobj(wbits=wbits)
    return compressor.compress(data) + compressor.flush()


@pytest.mark.parametrize(
    "content_encoding,body",
    [
        ("gzip", gzip.compress(_JSON_BODY)),
        ("GZIP", gzip.compress(_JSON_BODY)),
        ("x-gzip", gzip.compress(_JSON_BODY)),
        ("deflate", _deflate(_JSON_BODY, zlib.MAX_WBITS)),
        ("deflate", _deflate(_JSON_BODY, -zlib.MAX_WBITS)),
        ("identity", _JSON_BODY),
        ("gzip, deflate", _deflate(gzip.compress(_JSON_BODY), zlib.MAX_WBITS)),
        ("identity, gzip", gzip.compress(_JSON_BODY)),
    ],
)
def test_parse_response_body_decodes_content_encoding(content_encoding, body):
    from ddtrace.appsec._utils import parse_response_body

    headers = {"Content-Type": "application/json", "Content-Encoding": content_encoding}
    assert parse_response_body(body, headers) == {"email": "john@example.com"}


def test_parse_response_body_decodes_chunked_gzip_body():
    from ddtrace.appsec._utils import parse_response_body

    compressed = gzip.compress(_JSON_BODY)
    chunks = [compressed[:5], compressed[5:]]
    headers = [("content-type", "application/json"), ("content-encoding", "gzip")]
    assert parse_response_body(chunks, headers) == {"email": "john@example.com"}


def test_parse_response_body_decodes_zstd():
    zstd = pytest.importorskip("compression.zstd")

    from ddtrace.appsec._utils import parse_response_body

    headers = {"Content-Type": "application/json", "Content-Encoding": "zstd"}
    assert parse_response_body(zstd.compress(_JSON_BODY), headers) == {"email": "john@example.com"}


@pytest.mark.parametrize(
    "content_encoding,body",
    [
        ("br", b"\x1b\x1c\x00\xf8\xa5@"),
        ("gzip", _JSON_BODY),
        ("gzip", gzip.compress(_JSON_BODY)[:-12]),
        ("gzip", None),
    ],
    ids=["unsupported", "not-compressed", "truncated", "over-limit"],
)
def test_parse_response_body_skips_undecodable_content_encoding(content_encoding, body):
    from ddtrace.appsec._utils import parse_response_body

    if body is None:
        body = gzip.compress(b'{"a": "' + b"x" * 0x1000000 + b'"}')
    headers = {"Content-Type": "application/json", "Content-Encoding": content_encoding}
    assert parse_response_body(body, headers) is None


def test_parse_response_body_skips_gzip_str_body():
    from ddtrace.appsec._utils import parse_response_body

    headers = {"Content-Type": "application/json", "Content-Encoding": "gzip"}
    assert parse_response_body(_JSON_BODY.decode(), headers) is None


def test_parse_response_body_skips_zstd_when_unavailable(monkeypatch):
    import ddtrace.appsec._utils as appsec_utils

    monkeypatch.setattr(appsec_utils, "_get_zstd", lambda: None)
    headers = {"Content-Type": "application/json", "Content-Encoding": "zstd"}
    assert appsec_utils.parse_response_body(b"\x28\xb5\x2f\xfd", headers) is None


@pytest.mark.parametrize("case", ["truncated", "over-limit"])
def test_parse_response_body_skips_undecodable_zstd(case):
    zstd = pytest.importorskip("compression.zstd")

    from ddtrace.appsec._utils import parse_response_body

    if case == "truncated":
        body = zstd.compress(_JSON_BODY)[:-3]
    else:
        body = zstd.compress(b'{"a": "' + b"x" * 0x1000000 + b'"}')
    headers = {"Content-Type": "application/json", "Content-Encoding": "zstd"}
    assert parse_response_body(body, headers) is None
