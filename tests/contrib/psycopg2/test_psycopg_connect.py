from types import SimpleNamespace
from typing import Any

import psycopg2
import pytest

from ddtrace.contrib.internal.psycopg.patch import _patch
from ddtrace.contrib.internal.psycopg.patch import _unpatch
from tests.utils import TracerSpanContainer
from tests.utils import override_config


def test_retained_connect_after_unpatch(monkeypatch: pytest.MonkeyPatch, test_spans: TracerSpanContainer) -> None:
    _unpatch(psycopg2)
    connection = SimpleNamespace(closed=False, dsn="dbname=test host=localhost")

    def connect(*args: Any, **kwargs: Any) -> SimpleNamespace:
        return connection

    monkeypatch.setattr(psycopg2, "connect", connect)
    try:
        with override_config("psycopg", {"trace_connect": True}):
            _patch(psycopg2)
            retained_connect = psycopg2.connect
            assert retained_connect().__wrapped__ is connection
            assert len(test_spans.pop()) == 1

            _unpatch(psycopg2)
            assert retained_connect().__wrapped__ is connection
            assert test_spans.pop() == []

            _patch(psycopg2)
            assert retained_connect().__wrapped__ is connection
            assert len(test_spans.pop()) == 1
    finally:
        _unpatch(psycopg2)
