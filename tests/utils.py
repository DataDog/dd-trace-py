from __future__ import annotations

import base64
import contextlib
from contextlib import contextmanager
import gzip
import http.client as httplib
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
import importlib.metadata as importlib_metadata
import inspect
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from typing import Any
from typing import Iterator
from typing import Optional
from typing import TypedDict
from typing import cast
from urllib import parse
from uuid import uuid4

import pytest
import wrapt

import ddtrace
from ddtrace import config as dd_config
from ddtrace.constants import _SPAN_MEASURED_KEY
from ddtrace.ext import http
from ddtrace.internal import core
from ddtrace.internal import packages as _packages_module
from ddtrace.internal import process_tags
from ddtrace.internal.ci_visibility.writer import CIVisibilityWriter
from ddtrace.internal.constants import HIGHER_ORDER_TRACE_ID_BITS
from ddtrace.internal.encoding import JSONEncoder
from ddtrace.internal.encoding import MsgpackEncoderV04 as Encoder
from ddtrace.internal.packages import Distribution
from ddtrace.internal.packages import _third_party_packages
from ddtrace.internal.packages import filename_to_package
from ddtrace.internal.packages import is_third_party
from ddtrace.internal.remoteconfig import Payload
from ddtrace.internal.schema import SCHEMA_VERSION
from ddtrace.internal.service import ServiceStatusError
from ddtrace.internal.settings._agent import config as agent_config
from ddtrace.internal.settings._config import DD_TRACE_OBFUSCATION_QUERY_STRING_REGEXP_DEFAULT
from ddtrace.internal.settings._database_monitoring import dbm_config
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.settings.openfeature import config as ffe_config
from ddtrace.internal.settings.standalone import standalone_config
from ddtrace.internal.utils.formats import parse_tags_str
from ddtrace.internal.writer import AgentWriterInterface
from ddtrace.internal.writer import HTTPWriter
from ddtrace.internal.writer import NativeWriter
from ddtrace.propagation._database_monitoring import listen as dbm_config_listen
from ddtrace.propagation._database_monitoring import unlisten as dbm_config_unlisten
from ddtrace.propagation.http import _DatadogMultiHeader
from ddtrace.trace import Span
from ddtrace.trace import Tracer
from tests.subprocesstest import SubprocessTestCase
from tests.subprocesstest import run_process


NO_CHILDREN = object()
DDTRACE_PATH = Path(__file__).resolve().parents[1]
FILE_PATH = Path(__file__).resolve().parent

# Snapshot keys for the LLMObs APM shadow tags (`_dd.llmobs.*`). These are
# derived from response payloads and vary by cassette / SDK version, so we
# ignore them globally in snapshot comparisons. Their wiring is covered by
# dedicated unit tests under tests/llmobs and tests/contrib/<integration>/.
#
# The `_dd.p.llmobs_*` propagation tags are written to span.context._meta by
# LLMObs's `_inject_llmobs_context` hook whenever HTTPPropagator.inject fires
# while the span is still active. Their values are random per-trace identifiers
# (trace id, parent id) plus the ML app name — meaningless to verify in a
# snapshot. Ignored globally for the same reason as the `_dd.llmobs.*` shadow
# tags above.
_LLMOBS_SHADOW_IGNORES = [
    "meta._dd.llmobs.span_kind",
    "meta._dd.llmobs.model_name",
    "meta._dd.llmobs.model_provider",
    "meta._dd.llmobs.artificial_gen_ai_tags",
    "meta._dd.p.llmobs_trace_id",
    "meta._dd.p.llmobs_parent_id",
    "meta._dd.p.llmobs_ml_app",
    "metrics._dd.llmobs.enabled",
    "metrics._dd.llmobs.input_tokens",
    "metrics._dd.llmobs.output_tokens",
    "metrics._dd.llmobs.total_tokens",
    "metrics._dd.llmobs.cache_read_input_tokens",
    "metrics._dd.llmobs.cache_write_input_tokens",
    "meta.gen_ai.operation.name",
    "meta.gen_ai.request.model",
    "meta.gen_ai.provider.name",
    "meta.gen_ai.application.name",
    "meta.gen_ai.conversation.id",
    "metrics.gen_ai.usage.input_tokens",
    "metrics.gen_ai.usage.output_tokens",
    "metrics.gen_ai.usage.total_tokens",
    "metrics.gen_ai.usage.cache_read_input_tokens",
    "metrics.gen_ai.usage.cache_write_input_tokens",
    "metrics.gen_ai.usage.reasoning_output_tokens",
]


def assert_is_measured(span):
    """Assert that the span has the proper _dd.measured tag set"""
    assert _SPAN_MEASURED_KEY in span.get_metrics()
    assert _SPAN_MEASURED_KEY not in span.get_tags()
    assert span.get_metric(_SPAN_MEASURED_KEY) == 1


def assert_is_not_measured(span):
    """Assert that the span does not set _dd.measured"""
    assert _SPAN_MEASURED_KEY not in span.get_tags()
    if _SPAN_MEASURED_KEY in span.get_metrics():
        assert span.get_metric(_SPAN_MEASURED_KEY) == 0
    else:
        assert _SPAN_MEASURED_KEY not in span.get_metrics()


def assert_span_http_status_code(span, code):
    """Assert on the span's 'http.status_code' tag"""
    tag = span.get_tag(http.STATUS_CODE)
    code = str(code)
    assert tag == code, "%r != %r" % (tag, code)


def reinitialize_agentless_config():
    """Re-resolve the agentless settings from the environment as it stands now.

    ``ddtrace.internal.settings._agentless.config`` is resolved once, at import, and its consumers
    hold a reference to that instance -- so a test that changes the environment in-process has to
    refresh it in place rather than rebind the module attribute.
    """
    from ddtrace.internal.settings._agentless import AgentlessConfig
    from ddtrace.internal.settings._agentless import config as agentless_config

    agentless_config.__dict__ = AgentlessConfig().__dict__


@contextlib.contextmanager
def override_env(env, replace_os_env=False):
    """
    Temporarily override ``os.environ`` with provided values::

        >>> with self.override_env(dict(DD_TRACE_DEBUG=True)):
            # Your test
    """
    # Copy the full original environment
    original = dict(os.environ)

    # We allow callers to clear out the environment to prevent leaking variables into the test
    if replace_os_env:
        os.environ.clear()

    for k in os.environ.keys():
        if k.startswith(("_CI_DD_", "DD_CIVISIBILITY_", "DD_SITE")):
            del os.environ[k]

    # Update based on the passed in arguments
    os.environ.update(env)
    try:
        yield
    finally:
        # Full clear the environment out and reset back to the original
        os.environ.clear()
        os.environ.update(original)


@contextlib.contextmanager
def override_global_config(values: dict[str, Any]):
    """
    Temporarily override an global configuration::

        >>> with self.override_global_config(dict(name=value,...)):
            # Your test
    """
    # list of global variables we allow overriding
    # DEV: We do not do `ddtrace.config.keys()` because we have all of our integrations
    global_config_keys = [
        "_tracing_enabled",
        "_client_ip_header",
        "_retrieve_client_ip",
        "_report_hostname",
        "_logs_injection",
        "_health_metrics_enabled",
        "_propagation_style_extract",
        "_propagation_style_inject",
        "_propagation_behavior_extract",
        "_x_datadog_tags_max_length",
        "_128_bit_trace_id_enabled",
        "_x_datadog_tags_enabled",
        "_startup_logs_enabled",
        "env",
        "version",
        "service",
        "_raise",
        "_trace_compute_stats",
        "_trace_resource_renaming_always_simplified_endpoint",
        "_otel_trace_semantics_enabled",
        "_obfuscation_query_string_pattern",
        "_query_string_obfuscation_preserve_delimiter",
        "_global_query_string_obfuscation_disabled",
        "_trace_agentless_enabled",
        "_agentless_enabled",
        "_ci_visibility_agentless_url",
        "_ci_visibility_agentless_enabled",
        "_remote_config_enabled",
        "_remote_config_poll_interval",
        "_sampling_rules",
        "_sampling_rules_file",
        "_trace_rate_limit",
        "_trace_sampling_rules",
        "_trace_api",
        "_trace_writer_buffer_size",
        "_trace_writer_payload_size",
        "_trace_writer_interval_seconds",
        "_trace_writer_connection_reuse",
        "_trace_writer_log_err_payload",
        "_span_traceback_max_size",
        "_propagation_http_baggage_enabled",
        "_telemetry_enabled",
        "_telemetry_dependency_collection",
        "_dd_site",
        "_dd_api_key",
        "_dd_app_key",
        "_llmobs_enabled",
        "_llmobs_sample_rate",
        "_llmobs_sampling_rules",
        "_llmobs_ml_app",
        "_llmobs_agentless_enabled",
        "_llmobs_instrumented_proxy_urls",
        "_llmobs_payload_size_limit",
        "_llmobs_event_size_limit",
        "_data_streams_enabled",
        "_inferred_proxy_services_enabled",
        "_lib_was_injected",
        "_model_lab_enabled",
        "_trace_wrap_span_name_include_class",
    ]

    asm_config_keys = asm_config._asm_config_keys

    # Standalone (APM opt-out) config keys
    standalone_config_keys = standalone_config._standalone_config_keys

    # OpenFeature config keys
    openfeature_config_keys = ffe_config._openfeature_config_keys

    # Grab the current values of all keys
    originals = dict((key, getattr(ddtrace.config, key)) for key in global_config_keys)
    asm_originals = dict((key, getattr(asm_config, key)) for key in asm_config_keys)
    standalone_originals = dict((key, getattr(standalone_config, key)) for key in standalone_config_keys)
    openfeature_originals = dict((key, getattr(ffe_config, key)) for key in openfeature_config_keys)

    # Override from the passed in keys
    for key, value in values.items():
        if key in global_config_keys:
            setattr(ddtrace.config, key, value)
    if "_obfuscation_query_string_pattern" in values and "_query_string_obfuscation_preserve_delimiter" not in values:
        pattern = values["_obfuscation_query_string_pattern"]
        ddtrace.config._query_string_obfuscation_preserve_delimiter = (
            pattern is not None and pattern.pattern == DD_TRACE_OBFUSCATION_QUERY_STRING_REGEXP_DEFAULT.encode("ascii")
        )
    # rebuild asm config from env vars and global config
    for key, value in values.items():
        if key in asm_config_keys:
            setattr(asm_config, key, value)
    # Override standalone config
    for key, value in values.items():
        if key in standalone_config_keys:
            setattr(standalone_config, key, value)
    # Override openfeature config
    for key, value in values.items():
        if key in openfeature_config_keys:
            setattr(ffe_config, key, value)

    # If ddtrace.settings.asm.config has changed, check _asm_can_be_enabled again
    asm_config._eval_asm_can_be_enabled()
    from ddtrace.appsec._listeners import disable_appsec

    # disable_appsec() clears _asm_enabled, so read it first.
    asm_enabled = asm_config._asm_enabled
    disable_appsec()
    if asm_enabled:
        from ddtrace.appsec._listeners import load_appsec

        load_appsec()

    if asm_config._iast_enabled:
        from ddtrace.appsec._iast.processor import AppSecIastSpanProcessor

        AppSecIastSpanProcessor.enable()
    elif "_iast_enabled" in values:
        from ddtrace.appsec._iast.processor import AppSecIastSpanProcessor

        AppSecIastSpanProcessor.disable()
    try:
        core.dispatch("test.config.override")
        core.dispatch("asm.switch_state")
        yield
    finally:
        # Reset all to their original values
        for key, value in originals.items():
            setattr(ddtrace.config, key, value)

        asm_config.reset()
        for key, value in asm_originals.items():
            setattr(asm_config, key, value)

        standalone_config.reset()
        for key, value in standalone_originals.items():
            setattr(standalone_config, key, value)

        for key, value in openfeature_originals.items():
            setattr(ffe_config, key, value)

        ddtrace.config._reset()


@contextlib.contextmanager
def override_config(integration, values):
    """
    Temporarily override an integration configuration value::

        >>> with self.override_config('flask', dict(service_name='test-service')):
            # Your test
    """
    options = getattr(ddtrace.config, integration)

    original = dict((key, options.get(key)) for key in values.keys())

    options.update(values)
    try:
        yield
    finally:
        options.update(original)
        ddtrace.config._reset()


@contextlib.contextmanager
def override_http_config(integration, values):
    """
    Temporarily override an integration configuration for HTTP value::

        >>> with self.override_http_config('flask', dict(trace_query_string=True)):
            # Your test
    """
    options = getattr(ddtrace.config, integration).http

    original = {
        "_header_tags": options._header_tags,
    }
    for key, value in values.items():
        if key == "trace_headers":
            options.trace_headers(value)
        else:
            original[key] = getattr(options, key)
            setattr(options, key, value)

    try:
        yield
    finally:
        for key, value in original.items():
            setattr(options, key, value)


@contextlib.contextmanager
def scoped_tracer(use_dummy_writer=True):
    """Provides a test-scoped global tracer with no configuration leaks."""
    try:
        if use_dummy_writer:
            # Retire the old stats worker so it cannot flush into a later snapshot session.
            writer = ddtrace.tracer._span_aggregator.writer
            try:
                writer.flush_queue()
                writer.stop()
            except ServiceStatusError:
                # Native exporters exist even when the writer's periodic thread never started.
                shutdown_exporter = getattr(writer, "shutdown_exporter", None)
                if shutdown_exporter is not None:
                    shutdown_exporter()
            ddtrace.tracer._span_aggregator.writer = DummyWriter(trace_flush_enabled=check_test_agent_status())
        yield ddtrace.tracer
    finally:
        # Reset global tracer to original state
        ddtrace.tracer.shutdown()
        # Remove the instance attribute that was set during shutdown, so the class attribute is used again
        if (
            hasattr(ddtrace.tracer, "start_span")
            and ddtrace.tracer.start_span == ddtrace.tracer._start_span_after_shutdown
        ):
            delattr(ddtrace.tracer, "start_span")
        # Tracer uses a singleton pattern. We reinitialize the existing object (not create a new one)
        # because ddtrace.tracer, ddtrace.trace.tracer, ddtrace.internal.core.tracer, etc. all reference
        # the same object. Reinitializing updates all references automatically.
        Tracer._instance = None
        Tracer.__init__(ddtrace.tracer)


@contextlib.contextmanager
def override_dbm_config(values):
    config_keys = ["propagation_mode"]
    originals = dict((key, getattr(dbm_config, key)) for key in config_keys)

    # Override from the passed in keys
    for key, value in values.items():
        if key in config_keys:
            setattr(dbm_config, key, value)
    try:
        dbm_config_listen()
        yield
    finally:
        # Reset all to their original values
        for key, value in originals.items():
            setattr(dbm_config, key, value)
        dbm_config_unlisten()


@contextlib.contextmanager
def override_sys_modules(modules):
    """
    Temporarily override ``sys.modules`` with provided dictionary of modules::

        >>> mock_module = mock.MagicMock()
        >>> mock_module.fn.side_effect = lambda: 'test'
        >>> with self.override_sys_modules(dict(A=mock_module)):
            # Your test
    """
    original = dict(sys.modules)

    sys.modules.update(modules)
    try:
        yield
    finally:
        sys.modules.clear()
        sys.modules.update(original)


class BaseTestCase(SubprocessTestCase):
    """
    BaseTestCase extends ``unittest.TestCase`` to provide some useful helpers/assertions


    Example::

        from tests.utils import BaseTestCase


        class MyTestCase(BaseTestCase):
            def test_case(self):
                with self.override_config('flask', dict(distributed_tracing_enabled=True):
                    pass
    """

    override_env = staticmethod(override_env)
    override_global_config = staticmethod(override_global_config)
    override_config = staticmethod(override_config)
    override_http_config = staticmethod(override_http_config)
    override_sys_modules = staticmethod(override_sys_modules)
    assert_is_measured = staticmethod(assert_is_measured)
    assert_is_not_measured = staticmethod(assert_is_not_measured)


class TestSpanContainer:
    """
    Helper class for a container of Spans.

    Subclasses of this class must implement a `get_spans` method::

        def get_spans(self):
            return []

    This class provides methods and assertions over a list of spans::

        class TestCases(BaseTracerTestCase):
            def test_spans(self):
                # TODO: Create spans

                self.assert_has_spans()
                self.assert_span_count(3)
                self.assert_structure( ... )

                # Grab only the `requests.request` spans
                spans = self.filter_spans(name='requests.request')
    """

    def _ensure_test_spans(self, spans):
        """
        internal helper to ensure the list of spans are all :class:`tests.utils.span.TestSpan`

        :param spans: list of :class:`ddtrace.trace.Span` or :class:`tests.utils.span.TestSpan`
        :type spans: list
        :returns: A list og :class:`tests.utils.span.TestSpan`
        :rtype: list
        """
        return [span if isinstance(span, TestSpan) else TestSpan(span) for span in spans]

    @property
    def spans(self):
        return self._ensure_test_spans(self.get_spans())

    def get_spans(self):
        """subclass required property"""
        raise NotImplementedError

    def get_root_span(self) -> TestSpanNode:
        """
        Helper to get the root span from the list of spans in this container

        :returns: The root span if one was found, None if not, and AssertionError if multiple roots were found
        :rtype: :class:`tests.utils.span.TestSpanNode`, None
        :raises: AssertionError
        """
        return get_root_span(self.spans)

    def get_root_spans(self) -> list[Span]:
        """
        Helper to get all root spans from the list of spans in this container

        :returns: The root spans if any were found, None if not
        :rtype: list of :class:`tests.utils.span.TestSpanNode`, None
        """
        roots = []
        for span in self.spans:
            if span.parent_id is None:
                roots.append(_build_tree(self.spans, span))

        return sorted(roots, key=lambda s: s.start)

    def assert_trace_count(self, count):
        """Assert the number of unique trace ids this container has"""
        trace_count = len(self.get_root_spans())
        assert trace_count == count, f"Trace count {trace_count} != {count}"

    def assert_span_count(self, count):
        """Assert this container has the expected number of spans"""
        assert len(self.spans) == count, f"Span count {len(self.spans)} != {count}"

    def assert_has_spans(self):
        """Assert this container has spans"""
        assert len(self.spans), "No spans found"

    def assert_has_no_spans(self):
        """Assert this container does not have any spans"""
        assert len(self.spans) == 0, f"Span count {len(self.spans)}"

    def filter_spans(self, *args, **kwargs):
        """
        Helper to filter current spans by provided parameters.

        This function will yield all spans whose `TestSpan.matches` function return `True`.

        :param args: Positional arguments to pass to :meth:`tests.utils.span.TestSpan.matches`
        :type args: list
        :param kwargs: Keyword arguments to pass to :meth:`tests.utils.span.TestSpan.matches`
        :type kwargs: dict
        :returns: generator for the matched :class:`tests.utils.span.TestSpan`
        :rtype: generator
        """
        for span in self.spans:
            # ensure we have a TestSpan
            if not isinstance(span, TestSpan):
                span = TestSpan(span)

            if span.matches(*args, **kwargs):
                yield span

    def find_span(self, *args, **kwargs):
        """
        Find a single span matches the provided filter parameters.

        This function will find the first span whose `TestSpan.matches` function return `True`.

        :param args: Positional arguments to pass to :meth:`tests.utils.span.TestSpan.matches`
        :type args: list
        :param kwargs: Keyword arguments to pass to :meth:`tests.utils.span.TestSpan.matches`
        :type kwargs: dict
        :returns: The first matching span
        :rtype: :class:`tests.TestSpan`
        """
        span = next(self.filter_spans(*args, **kwargs), None)
        assert span is not None, f"No span found for filter {args!r} {kwargs!r}, have {len(self.spans)} spans"
        return span


class TracerTestCase(TestSpanContainer, BaseTestCase):
    """
    BaseTracerTestCase is a base test case for when you need access to a dummy tracer and span assertions.
    Uses the global ddtrace.tracer with a DummyWriter to capture spans.
    """

    def setUp(self):
        """Before each test case, configure the global tracer with a DummyWriter"""
        self.scoped_tracer = scoped_tracer()
        self.tracer = self.scoped_tracer.__enter__()
        super().setUp()

    def tearDown(self):
        """After each test case, reset the tracer state"""
        try:
            super().tearDown()
        finally:
            self.scoped_tracer.__exit__(None, None, None)
            self.reset()

    def get_spans(self):
        """Required subclass method for TestSpanContainer"""
        writer = self.tracer._span_aggregator.writer
        if hasattr(writer, "spans"):
            return writer.spans
        return []

    def pop_spans(self) -> list[Span]:
        """Pop and return all spans from the writer"""
        writer = self.tracer._span_aggregator.writer
        if hasattr(writer, "pop"):
            return writer.pop()  # type: ignore[no-any-return]
        return []

    def pop_traces(self) -> list[list[Span]]:
        """Pop and return all traces from the writer"""
        writer = self.tracer._span_aggregator.writer
        if hasattr(writer, "pop_traces"):
            return writer.pop_traces()  # type: ignore[no-any-return]
        return []

    def reset(self):
        """Helper to reset the existing list of spans created"""
        writer = self.tracer._span_aggregator.writer
        if hasattr(writer, "pop"):
            writer.pop()
        if hasattr(writer, "pop_traces"):
            writer.pop_traces()

    def trace(self, *args, **kwargs):
        """Wrapper for self.tracer.trace that returns a TestSpan"""
        return TestSpan(self.tracer.trace(*args, **kwargs))

    def start_span(self, *args, **kwargs):
        """Helper for self.tracer.start_span that returns a TestSpan"""
        return TestSpan(self.tracer.start_span(*args, **kwargs))

    def assert_structure(self, root, children=NO_CHILDREN):
        """Helper to call TestSpanNode.assert_structure on the current root span"""
        root_span = self.get_root_span()
        root_span.assert_structure(root, children)

    @contextlib.contextmanager
    def override_global_tracer(self, tracer=None):
        # TODO(munir): Remove this context manager. We no longer override
        # the global tracer in tests.
        yield


class DummyWriterMixin:
    def __init__(self, *args, **kwargs):
        self.spans: list[Span] = []
        self.traces: list[list[Span]] = []
        self.json_encoder = JSONEncoder()
        self.msgpack_encoder = Encoder(4 << 20, 4 << 20)

    def write(self, spans=None):
        if spans:
            # the traces encoding expect a list of traces so we
            # put spans in a list like we do in the real execution path
            # with both encoders
            traces = [spans]
            self.spans += spans
            self.traces += traces

    def pop(self) -> list[Span]:
        s = self.spans
        self.spans = []
        return s

    def pop_traces(self) -> list[list[Span]]:
        traces = self.traces
        self.traces = []
        return traces


class DummyWriter(DummyWriterMixin, AgentWriterInterface):
    """DummyWriter is a small fake writer used for tests. not thread-safe."""

    def __init__(self, *args, **kwargs):
        # Remove trace_flush_enabled as it's not accepted by NativeWriter/AgentWriter
        self.trace_flush_enabled = kwargs.pop("trace_flush_enabled", False)

        # original call
        if len(args) == 0 and "intake_url" not in kwargs:
            kwargs["intake_url"] = agent_config.trace_agent_url
        kwargs["api_version"] = kwargs.get("api_version", "v0.5")

        # DEV: We don't want to do anything with the response callback
        # so we set it to a no-op lambda function
        kwargs["response_callback"] = lambda *args, **kwargs: None
        kwargs["compute_stats_enabled"] = dd_config._trace_compute_stats
        kwargs["stats_opt_out"] = standalone_config.apm_opt_out
        self._inner_writer = NativeWriter(*args, **kwargs)
        DummyWriterMixin.__init__(self, *args, **kwargs)

    def write(self, spans=None):
        DummyWriterMixin.write(self, spans=spans)
        if spans:
            traces = [spans]
            self.json_encoder.encode_traces(traces)
            self.msgpack_encoder.put(spans)
            self.msgpack_encoder.encode()
            if self.trace_flush_enabled:
                self._inner_writer.write(spans)

    def pop(self):
        return DummyWriterMixin.pop(self)

    def recreate(
        self,
        appsec_enabled: Optional[bool] = None,
        llmobs_enabled: Optional[bool] = None,
        compute_stats_enabled: Optional[bool] = None,
        stats_opt_out: Optional[bool] = None,
    ) -> DummyWriter:
        api_version = "v0.4" if (appsec_enabled or llmobs_enabled) else self._inner_writer._api_version
        return DummyWriter(trace_flush_enabled=self.trace_flush_enabled, api_version=api_version)

    def flush_queue(self, raise_exc: bool = False) -> None:
        self._inner_writer.flush_queue(raise_exc)

    def set_test_session_token(self, token: Optional[str], compute_stats_enabled: Optional[bool] = None) -> None:
        self._inner_writer.set_test_session_token(token, compute_stats_enabled=compute_stats_enabled)

    def stop(self, timeout: Optional[float] = None) -> None:
        try:
            self._inner_writer.stop(timeout=timeout)
        except ServiceStatusError:
            # Nothing starts the inner writer, as no span aggregator installs it: send what it
            # holds, as stopping it would, and release its exporter.
            self._inner_writer.on_shutdown()

    @property
    def interval(self) -> float:
        return self._inner_writer._interval  # type: ignore[no-any-return]

    @interval.setter
    def interval(
        self,
        value: float,
    ) -> None:
        self._inner_writer.interval = value

    def _start_service(self, *args, **kwargs) -> None:
        self._inner_writer._start_service(*args, **kwargs)

    def join(
        self,
        timeout: Optional[float],
    ) -> None:
        self._inner_writer.join(timeout=timeout)

    def periodic(self):
        self._inner_writer.periodic()

    def _stop_service(
        self,
        timeout: Optional[float] = None,
    ) -> None:
        self._inner_writer._stop_service(timeout=timeout)

    def on_shutdown(self):
        self._inner_writer.on_shutdown()

    def __getattr__(self, name: str):
        return self._inner_writer.__getattribute__(name)


class DummyCIVisibilityWriter(DummyWriterMixin, CIVisibilityWriter):
    def __init__(self, *args, **kwargs):
        CIVisibilityWriter.__init__(self, *args, **kwargs)
        DummyWriterMixin.__init__(self, *args, **kwargs)
        self._encoded = None

    def write(self, spans=None):
        DummyWriterMixin.write(self, spans=spans)
        CIVisibilityWriter.write(self, spans=spans)
        # take a snapshot of the writer buffer for tests to inspect
        if spans:
            self._encoded = self._encoder._build_payload([spans])


class TestSpan(Span):
    """
    Test wrapper for a :class:`ddtrace.trace.Span` that provides additional functions and assertions

    Example::

        span = tracer.trace('my.span')
        span = TestSpan(span)

        if span.matches(name='my.span'):
            print('matches')

        # Raises an AssertionError
        span.assert_matches(name='not.my.span', meta={'process_id': getpid()})
    """

    def __init__(self, span):
        """
        Constructor for TestSpan

        :param span: The :class:`ddtrace.trace.Span` to wrap
        :type span: :class:`ddtrace.trace.Span`
        """
        if isinstance(span, TestSpan):
            span = span._span

        # DEV: Use `object.__setattr__` to by-pass this class's `__setattr__`
        object.__setattr__(self, "_span", span)

    def __getattribute__(self, name):
        _span = super().__getattribute__("_span")
        if hasattr(_span, name):
            result = getattr(_span, name)
            # If the attribute returns the wrapped span itself, return the wrapper instead
            if result is _span:
                return self
            return result
        return super().__getattribute__(name)

    def __getattr__(self, key):
        """
        First look for property on the base :class:`ddtrace.trace.Span` otherwise return this object's attribute
        """
        if hasattr(self._span, key):
            return getattr(self._span, key)

        return self.__getattribute__(key)

    def __setattr__(self, key, value):
        """Pass through all assignment to the base :class:`ddtrace.trace.Span`"""
        return setattr(self._span, key, value)

    def __eq__(self, other):
        """
        Custom equality code to ensure we are using the base :class:`ddtrace.trace.Span.__eq__`

        :param other: The object to check equality with
        :type other: object
        :returns: True if equal, False otherwise
        :rtype: bool
        """
        if isinstance(other, TestSpan):
            return other._span == self._span
        elif isinstance(other, Span):
            return other == self._span
        return other == self

    def matches(self, **kwargs):
        """
        Helper function to check if this span's properties matches the expected.

        Example::

            span = TestSpan(span)
            span.matches(name='my.span', resource='GET /')

        :param kwargs: Property/Value pairs to evaluate on this span
        :type kwargs: dict
        :returns: True if the arguments passed match, False otherwise
        :rtype: bool
        """
        for name, value in kwargs.items():
            # Special case for `meta`
            if name == "meta" and not self.meta_matches(value):
                return False

            # Ensure it has the property first
            if not hasattr(self, name):
                return False

            # Ensure the values match
            if getattr(self, name) != value:
                return False

        return True

    def meta_matches(self, meta, exact=False):
        """
        Helper function to check if this span's meta matches the expected

        Example::

            span = TestSpan(span)
            span.meta_matches({'process_id': getpid()})

        :param meta: Property/Value pairs to evaluate on this span
        :type meta: dict
        :param exact: Whether to do an exact match on the meta values or not, default: False
        :type exact: bool
        :returns: True if the arguments passed match, False otherwise
        :rtype: bool
        """
        if exact:
            return self.get_tags() == meta

        for key, value in meta.items():
            if not self._has_attribute(key):
                return False
            if self.get_tag(key) != value:
                return False
        return True

    def assert_matches(self, **kwargs):
        """
        Assertion method to ensure this span's properties match as expected

        Example::

            span = TestSpan(span)
            span.assert_matches(name='my.span')

        :param kwargs: Property/Value pairs to evaluate on this span
        :type kwargs: dict
        :raises: AssertionError
        """
        for name, value in kwargs.items():
            # Special case for `meta`
            if name == "meta":
                self.assert_meta(value)
            elif name == "metrics":
                self.assert_metrics(value)
            else:
                assert hasattr(self, name), f"{self!r} does not have property {name!r}"
                assert getattr(self, name) == value, f"{self!r} property {name}: {getattr(self, name)!r} != {value!r}"

    def assert_meta(self, meta, exact=False):
        """
        Assertion method to ensure this span's meta match as expected

        Example::

            span = TestSpan(span)
            span.assert_meta({'process_id': getpid()})

        :param meta: Property/Value pairs to evaluate on this span
        :type meta: dict
        :param exact: Whether to do an exact match on the meta values or not, default: False
        :type exact: bool
        :raises: AssertionError
        """
        if exact:
            assert self.get_tags() == meta
        else:
            for key, value in meta.items():
                assert self._has_attribute(key), f"{self} meta does not have property {key!r}"
                assert self.get_tag(key) == value, f"{self} meta property {key!r}: {self.get_tag(key)!r} != {value!r}"

    def assert_metrics(self, metrics, exact=False):
        """
        Assertion method to ensure this span's metrics match as expected

        Example::

            span = TestSpan(span)
            span.assert_metrics({'_dd1.sr.eausr': 1})

        :param metrics: Property/Value pairs to evaluate on this span
        :type metrics: dict
        :param exact: Whether to do an exact match on the metrics values or not, default: False
        :type exact: bool
        :raises: AssertionError
        """
        if exact:
            assert self._get_numeric_attributes() == metrics
        else:
            for key, value in metrics.items():
                assert self._has_attribute(key), f"{self} metrics does not have property {key!r}"
                assert self._get_numeric_attribute(key) == value, (
                    f"{self} metrics property {key!r}: {self._get_numeric_attribute(key)!r} != {value!r}"
                )

    def assert_span_event_count(self, count):
        """Assert this span has the expected number of span_events"""
        assert len(self._get_events()) == count, f"Span event count {len(self._get_events())} != {count}"

    def assert_span_event_attributes(self, event_idx, attrs):
        """
        Assertion method to ensure this span's span event match as expected

        Example::

            span = TestSpan(span)
            span.assert_span_event(0, {"exception.type": "builtins.RuntimeError"})

        :param event_idx: id of the span event
        :type event_idx: integer
        """
        span_event_attrs = self._get_events()[event_idx].attributes
        for name, value in attrs.items():
            assert name in span_event_attrs, f"{span_event_attrs!r} does not have property {name!r}"
            assert span_event_attrs[name] == value, (
                f"{span_event_attrs!r} property {name}: {span_event_attrs[name]!r} != {value!r}"
            )


class TracerSpanContainer(TestSpanContainer):
    """
    A class to wrap a :class:`ddtrace.trace.Tracer` with a
    :class:`tests.utils.span.TestSpanContainer` to use in tests
    """

    def __init__(self, tracer):
        if not isinstance(tracer._span_aggregator.writer, DummyWriter):
            raise ValueError("Tracer must have a DummyWriter")
        self.tracer = tracer
        super().__init__()

    @property
    def writer(self):
        return self.tracer._span_aggregator.writer

    def get_spans(self):
        """Required subclass method for TestSpanContainer"""
        return self.writer.spans

    def pop(self):
        """Pop and return all spans from the writer"""
        return self.writer.pop()

    def pop_traces(self):
        """Pop and return all traces from the writer"""
        return self.writer.pop_traces()

    def reset(self):
        """Helper to reset the existing list of spans created"""
        self.writer.pop()


class TestSpanNode(TestSpan, TestSpanContainer):
    """
    A :class:`tests.utils.span.TestSpan` which is used as part of a span tree.

    Each :class:`tests.utils.span.TestSpanNode` represents the current :class:`ddtrace.trace.Span`
    along with any children who have that span as its parent.

    This class can be used to assert on the parent/child relationships between spans.

    Example::

        class TestCase(BaseTestCase):
            def test_case(self):
                # TODO: Create spans

                self.assert_structure( ... )

                tree = self.get_root_span()

                # Find the first child of the root span with the matching name
                request = tree.find_span(name='requests.request')

                # Assert the parent/child relationship of this `request` span
                request.assert_structure( ... )
    """

    def __init__(self, root, children=None):
        super().__init__(root)
        object.__setattr__(self, "_children", children or [])

    def get_spans(self):
        """required subclass property, returns this spans children"""
        return self._children

    def assert_structure(self, root, children=NO_CHILDREN):
        """
        Assertion to assert on the structure of this node and its children.

        This assertion takes a dictionary of properties to assert for this node
        along with a list of assertions to make for its children.

        Example::

            def test_case(self):
                # Assert the following structure
                #
                # One root_span, with two child_spans, one with a requests.request span
                #
                # |                  root_span                |
                # |       child_span       | |   child_span   |
                # | requests.request |
                self.assert_structure(
                    # Root span with two child_span spans
                    dict(name='root_span'),

                    (
                        # Child span with one child of its own
                        (
                            dict(name='child_span'),

                            # One requests.request span with no children
                            (
                                dict(name='requests.request'),
                            ),
                        ),

                        # Child span with no children
                        dict(name='child_span'),
                    ),
                )

        :param root: Properties to assert for this root span, these are passed to
            :meth:`tests.utils.span.TestSpan.assert_matches`
        :type root: dict
        :param children: list of child assertions to make, if children is None then do not make any
            assertions about this nodes children. Each list element must be a list with 2 items
            the first is a ``dict`` of property assertions on that child, and the second is a ``list``
            of child assertions to make.
        :type children: list, None
        :raises:
        """
        self.assert_matches(**root)

        # Give them a way to ignore asserting on children
        if children is None:
            return
        elif children is NO_CHILDREN:
            children = ()

        spans = self.spans
        self.assert_span_count(len(children))
        for i, child in enumerate(children):
            if not isinstance(child, (list, tuple)):
                child = (child, NO_CHILDREN)

            root, _children = child
            spans[i].assert_matches(parent_id=self.span_id, trace_id=self.trace_id, _parent=self)
            spans[i].assert_structure(root, _children)


def _build_tree(
    spans: list[Span],
    root: Span,
) -> TestSpanNode:
    """helper to build a tree structure for the provided root span"""
    children = []
    for span in spans:
        if span.parent_id == root.span_id:
            children.append(_build_tree(spans, span))

    return TestSpanNode(root, children)


def get_root_span(
    spans: list[Span],
) -> TestSpanNode:
    """
    Helper to get the root span from the list of spans in this container

    :returns: The root span if one was found, None if not, and AssertionError if multiple roots were found
    :rtype: :class:`tests.utils.span.TestSpanNode`, None
    :raises: AssertionError
    """
    root = None
    for span in spans:
        if span.parent_id is None:
            if root is not None:
                raise AssertionError(f"Multiple root spans found {root!r} {span!r}")
            root = span

    assert root, f"No root span found in {spans!r}"

    return _build_tree(spans, root)


def assert_dict_issuperset(a, b):
    assert set(a.items()).issuperset(set(b.items())), f"{a} is not a superset of {b}"


@contextmanager
def override_global_tracer(tracer):
    """
    TODO(munir): Remove this context manager. We no longer overrid
    the global tracer in tests.
    """
    yield


class SnapshotFailed(Exception):
    pass


class TestAgentRequest(TypedDict):
    method: str
    url: str
    headers: dict[str, str]
    body: bytes
    status: int
    response: bytes


class TestAgentClient:
    def __init__(self, base_url: str, token: Optional[str] = None) -> None:
        self._base_url = base_url
        self._token = token

    def _url(self, path: str, **params: Any) -> str:
        parsed = parse.urlsplit(path)
        query = dict(parse.parse_qsl(parsed.query))
        query.update(params)
        if self._token is not None:
            query["test_session_token"] = self._token
        return parse.urlunsplit(("", "", parsed.path, parse.urlencode(query), ""))

    def create_connection(self, timeout: float = 5.0) -> httplib.HTTPConnection:
        parsed = parse.urlparse(self._base_url)
        assert parsed.hostname is not None
        connection = httplib.HTTPSConnection if parsed.scheme == "https" else httplib.HTTPConnection
        return connection(parsed.hostname, parsed.port, timeout=timeout)

    def _request(
        self,
        method: str,
        url: str,
        *,
        timeout: float = 5.0,
        retry: bool = True,
    ) -> tuple[int, bytes]:
        deadline = time.monotonic() + timeout
        for attempt in range(3 if retry else 1):
            conn = self.create_connection(timeout=max(0.001, deadline - time.monotonic()))
            try:
                conn.request(method, url)
                response = conn.getresponse()
                return response.status, response.read()
            except (OSError, httplib.HTTPException) as exc:
                remaining = deadline - time.monotonic()
                if not retry or attempt == 2 or remaining <= 0:
                    raise RuntimeError(f"Test agent request failed: {method} {url} at {self._base_url}") from exc
                time.sleep(min(0.1 * 2**attempt, remaining))
            finally:
                conn.close()
        raise AssertionError("Unreachable")

    def requests(self) -> list[TestAgentRequest]:
        status, resp = self._request("GET", self._url("/test/session/requests"))
        assert status == 200, "Failed to get test session requests"
        data = json.loads(resp)
        return cast(list[TestAgentRequest], data)

    def telemetry_requests(self, telemetry_type: Optional[str] = None) -> list[TestAgentRequest]:
        reqs = []
        for req in self.requests():
            if "dd-telemetry-request-type" not in req["headers"]:
                continue

            if telemetry_type is None:
                reqs.append(req)
            elif req["headers"]["dd-telemetry-request-type"] == telemetry_type:
                reqs.append(req)
        return reqs

    def crash_messages(self) -> list[TestAgentRequest]:
        reqs = []
        for req in self.telemetry_requests(telemetry_type="logs"):
            # Parse the json data in order to filter based on "origin" key,
            # but we give the user back just the raw body
            try:
                data = json.loads(base64.b64decode(req["body"]))
            except Exception:
                continue

            if data.get("origin") != "Crashtracker":
                continue

            req["body"] = base64.b64decode(req["body"])
            reqs.append(req)
        return reqs

    def clear(self) -> None:
        status, body = self._request("GET", self._url("/test/session/clear"), retry=False)
        if status != 200:
            raise RuntimeError(f"Failed to clear test session {self._token}: {status} {body!r}")


class SnapshotTest:
    def __init__(self, token: str, *, name: Optional[str] = None, base_url: Optional[str] = None) -> None:
        self.token = token
        self.name = name or token
        self.verify_on_exit = True
        base_url = base_url or ddtrace.tracer.agent_trace_url
        assert base_url is not None, "agent_trace_url must be set for SnapshotTest"
        self._client = TestAgentClient(base_url=base_url, token=token)

    def requests(self) -> list[TestAgentRequest]:
        return self._client.requests()

    def clear(self) -> None:
        """Clear this attempt's captured requests."""
        self._client.clear()

    def wait_for_traces(self, count: int, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        traces: list[list[dict[str, Any]]] = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                pytest.fail(
                    f"Snapshot {self.name} ({self.token}): expected {count} traces, got {len(traces)}: {traces}"
                )
            status, body = self._client._request("GET", self._client._url("/test/session/traces"), timeout=remaining)
            if status != 200:
                pytest.fail(body.decode("utf-8", errors="replace"), pytrace=False)
            traces = json.loads(body)
            if len(traces) >= count:
                return
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))

    def wait_for_spans(self, count: int, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        traces: list[list[dict[str, Any]]] = []
        while True:
            remaining = deadline - time.monotonic()
            span_count = sum(len(trace) for trace in traces)
            if remaining <= 0:
                pytest.fail(f"Snapshot {self.name} ({self.token}): expected {count} spans, got {span_count}: {traces}")
            status, body = self._client._request("GET", self._client._url("/test/session/traces"), timeout=remaining)
            if status != 200:
                pytest.fail(body.decode("utf-8", errors="replace"), pytrace=False)
            traces = json.loads(body)
            if sum(len(trace) for trace in traces) >= count:
                return
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))

    def verify(self, ignores: list[str], timeout: float) -> None:
        agent_dir = os.getenv("DD_TEST_AGENT_SNAPSHOT_DIR")
        if agent_dir is None:
            project_dir = os.getenv("CI_PROJECT_DIR")
            agent_dir = f"{project_dir}/tests/snapshots" if project_dir else "/snapshots"
        url = self._client._url("/test/session/snapshot", ignores=",".join(ignores), file=f"{agent_dir}/{self.name}")
        status, body = self._client._request("GET", url, timeout=timeout, retry=False)
        if status != 200:
            pytest.fail(
                f"Snapshot {self.name} ({self.token}):\n{body.decode('utf-8', errors='replace')}", pytrace=False
            )


@contextmanager
def snapshot_context(
    token: str,
    agent_sample_rate_by_service: Optional[dict[str, float]] = None,
    ignores: Optional[list[str]] = None,
    async_mode: bool = True,
    variants: Optional[dict[str, bool]] = None,
    wait_for_num_traces: Optional[int] = None,
    wait_for_num_spans: Optional[int] = None,
    timeout: float = 5.0,
    subprocess_mode: bool = False,
    compute_stats_enabled: bool = False,
) -> Iterator[SnapshotTest]:
    """Capture one tagged attempt; async_mode is retained for compatibility."""
    if (
        timeout <= 0
        or (wait_for_num_traces is not None and wait_for_num_traces < 0)
        or (wait_for_num_spans is not None and wait_for_num_spans < 0)
    ):
        raise ValueError("Snapshot timeout must be positive and trace and span counts must be nonnegative")
    if variants:
        applicable_variant_ids = [k for (k, v) in variants.items() if v]
        assert len(applicable_variant_ids) == 1
        variant_id = applicable_variant_ids[0]
        token = f"{token}_{variant_id}" if variant_id else token

    ignores = list(ignores or [])
    if not token.startswith("tests.internal.test_process_tags."):
        ignores.append("meta._dd.tags.process")
    ignores.extend(_LLMOBS_SHADOW_IGNORES)
    tracer = ddtrace.tracer
    writer = tracer._span_aggregator.writer
    assert isinstance(writer, (AgentWriterInterface, HTTPWriter)), "Snapshot tests require an HTTP trace writer"
    session = SnapshotTest(uuid4().hex, name=token, base_url=writer.intake_url)
    client = session._client
    old_headers = os.environ.get("_DD_TRACE_WRITER_ADDITIONAL_HEADERS")
    header = "X-Datadog-Test-Session-Token"
    old_token = (
        getattr(writer, "_test_session_token", None)
        if isinstance(writer, AgentWriterInterface)
        else writer._headers.get(header)
    )

    def flush(*, before_start: bool = False) -> None:
        if before_start or not subprocess_mode:
            writer_now = tracer._span_aggregator.writer
            if not isinstance(writer_now, (AgentWriterInterface, HTTPWriter)):
                pytest.fail("Snapshot tests require an HTTP trace writer")
            cast("AgentWriterInterface | HTTPWriter", writer_now).flush_queue(raise_exc=True)

    flush(before_start=True)
    original_compute_stats_enabled = dd_config._trace_compute_stats
    original_stats_env = os.environ.get("DD_TRACE_STATS_COMPUTATION_ENABLED")
    completed = False
    session_started = False
    try:
        headers = parse_tags_str(old_headers or "")
        headers[header] = session.token
        os.environ["_DD_TRACE_WRITER_ADDITIONAL_HEADERS"] = ",".join(f"{k}:{v}" for k, v in headers.items())
        dd_config._trace_compute_stats = compute_stats_enabled
        # Subprocesses must use the same stats setting as the snapshot writer.
        os.environ["DD_TRACE_STATS_COMPUTATION_ENABLED"] = str(compute_stats_enabled).lower()
        if not subprocess_mode:
            if isinstance(writer, AgentWriterInterface):
                writer.set_test_session_token(session.token, compute_stats_enabled=compute_stats_enabled)
            else:
                writer._headers[header] = session.token
        # Retiring the previous exporter can flush a final stats bucket. Do it before
        # opening the new session so trace-only snapshots cannot capture that payload.
        url = client._url(
            "/test/session/start", agent_sample_rate_by_service=json.dumps(agent_sample_rate_by_service or {})
        )
        # Parallel snapshot workers can briefly backlog the shared test agent while
        # opening their isolated sessions. Give session setup three normal request
        # windows without extending snapshot verification or cleanup deadlines.
        status, body = client._request("GET", url, timeout=timeout * 3, retry=False)
        if status != 200:
            pytest.fail(body.decode("utf-8", errors="replace"), pytrace=False)
        session_started = True
        try:
            yield session
            completed = session.verify_on_exit
        finally:
            if completed:
                flush()
            else:
                try:
                    flush()
                except Exception as exc:
                    logging.getLogger(__name__).warning("Snapshot %s cleanup flush failed: %s", token, exc)
        if completed:
            if wait_for_num_traces is not None:
                session.wait_for_traces(wait_for_num_traces, timeout)
            if wait_for_num_spans is not None:
                session.wait_for_spans(wait_for_num_spans, timeout)
            session.verify(ignores, timeout)
    finally:
        if original_stats_env is None:
            os.environ.pop("DD_TRACE_STATS_COMPUTATION_ENABLED", None)
        else:
            os.environ["DD_TRACE_STATS_COMPUTATION_ENABLED"] = original_stats_env
        dd_config._trace_compute_stats = original_compute_stats_enabled
        failed = sys.exc_info()[0] is not None or not session.verify_on_exit
        try:
            if session_started:
                session.clear()
        except Exception:
            if not failed:
                failed = True
                raise
            logging.getLogger(__name__).warning("Snapshot %s cleanup failed", token, exc_info=True)
        finally:
            if old_headers is None:
                os.environ.pop("_DD_TRACE_WRITER_ADDITIONAL_HEADERS", None)
            else:
                os.environ["_DD_TRACE_WRITER_ADDITIONAL_HEADERS"] = old_headers
            if not subprocess_mode:
                writer_now = tracer._span_aggregator.writer
                try:
                    if isinstance(writer_now, AgentWriterInterface):
                        if getattr(writer_now, "_test_session_token", None) == session.token:
                            writer_now.set_test_session_token(
                                old_token, compute_stats_enabled=original_compute_stats_enabled
                            )
                    elif isinstance(writer_now, HTTPWriter) and writer_now._headers.get(header) == session.token:
                        if old_token is None:
                            writer_now._headers.pop(header, None)
                        else:
                            writer_now._headers[header] = old_token
                except Exception:
                    if not failed:
                        raise
                    logging.getLogger(__name__).warning(
                        "Snapshot %s could not restore the writer token", token, exc_info=True
                    )


def snapshot(
    ignores=None,
    include_tracer=False,
    variants=None,
    async_mode=True,
    token_override=None,
    wait_for_num_traces=None,
    wait_for_num_spans=None,
    compute_stats_enabled=False,
):
    """Performs a snapshot integration test with the testing agent.

    All traces sent to the agent will be recorded and compared to a snapshot
    created for the test case.

    :param ignores: A list of keys to ignore when comparing snapshots. To refer
                    to keys in the meta or metrics maps use "meta.key" and
                    "metrics.key"
    """
    ignores = ignores or []

    @wrapt.decorator
    def wrapper(wrapped, instance, args, kwargs):
        clsname = instance.__class__.__name__ if instance is not None else ""

        module = inspect.getmodule(wrapped)

        # Use the module, class, and method name for the baseline filename.
        token = (
            "{}{}{}.{}".format(module.__name__, "." if clsname else "", clsname, wrapped.__name__)
            if token_override is None
            else token_override
        )

        with snapshot_context(
            token,
            ignores=ignores,
            async_mode=async_mode,
            variants=variants,
            wait_for_num_traces=wait_for_num_traces,
            wait_for_num_spans=wait_for_num_spans,
            compute_stats_enabled=compute_stats_enabled,
        ):
            # Run the test.
            if include_tracer:
                kwargs["tracer"] = ddtrace.tracer
            return wrapped(*args, **kwargs)

    def decorate(func):
        decorated = wrapper(func)
        decorated._snapshot_options = {
            "token": token_override,
            "ignores": ignores,
            "variants": variants,
            "async_mode": async_mode,
            "wait_for_num_traces": wait_for_num_traces,
            "wait_for_num_spans": wait_for_num_spans,
            "compute_stats_enabled": compute_stats_enabled,
        }
        return decorated

    return decorate


class AnyStr:
    def __eq__(self, other):
        return isinstance(other, str)


class AnyInt:
    def __eq__(self, other):
        return isinstance(other, int)


class AnyExc:
    def __eq__(self, other):
        return isinstance(other, Exception)


class AnyFloat:
    def __eq__(self, other):
        return isinstance(other, float)


def terminate_process_group(proc: subprocess.Popen[bytes], timeout: float = 3.0) -> None:
    """Stop a server started with start_new_session=True and its children, then reap the server."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        pass
    finally:
        # The parent may exit before a child that ignores SIGTERM.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate(timeout=timeout)


def call_program(*args, **kwargs):
    # TODO(mabdinur): remove and replace with python_process for Python code or run_process for other commands.
    return run_process(*args, **kwargs)


def request_token(request: pytest.FixtureRequest) -> str:
    from tests.conftest import get_original_test_name

    token = ""
    token += request.module.__name__
    token += ".%s" % request.cls.__name__ if request.cls else ""
    token += ".%s" % get_original_test_name(request)
    return token


def package_installed(package_name):
    try:
        importlib_metadata.distribution(package_name)
        return True
    except importlib_metadata.PackageNotFoundError:
        return False


def git_repo_empty(tmpdir):
    """Create temporary empty git directory, meaning no commits/users/repository-url to extract (error)"""
    cwd = str(tmpdir)
    version = subprocess.check_output("git version", shell=True)
    # decode "git version 2.28.0" to (2, 28, 0)
    decoded_version = tuple(int(n) for n in version.decode().strip().split(" ")[-1].split(".") if n.isdigit())
    if decoded_version >= (2, 28):
        # versions starting from 2.28 can have a different initial branch name
        # configured in ~/.gitconfig
        subprocess.check_output("git init --initial-branch=master", cwd=cwd, shell=True)
    else:
        # versions prior to 2.28 will create a master branch by default
        subprocess.check_output("git init", cwd=cwd, shell=True)
    return cwd


def git_repo(git_repo_empty):
    """Create temporary git directory, with one added file commit with a unique author and committer."""
    cwd = git_repo_empty
    subprocess.check_output('git remote add origin "git@github.com:test-repo-url.git"', cwd=cwd, shell=True)
    # Set temporary git directory to not require gpg commit signing
    subprocess.check_output("git config --local commit.gpgsign false", cwd=cwd, shell=True)
    # Set committer user to be "Jane Doe"
    subprocess.check_output('git config --local user.name "Jane Doe"', cwd=cwd, shell=True)
    subprocess.check_output('git config --local user.email "jane@doe.com"', cwd=cwd, shell=True)
    subprocess.check_output("touch tmp.py", cwd=cwd, shell=True)
    subprocess.check_output("git add tmp.py", cwd=cwd, shell=True)
    # Override author to be "John Doe"
    subprocess.check_output(
        'GIT_COMMITTER_DATE="2021-01-20T04:37:21-0400" git commit --date="2021-01-19T09:24:53-0400" '
        '-m "this is a commit msg" --author="John Doe <john@doe.com>" --no-edit',
        cwd=cwd,
        shell=True,
    )
    return cwd


def check_test_agent_status():
    try:
        parsed = parse.urlparse(agent_config.trace_agent_url)
        conn = httplib.HTTPConnection(parsed.hostname, parsed.port)
        conn.request("GET", "/info")
        response = conn.getresponse()
        if response.status == 200:
            return True
        else:
            return False
    except Exception:
        return False


def add_dd_env_variables_to_headers(headers):
    dd_env_vars = {key: value for key, value in os.environ.items() if key.startswith("DD_")}
    dd_env_vars["DD_SERVICE"] = dd_config.service
    dd_env_vars["DD_TRACE_SPAN_ATTRIBUTE_SCHEMA"] = SCHEMA_VERSION

    if dd_env_vars:
        dd_env_vars_string = ",".join(["%s=%s" % (key, value) for key, value in dd_env_vars.items()])
        headers["X-Datadog-Trace-Env-Variables"] = dd_env_vars_string

    return headers


def get_128_bit_trace_id_from_headers(headers):
    tags_value = _DatadogMultiHeader._get_tags_value(headers)
    meta = _DatadogMultiHeader._extract_meta(tags_value)
    return _DatadogMultiHeader._put_together_trace_id(
        meta[HIGHER_ORDER_TRACE_ID_BITS], int(headers["x-datadog-trace-id"])
    )


def _build_env(env=None, file_path=FILE_PATH):
    """When a script runs in a subprocess, there are times in the CI or locally when it's assigned a different
    path than expected. Even worse, we've seen scripts that worked for months suddenly stop working because of this.
    With this function, we always set the path to ensure consistent results both locally and across different
    CI environments
    """
    environ = dict(PATH="%s:%s" % (DDTRACE_PATH, file_path), PYTHONPATH="%s:%s" % (DDTRACE_PATH, file_path))
    if os.environ.get("PATH"):
        environ["PATH"] = "%s:%s" % (os.environ.get("PATH"), environ["PATH"])
    if os.environ.get("PYTHONPATH"):
        environ["PYTHONPATH"] = "%s:%s" % (os.environ.get("PYTHONPATH"), environ["PYTHONPATH"])
    if env:
        for k, v in env.items():
            environ[k] = v
    return environ


_ID = 0


def remote_config_build_payload(product, data, path, sha_hash=None, id_based_on_content=False):
    global _ID
    if not id_based_on_content:
        _ID += 1
    hash_key = str(sha_hash or hash(str(data)))
    return Payload(
        {
            "id": hash_key if id_based_on_content else _ID,
            "product_name": product,
            "sha256_hash": hash_key,
            "length": len(str(data)),
            "tuf_version": 1,
        },
        f"Datadog/1/{product}/{path}",
        data,
    )


@contextmanager
def override_third_party_packages(packages: list[str]):
    try:
        original_callonce = _third_party_packages.__wrapped__.__callonce_result__  # type: ignore[attr-defined]
    except AttributeError:
        original_callonce = None

    # filename_to_package looks the mapping up through the module at call time.
    original_mapping = _packages_module._package_for_root_module_mapping
    mapping = {p: Distribution(p, "0.0.0") for p in packages}

    _third_party_packages.__wrapped__.__callonce_result__ = (packages, None)  # type: ignore[attr-defined]
    _packages_module._package_for_root_module_mapping = lambda: mapping
    filename_to_package.cache_clear()
    is_third_party.cache_clear()

    try:
        yield
    finally:
        if original_callonce is not None:
            _third_party_packages.__wrapped__.__callonce_result__ = original_callonce  # type: ignore[attr-defined]
        else:
            del _third_party_packages.__wrapped__.__callonce_result__  # type: ignore[attr-defined]

        _packages_module._package_for_root_module_mapping = original_mapping

        filename_to_package.cache_clear()
        is_third_party.cache_clear()


def process_tag_reload():
    process_tags.process_tags, process_tags.process_tags_list = process_tags.generate_process_tags()


class _LogsIntakeRequest:
    def __init__(self, path: str, headers: dict[str, str], body: bytes) -> None:
        self.path = path
        self.headers = headers
        self.body = body


class LogsIntakeReceiver:
    """A local HTTP server standing in for the Datadog logs intake; it records the POSTed bodies."""

    def __init__(self) -> None:
        self.requests: list[_LogsIntakeRequest] = []

        class Handler(BaseHTTPRequestHandler):
            intake = self

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                self.intake.requests.append(
                    _LogsIntakeRequest(self.path, {k.lower(): v for k, v in self.headers.items()}, body)
                )
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args: Any) -> None:
                pass

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d" % self.port

    def events(self) -> list[dict[str, Any]]:
        """All events POSTed to the logs intake endpoint (the tracer may reuse the receiver)."""
        events = []
        for request in self.requests:
            if request.path == "/api/v2/logs":
                events.extend(json.loads(request.body))
        return events

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@contextmanager
def logs_intake_receiver() -> Iterator[LogsIntakeReceiver]:
    receiver = LogsIntakeReceiver()
    try:
        yield receiver
    finally:
        receiver.close()
