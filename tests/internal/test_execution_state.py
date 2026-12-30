import contextvars

import pytest

from ddtrace.internal import core
from ddtrace.internal.ci_visibility.context import CIContextProvider
from ddtrace.internal.core import Product
from ddtrace.llmobs._context import LLMObsContextProvider
from ddtrace.trace import Context


@pytest.mark.parametrize("key", [Product.APM, Product.CI_VISIBILITY, Product.LLMOBS])
def test_product_reset_preserves_context_and_token_ownership(key):
    def check():
        assert core.get_current_value(key) is None
        token = core.set_current_value(key, "parent")
        copied = contextvars.copy_context()
        assert copied.run(core.get_current_value, key) == "parent"
        copied.run(core.set_current_value, key, "child")
        assert core.get_current_value(key) == "parent"
        with pytest.raises(ValueError):
            copied.run(core.reset_current_value, key, token)
        assert copied.run(core.get_current_value, key) == "child"
        other = Product.LLMOBS if key != Product.LLMOBS else Product.APM
        with pytest.raises(ValueError):
            core.reset_current_value(other, token)
        assert core.get_current_value(key) == "parent"
        core.reset_current_value(key, token)
        assert core.get_current_value(key) is None
        assert copied.run(core.get_current_value, key) == "child"
        with pytest.raises(RuntimeError):
            core.reset_current_value(key, token)

    contextvars.Context().run(check)


@pytest.mark.parametrize("key", [Product.APM, Product.CI_VISIBILITY, Product.LLMOBS])
def test_reset_preserves_other_product_updates_from_finalizers(key):
    def check():
        other = Product.CI_VISIBILITY if key == Product.LLMOBS else Product.LLMOBS
        observed = []

        class Finalizer:
            def __del__(self):
                observed.append(core.get_current_value(other))
                core.set_current_value(other, "from-finalizer")

        core.set_current_value(other, "before")
        token = core.set_current_value(key, Finalizer())
        core.set_current_value(other, "latest")
        core.reset_current_value(key, token)
        assert observed == ["latest"]
        assert core.get_current_value(other) == "from-finalizer"

    contextvars.Context().run(check)


def test_llmobs_repairs_finished_span_and_notifies_once(tracer, mocker):
    provider = LLMObsContextProvider()
    with tracer.trace("parent", span_type="llm") as parent:
        with tracer.start_span("middle", child_of=parent) as middle:
            with tracer.start_span("child", child_of=middle) as child:
                pass
            listener = mocker.Mock()
            core.on("ddtrace.context_provider.activate", listener)
            token = core.set_current_value(Product.LLMOBS, child)
            try:
                listener.assert_not_called()
                assert provider.active() is parent
                assert provider.active() is parent
                listener.assert_called_once_with(provider, parent)
            finally:
                core.reset_current_value(Product.LLMOBS, token)
                core.reset_listeners("ddtrace.context_provider.activate", listener)


def test_ci_provider_restores_context_without_changing_apm(tracer):
    with tracer.trace("apm") as apm_span:
        provider = CIContextProvider()
        ci_parent = Context(trace_id=1, span_id=2)
        ci_parent._reactivate = True
        try:
            with tracer.start_span("ci", child_of=ci_parent) as ci_span:
                provider.activate(ci_span)
                assert provider.active() is ci_span
                assert tracer.current_span() is apm_span
                assert core.get_current_value(Product.APM) is apm_span
            assert provider.active() is ci_parent
            assert tracer.current_span() is apm_span
        finally:
            provider.activate(None)
