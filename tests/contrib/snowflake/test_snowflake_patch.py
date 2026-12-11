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

    def assert_module_patched(self, snowflake):
        self.assert_wrapped(snowflake.connect)
        # snowflake-connector-python 5.0 removed the Connect alias.
        if hasattr(snowflake, "Connect"):
            self.assert_wrapped(snowflake.Connect)

    def assert_not_module_patched(self, snowflake):
        self.assert_not_wrapped(snowflake.connect)
        if hasattr(snowflake, "Connect"):
            self.assert_not_wrapped(snowflake.Connect)

    def assert_not_module_double_patched(self, snowflake):
        self.assert_not_double_wrapped(snowflake.connect)
        if hasattr(snowflake, "Connect"):
            self.assert_not_double_wrapped(snowflake.Connect)
