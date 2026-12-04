"""Make the submodules of a package bridged to a split package resolve to the split package's modules.

A package bridge replaces ``ddtrace.internal.telemetry`` in ``sys.modules`` with ``_ddtrace_internal.telemetry``.
``import ddtrace.internal.telemetry.writer`` would then search that package's ``__path__`` and load ``writer.py`` a
second time, under the ddtrace name, with its own state. The finder below resolves such a submodule to the split
package's module object instead, lazily, so a bridge does not import every submodule up front. A submodule the split
package does not have falls through to the regular finders (dd-trace-py may keep some, e.g. ``wrapping.context``).
"""

from importlib.abc import Loader
from importlib.abc import MetaPathFinder
from importlib.machinery import ModuleSpec
from importlib.util import find_spec
from importlib.util import spec_from_loader
import sys
from types import ModuleType
from typing import Optional
from typing import Sequence


class _AliasLoader(Loader):
    def __init__(self, target: str) -> None:
        self.target = target

    def create_module(self, spec: ModuleSpec) -> ModuleType:
        __import__(self.target)
        return sys.modules[self.target]

    def exec_module(self, module: ModuleType) -> None:
        pass


class _AliasFinder(MetaPathFinder):
    def __init__(self) -> None:
        self.packages: dict[str, str] = {}

    def find_spec(
        self, fullname: str, path: Optional[Sequence[str]], target: Optional[ModuleType] = None
    ) -> Optional[ModuleSpec]:
        package, _, _ = fullname.rpartition(".")
        real_package = self.packages.get(package)
        if real_package is None:
            return None
        real = real_package + fullname[len(package) :]
        if real not in sys.modules and find_spec(real) is None:
            return None
        return spec_from_loader(fullname, _AliasLoader(real))


_finder = _AliasFinder()


def alias_submodules(name: str, target: str) -> None:
    """Resolve the submodules of package ``name`` to those of ``target`` (``name`` is already ``target``)."""
    _finder.packages[name] = target
    if _finder not in sys.meta_path:
        sys.meta_path.insert(0, _finder)
