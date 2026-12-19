import logging

import pytest

from ddtrace.appsec import _asm_request_context
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.security._taint_sources import _is_iast_taint_source_enabled
from ddtrace.internal.settings.asm import config as asm_config
from tests.appsec.utils import asm_context
from tests.utils import override_global_config


_TEST_IP = "1.2.3.4"
_TEST_HEADERS = {"foo": "bar"}

config_asm = {"_asm_enabled": True}


@pytest.mark.parametrize("iast_enabled", [False, True])
def test_iast_disabled_taint_sources(iast_enabled, monkeypatch):
    # Patch the attribute directly rather than through override_global_config: the latter
    # enables AppSecIastSpanProcessor (loading IAST for the rest of this suite) and never
    # undoes it, and iast_disabled_taint_sources reads only this attribute.
    monkeypatch.setattr(asm_config, "_iast_enabled", iast_enabled)
    assert _is_iast_taint_source_enabled()
    with _asm_request_context.iast_disabled_taint_sources():
        assert _is_iast_taint_source_enabled() is not iast_enabled
    assert _is_iast_taint_source_enabled()


@pytest.mark.subprocess(env={"DD_IAST_ENABLED": "false", "DD_APPSEC_ENABLED": "false"})
def test_iast_source_suppression_does_not_import_iast():
    import sys

    from ddtrace.appsec import _asm_request_context
    from ddtrace.internal.security._taint_sources import _is_iast_taint_source_enabled
    from ddtrace.internal.settings.asm import config as asm_config

    assert "ddtrace.appsec._iast" not in sys.modules
    asm_config._iast_enabled = True
    with _asm_request_context.iast_disabled_taint_sources():
        # Assert suppression actually happened: a nullcontext would also import no IAST.
        assert not _is_iast_taint_source_enabled()
        assert "ddtrace.appsec._iast" not in sys.modules
    assert _is_iast_taint_source_enabled()
    assert "ddtrace.appsec._iast" not in sys.modules


def test_context_set_and_reset():
    from ddtrace.internal import core

    with asm_context(
        ip_addr=_TEST_IP,
        headers=_TEST_HEADERS,
        headers_case_sensitive=True,
        blocking_supported=True,
        config=config_asm,
    ):
        assert _asm_request_context.get_ip() == _TEST_IP
        assert _asm_request_context.get_headers() == _TEST_HEADERS
        assert _asm_request_context.get_headers_case_sensitive()
        assert core.find_item("blocking_supported")
    assert _asm_request_context.get_ip() is None
    assert _asm_request_context.get_headers() == {}
    assert _asm_request_context.get_active_asm_context() is None
    assert not _asm_request_context.get_headers_case_sensitive()
    with asm_context(
        ip_addr=_TEST_IP,
        headers=_TEST_HEADERS,
        config=config_asm,
    ):
        assert not _asm_request_context.get_headers_case_sensitive()
        assert _asm_request_context.block_request() is None


def test_set_get_ip():
    with asm_context(config=config_asm):
        _asm_request_context.set_ip(_TEST_IP)
        assert _asm_request_context.get_ip() == _TEST_IP


def test_set_get_headers():
    with asm_context(config=config_asm):
        _asm_request_context.set_headers(_TEST_HEADERS)
        assert _asm_request_context.get_headers() == _TEST_HEADERS


def test_block_request_unsupported():
    with asm_context(config=config_asm):
        _asm_request_context.set_blocking_supported(False)
        assert _asm_request_context.block_request() is None
    assert _asm_request_context.block_request() is None


def test_block_request_supported_raises_default_block_config():
    with asm_context(config=config_asm, blocking_supported=True):
        with pytest.raises(BlockingException) as exc_info:
            _asm_request_context.block_request()
        assert exc_info.value.block_config is not None
        assert exc_info.value.block_config.status_code == 403
        assert exc_info.value.args[0] is exc_info.value.block_config
        assert str(exc_info.value) == "Request blocked (status_code=403)"
    assert _asm_request_context.get_active_asm_context() is None
    assert str(BlockingException()) == "Request blocked"


def test_block_request_supported_preserves_existing_block_config():
    from ddtrace.appsec._utils import Block_config

    with asm_context(config=config_asm):
        _asm_request_context.set_blocking_supported(True)
        existing = Block_config(status_code=429)
        _asm_request_context.set_blocked(existing)
        with pytest.raises(BlockingException) as exc_info:
            _asm_request_context.block_request()
        assert exc_info.value.block_config is existing


def test_block_request_works_with_inherited_asm_context():
    from ddtrace.internal import core

    # Outer WEB span opens ASM_Environment without blocking_supported; inner framework context arms it.
    with asm_context(config=config_asm, blocking_supported=False):
        assert _asm_request_context.block_request() is None
        with core.context_with_data("inner.framework", blocking_supported=True):
            with pytest.raises(BlockingException) as exc_info:
                _asm_request_context.block_request()
            assert exc_info.value.block_config is not None
            assert exc_info.value.block_config.status_code == 403
        # Automatically reverts when the inner context exits.
        assert _asm_request_context.block_request() is None


def test_resolve_block_config_negotiates_html_and_marks_blocked():
    from ddtrace.appsec._utils import Block_config

    # Outside ASM context, returns a default JSON Block_config.
    outside = _asm_request_context.resolve_block_config(None)
    assert outside.status_code == 403
    assert outside.content_type == "application/json"

    with asm_context(headers={"Accept": "text/html"}, config=config_asm):
        fallback = _asm_request_context.resolve_block_config(None)
        assert fallback.content_type == "text/html"
        assert _asm_request_context.get_blocked() is fallback

    with asm_context(headers={"Accept": "text/html"}, config=config_asm):
        explicit = Block_config(type="json", status_code=451)
        resolved = _asm_request_context.resolve_block_config(explicit)
        assert resolved is explicit
        assert resolved.content_type == "application/json"
        assert _asm_request_context.get_blocked() is explicit


def test_response_owner_claim_and_borrowers():
    outer = object()
    inner = object()

    # Outside an ASM context, nobody can claim or hold ownership.
    assert not _asm_request_context.claim_response_owner(outer)
    assert not _asm_request_context.is_response_owner(outer)

    with asm_context(service="svc-a", config=config_asm):
        env = _asm_request_context.get_active_asm_context()
        assert env is not None
        assert not _asm_request_context.is_response_owner(outer)

        # First boundary claims ownership; re-claiming by the same token is idempotent.
        assert _asm_request_context.claim_response_owner(outer)
        assert _asm_request_context.claim_response_owner(outer)
        assert _asm_request_context.is_response_owner(outer)

        # Nested same-service borrower cannot steal ownership.
        assert not _asm_request_context.claim_response_owner(inner)
        assert not _asm_request_context.is_response_owner(inner)
        assert _asm_request_context.is_response_owner(outer)

        # Distinct service entry gets its own ASM_Environment and independent owner.
        other_svc = object()
        with asm_context(service="svc-b", config=config_asm):
            assert _asm_request_context.claim_response_owner(other_svc)
            assert _asm_request_context.is_response_owner(other_svc)
            assert not _asm_request_context.is_response_owner(outer)

        assert _asm_request_context.is_response_owner(outer)

    # Finalization clears the reference to avoid pinning the owner token.
    assert env.response_owner is None
    assert not _asm_request_context.is_response_owner(outer)


def test_set_get_headers_case_sensitive():
    # default reset value should be False
    assert not _asm_request_context.get_headers_case_sensitive()
    with asm_context(config=config_asm):
        _asm_request_context.set_headers_case_sensitive(True)
        assert _asm_request_context.get_headers_case_sensitive()
        _asm_request_context.set_headers_case_sensitive(False)
        assert not _asm_request_context.get_headers_case_sensitive()


@pytest.mark.parametrize(
    "accept,expected",
    [
        ("", False),
        ("text/html", True),
        ("application/json", False),
        ("text/*", True),
        ("text/html;q=0.1, application/json;q=0.9", False),
        ("text/html;q=0.9, application/json;q=0.1", True),
        # RFC 9110 allows optional whitespace around ";" before the weight
        ("application/json; q=0.1, text/html", True),
        ("text/html; q=0.9, application/json; q=0.1", True),
        ("text/html ;q=0.1, application/json", False),
        # the weight follows any other media type parameters
        ("text/html;level=1;q=0.1, application/json;q=0.5", False),
        ("application/json;charset=utf-8;q=0.1, text/html", True),
        # the weight parameter name is case-insensitive
        ("application/json;Q=0.1, text/html", True),
        # invalid q values fall back to the default weight
        ("application/json;q=2, text/html;q=0.5", False),
        ("application/json;q=0.5foo, text/html;q=0.5", False),
        # irrelevant media ranges with parameters do not interfere
        ("image/png;a=1;q=0.9, text/html;q=0.5, application/json;q=0.1", True),
        # semicolons, commas, and escapes inside quoted parameter values are ignored
        ('text/html;profile="urn:example;q=0;v=1", application/json;q=0.5', True),
        ('text/html;profile="urn:example;q=0;v=1";q=0.1, application/json;q=0.5', False),
        ('text/html;profile="a,b;q=0";q=0.1, application/json;q=0.5', False),
        ('text/html;profile="a\\";q=0;b";q=0.9, application/json;q=0.5', True),
        ('text/html;profile="a\\\\";q=0.1, application/json;q=0.5', False),
    ],
)
def test_use_html_accept_weights(accept, expected):
    assert _asm_request_context._use_html({"Accept": accept}) is expected


def test_asm_request_context_manager():
    from ddtrace.internal import core

    with asm_context(
        ip_addr=_TEST_IP,
        headers=_TEST_HEADERS,
        headers_case_sensitive=True,
        blocking_supported=True,
        config=config_asm,
    ):
        assert _asm_request_context.get_ip() == _TEST_IP
        assert _asm_request_context.get_headers() == _TEST_HEADERS
        assert _asm_request_context.get_headers_case_sensitive()
        assert core.find_item("blocking_supported")

    assert _asm_request_context.get_ip() is None
    assert _asm_request_context.get_headers() == {}
    assert _asm_request_context.get_active_asm_context() is None
    assert not _asm_request_context.get_headers_case_sensitive()


def test_blocking_exception_correctly_propagated():
    with asm_context(config=config_asm):
        witness = 0
        with asm_context(config=config_asm):
            witness = 1
            raise BlockingException({}, "rule", "type", "value")
            # should be skipped by exception
            witness = 3
        # should be also skipped by exception
        witness = 4
    # no more exception there
    # ensure that the exception was raised and caught at the end of the last context manager
    assert witness == 1


def test_log_waf_callback(caplog):
    from ddtrace import tracer
    import ddtrace.internal.logger as ddlogger

    with tracer.trace("test", service="test_service") as span:
        with caplog.at_level(logging.WARNING), override_global_config({"_asm_enabled": True}):
            _asm_request_context.call_waf_callback()

    root_span = span._local_root or span
    assert root_span.get_tag("_dd.appsec.error.type") == "appsec::instrumentation::diagnostic"
    assert root_span.get_tag("_dd.appsec.error.message") == "asm_context::call_waf_callback::not_set"

    # warning log
    assert len(caplog.records) == 1, f"expected 1 log record, got {len(caplog.records)}: {caplog.records}"
    assert caplog.records[0].levelname == "WARNING"
    assert caplog.records[0].msg.startswith("appsec::asm_context::call_waf_callback::not_set")

    caplog.clear()
    # second time, the warning log should be filtered out
    with caplog.at_level(logging.WARNING), override_global_config({"_asm_enabled": True}):
        _asm_request_context.call_waf_callback()

    assert len(caplog.records) == 0, f"expected 0 log record, got {len(caplog.records)}: {caplog.records}"
    caplog.clear()
    # third time, the warning log should be not filtered out
    ddlogger.set_tag_rate_limit("asm_context::call_waf_callback::not_set", 0)
    with caplog.at_level(logging.WARNING), override_global_config({"_asm_enabled": True}):
        _asm_request_context.call_waf_callback()
        # warning log
    assert len(caplog.records) == 1, f"expected 1 log record, got {len(caplog.records)}: {caplog.records}"
    assert caplog.records[0].levelname == "WARNING"
    assert caplog.records[0].msg.startswith("appsec::asm_context::call_waf_callback::not_set")
    ddlogger.set_tag_rate_limit("asm_context::call_waf_callback::not_set", ddlogger.DAY)


def test_log_waf_callback_rasp_out_of_context(caplog):
    """RASP calls (rule_type set) out of context are benign: log at DEBUG, no warning, no error tag."""
    from ddtrace import tracer
    import ddtrace.internal.logger as ddlogger

    ddlogger.set_tag_rate_limit("asm_context::call_waf_callback::not_set", 0)
    try:
        with tracer.trace("test", service="test_service") as span:
            with caplog.at_level(logging.DEBUG), override_global_config({"_asm_enabled": True}):
                _asm_request_context.call_waf_callback(rule_type="lfi")
    finally:
        ddlogger.set_tag_rate_limit("asm_context::call_waf_callback::not_set", ddlogger.DAY)

    root_span = span._local_root or span
    assert root_span.get_tag("_dd.appsec.error.type") is None
    assert root_span.get_tag("_dd.appsec.error.message") is None

    records = [r for r in caplog.records if r.msg.startswith("appsec::asm_context::call_waf_callback::not_set")]
    assert len(records) == 1
    assert records[0].levelname == "DEBUG"
    assert not any(r.levelname == "WARNING" for r in caplog.records)


_API_SECURITY_CONFIG = {"_asm_enabled": True, "_api_security_enabled": True}


@pytest.fixture
def may_collect_schema(monkeypatch):
    def set_decision(value=True):
        monkeypatch.setattr(_asm_request_context, "API_SEC_MAY_COLLECT", lambda env: value)

    return set_decision


def _response_body_address():
    from ddtrace.appsec._constants import SPAN_DATA_NAMES

    env = _asm_request_context.get_active_asm_context()
    value = env.waf_addresses.get(SPAN_DATA_NAMES.RESPONSE_BODY)
    return value() if callable(value) else value


def test_response_body_chunks_are_joined(may_collect_schema):
    with asm_context(config=_API_SECURITY_CONFIG):
        may_collect_schema()
        _asm_request_context._set_headers_and_response_chunk(None, {"content-type": "application/json"})
        for chunk in (b'{"email": ', b'"john@example.com"', b"}", b""):
            _asm_request_context._set_headers_and_response_chunk(chunk, None)
        assert _response_body_address() == {"email": "john@example.com"}


def test_response_body_chunks_are_not_kept_for_unparsable_content_type(may_collect_schema):
    with asm_context(config=_API_SECURITY_CONFIG):
        may_collect_schema(False)
        _asm_request_context._set_headers_and_response_chunk(None, {"content-type": "application/octet-stream"})
        _asm_request_context._set_headers_and_response_chunk(b'{"a": 1}', None)
        env = _asm_request_context.get_active_asm_context()
        assert env.response_body_chunks is None
        assert not env.api_security_turned_away
        assert _response_body_address() is None


def test_response_body_chunks_are_dropped_over_the_size_limit(may_collect_schema):
    from ddtrace.appsec._constants import API_SECURITY

    with asm_context(config=_API_SECURITY_CONFIG):
        may_collect_schema()
        _asm_request_context._set_headers_and_response_chunk(None, {"content-type": "application/json"})
        _asm_request_context._set_headers_and_response_chunk(b'{"a": "', None)
        _asm_request_context._set_headers_and_response_chunk(b"x" * API_SECURITY.MAX_PAYLOAD_SIZE, None)
        _asm_request_context._set_headers_and_response_chunk(b'"}', None)
        env = _asm_request_context.get_active_asm_context()
        assert env.response_body_chunks == bytearray()
        assert _response_body_address() is None


def test_response_body_chunks_are_not_kept_when_the_endpoint_is_not_sampled(may_collect_schema):
    with asm_context(config=_API_SECURITY_CONFIG):
        may_collect_schema(False)
        _asm_request_context._set_headers_and_response_chunk(None, {"content-type": "application/json"})
        _asm_request_context._set_headers_and_response_chunk(b'{"a": 1}', None)
        env = _asm_request_context.get_active_asm_context()
        assert env.response_body_chunks is None
        assert env.api_security_turned_away
        assert _response_body_address() is None


def test_response_body_chunks_are_ignored_from_sub_app_middlewares(may_collect_schema):
    with asm_context(config=_API_SECURITY_CONFIG):
        may_collect_schema()
        _asm_request_context._set_headers_and_response_chunk(None, {"content-type": "application/json"})
        _asm_request_context._set_headers_and_response_chunk(b'{"a": 1}', None, True)
        _asm_request_context._set_headers_and_response_chunk(b'{"a": 1}', None, False)
        assert _response_body_address() == {"a": 1}


def test_response_body_chunks_are_not_kept_without_endpoint_key(may_collect_schema):
    with asm_context(config=_API_SECURITY_CONFIG):
        may_collect_schema(None)
        _asm_request_context._set_headers_and_response_chunk(None, {"content-type": "application/json"})
        _asm_request_context._set_headers_and_response_chunk(b'{"a": 1}', None)
        env = _asm_request_context.get_active_asm_context()
        assert env.response_body_chunks is None
        assert not env.api_security_turned_away


def test_response_body_chunks_are_released_when_the_context_is_finalized(may_collect_schema):
    from ddtrace.appsec._constants import SPAN_DATA_NAMES

    with asm_context(config=_API_SECURITY_CONFIG):
        may_collect_schema()
        _asm_request_context._set_headers_and_response_chunk(None, {"content-type": "application/json"})
        _asm_request_context._set_headers_and_response_chunk(b'{"a": 1}', None)
        env = _asm_request_context.get_active_asm_context()
        _asm_request_context.finalize_asm_env(env)
        assert env.response_body_chunks is None
        assert SPAN_DATA_NAMES.RESPONSE_BODY not in env.waf_addresses


@pytest.mark.parametrize(
    "content_type,kept",
    [
        ("application/problem+json", True),
        ("Text/XML; charset=utf-8", True),
        ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", False),
        ('application/octet-stream; name="report.json"', False),
        ("application/x-ndjson", False),
    ],
)
def test_response_body_chunks_content_type_gate(may_collect_schema, content_type, kept):
    with asm_context(config=_API_SECURITY_CONFIG):
        may_collect_schema()
        _asm_request_context._set_headers_and_response_chunk(None, {"content-type": content_type})
        _asm_request_context._set_headers_and_response_chunk(b"<a>1</a>", None)
        env = _asm_request_context.get_active_asm_context()
        assert (env.response_body_chunks is not None) is kept


@pytest.mark.parametrize("use_metastruct", [True, False])
def test_flush_waf_triggers_writes_env_triggers_fire_and_forget(tracer, use_metastruct):
    from tests.appsec.utils import get_triggers

    with override_global_config(
        {
            "_asm_enabled": True,
            "_use_metastruct_for_triggers": use_metastruct,
        }
    ):
        with tracer.trace("web.request", span_type="web", service="svc") as span:
            env = _asm_request_context.ASM_Environment(None, span=span)
            env.waf_triggers.append({"rule": {"id": "rule-1"}})
            env.waf_triggers.append({"rule": {"id": "rule-2"}})
            _asm_request_context.finalize_asm_env(env)

            assert env.waf_triggers == []
            assert get_triggers(span) == [{"rule": {"id": "rule-1"}}, {"rule": {"id": "rule-2"}}]


def test_start_context_reads_request_headers_from_event():
    from dataclasses import dataclass
    from typing import Any

    from ddtrace._trace.span import Span
    from ddtrace.internal import core
    from ddtrace.internal.core.events import Event

    @dataclass
    class RequestEvent(Event):
        event_name = "test.asm_request_context.request"
        request_headers: Any = None
        headers_case_sensitive: bool = False

    span = Span("test")
    with override_global_config(config_asm):
        # Events-based web framework contexts carry the request headers on their event.
        with core.context_with_event(RequestEvent(request_headers=_TEST_HEADERS, headers_case_sensitive=True)):
            _asm_request_context.start_context(None, span, "")
            assert _asm_request_context.get_headers() == _TEST_HEADERS
            assert _asm_request_context.get_headers_case_sensitive()
        # Context data still takes precedence over the event.
        with core.context_with_event(RequestEvent(request_headers=_TEST_HEADERS)) as ctx:
            ctx.set_item("headers", {"from": "context"})
            _asm_request_context.start_context(None, span, "")
            assert _asm_request_context.get_headers() == {"from": "context"}


def test_start_context_skips_event_lookup_when_context_has_headers():
    from unittest import mock

    from ddtrace._trace.span import Span
    from ddtrace.internal import core

    span = Span("test")
    with override_global_config(config_asm):
        # Data-only contexts (ASGI, WSGI) provide headers and casing; their missing event is not read.
        with core.context_with_data("test.data_only", headers=_TEST_HEADERS, headers_case_sensitive=True) as ctx:
            with mock.patch.object(type(ctx), "event", new_callable=mock.PropertyMock) as event:
                _asm_request_context.start_context(None, span, "")
            event.assert_not_called()
            assert _asm_request_context.get_headers() == _TEST_HEADERS
