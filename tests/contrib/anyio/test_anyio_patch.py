from ddtrace.contrib.internal.anyio.patch import get_version
from ddtrace.contrib.internal.anyio.patch import patch
from ddtrace.contrib.internal.anyio.patch import unpatch
from ddtrace.internal._context_watcher import context_switches_require_fallback
from tests.contrib.patch import PatchTestCase


class TestAnyIOPatch(PatchTestCase.Base):
    __integration_name__ = "anyio"
    __module_name__ = "anyio"
    __patch_func__ = patch
    __unpatch_func__ = unpatch
    __get_version__ = get_version

    def assert_module_patched(self, module):
        if context_switches_require_fallback():
            self.assert_wrapped(module.to_thread.run_sync)
        else:
            self.assert_not_wrapped(module.to_thread.run_sync)

    def assert_not_module_patched(self, module):
        self.assert_not_wrapped(module.to_thread.run_sync)

    def assert_not_module_double_patched(self, module):
        if context_switches_require_fallback():
            self.assert_not_double_wrapped(module.to_thread.run_sync)
        else:
            self.assert_not_wrapped(module.to_thread.run_sync)


def test_patch_retries_when_context_switch_listeners_appear():
    """uWSGI masters patch this integration before the OTel thread context product registers
    its listeners in the workers, so patch() skipped; the registration must retry it.
    """
    import anyio

    from ddtrace.internal import core
    from ddtrace.internal._context_watcher import PYTHON_CONTEXT_SWITCH_EVENT
    from ddtrace.internal._context_watcher import PYTHON_CONTEXT_SWITCH_LISTENERS_CHANGED
    from ddtrace.internal._context_watcher import context_switches_require_fallback

    unpatch()
    patch()
    assert getattr(anyio, "_datadog_patch", False) is False

    def _listener():
        pass

    core.on(PYTHON_CONTEXT_SWITCH_EVENT, _listener)
    try:
        core.dispatch(PYTHON_CONTEXT_SWITCH_LISTENERS_CHANGED)
        if context_switches_require_fallback():
            assert getattr(anyio, "_datadog_patch", False) is True
        else:
            assert getattr(anyio, "_datadog_patch", False) is False
    finally:
        unpatch()
        core.reset_listeners(PYTHON_CONTEXT_SWITCH_EVENT, _listener)


def test_listener_registration_does_not_patch_after_unpatch():
    """The retry serves the patch the application was given, not a request of its own."""
    import anyio

    from ddtrace.internal import core
    from ddtrace.internal._context_watcher import PYTHON_CONTEXT_SWITCH_EVENT
    from ddtrace.internal._context_watcher import PYTHON_CONTEXT_SWITCH_LISTENERS_CHANGED

    patch()
    unpatch()
    assert getattr(anyio, "_datadog_patch", False) is False

    def _listener():
        pass

    core.on(PYTHON_CONTEXT_SWITCH_EVENT, _listener)
    try:
        core.dispatch(PYTHON_CONTEXT_SWITCH_LISTENERS_CHANGED)
        assert getattr(anyio, "_datadog_patch", False) is False
    finally:
        core.reset_listeners(PYTHON_CONTEXT_SWITCH_EVENT, _listener)
