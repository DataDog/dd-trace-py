import pytest

from ddtrace.internal.logger import log_filter
from ddtrace.vendor.dogstatsd.base import log


def test_dogstatsd_logger():
    """Ensure dogstatsd logger is initialized as a rate limited logger"""
    assert log_filter in log.filters


@pytest.mark.subprocess()
def test_importing_the_vendored_dogstatsd_does_not_install_the_module_watchdog():
    """The vendored dogstatsd must not install the module watchdog process-wide.

    ddtrace/vendor/__init__.py used to register a module hook for the vendored dogstatsd,
    which installed the watchdog whenever any vendored package was imported. The log
    override now lives in ddtrace/vendor/dogstatsd/__init__.py, applied on first import.
    """
    from ddtrace.internal.logger import log_filter
    from ddtrace.internal.module import ModuleWatchdog
    import ddtrace.vendor.dogstatsd.base as base

    assert log_filter in base.log.filters
    assert not ModuleWatchdog.is_installed()
