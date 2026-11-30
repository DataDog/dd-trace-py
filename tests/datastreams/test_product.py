"""The data-streams product plugin: enablement and the exit-signal handler installed at startup."""

import pytest


@pytest.mark.subprocess(
    parametrize={
        "DD_REMOTE_CONFIGURATION_ENABLED": ["true", "false"],
        "DD_DATA_STREAMS_ENABLED": ["true", "false"],
    }
)
def test_enabled_and_activated():
    import os

    from ddtrace.internal.datastreams import product

    rc_enabled = os.environ["DD_REMOTE_CONFIGURATION_ENABLED"] == "true"
    dsm_enabled = os.environ["DD_DATA_STREAMS_ENABLED"] == "true"

    # Remote config alone starts the product, but DSM is only reported active when on.
    assert product.enabled() is (rc_enabled or dsm_enabled)
    assert product.activated() is dsm_enabled


@pytest.mark.subprocess
def test_start_installs_exit_signal_handler_on_main_thread():
    import signal

    from ddtrace.internal.datastreams import product
    from ddtrace.internal.datastreams._exit_signal import exit_signal_callbacks

    assert exit_signal_callbacks._installed_handlers is None
    original_sigterm_handler = signal.getsignal(signal.SIGTERM)

    product.start()

    assert signal.getsignal(signal.SIGTERM) is not original_sigterm_handler
    assert exit_signal_callbacks._installed_handlers == (
        signal.getsignal(signal.SIGTERM),
        signal.getsignal(signal.SIGINT),
    )


@pytest.mark.subprocess(
    parametrize={
        "DD_TRACE_ENABLED": ["true", "false"],
        "DD_REMOTE_CONFIGURATION_ENABLED": ["true", "false"],
        "DD_DATA_STREAMS_ENABLED": ["true", "false"],
    },
)
def test_product_manager_installs_exit_signal_handler_at_startup():
    import os

    import ddtrace.auto  # noqa: F401
    from ddtrace.internal import datastreams
    from ddtrace.internal.datastreams._exit_signal import exit_signal_callbacks
    from ddtrace.internal.products import manager

    rc_enabled = os.environ["DD_REMOTE_CONFIGURATION_ENABLED"] == "true"
    dsm_enabled = os.environ["DD_DATA_STREAMS_ENABLED"] == "true"

    assert "data-streams" in manager.__products__
    if not dsm_enabled:
        # No processor exists, so only the product start could have installed the handler.
        assert datastreams._processor is None
    assert (exit_signal_callbacks._installed_handlers is not None) is (rc_enabled or dsm_enabled)
