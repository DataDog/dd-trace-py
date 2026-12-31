"""Tests for physical profiler span-link cleanup."""

import pytest

from ddtrace.internal.datadog.profiling import stack as stack_module
from ddtrace.trace import Tracer
from tests.profiling.collector.test_utils import activate_with_span_links


pytestmark = pytest.mark.skipif(not stack_module.is_available, reason="stack profiler not available")


def test_context_deactivation_clears_physical_span_link(monkeypatch: pytest.MonkeyPatch, tracer: Tracer) -> None:
    cleared = []
    monkeypatch.setattr(stack_module, "clear_span", lambda: cleared.append(True))

    activate_with_span_links(tracer, None)

    assert cleared == [True]
