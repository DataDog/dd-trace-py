import asyncio
import contextvars
import gc
import weakref

import pytest

from ddtrace.internal import core
from ddtrace.internal.native._native import DD_CONTEXTVAR
from ddtrace.internal.native._native import ExecutionContextVar
from ddtrace.internal.native._native import current_execution_state
from ddtrace.trace import tracer


def test_operation_exit_preserves_independent_trace_activation():
    caller = tracer.context_provider.active()
    try:
        with core.context_with_data("operation") as operation:
            span = tracer.trace("manual")
            assert current_execution_state().operation is operation
            assert tracer.current_span() is span
        assert core.current is operation.parent
        assert tracer.current_span() is span
        span.finish()
    finally:
        tracer.context_provider.activate(caller)


def test_trace_activation_preserves_operation():
    with core.context_with_data("operation") as operation:
        with tracer.trace("manual") as span:
            assert core.current is operation
            assert DD_CONTEXTVAR.get() is span
        assert core.current is operation


def test_binding_reset_preserves_other_updates():
    a = ExecutionContextVar("a", default="default")
    b = ExecutionContextVar("b", default=None)
    token = a.set("outer")
    b.set("other")
    a.reset(token)
    assert a.get() == "default"
    assert b.get() == "other"
    with pytest.raises(RuntimeError):
        a.reset(token)


def test_binding_token_validation_does_not_change_state():
    a = ExecutionContextVar("same-name", default=None)
    b = ExecutionContextVar("same-name", default=None)
    token = a.set("outer")
    before = current_execution_state()
    with pytest.raises(ValueError):
        b.reset(token)
    assert current_execution_state() is before
    with pytest.raises(ValueError):
        contextvars.copy_context().run(a.reset, token)
    assert current_execution_state() is before
    a.reset(token)


def test_binding_default_and_explicit_none():
    var = ExecutionContextVar("value", default="fallback")
    assert var.get() == "fallback"
    assert var.get("argument") == "argument"
    token = var.set(None)
    assert token.var is var
    assert token.old_value is contextvars.Token.MISSING
    assert var.get("argument") is None
    var.reset(token)
    assert var.get() == "fallback"


def test_sibling_task_bindings_are_isolated():
    var = ExecutionContextVar("task", default=None)

    async def run():
        ready = asyncio.Event()
        release = asyncio.Event()
        var.set("parent")

        async def child():
            token = var.set("child")
            ready.set()
            await asyncio.wait_for(release.wait(), 5)
            assert var.get() == "child"
            var.reset(token)
            assert var.get() == "parent"

        task = asyncio.create_task(child())
        await asyncio.wait_for(ready.wait(), 5)
        assert var.get() == "parent"
        release.set()
        await asyncio.wait_for(task, 5)
        assert var.get() == "parent"

    asyncio.run(run())


def test_one_contextvar_carries_operation_and_native_activation():
    with core.context_with_data("operation") as operation:
        with tracer.trace("manual"):
            state = current_execution_state()
            values = contextvars.copy_context().items()
            assert sum(value is state for _, value in values) == 1
            assert state.operation is operation
            assert not any(var.name in ("datadog_contextvar", "ExecutionContext_var") for var, _ in values)


def test_execution_state_cycles_are_collectable():
    class Holder:
        pass

    def create_cycle():
        holder = Holder()
        reference = weakref.ref(holder)
        var = ExecutionContextVar("cycle", default=None)
        token = var.set(holder)
        holder.state = current_execution_state()
        var.reset(token)
        return reference

    reference = create_cycle()
    gc.collect()
    assert reference() is None


def test_explicit_snapshot_restore_restores_all_bindings():
    a = ExecutionContextVar("snapshot-a", default=None)
    b = ExecutionContextVar("snapshot-b", default=None)
    before = current_execution_state()
    token = a.set("a")
    b.set("b")
    token.restore()
    assert current_execution_state() is before
    assert a.get() is None
    assert b.get() is None
    with pytest.raises(RuntimeError):
        token.restore()


def test_projection_default_cycles_are_collectable():
    class Holder:
        pass

    def create_cycle():
        holder = Holder()
        reference = weakref.ref(holder)
        holder.var = ExecutionContextVar("default-cycle", default=holder)
        return reference

    reference = create_cycle()
    gc.collect()
    assert reference() is None
