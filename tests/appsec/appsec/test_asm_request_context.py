from concurrent.futures import ThreadPoolExecutor
import logging
import sys
import threading

import pytest

from ddtrace.appsec import _asm_request_context
from ddtrace.internal import core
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
    with asm_context(
        ip_addr=_TEST_IP,
        headers=_TEST_HEADERS,
        headers_case_sensitive=True,
        block_request_callable=(lambda: True),
        config=config_asm,
    ):
        assert _asm_request_context.get_ip() == _TEST_IP
        assert _asm_request_context.get_headers() == _TEST_HEADERS
        assert _asm_request_context.get_headers_case_sensitive()
        env = _asm_request_context.get_active_asm_context()
        assert env is not None and env.block_callable is not None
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
        assert not _asm_request_context.block_request()


def test_set_get_ip():
    with asm_context(config=config_asm):
        _asm_request_context.set_ip(_TEST_IP)
        assert _asm_request_context.get_ip() == _TEST_IP


def test_set_get_headers():
    with asm_context(config=config_asm):
        _asm_request_context.set_headers(_TEST_HEADERS)
        assert _asm_request_context.get_headers() == _TEST_HEADERS


def test_call_block_callable_none():
    with asm_context(config=config_asm):
        _asm_request_context.set_block_request_callable(None)
        assert not _asm_request_context.block_request()
    assert not _asm_request_context.block_request()


def test_call_block_callable_noargs():
    def _callable():
        return 42

    with asm_context(config=config_asm):
        _asm_request_context.set_block_request_callable(_callable)
        env = _asm_request_context.get_active_asm_context()
        assert env is not None and env.block_callable is not None
        assert env.block_callable() == 42
    assert _asm_request_context.get_active_asm_context() is None


def test_call_block_callable_curried():
    class TestException(Exception):
        pass

    def _callable():
        raise TestException()

    with asm_context(config=config_asm):
        _asm_request_context.set_block_request_callable(_callable)
        with pytest.raises(TestException):
            assert _asm_request_context.block_request()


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
        # media types are case-insensitive (RFC 9110)
        ("Text/HTML", True),
        ("TEXT/*", True),
        ("text/html;q=0.1, Application/JSON", False),
        ("TEXT/HTML;q=0.9, application/*;q=0.1", True),
    ],
)
def test_use_html_accept_weights(accept, expected):
    assert _asm_request_context._use_html({"Accept": accept}) is expected


def test_use_html_repeated_accept_header():
    assert _asm_request_context._use_html({"accept": ["application/json;q=0.5", "text/html"]})
    assert not _asm_request_context._use_html({"accept": ["text/html;q=0.5", "application/json"]})


def test_asm_request_context_manager():
    with asm_context(
        ip_addr=_TEST_IP,
        headers=_TEST_HEADERS,
        headers_case_sensitive=True,
        block_request_callable=(lambda: 42),
        config=config_asm,
    ):
        assert _asm_request_context.get_ip() == _TEST_IP
        assert _asm_request_context.get_headers() == _TEST_HEADERS
        assert _asm_request_context.get_headers_case_sensitive()
        env = _asm_request_context.get_active_asm_context()
        assert env is not None and env.block_callable is not None
        assert env.block_callable() == 42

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


@pytest.mark.parametrize("use_metastruct", [True, False])
@pytest.mark.parametrize("first", ["outer", "inner"])
def test_requests_with_the_same_entry_span_all_report_their_triggers(tracer, use_metastruct, first):
    from tests.appsec.utils import get_triggers

    with override_global_config({"_asm_enabled": True, "_use_metastruct_for_triggers": use_metastruct}):
        with tracer.trace("web.request", span_type="web", service="svc") as span:
            outer_env = _asm_request_context.ASM_Environment(None, span=span)
            envs = {
                "outer": outer_env,
                "inner": _asm_request_context.ASM_Environment(None, span=span, outer=outer_env),
            }
            order = ["outer", "inner"] if first == "outer" else ["inner", "outer"]
            for name in order:
                envs[name].waf_triggers.append({"rule": {"id": name}})
                _asm_request_context.finalize_asm_env(envs[name])
            assert get_triggers(span) == [{"rule": {"id": name}} for name in order]


def test_concurrent_requests_with_the_same_entry_span_all_report_their_triggers(tracer):
    from tests.appsec.utils import get_triggers

    switch_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        with override_global_config(config_asm), tracer.trace("web.request", span_type="web", service="svc") as span:
            outer_env = _asm_request_context.ASM_Environment(None, span=span)
            envs = [_asm_request_context.ASM_Environment(None, span=span, outer=outer_env) for _ in range(2000)]
            for index, env in enumerate(envs):
                env.waf_triggers.append({"rule": {"id": index}})
            with ThreadPoolExecutor(8) as executor:
                list(executor.map(_asm_request_context.finalize_asm_env, envs))
            assert sorted(trigger["rule"]["id"] for trigger in get_triggers(span)) == list(range(2000))
    finally:
        sys.setswitchinterval(switch_interval)


def test_requests_that_start_together_share_the_report_of_their_entry_span():
    class EntrySpan:
        def __init__(self):
            self.items = {}
            self.started = set()
            self.barrier = threading.Barrier(2)

        def _get_ctx_item(self, key):
            value = self.items.get(key)
            if threading.get_ident() not in self.started:
                self.started.add(threading.get_ident())
                self.barrier.wait(timeout=10)
            return value

        def _set_ctx_item(self, key, value):
            self.items[key] = value

    entry_span = EntrySpan()
    with ThreadPoolExecutor(2) as executor:
        reports = list(executor.map(_asm_request_context.get_entry_span_report, [entry_span, entry_span]))
    assert reports[0] is reports[1]


def test_in_process_request_does_not_describe_the_entry_span(monkeypatch, may_collect_schema, tracer):
    from ddtrace.appsec._constants import APPSEC

    collected = []
    with asm_context(tracer=tracer, config=_API_SECURITY_CONFIG, headers={"accept": "text/html"}) as span:
        may_collect_schema()
        monkeypatch.setattr(_asm_request_context, "API_SEC_CALLBACK", collected.append)
        outer_env = _asm_request_context.get_active_asm_context()
        with core.context_with_data("inner.request", headers={"accept": "*/*", "user-agent": "inner"}):
            _asm_request_context.start_context(None, span, "", {}, outer_env)
            inner_env = _asm_request_context.get_active_asm_context()
            assert inner_env is not outer_env
            _asm_request_context._set_headers_and_response_chunk(None, {"content-type": "application/json"})
            _asm_request_context._set_headers_and_response_chunk(b'{"a": 1}', None)
            _asm_request_context.report_truncated_request_body(200, 100)
            assert inner_env.response_body_chunks is None
            _asm_request_context.finalize_asm_env(inner_env)
        assert collected == []
    assert collected == [outer_env]
    assert span.get_tag("http.request.headers.accept") == "text/html"
    assert span.get_tag("http.request.headers.user-agent") is None
    assert span.get_tag("http.response.headers.content-type") is None
    assert span.get_metric(APPSEC.TRUNCATED_REQUEST_BODY) is None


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
