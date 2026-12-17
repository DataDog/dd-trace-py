import importlib

import pytest


@pytest.mark.parametrize(
    "name",
    [
        "forksafe",
        "threads",
        "periodic",
        "packages",
        "settings.env",
        "settings._core",
        "logger.setup",
        "telemetry",
        "telemetry.writer",
        "telemetry.dependency_tracker",
        "http_client",
    ],
)
def test_wave2_bridge_shares_module_state(name, monkeypatch):
    legacy = importlib.import_module(f"ddtrace.internal.{name}")
    shared = importlib.import_module(f"_ddtrace_internal.{name}")
    assert legacy is shared
    monkeypatch.setattr(legacy, "_bridge_identity_probe", object(), raising=False)
    assert legacy._bridge_identity_probe is shared._bridge_identity_probe


@pytest.mark.subprocess(env={"DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false"})
def test_disabled_telemetry_legacy_submodule_is_not_loaded_twice():
    import sys

    from _ddtrace_internal import telemetry as shared

    import ddtrace.internal.telemetry as legacy

    assert legacy is shared
    assert "_ddtrace_internal.telemetry.writer" not in sys.modules
    assert not shared.telemetry_writer.started

    from importlib import import_module

    from _ddtrace_internal.telemetry import writer as shared_writer

    from ddtrace.internal.telemetry import writer

    assert writer is shared_writer
    assert import_module("ddtrace.internal.telemetry.writer") is shared_writer
    assert shared_writer.__spec__.name == "_ddtrace_internal.telemetry.writer"
