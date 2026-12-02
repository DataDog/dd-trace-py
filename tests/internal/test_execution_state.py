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
    other = b.set("other")
    a.reset(token)
    assert a.get() == "default"
    assert b.get() == "other"
    b.reset(other)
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


def test_builtin_providers_share_storage_and_preserve_independent_values():
    from ddtrace.internal.ci_visibility.context import CIContextProvider
    from ddtrace.llmobs._context import LLMObsContextProvider
    from ddtrace.trace import Context

    snapshot = DD_CONTEXTVAR.set(DD_CONTEXTVAR.get())
    try:
        ci = CIContextProvider()
        llm = LLMObsContextProvider()
        native_context = Context(trace_id=1, span_id=2)
        ci_context = Context(trace_id=3, span_id=4)
        llm_context = Context(trace_id=5, span_id=6)
        tracer.context_provider.activate(native_context)
        ci.activate(ci_context)
        llm.activate(llm_context)
        with core.context_with_data("products"):
            assert tracer.context_provider.active() is native_context
            assert ci.active() is ci_context
            assert llm.active() is llm_context
            state = current_execution_state()
            assert sum(value is state for _, value in contextvars.copy_context().items()) == 1
            names = {var.name for var, _ in contextvars.copy_context().items()}
            assert "datadog_civisibility_contextvar" not in names
            assert "datadog_llmobs_contextvar" not in names
        assert ci.active() is ci_context
        assert llm.active() is llm_context
    finally:
        snapshot.restore()


def test_product_token_reset_preserves_native_changes():
    from ddtrace.llmobs._context import _DD_LLMOBS_CONTEXTVAR
    from ddtrace.trace import Context

    snapshot = DD_CONTEXTVAR.set(DD_CONTEXTVAR.get())
    try:
        before = _DD_LLMOBS_CONTEXTVAR.get()
        token = _DD_LLMOBS_CONTEXTVAR.set(Context(trace_id=1, span_id=2))
        native_context = Context(trace_id=3, span_id=4)
        tracer.context_provider.activate(native_context)
        _DD_LLMOBS_CONTEXTVAR.reset(token)
        assert _DD_LLMOBS_CONTEXTVAR.get() is before
        assert tracer.context_provider.active() is native_context
    finally:
        snapshot.restore()


def test_routing_context_uses_shared_binding_without_changing_ownership():
    from ddtrace.llmobs._routing import _ROUTING_CONTEXTVAR
    from ddtrace.llmobs._routing import get_routing_context

    before = get_routing_context()
    value = {"targets": [{"api_key": "test-key"}]}
    token = _ROUTING_CONTEXTVAR.set(value)
    try:
        assert get_routing_context() is value
        assert not any(var.name == "dd_llmobs_routing_context" for var, _ in contextvars.copy_context().items())
    finally:
        _ROUTING_CONTEXTVAR.reset(token)
    assert get_routing_context() is before
