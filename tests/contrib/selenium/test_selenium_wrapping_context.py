"""Storage lifecycle of the selenium wrapping contexts.

No browser: the context is exercised over a plain function, which is all that is needed to observe
what it leaves behind on the context variable.
"""

from unittest import mock

import pytest

from ddtrace.contrib.internal.selenium.patch import SeleniumGetWrappingContext
from ddtrace.internal.wrapping.context import _STORAGE_PREV


def _chain_depth(context) -> int:
    """How many per-call storage dicts the context still holds on its context variable."""
    depth = 0
    storage = context._storage.get()
    while storage is not None:
        depth += 1
        storage = storage.get(_STORAGE_PREV)
    return depth


def _target(self, value):
    if value == "boom":
        raise RuntimeError("boom")
    return value


@pytest.fixture
def dispatch_event():
    with mock.patch("ddtrace.contrib.internal.selenium.patch.core.dispatch_event") as dispatch_event:
        yield dispatch_event


@pytest.fixture
def context(dispatch_event):
    ctx = SeleniumGetWrappingContext(_target)
    ctx.wrap()
    try:
        yield ctx
    finally:
        ctx.unwrap()


def test_a_successful_call_leaves_no_storage_behind(context, dispatch_event):
    assert _target(None, "ok") == "ok"

    dispatch_event.assert_called_once()
    assert _chain_depth(context) == 0


def test_repeated_calls_do_not_accumulate_storage(context):
    for _ in range(50):
        _target(None, "ok")

    # Regression: __return__ used to return the value without chaining to super(), so every
    # successful call chained another dict onto the context variable for the thread's lifetime.
    assert _chain_depth(context) == 0


def test_a_failing_call_leaves_no_storage_behind(context):
    with pytest.raises(RuntimeError):
        _target(None, "boom")

    assert _chain_depth(context) == 0


def test_failing_instrumentation_neither_leaks_nor_reaches_the_caller(context, dispatch_event):
    dispatch_event.side_effect = ValueError("instrumentation is broken")

    assert _target(None, "ok") == "ok"
    assert _chain_depth(context) == 0
