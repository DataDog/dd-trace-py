import contextvars

import pytest

from ddtrace.internal import core
from ddtrace.internal.core import ContextVarKey


@pytest.mark.parametrize("key", [ContextVarKey.APM, ContextVarKey.CI_VISIBILITY, ContextVarKey.LLMOBS])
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
        other = ContextVarKey.LLMOBS if key != ContextVarKey.LLMOBS else ContextVarKey.APM
        with pytest.raises(ValueError):
            core.reset_current_value(other, token)
        assert core.get_current_value(key) == "parent"
        core.reset_current_value(key, token)
        assert core.get_current_value(key) is None
        assert copied.run(core.get_current_value, key) == "child"
        with pytest.raises(RuntimeError):
            core.reset_current_value(key, token)

    contextvars.Context().run(check)


@pytest.mark.parametrize("key", [ContextVarKey.APM, ContextVarKey.CI_VISIBILITY, ContextVarKey.LLMOBS])
def test_reset_preserves_other_product_updates_from_finalizers(key):
    def check():
        other = ContextVarKey.CI_VISIBILITY if key == ContextVarKey.LLMOBS else ContextVarKey.LLMOBS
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
