"""Resolve legacy telemetry submodules without loading their source twice."""

from importlib import import_module
from importlib.abc import Loader
from importlib.machinery import ModuleSpec
from importlib.util import find_spec
import sys
from types import ModuleType
from typing import Optional
from typing import Sequence


class _TelemetryAliasLoader(Loader):
    def __init__(self, name: str) -> None:
        self.name = name
        self._shared_spec: Optional[ModuleSpec] = None

    def create_module(self, spec: ModuleSpec) -> ModuleType:
        module = import_module(self.name)
        self._shared_spec = module.__spec__
        return module

    def exec_module(self, module: ModuleType) -> None:
        # The import machinery assigns the legacy spec even to an existing module.
        module.__spec__ = self._shared_spec


class _TelemetryAliasFinder:
    def find_spec(
        self, fullname: str, path: Optional[Sequence[str]] = None, target: Optional[ModuleType] = None
    ) -> Optional[ModuleSpec]:
        prefix = "ddtrace.internal.telemetry."
        if not fullname.startswith(prefix):
            return None
        shared = "_ddtrace_internal.telemetry." + fullname[len(prefix) :]
        if shared not in sys.modules and find_spec(shared) is None:
            return None
        return ModuleSpec(fullname, _TelemetryAliasLoader(shared))


_finder = _TelemetryAliasFinder()


def install_telemetry_aliases() -> None:
    # The legacy package is itself an alias, so its __path__ points to the shared source.
    # Without this finder, importing a legacy child would execute that source a second time.
    if _finder not in sys.meta_path:
        sys.meta_path.insert(0, _finder)
