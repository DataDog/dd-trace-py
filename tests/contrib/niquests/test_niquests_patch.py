from ddtrace.contrib.internal.niquests.patch import get_version
from ddtrace.contrib.internal.niquests.patch import patch
from ddtrace.contrib.internal.niquests.patch import unpatch
from tests.contrib.patch import PatchTestCase


class TestNiquestsPatch(PatchTestCase.Base):
    __integration_name__ = "niquests"
    __module_name__ = "niquests"
    __patch_func__ = patch
    __unpatch_func__ = unpatch
    __get_version__ = get_version

    def assert_module_patched(self, niquests):
        self.assert_wrapped(niquests.Session.send)
        self.assert_wrapped(niquests.AsyncSession.send)
        self.assert_wrapped(niquests.adapters.HTTPAdapter.send)

    def assert_not_module_patched(self, niquests):
        self.assert_not_wrapped(niquests.Session.send)
        self.assert_not_wrapped(niquests.AsyncSession.send)
        self.assert_not_wrapped(niquests.adapters.HTTPAdapter.send)

    def assert_not_module_double_patched(self, niquests):
        self.assert_not_double_wrapped(niquests.Session.send)
        self.assert_not_double_wrapped(niquests.AsyncSession.send)
        self.assert_not_double_wrapped(niquests.adapters.HTTPAdapter.send)
