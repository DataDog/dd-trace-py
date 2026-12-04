import contextvars

import pytest

from ddtrace.internal import core
from ddtrace.internal.core import ProductKey
from ddtrace.llmobs._utils import get_llmobs_context


@pytest.mark.parametrize("key", [ProductKey.APM, ProductKey.CI_VISIBILITY, ProductKey.LLMOBS])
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
        other = ProductKey.LLMOBS if key != ProductKey.LLMOBS else ProductKey.APM
        with pytest.raises(ValueError):
            core.reset_current_value(other, token)
        assert core.get_current_value(key) == "parent"
        core.reset_current_value(key, token)
        assert core.get_current_value(key) is None
        assert copied.run(core.get_current_value, key) == "child"
        with pytest.raises(RuntimeError):
            core.reset_current_value(key, token)

    contextvars.Context().run(check)


@pytest.mark.parametrize("key", [ProductKey.APM, ProductKey.CI_VISIBILITY, ProductKey.LLMOBS])
def test_reset_preserves_other_product_updates_from_finalizers(key):
    def check():
        other = ProductKey.CI_VISIBILITY if key == ProductKey.LLMOBS else ProductKey.LLMOBS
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
    with tracer.trace("parent", span_type="llm") as parent:
        with tracer.start_span("middle", child_of=parent) as middle:
            with tracer.start_span("child", child_of=middle) as child:
                pass
            listener = mocker.Mock()
            core.on("ddtrace.context_provider.activate", listener)
            token = core.set_current_value(ProductKey.LLMOBS, child)
            try:
                listener.assert_not_called()
                assert get_llmobs_context() is parent
                assert get_llmobs_context() is parent
                listener.assert_called_once_with(ProductKey.LLMOBS, parent)
            finally:
                core.reset_current_value(ProductKey.LLMOBS, token)
                core.reset_listeners("ddtrace.context_provider.activate", listener)
