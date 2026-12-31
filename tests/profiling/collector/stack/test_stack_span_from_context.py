from typing import Any

import pytest

from ddtrace.internal.native._native import BaseContextProvider
from ddtrace.internal.native._native import DefaultContextProvider
from ddtrace.internal.profiling import tracer_hooks
from ddtrace.trace import Tracer


class _SubclassedProvider(DefaultContextProvider):
    pass


class _OwnStorageProvider(BaseContextProvider):
    def activate(self, ctx: Any) -> None:
        super().activate(ctx)

    def active(self) -> Any:
        return None


@pytest.mark.parametrize(
    "provider,expected",
    [
        (DefaultContextProvider(), True),
        (_SubclassedProvider(), False),
        (_OwnStorageProvider(), False),
    ],
)
def test_provider_keeps_span_in_contextvar(provider: Any, expected: bool) -> None:
    assert tracer_hooks._provider_keeps_span_in_contextvar(provider) is expected


@pytest.mark.parametrize("provider,expected", [(DefaultContextProvider(), [True, False]), (_OwnStorageProvider(), [False])])
def test_link_spans_sets_span_from_context(monkeypatch: pytest.MonkeyPatch, provider: Any, expected: list) -> None:
    calls: list = []
    monkeypatch.setattr(tracer_hooks.stack, "set_span_from_context", calls.append)
    tracer = Tracer()
    monkeypatch.setattr(tracer, "context_provider", provider)

    unlink = tracer_hooks.link_spans(tracer)()
    unlink()

    assert calls == expected
