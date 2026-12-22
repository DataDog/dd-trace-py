import pika

from ddtrace.contrib.internal.pika.patch import PIKA_VERSION
from ddtrace.contrib.internal.pika.patch import get_version
from ddtrace.contrib.internal.pika.patch import patch
from ddtrace.contrib.internal.pika.patch import unpatch
from tests.contrib.patch import PatchTestCase


class TestPikaPatch(PatchTestCase.Base):
    __integration_name__ = "pika"
    __module_name__ = "pika"
    __patch_func__ = patch
    __unpatch_func__ = unpatch
    __get_version__ = get_version

    def _targets(self, module):
        blocking_channel = module.adapters.blocking_connection.BlockingChannel
        targets = [
            module.channel.Channel.basic_publish,
            module.channel.Channel.basic_consume,
            module.channel.Channel.basic_get,
            blocking_channel.basic_publish,
            blocking_channel.basic_consume,
            blocking_channel.basic_get,
            blocking_channel.consume,
        ]
        if PIKA_VERSION >= (1, 5, 0):
            thread_safe_channel = module.adapters.thread_safe_connection.Channel
            targets += [
                thread_safe_channel.basic_publish,
                thread_safe_channel.basic_consume,
                thread_safe_channel.basic_get,
            ]
        return targets

    def assert_module_patched(self, pika):
        for target in self._targets(pika):
            self.assert_wrapped(target)

    def assert_not_module_patched(self, pika):
        for target in self._targets(pika):
            self.assert_not_wrapped(target)

    def assert_not_module_double_patched(self, pika):
        for target in self._targets(pika):
            self.assert_not_double_wrapped(target)


def teardown_module():
    unpatch()
    assert not getattr(pika, "_datadog_patch", False)
