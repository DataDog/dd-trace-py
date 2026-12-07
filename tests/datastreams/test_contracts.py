"""DSM's listeners for the schema and processor lookup events in ddtrace.internal.core.events."""

from unittest import mock

import pytest

from ddtrace.ext import schema as SCHEMA_TAGS
from ddtrace.internal import core
from ddtrace.internal import datastreams
from ddtrace.internal.core.events.schema import SchemaOperationEvent
from ddtrace.internal.datastreams.schemas.schema import Schema
from ddtrace.trace import tracer


class _Iterator:
    def __init__(self):
        self.walks = 0

    def iterate_over_schema(self, builder):
        self.walks += 1
        builder.should_extract_schema("Msg", 1)
        builder.add_property("Msg", "id", False, "integer", None, None, "int64", None)


def _dispatch(span, iterator, operation="serialization"):
    core.dispatch_event(
        SchemaOperationEvent(span=span, operation=operation, schema_type="avro", schema_name="Msg", iterator=iterator)
    )


@pytest.fixture
def processor():
    p = mock.Mock()
    p.can_sample_schema.return_value = True
    p.try_sample_schema.return_value = 3
    p.get_schema.side_effect = lambda name, iterator: Schema('{"openapi": "3.0.0"}', "42")
    with mock.patch.object(datastreams, "data_streams_processor", lambda: p):
        yield p


def test_schema_operation_without_processor_leaves_span_and_schema_alone():
    iterator = _Iterator()
    with mock.patch.object(datastreams, "data_streams_processor", lambda: None):
        with tracer.trace("op") as span:
            _dispatch(span, iterator)

    assert span.get_tag(SCHEMA_TAGS.SCHEMA_TYPE) is None
    assert iterator.walks == 0


def test_schema_operation_sampled_enriches_span(processor):
    iterator = _Iterator()
    with tracer.trace("op") as span:
        span.context.sampling_priority = 1
        _dispatch(span, iterator)

    assert span.get_tag(SCHEMA_TAGS.SCHEMA_TYPE) == "avro"
    assert span.get_tag(SCHEMA_TAGS.SCHEMA_NAME) == "Msg"
    assert span.get_tag(SCHEMA_TAGS.SCHEMA_OPERATION) == "serialization"
    assert span.get_tag(SCHEMA_TAGS.SCHEMA_DEFINITION) == '{"openapi": "3.0.0"}'
    assert span.get_tag(SCHEMA_TAGS.SCHEMA_ID) == "42"
    assert span.get_metric(SCHEMA_TAGS.SCHEMA_WEIGHT) == 3
    processor.get_schema.assert_called_once_with("Msg", iterator)


@pytest.mark.parametrize(
    "can_sample,priority,weight",
    [(False, 1, 3), (True, 0, 3), (True, 1, 0)],
)
def test_schema_operation_not_sampled_skips_schema(processor, can_sample, priority, weight):
    processor.can_sample_schema.return_value = can_sample
    processor.try_sample_schema.return_value = weight
    with tracer.trace("op") as span:
        span.context.sampling_priority = priority
        _dispatch(span, _Iterator())

    assert span.get_tag(SCHEMA_TAGS.SCHEMA_TYPE) == "avro"
    assert span.get_tag(SCHEMA_TAGS.SCHEMA_DEFINITION) is None
    processor.get_schema.assert_not_called()


def test_schema_builder_walks_iterator_once_per_schema_name():
    from ddtrace.internal.datastreams.schemas.schema_builder import SchemaBuilder

    iterator = _Iterator()
    name = "test_contracts.Unique"
    try:
        first = SchemaBuilder.get_schema(name, iterator)
        second = SchemaBuilder.get_schema(name, iterator)
    finally:
        SchemaBuilder.CACHE.pop(name, None)

    assert first is second
    assert iterator.walks == 1


@pytest.mark.subprocess(env={"DD_DATA_STREAMS_ENABLED": "true"}, err=None)
def test_deprecated_tracer_accessor_returns_dsm_processor():
    import warnings

    from ddtrace.internal.datastreams import data_streams_processor
    from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning
    from ddtrace.trace import tracer

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        processor = tracer.data_streams_processor

    assert processor is not None
    assert processor is data_streams_processor()
    assert any(issubclass(w.category, DDTraceDeprecationWarning) for w in caught)


@pytest.mark.subprocess(env={"DD_DATA_STREAMS_ENABLED": "false"})
def test_deprecated_tracer_accessor_returns_none_when_dsm_disabled():
    import warnings

    from ddtrace.trace import tracer

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert tracer.data_streams_processor is None
