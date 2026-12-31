from collections.abc import Generator
from functools import partial
from importlib import import_module
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest

from ddtrace.contrib.internal.psycopg.async_connection import patched_connect_async_factory
from ddtrace.contrib.internal.psycopg.patch import _patch
from ddtrace.contrib.internal.psycopg.patch import _unpatch
from ddtrace.trace import tracer
from tests.utils import TracerSpanContainer
from tests.utils import override_config


@pytest.fixture
def connection(monkeypatch: pytest.MonkeyPatch) -> Generator[SimpleNamespace, None, None]:
    _unpatch(psycopg)
    connection = SimpleNamespace(closed=False, dsn="dbname=test host=localhost")

    def connect(*args: Any, **kwargs: Any) -> SimpleNamespace:
        return connection

    async def async_connect(*args: Any, **kwargs: Any) -> SimpleNamespace:
        return connection

    monkeypatch.setattr(psycopg, "connect", connect)
    monkeypatch.setattr(psycopg.Connection, "connect", classmethod(connect))
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", classmethod(async_connect))
    patch_module = import_module("ddtrace.contrib.internal.psycopg.patch")
    monkeypatch.setattr(patch_module, "_original_connect", psycopg.Connection.__dict__["connect"])
    monkeypatch.setattr(patch_module, "_original_async_connect", psycopg.AsyncConnection.__dict__["connect"])
    try:
        with override_config("psycopg", {"trace_connect": True}):
            _patch(psycopg)
            yield connection
    finally:
        _unpatch(psycopg)


@pytest.mark.parametrize("entry_point", ["module", "class"])
def test_retained_connect_after_unpatch(
    connection: SimpleNamespace, test_spans: TracerSpanContainer, entry_point: str
) -> None:
    retained_connect = psycopg.connect if entry_point == "module" else psycopg.Connection.connect
    assert retained_connect().__wrapped__ is connection
    assert len(test_spans.pop()) == 1

    _unpatch(psycopg)
    assert retained_connect().__wrapped__ is connection
    assert test_spans.pop() == []

    _patch(psycopg)
    assert retained_connect().__wrapped__ is connection
    assert len(test_spans.pop()) == 1


@pytest.mark.asyncio
async def test_retained_async_connect_after_unpatch(
    connection: SimpleNamespace, test_spans: TracerSpanContainer
) -> None:
    retained_connect = psycopg.AsyncConnection.connect
    assert (await retained_connect()).__wrapped__ is connection
    assert len(test_spans.pop()) == 1

    _unpatch(psycopg)
    assert (await retained_connect()).__wrapped__ is connection
    assert test_spans.pop() == []

    _patch(psycopg)
    assert (await retained_connect()).__wrapped__ is connection
    assert len(test_spans.pop()) == 1


@pytest.mark.parametrize("trace_connect, tracing_enabled", [(False, True), (True, False)])
def test_unnamed_connect_when_connect_is_not_traced(
    connection: SimpleNamespace,
    test_spans: TracerSpanContainer,
    monkeypatch: pytest.MonkeyPatch,
    trace_connect: bool,
    tracing_enabled: bool,
) -> None:
    def connect(*args: Any, **kwargs: Any) -> SimpleNamespace:
        return connection

    _unpatch(psycopg)
    monkeypatch.setattr(psycopg, "connect", partial(connect))
    monkeypatch.setattr(tracer, "enabled", tracing_enabled)
    with override_config("psycopg", {"trace_connect": trace_connect}):
        _patch(psycopg)
        assert psycopg.connect().__wrapped__ is connection
    assert test_spans.pop() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("trace_connect, tracing_enabled", [(False, True), (True, False)])
async def test_unnamed_async_connect_when_connect_is_not_traced(
    connection: SimpleNamespace,
    test_spans: TracerSpanContainer,
    monkeypatch: pytest.MonkeyPatch,
    trace_connect: bool,
    tracing_enabled: bool,
) -> None:
    async def connect(*args: Any, **kwargs: Any) -> SimpleNamespace:
        return connection

    traced_connect = patched_connect_async_factory(psycopg)
    monkeypatch.setattr(tracer, "enabled", tracing_enabled)
    with override_config("psycopg", {"trace_connect": trace_connect}):
        assert (await traced_connect(partial(connect), None, (), {})).__wrapped__ is connection
    assert test_spans.pop() == []
