"""Resolve the legacy profiler submodules to datadog-profiling without loading their source twice."""

from importlib import import_module
from importlib.abc import Loader
from importlib.machinery import ModuleSpec
from importlib.util import find_spec
import sys
from types import ModuleType
from typing import Optional
from typing import Sequence


# The legacy packages whose modules all moved to datadog-profiling.
_PACKAGES: dict[str, str] = {
    "ddtrace.profiling.collector.": "_datadog_profiling.collector.",
    "ddtrace.internal.datadog.profiling.ddup.": "_datadog_profiling.internal.ddup.",
    "ddtrace.internal.datadog.profiling.stack.": "_datadog_profiling.internal.stack.",
}

# The legacy modules that keep naming the module they named before, which is not in datadog-profiling.
_OVERRIDES: dict[str, str] = {
    "ddtrace.profiling.collector._memalloc": "_ddtrace_native.profiling.collector._memalloc",
}


# The legacy modules that ddtrace provides itself, from the legacy package's directory.
_OWNED: frozenset[str] = frozenset(
    {
        "ddtrace.profiling.collector.asyncio",
        "ddtrace.profiling.collector.stack",
        "ddtrace.profiling.collector.threading",
    }
)


def _shared_name(fullname: str) -> Optional[str]:
    if fullname in _OWNED:
        return None
    if fullname in _OVERRIDES:
        return _OVERRIDES[fullname]
    for legacy, shared in _PACKAGES.items():
        if fullname.startswith(legacy):
            return shared + fullname[len(legacy) :]
    return None


class _ProfilingAliasLoader(Loader):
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


class _ProfilingAliasFinder:
    def find_spec(
        self, fullname: str, path: Optional[Sequence[str]] = None, target: Optional[ModuleType] = None
    ) -> Optional[ModuleSpec]:
        shared = _shared_name(fullname)
        if shared is None:
            return None
        if shared not in sys.modules and find_spec(shared) is None:
            return None
        return ModuleSpec(fullname, _ProfilingAliasLoader(shared))


_finder = _ProfilingAliasFinder()


def install_profiling_aliases() -> None:
    # The legacy packages are aliases, so their __path__ points to the shared source.
    # Without this finder, importing a legacy child would execute that source a second time.
    if _finder not in sys.meta_path:
        sys.meta_path.insert(0, _finder)
