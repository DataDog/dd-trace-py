import warnings

import pytest

from ddtrace._trace.provider import DefaultContextProvider
from ddtrace._trace.provider import _BaseContextProvider
from ddtrace.internal import core
from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning
import ddtrace.trace as trace_api
from ddtrace.trace import Context


def test_legacy_provider_read_warns_and_returns_internal_provider(tracer):
    with pytest.warns(DDTraceDeprecationWarning, match="Tracer.context_provider is deprecated"):
        provider = tracer.context_provider
    assert provider is tracer._context_provider


@pytest.mark.parametrize("configure", ["attribute", "keyword", "positional"])
def test_legacy_provider_configuration_warns_and_preserves_hooks(tracer, configure):
    activated = []

    class CustomProvider(DefaultContextProvider):
        def activate(self, context):
            activated.append(context)
            super().activate(context)

    provider = CustomProvider()
    with pytest.warns(DDTraceDeprecationWarning, match="context_provider.*deprecated") as recorded:
        if configure == "attribute":
            tracer.context_provider = provider
        elif configure == "keyword":
            tracer.configure(context_provider=provider)
        else:
            tracer.configure(provider)
    assert len(recorded) == 1
    assert tracer._context_provider is provider

    with warnings.catch_warnings():
        warnings.simplefilter("error", DDTraceDeprecationWarning)
        with tracer.trace("parent") as parent:
            with tracer.trace("child") as child:
                assert child._parent is parent
            assert tracer.current_span() is parent
        assert tracer.current_span() is None
    assert activated == [parent, child, parent, None]


def test_private_provider_preserves_core_storage_and_activation_events(tracer):
    observed = []

    def listener(provider, context):
        observed.append((provider, context))

    remote = Context(trace_id=123, span_id=456)
    core.on("ddtrace.context_provider.activate", listener)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", DDTraceDeprecationWarning)
            with tracer._activate_context(remote):
                assert core.get_current_value(core.Product.APM) is remote
                with tracer.trace("request") as span:
                    assert span.parent_id == remote.span_id
                    assert tracer.current_trace_context() is span.context
                assert tracer.current_trace_context() is remote
            assert tracer.current_span() is None
        assert observed == [(tracer._context_provider, value) for value in (remote, span, remote, None)]
    finally:
        core.reset_listeners("ddtrace.context_provider.activate", listener)


def test_public_provider_import_remains_available_with_warning():
    assert "BaseContextProvider" not in vars(trace_api)
    with pytest.warns(DDTraceDeprecationWarning, match="BaseContextProvider is deprecated and will be removed"):
        from ddtrace.trace import BaseContextProvider as legacy_provider

    assert legacy_provider is _BaseContextProvider


def test_old_provider_module_import_is_deprecated_for_removal():
    with pytest.warns(DDTraceDeprecationWarning, match="BaseContextProvider is deprecated and will be removed"):
        from ddtrace._trace.provider import BaseContextProvider as legacy_provider

    assert legacy_provider is _BaseContextProvider

    class CustomProvider(legacy_provider):
        def _has_active_context(self):
            return False

        def active(self):
            return None

    assert CustomProvider()() is None


def test_native_provider_base_is_private():
    assert _BaseContextProvider.__name__ == "_BaseContextProvider"
    assert DefaultContextProvider.__base__ is _BaseContextProvider
    with pytest.raises(TypeError, match="abstract class _BaseContextProvider"):
        _BaseContextProvider()


def test_unknown_trace_attribute_still_raises():
    with pytest.raises(AttributeError, match="has no attribute 'missing_provider'"):
        getattr(trace_api, "missing_provider")
