import abc
from collections import defaultdict
from contextvars import ContextVar
from importlib._bootstrap import _init_module_attrs
from importlib.machinery import ModuleSpec
from importlib.util import find_spec
from importlib.util import spec_from_loader
from pathlib import Path
import runpy
import sys
from types import CodeType
from types import ModuleType
import typing as t

from wrapt import importer as wrapt_importer

from ddtrace.internal.logger import get_logger
from ddtrace.internal.utils import get_argument_value


if t.TYPE_CHECKING:
    from importlib.abc import Loader


ModuleHookType = t.Callable[[ModuleType], None]
TransformerType = t.Callable[[CodeType, ModuleType], CodeType]
PreExecHookType = t.Callable[[t.Any, ModuleType], None]
PreExecHookCond = t.Union[str, t.Callable[[str], bool]]

ImportExceptionHookType = t.Callable[[t.Any, ModuleType], None]
ImportExceptionHookCond = t.Union[str, t.Callable[[str], bool]]


log = get_logger(__name__)


class _ActiveExec(t.NamedTuple):
    loader: t.Any
    chained_loader: "_ImportHookChainedLoader"
    module: ModuleType


# Context-local state for the module currently being executed by
# _ImportHookChainedLoader._exec_module. Shared loaders (e.g. zipimporter)
# serve multiple modules, so the wrapped get_code reads this to find the
# module and transformers for the import on the current thread/task.
_active_exec: ContextVar[t.Optional[_ActiveExec]] = ContextVar("_dd_active_exec", default=None)


def _wrap_loader_get_code(loader: t.Any) -> t.Any:
    """Wrap loader.get_code once so active imports run transformers.

    Returns the object owning get_code, or None if the loader has no get_code
    method. Resolving via __self__ handles proxies such as wrapt's chained
    loader as well as loaders already wrapped by an earlier import.
    """
    original_get_code = getattr(loader, "get_code", None)
    if original_get_code is None:
        return None

    owner = getattr(original_get_code, "__self__", loader)
    if not getattr(original_get_code, "_dd_get_code", False):

        def get_code(loader_self: t.Any, fullname: str) -> t.Optional[CodeType]:
            code = original_get_code(fullname)
            active = _active_exec.get()
            if active is not None and active.loader is loader_self and active.module.__name__ == fullname:
                # Consume once so get_code() calls from the module body itself
                # (e.g. inspect, linecache) return untransformed code.
                _active_exec.set(None)
                if code is not None:
                    for callback in active.chained_loader.transformers.values():
                        code = callback(code, active.module)
            return code

        setattr(get_code, "_dd_get_code", True)
        owner.get_code = get_code.__get__(owner, type(owner))

    return owner


_run_code = None
_post_run_module_hooks: list[ModuleHookType] = []


def _wrapped_run_code(*args: t.Any, **kwargs: t.Any) -> dict[str, t.Any]:
    # DEV: If we are calling this wrapper then _run_code must have been set to
    # the original runpy._run_code.
    assert _run_code is not None

    mod_name = t.cast(str, get_argument_value(args, kwargs, 3, "mod_name"))

    try:
        return _run_code(*args, **kwargs)
    finally:
        # DEV: runpy only registers the module in sys.modules when alter_sys is true (or for __main__)
        if (module := sys.modules.get(mod_name)) is not None:
            for hook in _post_run_module_hooks:
                hook(module)


def _patch_run_code() -> None:
    global _run_code

    if _run_code is None:
        _run_code = runpy._run_code  # type: ignore[attr-defined]
        runpy._run_code = _wrapped_run_code  # type: ignore[attr-defined]


def register_post_run_module_hook(hook: ModuleHookType) -> None:
    """Register a post run module hook.

    The hooks gets called after the module is loaded. For this to work, the
    hook needs to be registered during the interpreter initialization, e.g. as
    part of a sitecustomize.py script.
    """
    global _run_code, _post_run_module_hooks

    _patch_run_code()

    _post_run_module_hooks.append(hook)


def unregister_post_run_module_hook(hook: ModuleHookType) -> None:
    """Unregister a post run module hook.

    If the hook was not registered, a ``ValueError`` exception is raised.
    """
    global _post_run_module_hooks

    _post_run_module_hooks.remove(hook)


def origin(module: ModuleType) -> t.Optional[Path]:
    """Get the origin source file of the module."""
    try:
        # Do not access __dd_origin__ directly to avoid force-loading lazy
        # modules.
        return object.__getattribute__(module, "__dd_origin__")
    except AttributeError:
        try:
            # DEV: Use object.__getattribute__ to avoid potential side-effects.
            orig = Path(object.__getattribute__(module, "__file__")).resolve()
        except (AttributeError, TypeError):
            # Module is probably only partially initialised, so we look at its
            # spec instead
            try:
                # DEV: Use object.__getattribute__ to avoid potential side-effects.
                orig = Path(object.__getattribute__(module, "__spec__").origin).resolve()
            except (AttributeError, ValueError, TypeError):
                orig = None

        if orig is not None and orig.suffix == "pyc":
            orig = orig.with_suffix(".py")

        if orig is not None:
            # If we failed to find a valid origin we don't cache the value and
            # try again the next time.
            try:
                module.__dd_origin__ = orig  # type: ignore[attr-defined]
            except AttributeError:
                pass

        return orig


def _resolve(path: Path) -> t.Optional[Path]:
    """Resolve a (relative) path with respect to sys.path."""
    for base in (Path(_) for _ in sys.path):
        if base.is_dir():
            resolved_path = (base / path.expanduser()).resolve()
            if resolved_path.is_file():
                return resolved_path
    return None


# Borrowed from the wrapt module
# https://github.com/GrahamDumpleton/wrapt/blob/df0e62c2740143cceb6cafea4c306dae1c559ef8/src/wrapt/importer.py


def find_loader(fullname: str) -> t.Optional["Loader"]:
    return getattr(find_spec(fullname), "loader", None)


def is_module_installed(module_name: str) -> bool:
    return find_loader(module_name) is not None


def is_namespace_spec(spec: ModuleSpec) -> bool:
    return spec.origin is None and spec.submodule_search_locations is not None


class _ImportHookChainedLoader:
    def __init__(self, loader: t.Optional["Loader"], spec: t.Optional[ModuleSpec] = None) -> None:
        self.loader = loader
        self.spec = spec

        self.callbacks: dict[t.Any, t.Callable[[ModuleType], None]] = {}
        self.import_exception_callbacks: dict[t.Any, t.Callable[[ModuleType], None]] = {}

        self.transformers: dict[t.Any, TransformerType] = {}

        # A missing loader is generally an indication of a namespace package.
        if loader is None or hasattr(loader, "create_module"):
            self.create_module = self._create_module
        if loader is None or hasattr(loader, "exec_module"):
            self.exec_module = self._exec_module

    def __getattr__(self, name):
        # Proxy any other attribute access to the underlying loader.
        return getattr(self.loader, name)

    def namespace_module(self, spec: ModuleSpec) -> ModuleType:
        module = ModuleType(spec.name)
        # Pretend that we do not have a loader (this would be self), to
        # allow _init_module_attrs to create the appropriate NamespaceLoader
        # for the namespace module.
        spec.loader = None

        _init_module_attrs(spec, module, override=True)

        # Chain the loaders
        self.loader = spec.loader
        module.__loader__ = spec.loader = self  # type: ignore[assignment]

        return module

    def add_callback(self, key: t.Any, callback: t.Callable[[ModuleType], None]) -> None:
        self.callbacks[key] = callback

    def add_import_exception_callback(self, key: t.Any, callback: t.Callable[[ModuleType], None]) -> None:
        self.import_exception_callbacks[key] = callback

    def add_transformer(self, key: t.Any, transformer: TransformerType) -> None:
        self.transformers[key] = transformer

    def call_back(self, module: ModuleType) -> None:
        # Restore the original loader, if possible. Some specs might be native
        # and won't support attribute assignment. Only restore loaders that
        # still point to us, since the wrapped loader might have replaced them
        # during execution (e.g. importlib.util.LazyLoader).
        try:
            if object.__getattribute__(module, "__loader__") is self:
                module.__loader__ = self.loader
        except (AttributeError, TypeError):
            pass
        try:
            spec = object.__getattribute__(module, "__spec__")
            if spec.loader is self:
                spec.loader = self.loader
        except (AttributeError, TypeError):
            pass

        if module.__name__ == "pkg_resources":
            # DEV: pkg_resources support to prevent errors such as
            # NotImplementedError: Can't perform this operation for unregistered
            # loader type
            module.register_loader_type(_ImportHookChainedLoader, module.DefaultProvider)

        for key, callback in self.callbacks.items():
            try:
                callback(module)
            except Exception:
                log.exception("Exception ignored in after_import hook %r for module %s", key, module.__name__)

    def load_module(self, fullname: str) -> t.Optional[ModuleType]:
        if self.loader is None:
            if self.spec is None:
                return None
            sys.modules[self.spec.name] = module = self.namespace_module(self.spec)
        else:
            module = self.loader.load_module(fullname)

        try:
            self.call_back(module)
        except Exception:
            log.exception("Failed to call back on module %s", module)

        return module

    def _create_module(self, spec):
        if self.loader is not None:
            return self.loader.create_module(spec)

        if is_namespace_spec(spec):
            return self.namespace_module(spec)

        return None

    def _find_first_hook(
        self, module: ModuleType, hooks_attr: str
    ) -> t.Optional[t.Callable[[t.Any, ModuleType], None]]:
        universal = _UniversalModuleWatchdog._instance
        if universal is None:
            return None
        return universal._find_first_hook(module, hooks_attr)

    def _find_first_exception_hook(self, module: ModuleType) -> t.Optional[t.Callable[[t.Any, ModuleType], None]]:
        return self._find_first_hook(module, "_import_exception_hooks")

    def _find_first_pre_exec_hook(self, module: ModuleType) -> t.Optional[t.Callable[[t.Any, ModuleType], None]]:
        return self._find_first_hook(module, "_pre_exec_module_hooks")

    def _exec_module(self, module: ModuleType) -> None:
        code_owner = _wrap_loader_get_code(self.loader)
        pre_exec_hook = self._find_first_pre_exec_hook(module)

        token = _active_exec.set(_ActiveExec(code_owner, self, module)) if code_owner is not None else None
        try:
            if pre_exec_hook:
                pre_exec_hook(self, module)
                # The hook (e.g. IAST) executes the module itself, bypassing self.loader.
                # Run wrapt's post-import hooks it would have run (once: wrapt pops them).
                if type(self.loader) is getattr(wrapt_importer, "_ImportHookChainedLoader", None):
                    wrapt_importer.notify_module_loaded(module)
            elif self.loader is None:
                spec = getattr(module, "__spec__", None)
                if spec is not None and is_namespace_spec(spec):
                    sys.modules[spec.name] = module
            else:
                try:
                    self.loader.exec_module(module)
                except Exception:
                    exception_hook = self._find_first_exception_hook(module)
                    if exception_hook is not None:
                        exception_hook(self, module)

                    # Hide the chained loader method from the traceback
                    _, e, tb = sys.exc_info()
                    if e is not None and tb is not None:
                        e.__traceback__ = tb.tb_next

                    raise
        finally:
            if token is not None:
                _active_exec.reset(token)

        # call_back runs after _active_exec is reset so after-import hooks calling
        # get_code() (e.g. pkg_resources) receive untransformed code.
        try:
            self.call_back(module)
        except Exception:
            log.exception("Failed to call back on module %s", module)


class _UniversalModuleWatchdog:
    """The single finder ever inserted into ``sys.meta_path`` for module watchdog purposes.

    Concrete ``BaseModuleWatchdog`` subclasses register their instances here as
    virtual participants, instead of each inserting itself into ``sys.meta_path``.
    This collapses what would otherwise be O(N) redundant, mutually-recursive
    ``find_spec`` scans (one per installed watchdog, each re-scanning the rest of
    ``sys.meta_path`` to find the real underlying finder) into a single O(1) lookup
    per import, regardless of how many watchdogs are installed.
    """

    _instance: t.Optional["_UniversalModuleWatchdog"] = None

    def __init__(self) -> None:
        self._watchdogs: list[BaseModuleWatchdog] = []
        self._finding: set[str] = set()

        # DEV: pkg_resources support to prevent errors such as
        # NotImplementedError: Can't perform this operation for unregistered
        pkg_resources = sys.modules.get("pkg_resources")
        if pkg_resources is not None:
            for _ in range(5):
                # The package might be in the process of being imported by
                # another thread by the time this module watchdog is created. If
                # we fail to find the method we try again after a short wait.
                # This is likely to happen when a module watchdog is installed
                # lazily after boot, e.g. as a response to a RC enablement
                # record. This means that we are unlikely to add delays to the
                # main or any other use threads.
                try:
                    pkg_resources.register_loader_type(_ImportHookChainedLoader, pkg_resources.DefaultProvider)
                    break
                except AttributeError:
                    from time import sleep

                    sleep(0.1)
            else:
                log.warning("Cannot ensure correct support with pkg_resources")

    def register(self, participant: "BaseModuleWatchdog") -> None:
        self._watchdogs.append(participant)

    def unregister(self, participant: "BaseModuleWatchdog") -> None:
        try:
            self._watchdogs.remove(participant)
        except ValueError:
            pass

    def find_module(self, fullname: str, path: t.Optional[str] = None) -> t.Optional["Loader"]:
        if fullname in self._finding:
            return None

        self._finding.add(fullname)

        try:
            original_loader = find_loader(fullname)
            if original_loader is not None:
                loader = (
                    _ImportHookChainedLoader(original_loader)
                    if not isinstance(original_loader, _ImportHookChainedLoader)
                    else original_loader
                )

                for watchdog in list(self._watchdogs):
                    loader.add_callback(type(watchdog), watchdog.after_import)
                    loader.add_transformer(type(watchdog), watchdog.transform)

                return t.cast("Loader", loader)

        finally:
            self._finding.remove(fullname)

        return None

    def find_spec(
        self, fullname: str, path: t.Optional[str] = None, target: t.Optional[ModuleType] = None
    ) -> t.Optional[ModuleSpec]:
        if fullname in self._finding:
            return None

        self._finding.add(fullname)

        try:
            # Iterate sys.meta_path directly to avoid re-entering the import machinery
            # and acquiring per-module locks (A-B deadlock risk when a background thread
            # calls importlib.files() during module __init__).
            spec = None
            for finder in sys.meta_path:
                if finder is self:
                    continue
                _find_spec = getattr(finder, "find_spec", None)
                if _find_spec is not None:
                    spec = _find_spec(fullname, path, target)
                else:
                    # Fallback for legacy finders that only implement find_module()
                    # (deprecated in 3.4, removed in 3.12) — mirrors CPython _find_spec().
                    _find_module = getattr(finder, "find_module", None)
                    if _find_module is None:
                        continue
                    loader = _find_module(fullname, path)
                    spec = spec_from_loader(fullname, loader) if loader is not None else None
                if spec is not None:
                    break

            if spec is None:
                return None

            loader = getattr(spec, "loader", None)

            if not isinstance(loader, _ImportHookChainedLoader):
                spec.loader = t.cast("Loader", _ImportHookChainedLoader(loader, spec))

            for watchdog in list(self._watchdogs):
                t.cast(_ImportHookChainedLoader, spec.loader).add_callback(type(watchdog), watchdog.after_import)
                t.cast(_ImportHookChainedLoader, spec.loader).add_transformer(type(watchdog), watchdog.transform)

            return spec

        finally:
            self._finding.remove(fullname)

    def _find_first_hook(
        self, module: ModuleType, hooks_attr: str
    ) -> t.Optional[t.Callable[[t.Any, ModuleType], None]]:
        for watchdog in list(self._watchdogs):
            try:
                for (
                    cond,
                    hook,
                ) in getattr(watchdog, hooks_attr, []):
                    if (isinstance(cond, str) and cond == module.__name__) or (
                        callable(cond) and cond(module.__name__)
                    ):
                        return hook
            except Exception:
                log.debug("Exception happened while processing %s", hooks_attr, exc_info=True)
        return None

    @classmethod
    def _register(cls, participant: "BaseModuleWatchdog") -> None:
        if cls._instance is None:
            cls._instance = cls()
        else:
            # DEV: Some other finder (eg: pytest's assertion rewriter) may have
            # inserted itself ahead of us in the meantime. Each individual watchdog
            # used to re-insert itself at position 0 on every install(), so match
            # that behavior by moving the shared instance back to the front on every
            # new registration, not just the very first one.
            try:
                sys.meta_path.remove(cls._instance)  # type: ignore[arg-type]
            except ValueError:
                pass
        sys.meta_path.insert(0, cls._instance)  # type: ignore[arg-type]
        cls._instance.register(participant)

    @classmethod
    def _unregister(cls, participant: "BaseModuleWatchdog") -> None:
        if cls._instance is None:
            return
        cls._instance.unregister(participant)
        if not cls._instance._watchdogs:
            try:
                sys.meta_path.remove(cls._instance)  # type: ignore[arg-type]
            except ValueError:
                log.warning("%s is not installed", cls.__name__)
            cls._instance = None


class BaseModuleWatchdog(abc.ABC):
    """Base module watchdog.

    Invokes ``after_import`` every time a new module is imported.
    """

    _instance: t.Optional["BaseModuleWatchdog"] = None

    def after_import(self, module: ModuleType) -> None:
        raise NotImplementedError()

    def transform(self, code: CodeType, _module: ModuleType) -> CodeType:
        return code

    @classmethod
    def install(cls) -> None:
        """Install the module watchdog."""
        if cls.is_installed():
            return
        cls._instance = cls()
        _UniversalModuleWatchdog._register(cls._instance)
        log.debug("%s installed", cls)

    @classmethod
    def is_installed(cls) -> bool:
        """Check whether this module watchdog class is installed."""
        return cls._instance is not None and type(cls._instance) is cls

    @classmethod
    def uninstall(cls) -> None:
        """Uninstall the module watchdog.

        This will uninstall only the most recently installed instance of this
        class.
        """
        if not cls.is_installed():
            return

        _UniversalModuleWatchdog._unregister(t.cast("BaseModuleWatchdog", cls._instance))

        cls._instance = None

        log.debug("%s uninstalled", cls)


class ModuleWatchdog(BaseModuleWatchdog):
    """Module watchdog.

    Hooks into the import machinery to detect when modules are loaded/unloaded.
    This is also responsible for triggering any registered import hooks.

    Subclasses might customize the default behavior by overriding the
    ``after_import`` method, which is triggered on every module import, once
    the subclass is installed.
    """

    def __init__(self) -> None:
        super().__init__()

        self._hook_map: defaultdict[str, list[ModuleHookType]] = defaultdict(list)
        # _pre_exec_module_hooks is a set of tuples (condition, hook) instead
        # of a list to ensure that no hook is duplicated
        self._pre_exec_module_hooks: set[tuple[PreExecHookCond, PreExecHookType]] = set()
        self._import_exception_hooks: set[tuple[ImportExceptionHookCond, ImportExceptionHookType]] = set()

    def after_import(self, module: ModuleType) -> None:
        if hooks := self._hook_map.get(module.__name__):
            log.debug("Calling %d registered hooks on import of module '%s'", len(hooks), module.__name__)
            for hook in list(hooks):
                hook(module)

    @classmethod
    def register_module_hook(cls, module: str, hook: ModuleHookType) -> None:
        """Register a hook to be called when the module with the given name is
        imported.

        The hook will be called with the module object as argument.
        """
        cls.install()

        log.debug("Registering hook '%r' on module '%s'", hook, module)
        instance = t.cast(ModuleWatchdog, cls._instance)
        instance._hook_map[module].append(hook)
        try:
            module_object = sys.modules[module]
        except KeyError:
            # The module is not loaded yet. Nothing more we can do.
            return

        # The module was already imported so we invoke the hook straight-away
        log.debug("Calling hook '%r' on already imported module '%s'", hook, module)
        hook(module_object)

    @classmethod
    def unregister_module_hook(cls, module: str, hook: ModuleHookType) -> None:
        """Unregister the hook registered with the given module name and
        argument.
        """
        if not cls.is_installed():
            return

        instance = t.cast(ModuleWatchdog, cls._instance)
        if module not in instance._hook_map:
            log.warning("No hooks registered for module %s", module)
            return

        try:
            if module in instance._hook_map:
                hooks = instance._hook_map[module]
                hooks.remove(hook)
                if not hooks:
                    del instance._hook_map[module]
        except ValueError:
            log.warning("Hook %r not registered for module %r", hook, module)
            return

    @classmethod
    def after_module_imported(cls, module: str) -> t.Callable[[ModuleHookType], None]:
        def _(hook: ModuleHookType) -> None:
            cls.register_module_hook(module, hook)

        return _

    @classmethod
    def register_pre_exec_module_hook(
        cls: type["ModuleWatchdog"], cond: PreExecHookCond, hook: PreExecHookType
    ) -> None:
        """Register a hook to execute before/instead of exec_module.

        The pre exec_module hook is executed before the module is executed
        to allow for changed modules to be executed as needed. To ensure
        that the hook is applied only to the modules that are required,
        the condition is evaluated against the module name.
        """
        cls.install()

        log.debug("Registering pre_exec module hook '%r' on condition '%s'", hook, cond)
        instance = t.cast(ModuleWatchdog, cls._instance)
        instance._pre_exec_module_hooks.add((cond, hook))

    @classmethod
    def remove_pre_exec_module_hook(cls: type["ModuleWatchdog"], cond: PreExecHookCond, hook: PreExecHookType) -> None:
        """Register a hook to execute before/instead of exec_module. Only for testing proposes"""
        instance = t.cast(ModuleWatchdog, cls._instance)
        instance._pre_exec_module_hooks.remove((cond, hook))

    @classmethod
    def register_import_exception_hook(
        cls: type["ModuleWatchdog"], cond: ImportExceptionHookCond, hook: ImportExceptionHookType
    ):
        cls.install()

        instance = t.cast(ModuleWatchdog, cls._instance)
        instance._import_exception_hooks.add((cond, hook))
