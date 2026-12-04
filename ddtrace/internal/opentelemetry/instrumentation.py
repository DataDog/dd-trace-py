"""Opt-in bootstrap for the experimental OTel-backed integrations."""

from importlib import import_module
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version
from importlib.util import find_spec
import sys
from types import ModuleType
from typing import Any

from ddtrace.internal import core
from ddtrace.internal.products import manager
from ddtrace.internal.settings import env


_INTEGRATIONS = {
    "flask": ("flask", "opentelemetry-instrumentation-flask"),
    "psycopg": ("psycopg2", "opentelemetry-instrumentation-psycopg2"),
    "kafka": ("confluent_kafka", "opentelemetry-instrumentation-confluent-kafka"),
    "redis": ("redis", "opentelemetry-instrumentation-redis"),
    "openai": ("openai", "opentelemetry-instrumentation-genai-openai"),
}
_active: dict[str, ModuleType] = {}
_products_started = False


def discover() -> list[str]:
    """Find supported instrumentations whose package and application library are installed."""
    available = []
    for name, (library, package) in _INTEGRATIONS.items():
        try:
            version(package)
        except PackageNotFoundError:
            continue
        if find_spec(library) is not None:
            available.append(name)
    return available


def patch(*integrations: str) -> None:
    """Enable named integrations, or discover installed members of the v2 sample."""
    global _products_started
    selected = list(integrations) if integrations else discover()
    for name in selected:
        if name not in _INTEGRATIONS:
            raise ValueError("Unknown v2 integration: " + name)
    if not selected:
        return

    # Optional OTel dependencies must load after the native context entry point is selected.
    if "opentelemetry.context" not in sys.modules:
        env["OTEL_PYTHON_CONTEXT"] = "ddcontextvars_context"
    context = import_module("opentelemetry.context")
    runtime = import_module("ddtrace.internal.opentelemetry.context")
    if not isinstance(context._RUNTIME_CONTEXT, runtime.DDRuntimeContext):
        raise RuntimeError("Set OTEL_PYTHON_CONTEXT=ddcontextvars_context before importing OpenTelemetry")
    api = import_module("opentelemetry.trace")
    provider_type = import_module("ddtrace.opentelemetry").TracerProvider
    provider: Any = api.get_tracer_provider()
    if isinstance(provider, api.ProxyTracerProvider):
        provider = provider_type()
        api.set_tracer_provider(provider)
    elif not isinstance(provider, provider_type):
        raise RuntimeError("A different OpenTelemetry tracer provider is already configured")

    enabled = []
    # Product startup must not auto-patch libraries selected for the v2 adapters.
    core.root.set_item("v2.integrations", set(_active).union(selected))
    try:
        if not _products_started:
            manager.run_protocol()
            # Tracing post-preload enables legacy patch_all; only IAST needs its import hooks here.
            for name, product in manager.products:
                if name == "iast" and product.enabled():
                    product.post_preload()
            _products_started = True
        for name in selected:
            if name in _active:
                continue
            try:
                module = import_module("ddtrace.contrib.internal.v2." + name + ".patch")
            except ImportError as error:
                raise ImportError("Install ddtrace[otel-" + name + "] and its application library") from error
            module.patch(provider)
            _active[name] = module
            enabled.append(name)
    except BaseException:
        if enabled:
            unpatch(*reversed(enabled))
        raise
    finally:
        core.root.set_item("v2.integrations", set(_active))


def unpatch(*integrations: str) -> None:
    """Remove v2 wrappers; leave the provider and product lifecycles in place."""
    for name in integrations or tuple(reversed(_active)):
        module = _active.pop(name, None)
        if module is not None:
            module.unpatch()
    core.root.set_item("v2.integrations", set(_active))
