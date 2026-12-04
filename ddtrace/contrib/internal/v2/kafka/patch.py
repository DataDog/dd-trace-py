from types import SimpleNamespace
from typing import Any

import confluent_kafka
from opentelemetry import trace
from opentelemetry.instrumentation.confluent_kafka import AutoInstrumentedConsumer
from opentelemetry.instrumentation.confluent_kafka import AutoInstrumentedProducer
from opentelemetry.instrumentation.confluent_kafka import ConfluentKafkaInstrumentor
from opentelemetry.trace import TracerProvider
from wrapt import wrap_function_wrapper

from ddtrace.contrib.internal.v2._utils import check_patch
from ddtrace.contrib.internal.v2._utils import native_span
from ddtrace.internal import core
from ddtrace.internal.utils.wrappers import unwrap


_patched = False
_originals: dict[tuple[Any, str], Any] = {}


def get_version() -> str:
    return str(confluent_kafka.__version__)


def _supported_versions() -> dict[str, str]:
    return {"confluent-kafka": ">=1.8.2"}


def _consumer(instance: Any) -> Any:
    config = instance.config or {}
    auto_commit = config.get("enable.auto.commit", True)
    if isinstance(auto_commit, str):
        auto_commit = auto_commit.lower() == "true"
    return SimpleNamespace(_group_id=config.get("group.id", ""), _auto_commit=auto_commit)


def _produce(wrapped: Any, instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    if len(args) > 7:
        return wrapped(*args, **kwargs)
    # The native DSM callback expects optional arguments by name.
    optional = ("key", "partition", "on_delivery", "timestamp", "headers")
    for name, value in zip(optional, args[2:]):
        if name in kwargs:
            raise TypeError("Multiple values for Kafka produce argument: " + name)
        kwargs[name] = value
    args = args[:2]
    span = native_span(trace.get_current_span(), "kafka", "worker")
    topic = kwargs.get("topic") or args[0]
    with core.context_with_data("v2.kafka.produce", kafka_topic=topic):
        core.dispatch("kafka.produce.start", (instance, args, kwargs, False, span))
        return wrapped(*args, **kwargs)


def _consume(wrapped: Any, instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    result = wrapped(*args, **kwargs)
    for message in result if isinstance(result, list) else [result]:
        if message is None or message.error() is not None:
            continue
        span = native_span(trace.get_current_span(), "kafka", "worker")
        with core.context_with_data("v2.kafka.consume", kafka_topic=message.topic()):
            core.dispatch("kafka.consume.start", (_consumer(instance), message, span))
    return result


def _commit(wrapped: Any, instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    core.dispatch("kafka.commit.start", (_consumer(instance), args, kwargs))
    return wrapped(*args, **kwargs)


def patch(provider: TracerProvider) -> None:
    global _patched
    if _patched:
        return
    instrumentor = ConfluentKafkaInstrumentor()
    check_patch(confluent_kafka, instrumentor)
    for owner, names in (
        (AutoInstrumentedProducer, ("produce",)),
        (AutoInstrumentedConsumer, ("poll", "consume", "close", "commit")),
    ):
        for name in names:
            _originals[owner, name] = getattr(owner, name)
    # DSM needs the producer span active, so its hook sits inside OTel's wrapper.
    wrap_function_wrapper(AutoInstrumentedProducer, "produce", _produce)
    try:
        instrumentor.instrument(tracer_provider=provider)
        wrap_function_wrapper(AutoInstrumentedConsumer, "poll", _consume)
        wrap_function_wrapper(AutoInstrumentedConsumer, "consume", _consume)
        wrap_function_wrapper(AutoInstrumentedConsumer, "commit", _commit)
    except BaseException:
        for (owner, name), method in _originals.items():
            setattr(owner, name, method)
        _originals.clear()
        raise
    _patched = True


def unpatch() -> None:
    global _patched
    if _patched:
        for name in ("poll", "consume", "commit"):
            unwrap(AutoInstrumentedConsumer, name)
        ConfluentKafkaInstrumentor().uninstrument()
        for (owner, name), method in _originals.items():
            setattr(owner, name, method)
        _originals.clear()
        _patched = False
