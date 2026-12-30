from ddtrace.contrib.internal.snowflake.patch import get_version
from ddtrace.contrib.internal.snowflake.patch import patch
from ddtrace.contrib.internal.snowflake.patch import unpatch
from tests.contrib.patch import PatchTestCase


class TestSnowflakePatch(PatchTestCase.Base):
    __integration_name__ = "snowflake"
    __module_name__ = "snowflake.connector"
    __patch_func__ = patch
    __unpatch_func__ = unpatch
    __get_version__ = get_version

    @staticmethod
    def _connect_targets(snowflake):
        # snowflake-connector-python 5.0 removed the Connect alias.
        names = ("connect", "Connect") if hasattr(snowflake, "Connect") else ("connect",)
        return [getattr(snowflake, name) for name in names]

    def assert_module_patched(self, snowflake):
        for target in self._connect_targets(snowflake):
            self.assert_wrapped(target)

    def assert_not_module_patched(self, snowflake):
        for target in self._connect_targets(snowflake):
            self.assert_not_wrapped(target)

    def assert_not_module_double_patched(self, snowflake):
        for target in self._connect_targets(snowflake):
            self.assert_not_double_wrapped(target)
