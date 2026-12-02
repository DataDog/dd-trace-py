import os
from unittest import mock

import pytest

from ddtrace.constants import SPAN_KIND
from ddtrace.ext import SpanKind
from ddtrace.internal.peer_service.processor import PeerServiceProcessor
from ddtrace.internal.settings.peer_service import PeerServiceConfig
from ddtrace.trace import Span


@pytest.fixture
def peer_service_config():
    return PeerServiceConfig()


@pytest.fixture
def processor(peer_service_config):
    return PeerServiceProcessor(peer_service_config)


@pytest.fixture
def test_span():
    return Span(
        "test_messaging_span",
        service="test_service",
        resource="test_resource",
        span_type="test_span_type",
    )


@pytest.fixture
def test_trace(test_span):
    return [test_span]


@pytest.mark.parametrize("span_kind", [SpanKind.CLIENT, SpanKind.PRODUCER])
def test_processing_peer_service_exists(processor, test_trace, span_kind, peer_service_config):
    processor._set_defaults_enabled = True
    span = test_trace[0]
    span.set_tag(SPAN_KIND, span_kind)
    span.set_tag(peer_service_config.tag_name, "fake_peer_service")
    span.set_tag("out.host", "fake_falue")  # Should not show up
    processor.process_trace(test_trace)

    assert span.get_tag(peer_service_config.tag_name) == "fake_peer_service"
    assert span.get_tag(peer_service_config.source_tag_name) == "peer.service"


@pytest.mark.parametrize("span_kind", [SpanKind.SERVER, SpanKind.CONSUMER])
def test_nothing_happens_for_server_and_consumer(processor, test_trace, span_kind, peer_service_config):
    span = test_trace[0]
    processor._set_defaults_enabled = True
    span.set_tag(SPAN_KIND, span_kind)
    span.set_tag("out.host", "fake_host")
    processor.process_trace(test_trace)

    assert span.get_tag(peer_service_config.source_tag_name) is None


@pytest.mark.parametrize("data_source", PeerServiceConfig.prioritized_data_sources)
def test_existing_data_sources(processor, test_trace, data_source, peer_service_config):
    processor._set_defaults_enabled = True
    span = test_trace[0]
    span.set_tag(SPAN_KIND, SpanKind.CLIENT)
    span.set_tag(data_source, "test_value")

    processor.process_trace(test_trace)

    assert span.get_tag(peer_service_config.tag_name) == "test_value"
    assert span.get_tag(peer_service_config.source_tag_name) == data_source


@pytest.mark.parametrize("data_source", PeerServiceConfig.prioritized_data_sources)
def test_disabled_peer_service(processor, test_trace, data_source, peer_service_config):
    processor._set_defaults_enabled = False
    span = test_trace[0]
    span.set_tag(data_source, "test_value")
    processor.process_trace(test_trace)

    assert span.get_tag(peer_service_config.tag_name) is None
    assert span.get_tag(peer_service_config.source_tag_name) is None


@pytest.mark.parametrize(
    "schema_peer_enabled",
    [
        ("v0", "False", False),
        ("v0", "True", True),
        ("v1", "False", True),
        ("v1", "True", True),
    ],
)
def test_peer_service_enablement(schema_peer_enabled):
    schema_version, env_enabled, expected = schema_peer_enabled

    with mock.patch.dict(os.environ, {"DD_TRACE_PEER_SERVICE_DEFAULTS_ENABLED": env_enabled}):
        with mock.patch("ddtrace.internal.settings.peer_service.SCHEMA_VERSION", schema_version):
            assert PeerServiceConfig().set_defaults_enabled == expected


def test_otel_http_semantics_disable_peer_service_defaults():
    with mock.patch("ddtrace.internal.settings.peer_service.config._otel_trace_semantics_enabled", True):
        assert PeerServiceConfig(set_defaults_enabled=True).set_defaults_enabled is False


@pytest.mark.subprocess(env=dict(DD_TRACE_PEER_SERVICE_DEFAULTS_ENABLED="True"), ddtrace_run=True)
def test_tracer_hooks():
    from ddtrace.constants import SPAN_KIND
    from ddtrace.ext import SpanKind
    from ddtrace.internal.settings.peer_service import PeerServiceConfig
    from ddtrace.trace import tracer

    peer_service_config = PeerServiceConfig()
    span = tracer.trace(
        "test",
        service="test_service",
        resource="test_resource",
        span_type="span_type",
    )
    span.set_tag(SPAN_KIND, SpanKind.CLIENT)
    span.set_tag("out.host", "test_value")

    span.finish()

    assert span.get_tag(peer_service_config.tag_name) == "test_value"
    assert span.get_tag(peer_service_config.source_tag_name) == "out.host"


def test_peer_service_remap(test_trace):
    with mock.patch.dict(os.environ, {"DD_TRACE_PEER_SERVICE_MAPPING": "fake_peer_service:remapped_service"}):
        peer_service_config = PeerServiceConfig(set_defaults_enabled=True)
        processor = PeerServiceProcessor(peer_service_config)
        processor._set_defaults_enabled = True
        span = test_trace[0]
        span.set_tag(SPAN_KIND, SpanKind.CLIENT)
        span.set_tag(peer_service_config.tag_name, "fake_peer_service")
        processor.process_trace(test_trace)

        assert span.get_tag(peer_service_config.tag_name) == "remapped_service"
        assert span.get_tag(peer_service_config.remap_tag_name) == "fake_peer_service"
        assert span.get_tag(peer_service_config.source_tag_name) == "peer.service"


def test_remap_still_happens_when_defaults_disabled(test_trace):
    with mock.patch.dict(os.environ, {"DD_TRACE_PEER_SERVICE_MAPPING": "fake_peer_service:remapped_service"}):
        peer_service_config = PeerServiceConfig(set_defaults_enabled=False)
        processor = PeerServiceProcessor(peer_service_config)
        processor._set_defaults_enabled = False
        span = test_trace[0]
        span.set_tag(peer_service_config.tag_name, "fake_peer_service")
        processor.process_trace(test_trace)

        assert span.get_tag(peer_service_config.tag_name) == "remapped_service"
        assert span.get_tag(peer_service_config.remap_tag_name) == "fake_peer_service"


@pytest.mark.parametrize("defaults_enabled", [False, True])
def test_peer_service_reads_tag_once_per_span(defaults_enabled):
    peer_service_config = PeerServiceConfig(set_defaults_enabled=defaults_enabled)
    processor = PeerServiceProcessor(peer_service_config)

    calls: list[str] = []

    class _StubSpan:
        def __init__(self, tags):
            self._tags = dict(tags)

        def get_tag(self, key: str):
            calls.append(key)
            return self._tags.get(key)

        def _set_attribute(self, key: str, value: str) -> None:
            self._tags[key] = value

    span_with_peer = _StubSpan({peer_service_config.tag_name: "svc-a"})
    span_client_default = _StubSpan({SPAN_KIND: SpanKind.CLIENT, "out.host": "db.local"})
    assert processor.process_trace([]) is None
    assert processor.process_trace([span_with_peer, span_client_default]) == [span_with_peer, span_client_default]

    assert calls.count(peer_service_config.tag_name) == 2
    assert span_with_peer._tags[peer_service_config.source_tag_name] == peer_service_config.tag_name
    if defaults_enabled:
        assert span_client_default._tags[peer_service_config.tag_name] == "db.local"
        assert span_client_default._tags[peer_service_config.source_tag_name] == "out.host"
    else:
        assert peer_service_config.tag_name not in span_client_default._tags


def test_update_peer_service_tags_direct_call(processor, test_span, peer_service_config):
    test_span.set_tag(peer_service_config.tag_name, "direct_peer")
    processor._update_peer_service_tags(test_span)
    assert test_span.get_tag(peer_service_config.source_tag_name) == peer_service_config.tag_name
