import builtins
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import field
import dis
from enum import Enum
from functools import cached_property
import gzip
import hashlib
from inspect import CO_VARARGS
from inspect import CO_VARKEYWORDS
from inspect import isasyncgenfunction
from inspect import iscoroutinefunction
from inspect import isgeneratorfunction
from itertools import chain
from itertools import islice
from itertools import tee
import json
import os
from pathlib import Path
import sys
from types import CodeType
from types import FunctionType
from types import ModuleType
import typing as t

from ddtrace import config
from ddtrace.internal import forksafe
from ddtrace.internal import packages
from ddtrace.internal._runtime_id import get_ancestor_runtime_id
from ddtrace.internal._runtime_id import get_runtime_id
from ddtrace.internal.compat import singledispatchmethod
from ddtrace.internal.constants import DEFAULT_SERVICE_NAME
from ddtrace.internal.logger import get_logger
from ddtrace.internal.module import BaseModuleWatchdog
from ddtrace.internal.module import origin
from ddtrace.internal.native import SymDBSender
from ddtrace.internal.native import uuid4
from ddtrace.internal.native_runtime import get_native_runtime
from ddtrace.internal.periodic import Debouncer
from ddtrace.internal.safety import _isinstance
from ddtrace.internal.settings._agent import config as agent_config
from ddtrace.internal.settings.dynamic_instrumentation import config as di_config
from ddtrace.internal.settings.symbol_db import config as symdb_config
from ddtrace.internal.utils.cache import IdentityWeakKeyDictionary
from ddtrace.internal.utils.formats import get_test_session_token
from ddtrace.internal.utils.http import FormData
from ddtrace.internal.utils.http import multipart
from ddtrace.internal.utils.inspection import ModuleCodeCollector
from ddtrace.internal.utils.inspection import linenos
from ddtrace.internal.utils.inspection import resolved_code_origin
from ddtrace.internal.utils.inspection import undecorated
from ddtrace.internal.utils.obfuscation import is_obfuscated_code
from ddtrace.internal.wrapping import get_wrapped


log = get_logger(__name__)


def plain_dict(mapping: t.Any) -> dict[str, t.Any]:
    if not _isinstance(mapping, dict):
        return {}
    return {k: v for k, v in dict.items(mapping) if type(k) is str}


if sys.version_info >= (3, 14):
    import annotationlib

    def function_annotations(f: FunctionType) -> dict[str, t.Any]:
        # annotationlib's STRING format without the probe call it makes with the
        # real globals (CPython gh-138764), which would evaluate the annotations.
        annotate = f.__annotate__
        if annotate is None:
            return plain_dict(f.__annotations__)
        if not _isinstance(annotate, FunctionType):
            return {}
        try:
            fake_globals = annotationlib._StringifierDict({}, format=annotationlib.Format.STRING)
            closure = annotationlib._build_closure(annotate, None, False, fake_globals, allow_evaluation=False)
            if sys.version_info >= (3, 14, 1):
                closure = closure[0]
            stringifier = FunctionType(
                annotate.__code__,
                fake_globals,
                closure=closure,
                argdefs=annotate.__defaults__,
                kwdefaults=annotate.__kwdefaults__,
            )
            annotations = stringifier(annotationlib.Format.VALUE_WITH_FAKE_GLOBALS)
        except (AttributeError, TypeError, NotImplementedError):
            log.debug("Cannot get the annotations of %s", f.__qualname__, exc_info=True)
            return {}
        return {name: stringify(value) for name, value in plain_dict(annotations).items()}

    def stringify(value: t.Any) -> str:
        if is_exactly(value, (str, annotationlib._Stringifier)) or renders_safely(value):
            return t.cast(str, annotationlib._stringify_single(value))
        return type_qualname(type(value))

else:

    def function_annotations(f: FunctionType) -> dict[str, t.Any]:
        return plain_dict(f.__annotations__)


_TYPING_MODULES = frozenset({"builtins", "types", "typing"})
_METACLASS_MODULES = frozenset({"abc", "builtins", "enum", "typing"})

SOF = 0
EOF = 2147483647
MAX_FILE_SIZE = 1 << 20  # 1MB
UPLOAD_TIMEOUT = 5.0  # seconds


def build_symdb_sender() -> SymDBSender:
    """Build a sender for symbol uploads."""
    timeout_ms = int(UPLOAD_TIMEOUT * 1000)

    if config._agentless_enabled:
        return SymDBSender(
            get_native_runtime(),
            site=config._dd_site,
            api_key=config._dd_api_key,
            tags=di_config.tags,
            timeout_ms=timeout_ms,
            test_session_token=get_test_session_token(),
        )

    return SymDBSender(
        get_native_runtime(),
        url=agent_config.trace_agent_url,
        tags=di_config.tags,
        timeout_ms=timeout_ms,
        test_session_token=get_test_session_token(),
    )


def _line_ranges(lines: set[int]) -> list[dict[str, int]]:
    """Convert a set of line numbers into a list of contiguous ranges."""
    if not lines:
        return []
    it = iter(sorted(lines))
    start = prev = next(it)
    ranges = []
    for ln in it:
        if ln == prev + 1:
            prev = ln
        else:
            ranges.append({"start": start, "end": prev})
            start = prev = ln
    ranges.append({"start": start, "end": prev})
    return ranges


def module_name(obj: t.Any) -> str:
    if _isinstance(obj, type):
        module = vars(type)["__module__"].__get__(obj)
    else:
        module = object.__getattribute__(obj, "__module__")
    if type(module) is not str:
        raise AttributeError("__module__")
    return module


_user_modules: IdentityWeakKeyDictionary[ModuleType, t.Optional[bool]] = IdentityWeakKeyDictionary()


def is_from_user_code(obj: t.Any) -> t.Optional[bool]:
    try:
        module = sys.modules[module_name(obj)]
    except (AttributeError, KeyError):
        return None
    if module in _user_modules:
        return _user_modules[module]
    path = origin(module)
    result = packages.is_user_code(path) if path is not None else None
    try:
        _user_modules[module] = result
    except TypeError:
        pass
    return result


def is_exactly(obj: t.Any, types: tuple[type, ...]) -> bool:
    cls = type(obj)
    return any(cls is _ for _ in types)


def is_module_type(cls: type, modules: frozenset[str]) -> bool:
    try:
        name = module_name(cls)
    except AttributeError:
        return False
    if name not in modules or (module := sys.modules.get(name)) is None:
        return False
    return vars(module).get(vars(type)["__qualname__"].__get__(cls)) is cls


def renders_safely(obj: t.Any) -> bool:
    if obj is None or obj is Ellipsis or is_exactly(obj, (str, bytes, int, bool)):
        return True
    if _isinstance(obj, type):
        return is_module_type(type(obj), _METACLASS_MODULES)
    if not is_module_type(type(obj), _TYPING_MODULES):
        return False
    for attr in ("__args__", "__metadata__"):
        try:
            parts = object.__getattribute__(obj, attr)
        except AttributeError:
            continue
        if not (_isinstance(parts, tuple) and all(renders_safely(_) for _ in parts)):
            return False
    return True


def type_qualname(_type: t.Any) -> str:
    if not _isinstance(_type, type):
        return str(_type) if renders_safely(_type) else type_qualname(type(_type))

    qualname: str = vars(type)["__qualname__"].__get__(_type)

    try:
        module = module_name(_type)
    except AttributeError:
        module = "<unknown>"

    return qualname if module == int.__module__ or qualname.startswith(f"{module}.") else f"{module}.{qualname}"


def resolve_name(f: FunctionType, name: str) -> t.Any:
    first, *rest = name.split(".")
    for namespace in (f.__globals__, vars(builtins)):
        if _isinstance(namespace, dict) and first in dict.keys(namespace):
            obj = dict.__getitem__(namespace, first)
            break
    else:
        return None
    for part in rest:
        if _isinstance(obj, ModuleType):
            namespace = vars(ModuleType)["__dict__"].__get__(obj)
        elif _isinstance(obj, type):
            namespace = vars(type)["__dict__"].__get__(obj)
        else:
            return None
        obj = namespace.get(part)
    return obj


def annotation_name(f: FunctionType, ann: t.Any) -> str:
    if not _isinstance(ann, str):
        return type_qualname(ann)
    name: str = str.__str__(ann)
    if all(_.isidentifier() for _ in name.split(".")) and _isinstance(obj := resolve_name(f, name), type):
        return type_qualname(obj)
    return name


def func_origin(f: FunctionType) -> t.Optional[str]:
    try:
        filename = f.__code__.co_filename
    except AttributeError:
        return None
    return filename if Path(filename).exists() else None


def get_fields(cls: type) -> set[str]:
    namespace = vars(type)["__dict__"].__get__(cls)

    # If the class has a __slots__ attribute, return it.
    if "__slots__" in namespace:
        slots = namespace["__slots__"]
        if type(slots) is str:
            return {slots}
        if is_exactly(slots, (tuple, list, dict, set, frozenset)):
            return {_ for _ in slots if type(_) is str}
        return set()

    # Otherwise, look at the bytecode for the __init__ method.
    init = namespace.get("__init__")
    if not _isinstance(init, FunctionType):
        return set()
    code = init.__code__

    # Trying to disassemble an obfuscated code object can lead to a crash.
    if is_obfuscated_code(code):
        return set()

    return {
        code.co_names[b.arg]
        for a, b in zip(*(islice(t, i, None) for i, t in enumerate(tee(dis.get_instructions(code), 2))))
        # Python 3.14 changed this to LOAD_FAST_BORROW
        if a.opname.startswith("LOAD_FAST") and a.arg & 15 == 0 and b.opname == "STORE_ATTR"
    }


class SymbolType(str, Enum):
    FIELD = "FIELD"
    STATIC_FIELD = "STATIC_FIELD"
    ARG = "ARG"
    LOCAL = "LOCAL"


@dataclass
class Symbol:
    """A symbol available from a scope."""

    symbol_type: str
    name: str
    line: int
    type: t.Optional[str] = None

    @classmethod
    def from_code(cls, code: CodeType) -> list["Symbol"]:
        nargs = code.co_argcount + bool(code.co_flags & CO_VARARGS) + bool(code.co_flags & CO_VARKEYWORDS)
        arg_names = code.co_varnames[:nargs]
        locals_names = code.co_varnames[nargs:]

        start_line = min(linenos(code))

        return list(
            chain(
                (cls(symbol_type=SymbolType.ARG, name=name, line=start_line) for name in arg_names),
                (cls(symbol_type=SymbolType.LOCAL, name=name, line=start_line) for name in locals_names),
            )
        )


class ScopeType(str, Enum):
    MODULE = "MODULE"
    CLASS = "CLASS"
    FUNCTION = "FUNCTION"
    CLOSURE = "CLOSURE"


@dataclass
class ScopeData:
    origin: Path
    seen: set[int]

    def visit(self, obj: t.Any) -> bool:
        if (key := id(obj)) in self.seen:
            return False
        self.seen.add(key)
        return True


@dataclass
class Scope:
    """A scope is a collection of symbols."""

    scope_type: str
    name: str
    source_file: str
    start_line: int
    end_line: int
    symbols: list[Symbol]
    scopes: list["Scope"]
    injectible_lines: list[dict[str, t.Any]] = field(default_factory=list)
    has_injectible_lines: bool = False

    language_specifics: dict[str, t.Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, t.Any]:
        return asdict(self)

    @classmethod
    def _get_from(cls, obj: t.Any, data: ScopeData) -> t.Optional["Scope"]:
        # Not the singledispatchmethod call, which dispatches on obj.__class__: proxies override it.
        handler = Scope.__dict__["_dispatch"].dispatcher.dispatch(type(obj))
        return t.cast(t.Optional["Scope"], handler.__get__(None, cls)(obj, data))

    @singledispatchmethod
    @classmethod
    def _dispatch(cls, _: t.Any, data: ScopeData) -> t.Optional["Scope"]:
        return None

    # DEV: We pass the type explicitly to all @_dispatch.register() calls below
    # rather than relying on annotation inference. When the type is omitted,
    # singledispatch calls get_type_hints() to determine the dispatch type, which
    # evaluates forward references (e.g. Optional["Scope"]) at class-definition
    # time — before Scope is fully defined — causing a NameError on Python 3.13+.
    # See https://github.com/python/cpython/issues/86153
    @_dispatch.register(ModuleType)
    @classmethod
    def _(cls, module: ModuleType, data: ScopeData) -> t.Optional["Scope"]:
        if not data.visit(module):
            return None

        module_origin = origin(module)
        if module_origin is None:
            return None

        try:
            # PyArmor's "obf_mod" mode encrypts the module's entire top-level
            # code object, so everything declared in it is inspected from
            # garbage bytecode at best. Skip the module outright instead of
            # recursing into its classes/functions.
            if ModuleCodeCollector.is_obfuscated(module):
                return None
        except KeyError:
            # The module was never tracked by the code collector (e.g. a C
            # extension module, or one imported before the collector was
            # installed). Nothing to gate on; fall through to inspect it.
            pass

        symbols = []
        scopes = []

        for alias, child in vars(ModuleType)["__dict__"].__get__(module).items():
            if _isinstance(child, ModuleType):
                # We don't want to traverse other modules.
                continue

            try:
                scope = Scope._get_from(child, data)
                if scope is not None:
                    scopes.append(scope)
                elif not callable(child):
                    symbols.append(
                        Symbol(
                            symbol_type=SymbolType.STATIC_FIELD,
                            name=alias,
                            line=0,
                        )
                    )
            except Exception:
                log.debug("Cannot get child scope %r for module %s", child, module.__name__, exc_info=True)

        # We use the result of the module code collector to get all the code
        # objects declared in the module. This way we don't have to worry about
        # decorated functions.
        code_objects = ModuleCodeCollector.get_code_objects(module)
        if code_objects is not None:
            for code in code_objects:
                try:
                    scope = Scope._get_from(code, data)
                except Exception:
                    log.debug(
                        "Cannot get child scope for code object %r of module %s", code, module.__name__, exc_info=True
                    )
                    continue
                if scope is not None:
                    scopes.append(scope)

        # usedforsecurity=False: this sha1 computes a git-blob identity hash of the
        # module source, not a security digest. It also prevents IAST from flagging
        # this internal use as a weak-hash false positive (APPSEC-68795). Resolve
        # hashlib.sha1 at call time (not via a module-level `from hashlib import
        # sha1`) so the call goes through IAST's wrapped constructor when patched:
        # symbol_db can be imported before patch_iast() runs, which would otherwise
        # freeze a stale, unwrapped reference and leave the object untracked.
        source_git_hash = hashlib.sha1(usedforsecurity=False)  # nosec B324
        source_git_hash.update(f"blob {module_origin.stat().st_size}\0".encode())
        with module_origin.open("rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                source_git_hash.update(chunk)

        return Scope(
            scope_type=ScopeType.MODULE,
            name=module.__name__,
            source_file=str(module_origin),
            start_line=0,
            end_line=0,
            symbols=symbols,
            scopes=scopes,
            language_specifics={"file_hash": source_git_hash.hexdigest()},
        )

    @_dispatch.register(type)
    @classmethod
    def _(cls, obj: type, data: ScopeData) -> t.Optional["Scope"]:
        if not data.visit(obj):
            return None

        if not is_from_user_code(obj):
            return None

        symbols = []
        scopes = []

        try:
            type_origin = origin(sys.modules[module_name(obj)])
            if type_origin is None or type_origin != data.origin:
                return None
        except (KeyError, AttributeError):
            return None

        # Get whatever we see in the dir() of the class.
        for name, child in vars(type)["__dict__"].__get__(obj).items():
            try:
                if _isinstance(child, FunctionType):
                    child = undecorated(child, name, type_origin)
                try:
                    if module_name(child) == "builtins":
                        # We don't want to see builtins. This also stops an
                        # infinite recursion.
                        continue
                except AttributeError:
                    pass
            except AttributeError:
                # best effort
                continue
            scope = Scope._get_from(child, data)
            if scope is not None:
                scopes.append(scope)
            else:
                if not callable(child):
                    symbols.append(
                        Symbol(
                            symbol_type=SymbolType.STATIC_FIELD,
                            name=name,
                            line=0,
                        )
                    )

        # Infer object instance fields from __slots__ or the __init__ method.
        for f in get_fields(obj):
            symbols.append(
                Symbol(
                    symbol_type=SymbolType.FIELD,
                    name=f,
                    line=0,
                )
            )

        # Compute line numbers from child scopes
        if scopes:
            try:
                start_line = min(_.start_line for _ in scopes if _.start_line > SOF)
            except ValueError:
                start_line = SOF
            try:
                end_line = max(_.end_line for _ in scopes if _.end_line < EOF)
            except ValueError:
                end_line = EOF
        else:
            start_line = end_line = SOF

        try:
            # Exclude object and self from the MRO.
            super_classes = [
                type_qualname(_) for _ in vars(type)["__mro__"].__get__(obj) if _ is not object and _ is not obj
            ]
        except Exception:
            log.debug("Cannot get super-classes for %r", obj, exc_info=True)
            super_classes = []

        return Scope(
            scope_type=ScopeType.CLASS,
            name=type_qualname(obj),
            source_file=str(type_origin),
            start_line=start_line,
            end_line=end_line,
            symbols=symbols,
            scopes=scopes,
            language_specifics={"super_classes": super_classes},
        )

    @_dispatch.register(CodeType)
    @classmethod
    def _(cls, code: CodeType, data: ScopeData) -> t.Optional["Scope"]:
        if not data.visit(code):
            return None

        # PyArmor's default mode protects individual functions rather than the
        # whole module, so the module-level check does not catch these.
        if is_obfuscated_code(code):
            return None

        if (code_origin := resolved_code_origin(code)) != data.origin:
            # Comes from another module.
            return None

        ls = linenos(code)
        if not ls:
            return None

        start_line = min(ls)
        end_line = max(ls)

        return Scope(
            scope_type=ScopeType.CLOSURE,  # DEV: Not in the sense of a Python closure.
            name=code.co_name,
            source_file=str(code_origin),
            start_line=start_line,
            end_line=end_line,
            symbols=Symbol.from_code(code),
            scopes=[
                _ for _ in (cls._get_from(_, data) for _ in code.co_consts if isinstance(_, CodeType)) if _ is not None
            ],
            injectible_lines=_line_ranges(ls),
            has_injectible_lines=True,
        )

    @_dispatch.register(FunctionType)
    @classmethod
    def _(cls, f: FunctionType, data: ScopeData) -> t.Optional["Scope"]:
        if not data.visit(f):
            return None

        if not is_from_user_code(f):
            return None

        inner = get_wrapped(f)
        code = inner.__code__ if inner is not None else f.__code__
        code_scope = t.cast(t.Optional[Scope], cls._get_from(code, data))
        if code_scope is None:
            return None

        # Code objects define a closure scope in general. In this case we know
        # that this comes from a function scope, so we override the type.
        code_scope.scope_type = ScopeType.FUNCTION

        annotations = function_annotations(f)
        for arg in (_ for _ in code_scope.symbols if _.symbol_type == SymbolType.ARG and _.name in annotations):
            arg.type = annotation_name(f, annotations[arg.name])

        if "return" in annotations:
            code_scope.language_specifics["return_type"] = annotation_name(f, annotations["return"])

        function_type = None
        if isasyncgenfunction(f):
            function_type = "asyncgen"
        elif isgeneratorfunction(f):
            function_type = "generator"
        elif iscoroutinefunction(f):
            function_type = "coroutine"

        if function_type is not None:
            code_scope.language_specifics["function_type"] = function_type

        return code_scope

    @_dispatch.register(classmethod)
    @classmethod
    def _(cls, method: "classmethod[t.Any, t.Any, t.Any]", data: ScopeData) -> t.Optional["Scope"]:
        scope = cls._get_from(method.__func__, data)

        if scope is not None:
            scope.language_specifics["method_type"] = "class"

        return scope

    @_dispatch.register(staticmethod)
    @classmethod
    def _(cls, method: "staticmethod[t.Any, t.Any]", data: ScopeData) -> t.Optional["Scope"]:
        scope = cls._get_from(method.__func__, data)

        if scope is not None:
            scope.language_specifics["method_type"] = "static"

        return scope

    @_dispatch.register(property)
    @classmethod
    def _(cls, pr: property, data: ScopeData) -> t.Optional["Scope"]:
        if not data.visit(pr.fget):
            return None

        # TODO: These names don't match what is reported by the discovery.
        if pr.fget is None or not is_from_user_code(pr.fget):
            return None

        path = func_origin(t.cast(FunctionType, pr.fget))
        if path is None:
            return None

        # DEV: This is a "logical" scope.
        return Scope(
            scope_type=ScopeType.FUNCTION,
            name=pr.fget.__name__,
            source_file=path,
            start_line=SOF,
            end_line=SOF,
            symbols=[],
            scopes=[
                _
                for _ in (cls._get_from(_, data) for _ in (pr.fget, pr.fset, pr.fdel) if _ is not None)
                if _ is not None
            ],
            language_specifics={"method_type": "property"},
        )

    # TODO: support for singledispatch

    @classmethod
    def from_module(cls, module: ModuleType) -> "Scope":
        """Get the scope of a module.

        The module must have an origin.
        """
        module_origin = origin(module)
        if module_origin is None:
            raise ValueError(f"Cannot get scope of module with no origin '{module.__name__}'")

        try:
            return t.cast(Scope, cls._get_from(module, ScopeData(module_origin, set())))
        finally:
            # We no longer need to keep this collection around.
            ModuleCodeCollector.release(module, "symdb")


class ScopeContext:
    __scope_limit__: int = 400

    def __init__(self, scopes: t.Optional[list[Scope]] = None) -> None:
        # The lock is taken by application threads on module import, so
        # another thread can fork while it is held. A fork-safe lock is
        # replaced in the child instead of being inherited locked.
        self._scopes: list[Scope] = scopes if scopes is not None else []
        self._scopes_lock = forksafe.RLock()

        # Set once the uploader that owns this context is uninstalled. An
        # import that was already being processed then must not add its scope.
        self._closed = False

        # upload_id is stable for the lifetime of this process; all batches
        # uploaded by the process share it. A forked child gets a fresh
        # upload_id and batch counter via _reset_on_fork below.
        self._upload_id: str = uuid4()
        self._batch_counter: int = 0

        # Static portion of the event message. Dynamic fields (batchNum,
        # attachmentSize) are set per upload. uploadId/runtimeId/parentId
        # are refreshed by _reset_on_fork in forked children.
        self._event_data: dict[str, t.Union[str, bool, int, None]] = {
            "ddsource": "python",
            "service": config.service or DEFAULT_SERVICE_NAME,
            "version": config.version or "",
            "language": "python",
            "runtimeId": get_runtime_id(),
            "parentId": get_ancestor_runtime_id(),
            "type": "symdb",
            "uploadId": self._upload_id,
            "final": False,
        }

        forksafe.register(self._reset_on_fork)

    @cached_property
    def _sender(self) -> SymDBSender:
        # Built on the first upload to reduce startup cost.
        return build_symdb_sender()

    def _reset_on_fork(self) -> None:
        # Runs after fork in the child. The runtime module's own forksafe
        # hook regenerates the runtime_id first (registered earlier at
        # import time), so the calls below return the post-fork values.
        self._upload_id = uuid4()
        self._batch_counter = 0
        # Scopes still pending at fork time are the parent's to upload. The
        # child inherits the debouncer's pending deadline too, so without this
        # every child would send a duplicate of the parent's batch.
        self._scopes.clear()
        self._event_data["uploadId"] = self._upload_id
        self._event_data["runtimeId"] = get_runtime_id()
        self._event_data["parentId"] = get_ancestor_runtime_id()

    def upload(self) -> None:
        """Upload the pending scopes, if any."""
        with self._scopes_lock:
            batch = self._take_batch_locked()
        self._send_batch(batch)

    def add_scope(self, scope: Scope) -> None:
        batch = None
        with self._scopes_lock:
            if self._closed:
                return

            # Flush the scopes if we reached the size limit.
            if (n := len(self._scopes)) >= self.__scope_limit__:
                log.debug("[PID %d] SymDB: Flushing batch of %d module scopes due to size limit", os.getpid(), n)
                batch = self._take_batch_locked()

            # Add the new scope.
            self._scopes.append(scope)

        # Send outside the lock, which application threads take on module import.
        self._send_batch(batch)

    def close(self) -> None:
        """Upload the pending batch and drop every scope added from now on."""
        with self._scopes_lock:
            if self._closed:
                return
            self._closed = True

        # Scopes added before the context was closed are still uploaded. A scope
        # added after, by an import in flight, is dropped under the lock.
        self.upload()

        # The fork hook is the last reference to this context once its uploader
        # is gone, so every install/uninstall cycle would leave one behind.
        forksafe.unregister(self._reset_on_fork)

    def to_json(self) -> dict[str, t.Any]:
        with self._scopes_lock:
            return {
                "schema_version": 1,
                "service": config.service or DEFAULT_SERVICE_NAME,
                "env": config.env or "",
                "version": config.version or "",
                "language": "python",
                "scopes": [_.to_json() for _ in self._scopes],
            }

    # The caller must hold _scopes_lock. The batch is sent with _send_batch, without the lock: a
    # thread that holds it while sending would make module imports on application threads wait.
    def _take_batch_locked(self) -> t.Optional[tuple[bytes, str, int]]:
        if not self._scopes:
            return None

        self._batch_counter += 1
        batch_num = self._batch_counter

        payload = self.to_json()
        # Embed the upload metadata in the attachment too, so the
        # attachment is self-contained.
        payload["upload_id"] = self._upload_id
        payload["batch_num"] = batch_num
        payload["final"] = False
        n = len(self._scopes)
        self._scopes.clear()

        compressed = gzip.compress(json.dumps(payload).encode("utf-8"))

        self._event_data["batchNum"] = batch_num
        self._event_data["attachmentSize"] = len(compressed)
        event_json = json.dumps(self._event_data)

        body, headers = multipart(
            parts=[
                FormData(
                    name="event",
                    filename="event.json",
                    data=event_json,
                    content_type="json",
                ),
                FormData(
                    name="file",
                    filename=f"symbols_{os.getpid()}.json.gz",
                    data="[symbols_placeholder]",
                    content_type="gzip",
                ),
            ]
        )

        # DEV: The as_bytes method ends up writing the data line by line, which
        # breaks the final payload. We add a placeholder instead and manually
        # replace it with the compressed JSON.
        body = body.replace(b"[symbols_placeholder]", compressed)
        return body, headers["Content-Type"], n

    def _send_batch(self, batch: t.Optional[tuple[bytes, str, int]]) -> None:
        if batch is None:
            return
        body, content_type, n = batch

        log.debug("[PID %d] SymDB: Uploading symbols context with %d scopes", os.getpid(), n)
        try:
            response = self._sender.send(body, content_type)
        except Exception:
            log.exception("[PID %d] SymDB: Failed to upload symbols context with %d scopes", os.getpid(), n)
        else:
            if not response.accepted:
                log.error(
                    "[PID %d] SymDB: Bad response while uploading symbols: [%d] %r",
                    os.getpid(),
                    response.status,
                    response.body,
                )

    def __bool__(self) -> bool:
        with self._scopes_lock:
            return bool(self._scopes)

    def __len__(self) -> int:
        with self._scopes_lock:
            return len(self._scopes)


def is_module_included(module: ModuleType) -> bool:
    # Check if module name matches the include patterns
    if symdb_config.includes and symdb_config._includes_re.match(module.__name__):
        return True

    # Check if it is user code
    module_origin = origin(module)
    if module_origin is None or not module_origin.exists():
        return False

    if module_origin.stat().st_size > MAX_FILE_SIZE:
        # Skip large files
        return False

    if packages.is_user_code(module_origin):
        return True

    # Check if the package name matches the include patterns
    if symdb_config.includes:
        package = packages.filename_to_package(module_origin)
        if package is not None and symdb_config._includes_re.match(package.name):
            return True

    return False


class SymbolDatabaseUploader(BaseModuleWatchdog):
    __file_number_limit__: int = 10000
    # Scopes are uploaded once none has been added for this many seconds.
    __batch_delay__: float = 1.0

    # Uploads the scopes of the installed uploader once none has been added for
    # a while. There is one for the process: it goes dormant, rather than
    # stopping, while no uploader is installed.
    _upload_debouncer: t.ClassVar[t.Optional[Debouncer]] = None

    def __init__(self) -> None:
        super().__init__()

        self._seen_modules: set[str] = set()
        self._update_called = False
        self._processed_files_count = 0

        self._context = ScopeContext()
        # Not "is the installed instance": install() makes this uploader the installed one only
        # after this constructor, which already collects the symbols of loaded modules.
        self._uninstalled = False

        # Installed at startup or by remote configuration, never by an
        # application thread, which only touches the debouncer.
        cls = type(self)
        if (debouncer := cls._upload_debouncer) is None:
            debouncer = cls._upload_debouncer = Debouncer(cls.__batch_delay__)
            debouncer.start()
        # Set rather than passed to the constructor: the debouncer outlives
        # this uploader, and every later install points it at its own context.
        debouncer.target = self._context.upload
        self._debouncer = debouncer

        self._process_unseen_loaded_modules()

    def _add_scope(self, scope: Scope) -> None:
        if self._uninstalled:
            # Uninstalled, e.g. by remote configuration while an import was in flight: this
            # uploader no longer collects symbols, and its final upload has already run.
            return
        self._context.add_scope(scope)
        # After the scope is in, as the debouncer requires.
        self._debouncer.touch()

    def _process_unseen_loaded_modules(self) -> None:
        # Look for all the modules that are already imported when this is
        # installed and upload the symbols that are marked for inclusion.
        for name, module in list(sys.modules.items()):
            if self._processed_files_count >= self.__file_number_limit__:
                log.debug("[PID %d] SymDB: Reached file limit of %d", os.getpid(), self.__file_number_limit__)
                break

            # Skip modules that are being initialized as they might not be
            # fully loaded yet.
            try:
                if module.__spec__._initializing:  # type: ignore[union-attr]
                    continue
            except AttributeError:
                pass

            if name in self._seen_modules:
                continue

            self._seen_modules.add(name)

            if not is_module_included(module):
                continue

            try:
                scope = Scope.from_module(module)
            except Exception:
                log.debug("Cannot get symbol scope for module %s", module.__name__, exc_info=True)
                continue

            if scope is not None:
                log.debug("[PID %d] SymDB: Adding Symbol DB module scope %r", os.getpid(), scope.name)
                self._add_scope(scope)
                self._processed_files_count += 1

    def after_import(self, module: ModuleType) -> None:
        if self._processed_files_count >= self.__file_number_limit__:
            log.debug("[PID %d] SymDB: Reached file limit of %d", os.getpid(), self.__file_number_limit__)
            return

        if not is_module_included(module):
            log.debug("[PID %d] SymDB: Excluding imported module %s from symbol database", os.getpid(), module.__name__)
            return

        # Mark the module as seen so that update() does not collect it again.
        # Excluded modules are not recorded: update() skips them anyway, and an
        # application that keeps creating modules would grow the set forever.
        self._seen_modules.add(module.__name__)

        if (scope := Scope.from_module(module)) is not None:
            self._add_scope(scope)
            self._processed_files_count += 1

    @classmethod
    def update(cls) -> None:
        instance = t.cast(t.Optional[SymbolDatabaseUploader], cls._instance)
        if instance is None:
            return

        if instance._update_called:
            return

        # We only need to update the symbol database once, in case the
        # enablement raced with module imports.
        instance._process_unseen_loaded_modules()

        instance._update_called = True

    @classmethod
    def install(cls) -> None:
        return super().install()

    @classmethod
    def uninstall(cls) -> None:
        instance = t.cast(SymbolDatabaseUploader, cls._instance) if cls.is_installed() else None
        super().uninstall()
        if instance is not None:
            instance._uninstalled = True
            # Only the installed uploader sets the target. The debouncer goes
            # dormant: upload what it would have. Closing also drops, under the
            # context lock, any scope that an import in flight adds after the
            # check in _add_scope.
            if (debouncer := cls._upload_debouncer) is not None:
                debouncer.target = None
            instance._context.close()
