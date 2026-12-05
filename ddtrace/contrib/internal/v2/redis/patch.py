from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.trace import TracerProvider
import redis

from ddtrace.contrib.internal.v2._utils import check_patch
from ddtrace.contrib.internal.v2._utils import native_span


_patched = False


class _Tracer:
    def __init__(self, tracer: Any) -> None:
        self._tracer = tracer

    def start_span(self, name: str, *args: Any, **kwargs: Any) -> Any:
        span: Any = self._tracer.start_span(name, *args, **kwargs)
        span.name = name
        return span

    @contextmanager
    def start_as_current_span(self, name: str, *args: Any, **kwargs: Any) -> Iterator[Any]:
        with self._tracer.start_as_current_span(name, *args, **kwargs) as span:
            # The upstream Redis instrumentation reads the SDK-only name attribute.
            setattr(span, "name", name)
            yield span


class _Provider:
    def __init__(self, provider: TracerProvider) -> None:
        self._provider = provider

    def get_tracer(self, *args: Any, **kwargs: Any) -> Any:
        return _Tracer(self._provider.get_tracer(*args, **kwargs))


def get_version() -> str:
    return str(redis.__version__)


def _supported_versions() -> dict[str, str]:
    return {"redis": ">=3.0"}


def _request(span: Any, instance: Any, args: Any, kwargs: Any) -> None:
    native_span(span, "redis", "redis")


def patch(provider: TracerProvider) -> None:
    global _patched
    if not _patched:
        instrumentor = RedisInstrumentor()
        check_patch(redis, instrumentor)
        instrumentor.instrument(tracer_provider=_Provider(provider), request_hook=_request)
        _patched = True


def unpatch() -> None:
    global _patched
    if _patched:
        RedisInstrumentor().uninstrument()
        _patched = False
