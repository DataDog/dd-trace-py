import pytest


@pytest.mark.subprocess(
    env={
        "_DD_GLOBAL_TRACER_INIT": "false",
        "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false",
        "AWS_LAMBDA_MICROVM_IMAGE_ARN": None,
    }
)
def test_deferred_global_initialization_keeps_registration_imports_lazy() -> None:
    import sys

    import ddtrace  # noqa: F401

    for module in (
        "ddtrace.trace",
        "ddtrace._trace._registration",
        "ddtrace._trace.subscribers",
        "ddtrace.internal.core",
        "ddtrace.internal.core.subscriber",
    ):
        assert module not in sys.modules, module


@pytest.mark.subprocess(
    env={
        "_DD_GLOBAL_TRACER_INIT": "false",
        "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false",
        "AWS_LAMBDA_MICROVM_IMAGE_ARN": None,
    }
)
def test_wsgi_request_contract_does_not_import_contrib() -> None:
    import sys

    from ddtrace._trace.wsgi import WSGIRequestEvent
    from ddtrace.internal import core

    assert WSGIRequestEvent.event_name == "web.request.wsgi"
    assert not any(name == "ddtrace.contrib" or name.startswith("ddtrace.contrib.") for name in tuple(sys.modules))
    assert "ddtrace._trace.subscribers" not in sys.modules
    assert "ddtrace.trace" not in sys.modules
    assert not core.has_listeners("context.started.web.request.wsgi")
    assert not core.has_listeners("web.response.started")
    assert not core.has_listeners("context.started.web.request")


@pytest.mark.subprocess(env=dict(_DD_GLOBAL_TRACER_INIT="false"))
def test_tracing_subscriber_definitions_do_not_register_listeners() -> None:
    from importlib import import_module
    from importlib import reload

    from ddtrace._trace._registration import subscriber_bundles
    from ddtrace.internal import core
    from ddtrace.internal.core.subscriber import ContextSubscriber

    assert {bundle.module.rsplit(".", 1)[-1] for bundle in subscriber_bundles} >= {
        "_base",
        "http_client",
        "messaging",
        "kafka",
        "rabbitmq",
        "llm",
        "molten",
        "aws_durable",
        "browser",
        "web_framework",
    }
    modules = {bundle.module: import_module(bundle.module) for bundle in subscriber_bundles}
    for bundle in subscriber_bundles:
        bundle.unregister()
    for module in modules.values():
        reload(module)
    for bundle in subscriber_bundles:
        module = modules[bundle.module]
        for name in bundle.subscribers:
            subscriber = getattr(module, name)
            for event_name in subscriber.event_names:
                prefix = "context.started." if issubclass(subscriber, ContextSubscriber) else ""
                assert not core.has_listeners(prefix + event_name), (name, event_name)


@pytest.mark.subprocess(env=dict(_DD_GLOBAL_TRACER_INIT="false"))
def test_product_start_restores_all_tracing_families_without_duplicates() -> None:
    from importlib import import_module

    from ddtrace import config
    from ddtrace._trace import product
    from ddtrace._trace._registration import subscriber_bundles
    from ddtrace._trace.events import TracingEvent
    from ddtrace.internal import core
    from ddtrace.internal.core.subscriber import ContextSubscriber
    from ddtrace.internal.settings.integration import IntegrationConfig
    from ddtrace.trace import tracer

    product.start()
    for bundle in subscriber_bundles:
        bundle.unregister()
        module = import_module(bundle.module)
        for name in bundle.subscribers:
            subscriber = getattr(module, name)
            for event_name in subscriber.event_names:
                prefix = "context.started." if issubclass(subscriber, ContextSubscriber) else ""
                assert not core.has_listeners(prefix + event_name), (name, event_name)

    product.start()
    product.start()
    for bundle in subscriber_bundles:
        module = import_module(bundle.module)
        for name in bundle.subscribers:
            subscriber = getattr(module, name)
            for event_name in subscriber.event_names:
                prefixes = (
                    ("context.started.", "context.ended.") if issubclass(subscriber, ContextSubscriber) else ("",)
                )
                for prefix in prefixes:
                    assert core.has_listeners(prefix + event_name), (name, event_name)

    with core.context_with_event(
        TracingEvent.create(
            component="registration-test",
            integration_config=IntegrationConfig(config, "registration-test"),
            operation_name="registration.request",
            span_type="custom",
            span_kind="internal",
        )
    ) as ctx:
        span = ctx.get_item("_inner_span")
        assert span is not None
        assert tracer.current_span() is span
    assert span.finished
    assert tracer.current_span() is None


@pytest.mark.subprocess(parametrize={"DD_TRACE_ENABLED": ["true", "false"]})
def test_manual_initialization_activates_all_families_without_optional_sdks() -> None:
    from importlib import import_module
    import sys

    import ddtrace
    from ddtrace._trace._registration import subscriber_bundles
    from ddtrace.internal import core
    from ddtrace.internal.core.subscriber import ContextSubscriber
    from ddtrace.internal.settings._config import config
    from ddtrace.trace import tracer

    assert tracer.enabled is config._tracing_enabled
    assert "ddtrace.contrib" not in sys.modules
    import ddtrace.contrib  # noqa: F401

    for event_name in ("llm.request", "http.client.request", "messaging.produce", "messaging.consume"):
        assert core.has_listeners("context.started." + event_name), event_name
    for bundle in subscriber_bundles:
        module = import_module(bundle.module)
        for name in bundle.subscribers:
            subscriber = getattr(module, name)
            for event_name in subscriber.event_names:
                prefix = "context.started." if issubclass(subscriber, ContextSubscriber) else ""
                assert core.has_listeners(prefix + event_name), (name, event_name)
    assert "ray" not in sys.modules
    assert "ddtrace._trace.subscribers.ray" not in sys.modules
    assert "aws_durable_execution_sdk_python" not in sys.modules
    assert "vllm" not in sys.modules
    assert ddtrace.tracer is tracer

    from ddtrace._trace import product

    product.start()
    assert "ray" not in sys.modules
    assert "ddtrace._trace.subscribers.ray" not in sys.modules


@pytest.mark.subprocess(env=dict(_DD_GLOBAL_TRACER_INIT="false"), parametrize={"DD_TRACE_ENABLED": ["true", "false"]})
def test_deferred_global_initialization_preserves_manual_tracing() -> None:
    import ddtrace.contrib  # noqa: F401
    from ddtrace.internal import core
    from ddtrace.trace import tracer

    for event_name in ("http.client.request", "llm.request", "messaging.produce", "messaging.consume"):
        assert core.has_listeners("context.started." + event_name), event_name
        assert core.has_listeners("context.ended." + event_name), event_name
    # Error recording and the web request bundle are available with manual tracing.
    assert core.has_listeners("context.started.web.request")
    assert core.has_listeners("context.ended.web.request")
    assert core.has_listeners("context.started.web.request.wsgi")
    assert core.has_listeners("web.response.started")
    assert core.has_listeners("context.exception")
    assert tracer is not None


def test_ray_registration_waits_for_patch_import(monkeypatch: pytest.MonkeyPatch) -> None:
    from importlib.machinery import ModuleSpec
    import sys
    from types import ModuleType
    from unittest.mock import Mock

    from ddtrace._trace import _registration

    ray_patch = ModuleType("ddtrace.contrib.internal.ray.patch")
    ray_patch.__spec__ = ModuleSpec(ray_patch.__name__, loader=None)
    monkeypatch.setattr(ray_patch.__spec__, "_initializing", True, raising=False)
    monkeypatch.setitem(sys.modules, ray_patch.__name__, ray_patch)
    ray_bundle = Mock()
    monkeypatch.setattr(_registration, "RAY_SUBSCRIBERS", ray_bundle)

    _registration.register_subscribers(())
    ray_bundle.register.assert_not_called()

    monkeypatch.setattr(ray_patch.__spec__, "_initializing", False)
    _registration.register_subscribers(())
    ray_bundle.register.assert_called_once_with()


@pytest.mark.subprocess(
    env={"_DD_GLOBAL_TRACER_INIT": "false"},
    parametrize={"DD_TRACE_ENABLED": ["true", "false"]},
)
def test_manual_tracing_restores_exception_recording_without_product_startup() -> None:
    import sys
    from unittest import mock

    from ddtrace import config
    from ddtrace._trace._registration import MANUAL_SUBSCRIBER_BUNDLES
    from ddtrace._trace._registration import register_subscribers
    from ddtrace._trace.events import TracingEvent
    import ddtrace.contrib  # noqa: F401
    from ddtrace.internal import core
    from ddtrace.internal.core import event_hub
    from ddtrace.internal.core.events.exception import ContextExceptionEvent
    from ddtrace.internal.settings.integration import IntegrationConfig
    from ddtrace.internal.span_bus import span_from_context
    from ddtrace.trace import tracer

    assert core.has_listeners("context.exception")
    event_hub.reset()
    assert not core.has_listeners("context.exception")
    assert not core.has_listeners("context.started.span.lifecycle")
    register_subscribers(MANUAL_SUBSCRIBER_BUNDLES)
    register_subscribers(MANUAL_SUBSCRIBER_BUNDLES)
    assert core.has_listeners("context.exception")
    assert not core.has_listeners("context.started.web.request")
    assert "openai" not in sys.modules

    event = TracingEvent.create(
        component="registration-test",
        integration_config=IntegrationConfig(config, "registration-test"),
        operation_name="manual.request",
        span_type="custom",
        span_kind="internal",
    )
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        assert span is not None
        with mock.patch.object(
            type(span), "set_exc_info", autospec=True, side_effect=type(span).set_exc_info
        ) as record:
            try:
                raise ValueError("manual operation failed")
            except ValueError:
                core.dispatch_event(ContextExceptionEvent(context=ctx, exc_info=sys.exc_info()))
            assert record.call_count == 1
        assert span.error == 1
        assert span.get_tag("error.message") == "manual operation failed"
        assert span.get_tag("error.type") == "builtins.ValueError"
        assert not span.finished
    assert span.finished
    assert tracer.current_span() is None


@pytest.mark.subprocess()
def test_subscriber_package_activation_registers_without_import_hooks() -> None:
    import sys

    import ddtrace
    from ddtrace._trace import subscribers  # noqa: F401
    from ddtrace.internal import core

    # Manual instrumentation does not run the product manager, so loading this package activates every tracing family.
    assert core.has_listeners("context.started.web.request")
    for event_name in ("http.client.request", "llm.request", "messaging.produce", "messaging.consume"):
        assert core.has_listeners("context.started." + event_name), event_name
    assert not [finder for finder in sys.meta_path if type(finder).__module__.startswith("wrapt")]
    assert ddtrace.tracer is not None


@pytest.mark.subprocess(env=dict(_DD_GLOBAL_TRACER_INIT="false"))
def test_subscriber_package_activation_under_deferred_init() -> None:
    import sys

    from ddtrace._trace import subscribers  # noqa: F401
    from ddtrace.internal import core
    from ddtrace.internal.core.events.exception import ContextExceptionEvent

    # In deferred mode the manual families, including exception recording, and the web
    # bundle load with this package: WSGI requests need the web subscribers to create their spans.
    assert core.has_listeners("context.started.web.request")
    assert core.has_listeners("context.started.web.request.wsgi")
    assert core.has_listeners(ContextExceptionEvent.event_name)
    assert not [finder for finder in sys.meta_path if type(finder).__module__.startswith("wrapt")]
