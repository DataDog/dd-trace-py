import atexit
import gzip
from importlib.machinery import ModuleSpec
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import ModuleType
import typing as t
from unittest import mock

import pytest

from ddtrace.internal.symbol_db.symbols import Scope
from ddtrace.internal.symbol_db.symbols import ScopeContext
from ddtrace.internal.symbol_db.symbols import ScopeData
from ddtrace.internal.symbol_db.symbols import ScopeType
from ddtrace.internal.symbol_db.symbols import Symbol
from ddtrace.internal.symbol_db.symbols import SymbolType
from ddtrace.internal.symbol_db.symbols import _line_ranges
from ddtrace.internal.symbol_db.symbols import annotation_name
from ddtrace.internal.symbol_db.symbols import function_annotations
from ddtrace.internal.symbol_db.symbols import get_fields
from ddtrace.internal.symbol_db.symbols import type_qualname


@pytest.fixture(autouse=True, scope="function")
def symdb_slots(tmp_path):
    """Keep the uploader slots of in-process tests private to the test.

    The real slot files are keyed by the parent PID, which pytest-xdist workers
    share, and a slot stays taken for as long as its holder lives.
    """
    from ddtrace.internal.symbol_db import remoteconfig

    with mock.patch.object(remoteconfig, "_SLOT_PREFIX", str(tmp_path / "symdb")):
        yield str(tmp_path / "symdb")
        remoteconfig._forget_inherited_slot()


def test_symbol_from_code():
    def foo(a, b, c=None):
        loc = 42
        return loc

    symbols = Symbol.from_code(foo.__code__)
    assert {s.name for s in symbols if s.symbol_type == SymbolType.ARG} == {"a", "b", "c"}
    assert {s.name for s in symbols if s.symbol_type == SymbolType.LOCAL} == {"loc"}


def test_get_fields_from_init():
    class Foo:
        def __init__(self):
            self.a = 1
            self.b = 2

    assert get_fields(Foo) == {"a", "b"}


@pytest.mark.parametrize(
    "slots,expected",
    [
        ("value", {"value"}),
        (("a", "b"), {"a", "b"}),
        (["a", "b"], {"a", "b"}),
        ({"a": "doc", "b": "doc"}, {"a", "b"}),
        ({"a", "b"}, {"a", "b"}),
        (frozenset({"a", "b"}), {"a", "b"}),
        (iter(("a", "b")), set()),
    ],
)
def test_get_fields_from_slots(slots, expected):
    Foo = type("Foo", (), {"__slots__": slots})

    assert get_fields(Foo) == expected


def test_is_from_user_code_follows_module_rebinding():
    from ddtrace.internal.symbol_db.symbols import is_from_user_code

    name = "symdb_rebound_module"
    cls = type("C", (), {"__module__": name})
    first, second = ModuleType(name), ModuleType(name)
    first.__file__, second.__file__ = "first.py", "second.py"

    with (
        mock.patch.dict(sys.modules, {name: first}),
        mock.patch("ddtrace.internal.packages.is_user_code", side_effect=lambda p: p.name == "second.py"),
    ):
        assert is_from_user_code(cls) is False
        sys.modules[name] = second
        assert is_from_user_code(cls) is True


def test_is_from_user_code_does_not_retain_unloaded_modules():
    import gc
    import weakref

    from ddtrace.internal.symbol_db.symbols import is_from_user_code

    name = "symdb_transient_module"
    module = ModuleType(name)
    module.__file__ = "transient.py"
    ref = weakref.ref(module)

    with mock.patch.dict(sys.modules, {name: module}):
        is_from_user_code(type("C", (), {"__module__": name}))
    del module
    gc.collect()

    assert ref() is None


def test_get_fields_does_not_compare_slots_type():
    class Meta(type):
        def __eq__(cls, other):
            raise AssertionError("__eq__ called")

        __hash__ = type.__hash__

    Slots = Meta("Slots", (tuple,), {})
    Foo = type("Foo", (), {"__slots__": ("a",)})
    Foo.__slots__ = Slots(("a",))

    assert get_fields(Foo) == set()


def test_get_fields_skips_non_str_slots():
    class Foo:
        __slots__ = ("a",)

    Foo.__slots__ = ("a", 1)

    assert get_fields(Foo) == {"a"}


def test_get_fields_skips_obfuscated_init():
    class Foo:
        def __init__(self):
            self.a = 1

    # Simulate a PyArmor-obfuscated __init__: disassembling it is what can
    # hard-crash the interpreter, so get_fields must skip that step entirely
    # rather than attempt it and rely on catching the fallout.
    with mock.patch("ddtrace.internal.symbol_db.symbols.is_obfuscated_code", return_value=True):
        assert get_fields(Foo) == set()


def test_symbols_class():
    class Sup:
        pass

    class Sym(Sup):
        def __init__(self):
            self._foo = "foo"

        @property
        def foo(self):
            return self._foo

        @foo.setter
        def _(self, value):
            self._foo = value

        @classmethod
        def bar(cls):
            pass

        @staticmethod
        def baz():
            pass

        def gen(n: int = 10, _untyped=None) -> t.Generator[int, None, None]:  # type: ignore[misc]
            yield from range(n)

        async def coro(b):
            oroc = 42
            yield oroc

        def me(self) -> "Sym":
            # The return type for this function MUST be quoted.
            # Using from __future__ import annotations would also postpone
            # gen's annotation, and symbol_db would then report t.Generator[...].
            return self

    module = ModuleType("test")
    module.Sym = Sym
    module.__spec__ = ModuleSpec("test", None)
    module.__spec__.origin = __file__

    scope = Scope.from_module(module)

    (class_scope,) = scope.scopes
    assert class_scope.name == "tests.internal.symbol_db.test_symbols.test_symbols_class.<locals>.Sym"

    assert class_scope.language_specifics == {
        "super_classes": ["tests.internal.symbol_db.test_symbols.test_symbols_class.<locals>.Sup"]
    }

    (field,) = (s for s in class_scope.symbols if s.symbol_type == SymbolType.FIELD)
    assert field.name == "_foo"

    assert {s.name for s in class_scope.scopes if s.scope_type == ScopeType.FUNCTION} == {
        "__init__",
        "bar",
        "baz",
        "coro",
        "foo",
        "gen",
        "me",
    }

    gen_scope = next(_ for _ in class_scope.scopes if _.name == "gen")
    assert gen_scope.language_specifics == {
        # Python 3.14+ reports unevaluated annotations as written in the source.
        "return_type": "t.Generator[int, None, None]"
        if sys.version_info >= (3, 14)
        else "typing.Generator[int, NoneType, NoneType]",
        "function_type": "generator",
    }
    gen_line = Sym.gen.__code__.co_firstlineno + 1
    assert gen_scope.symbols == [
        Symbol(symbol_type=SymbolType.ARG, name="n", line=gen_line, type="int"),
        Symbol(symbol_type=SymbolType.ARG, name="_untyped", line=gen_line, type=None),
    ]

    assert next(_ for _ in class_scope.scopes if _.name == "foo").language_specifics == {"method_type": "property"}

    assert next(_ for _ in class_scope.scopes if _.name == "bar").language_specifics == {"method_type": "class"}

    assert next(_ for _ in class_scope.scopes if _.name == "me").language_specifics == {"return_type": "Sym"}


class _Hostile:
    def __hash__(self):
        raise AssertionError("__hash__ called")

    def __eq__(self, other):
        raise AssertionError("__eq__ called")

    def __repr__(self):
        raise AssertionError("__repr__ called")

    __str__ = __repr__


class _HostileRepr:
    def __repr__(self):
        raise AssertionError("__repr__ called")


def test_type_qualname_does_not_call_user_methods():
    assert type_qualname(_Hostile()) == "tests.internal.symbol_db.test_symbols._Hostile"
    assert type_qualname(None) == "None"
    assert type_qualname(list[int]) == "list[int]"
    assert type_qualname(t.Optional[t.Literal["a", 1]]) == str(t.Optional[t.Literal["a", 1]])
    assert type_qualname(t.Annotated[int, _HostileRepr()]) == "typing._AnnotatedAlias"


def test_type_qualname_does_not_trust_spoofed_typing_module():
    class Spoofed(_HostileRepr):
        __module__ = "typing"

        @property
        def __args__(self):
            raise AssertionError("__args__ property called")

    assert type_qualname(Spoofed()) == f"typing.{Spoofed.__qualname__}"


def test_type_qualname_does_not_call_user_metaclass_or_scalar_methods():
    import abc

    class HostileInt(int):
        def __str__(self):
            raise AssertionError("__str__ called")

        __repr__ = __str__

    class Meta(type):
        def __eq__(cls, other):
            raise AssertionError("__eq__ called")

        __hash__ = type.__hash__

        @property
        def __module__(cls):
            raise AssertionError("__module__ property called")

    class Model(metaclass=Meta):
        pass

    class Base(abc.ABC):
        pass

    assert type_qualname(HostileInt(1)) == f"{__name__}.{HostileInt.__qualname__}"
    assert type_qualname(list[Model]) == "types.GenericAlias"
    assert type_qualname(list[Base]) == str(list[Base])


@pytest.mark.skipif(sys.version_info < (3, 14), reason="lazy annotations are Python 3.14+")
def test_stringify_does_not_repr_unknown_values():
    from ddtrace.internal.symbol_db.symbols import stringify

    assert stringify(_HostileRepr()) == f"{__name__}._HostileRepr"
    assert stringify(3) == "3"


def test_annotation_name_resolves_dotted_names():
    module = ModuleType("annotated")
    exec(
        "import os\n"
        "class Foo:\n    class Bar:\n        pass\n"
        "def f(a: 'Foo', b: 'Foo.Bar', c: 'int', d: 'os.PathLike', e: 'list[Foo]', g: 'Missing'): pass\n",
        vars(module),
    )
    f = module.f
    names = {k: annotation_name(f, v) for k, v in function_annotations(f).items()}

    assert names == {
        "a": "annotated.Foo",
        "b": "annotated.Foo.Bar",
        "c": "int",
        "d": "os.PathLike",
        "e": "list[Foo]",
        "g": "Missing",
    }


def test_annotation_name_does_not_call_module_dict_property():
    class LazyModule(ModuleType):
        @property
        def __dict__(self):
            raise AssertionError("__dict__ property called")

    lazy = LazyModule("lazy_pkg")
    vars(ModuleType)["__dict__"].__get__(lazy)["Thing"] = type("Thing", (), {"__module__": "lazy_pkg"})
    module = ModuleType("annotated")
    exec("def f(a: 'lazy_pkg.Thing'): pass\n", vars(module))
    vars(module)["lazy_pkg"] = lazy

    assert annotation_name(module.f, "lazy_pkg.Thing") == "lazy_pkg.Thing"


def test_annotation_name_does_not_call_metaclass_descriptors():
    class Meta(type):
        @property
        def __module__(cls):
            raise AssertionError("__module__ property called")

    module = ModuleType("annotated")
    exec("def f(a: 'Model'): pass\n", vars(module))
    vars(module)["Model"] = Meta("Model", (), {"__module__": "annotated"})

    assert annotation_name(module.f, "Model") == "annotated.Model"


def test_symbols_function_annotations_dict_subclass():
    class Annotations(dict):
        def _fail(self, *args):
            raise AssertionError("mapping method called")

        __contains__ = __getitem__ = __iter__ = keys = items = get = _fail

    def typed(n):
        return str(n)

    typed.__annotations__ = Annotations(n=int, **{"return": str})

    scope = Scope._get_from(typed, ScopeData(Path(__file__), set()))

    assert scope is not None
    assert scope.language_specifics["return_type"] == "str"
    assert [s.type for s in scope.symbols if s.symbol_type == SymbolType.ARG] == ["int"]


def test_symbols_wrapped_function_keeps_annotations():
    from ddtrace.internal.wrapping import unwrap
    from ddtrace.internal.wrapping import wrap

    def typed(n: int) -> str:
        return str(n)

    def wrapper(f, args, kwargs):
        return f(*args, **kwargs)

    wrap(typed, wrapper)
    try:
        scope = Scope._get_from(typed, ScopeData(Path(__file__), set()))
    finally:
        unwrap(typed, wrapper)

    assert scope is not None
    assert scope.language_specifics["return_type"] == "str"
    assert [s.type for s in scope.symbols if s.symbol_type == SymbolType.ARG] == ["int"]


@pytest.mark.skipif(sys.version_info < (3, 14), reason="lazy annotations are Python 3.14+")
def test_function_annotations_are_not_evaluated():
    module = ModuleType("lazy")
    exec("def f(x: side_effect()) -> int: pass\n", vars(module))
    module.side_effect = mock.Mock(side_effect=AssertionError("annotation evaluated"))

    annotations = function_annotations(module.f)

    assert annotations == {"x": "side_effect()", "return": "int"}
    assert annotation_name(module.f, annotations["return"]) == "int"
    module.side_effect.assert_not_called()


@pytest.mark.skipif(sys.version_info < (3, 14), reason="lazy annotations are Python 3.14+")
def test_function_annotations_with_closure():
    def outer():
        T = int
        U = str

        def one(x: T): ...

        def two(x: T) -> U: ...

        return one, two

    one, two = outer()

    assert function_annotations(one) == {"x": "T"}
    assert function_annotations(two) == {"x": "T", "return": "U"}


def test_annotation_name_does_not_call_str_subclass_methods():
    class Hostile(str):
        def _fail(self, *args):
            raise AssertionError("str subclass method called")

        split = isidentifier = __hash__ = __eq__ = _fail

    module = ModuleType("annotated")
    exec("class Foo: pass\ndef f(): pass\n", vars(module))

    assert annotation_name(module.f, Hostile("Foo")) == "annotated.Foo"
    assert type(name := annotation_name(module.f, Hostile("list[Foo]"))) is str
    assert name == "list[Foo]"


def test_symbols_class_attribute_with_hostile_getattribute():
    class Guarded:
        def __getattribute__(self, name):
            raise AssertionError("__getattribute__ called")

    class Sym:
        guarded = Guarded()

        def method(self):
            pass

    module = ModuleType("test")
    module.Sym = Sym
    module.__spec__ = ModuleSpec("test", None)
    module.__spec__.origin = __file__

    (class_scope,) = Scope.from_module(module).scopes

    assert Symbol(symbol_type=SymbolType.STATIC_FIELD, name="guarded", line=0) in class_scope.symbols


def test_symbols_class_does_not_call_metaclass_methods():
    def fail(*args):
        raise AssertionError("metaclass method called")

    class Meta(type):
        __hash__ = __eq__ = fail
        __dict__ = __mro__ = property(fail)

    class Sym(metaclass=Meta):
        attr = 1

        def __init__(self):
            self.field = 1

        def method(self):
            pass

    module = ModuleType("test")
    module.Sym = Sym
    module.__spec__ = ModuleSpec("test", None)
    module.__spec__.origin = __file__

    (class_scope,) = Scope.from_module(module).scopes

    assert class_scope.name.endswith("<locals>.Sym")
    assert {"attr", "field"} <= {s.name for s in class_scope.symbols}
    assert [s.name for s in class_scope.scopes] == ["__init__", "method"]


def test_symbols_decorators():
    """Test that we get the undecorated functions from a module scope."""

    def deco(f):
        return f

    @deco
    def foo():
        pass

    module = ModuleType("test")
    module.foo = foo
    module.__spec__ = ModuleSpec("test", None)
    module.__spec__.origin = __file__

    scope = Scope.from_module(module)

    (foo_scope,) = scope.scopes
    assert foo_scope.name == "foo"


def test_symbols_decorators_included():
    def deco(f):
        return f

    @deco
    def foo():
        pass

    module = ModuleType("test")
    module.deco = deco
    module.foo = foo
    module.__spec__ = ModuleSpec("test", None)
    module.__spec__.origin = __file__

    scope = Scope.from_module(module)

    assert {_.name for _ in scope.scopes} == {"foo", "deco"}


def test_symbols_decorated_methods():
    """Test that we get the undecorated class methods."""

    def method_decorator(f):
        def _(self, *args, **kwargs):
            return f(self, *args, **kwargs)

        return _

    class Foo:
        @method_decorator
        def bar(self):
            pass

    scope = Scope._get_from(Foo, ScopeData(Path(__file__), set()))
    assert scope is not None
    (bar_scope,) = scope.scopes
    assert bar_scope.name == "bar"


def test_symbols_skips_obfuscated_function():
    class Foo:
        def bar(self):
            pass

        def baz(self):
            pass

    # PyArmor's default mode protects individual functions, so the module
    # level check alone does not keep them from being inspected.
    obfuscated = Foo.bar.__code__
    with mock.patch(
        "ddtrace.internal.symbol_db.symbols.is_obfuscated_code", side_effect=lambda code: code is obfuscated
    ):
        scope = Scope._get_from(Foo, ScopeData(Path(__file__), set()))

    assert scope is not None
    assert [s.name for s in scope.scopes] == ["baz"]


@pytest.mark.subprocess
def test_symbols_finds_decorator_discarded_function():
    # tests.submod.custom_decorated_stuff's "home" function is rebound to None
    # by its decorator, so a namespace walk alone would miss it. Scope.from_module
    # recovers it from ModuleCodeCollector's code objects instead.
    from ddtrace.internal.symbol_db.symbols import Scope
    from ddtrace.internal.utils.inspection import ModuleCodeCollector

    ModuleCodeCollector.register("symdb")

    import tests.submod.custom_decorated_stuff as custom_decorated_stuff

    assert custom_decorated_stuff.home is None

    scope = Scope.from_module(custom_decorated_stuff)

    assert any(s.name == "home" for s in scope.scopes)


def test_symbols_to_json():
    assert Scope(
        scope_type=ScopeType.MODULE,
        name="test",
        source_file=__file__,
        start_line=0,
        end_line=0,
        symbols=[
            Symbol(
                symbol_type=SymbolType.STATIC_FIELD,
                name="foo",
                line=0,
            ),
        ],
        scopes=[],
    ).to_json() == {
        "scope_type": ScopeType.MODULE,
        "name": "test",
        "source_file": __file__,
        "start_line": 0,
        "end_line": 0,
        "symbols": [
            {
                "symbol_type": SymbolType.STATIC_FIELD,
                "name": "foo",
                "line": 0,
                "type": None,
            }
        ],
        "scopes": [],
        "injectible_lines": [],
        "has_injectible_lines": False,
        "language_specifics": {},
    }


@pytest.mark.parametrize(
    "file_size,num_attributes",
    [
        (1000, 5),
        (10_000, 50),
        (100_000, 200),
        (1_000_000, 1000),
    ],
)
def test_benchmark_module_get_from(benchmark, file_size, num_attributes):
    """Benchmark performance of Scope._get_from with modules of different complexities."""
    # Create a module with the specified number of attributes
    module_name = f"test_module_{num_attributes}"
    test_module = ModuleType(module_name)
    test_module.__spec__ = ModuleSpec(module_name, None)

    # Create temp files with the specified size
    temp_file = tempfile.NamedTemporaryFile(delete=False)
    for i in range(file_size):
        temp_file.write(b"0")
    temp_file.close()
    test_module.__spec__.origin = temp_file.name

    # Register cleanup to delete temp file after test
    atexit.register(lambda: os.unlink(temp_file.name))

    # Add attributes
    for i in range(num_attributes):
        setattr(test_module, f"attr_{i}", f"value_{i}")

    # Define a wrapper function that creates a fresh ScopeData object for each benchmark run
    def benchmark_wrapper():
        data = ScopeData(Path(__file__), set())
        result = Scope._get_from(test_module, data)
        return result

    # Run the benchmark
    result = benchmark(benchmark_wrapper)

    # Verify results
    assert result is not None
    assert result.scope_type == ScopeType.MODULE
    assert result.name == module_name

    # Check that our custom attributes are in the symbols
    attr_names = {symbol.name for symbol in result.symbols}
    for i in range(num_attributes):
        assert f"attr_{i}" in attr_names

    assert result.language_specifics["file_hash"] != ""


@pytest.mark.parametrize(
    "lines,expected",
    [
        # Empty input
        (set(), []),
        # Single line
        ({5}, [{"start": 5, "end": 5}]),
        # Single contiguous range
        ({1, 2, 3, 4, 5}, [{"start": 1, "end": 5}]),
        # Two disjoint ranges
        ({1, 2, 3, 7, 8, 9}, [{"start": 1, "end": 3}, {"start": 7, "end": 9}]),
        # Multiple single-line ranges (no contiguous pairs)
        (
            {1, 3, 5, 7},
            [{"start": 1, "end": 1}, {"start": 3, "end": 3}, {"start": 5, "end": 5}, {"start": 7, "end": 7}],
        ),
        # Mixed: single lines and a run
        ({10, 20, 21, 22, 30}, [{"start": 10, "end": 10}, {"start": 20, "end": 22}, {"start": 30, "end": 30}]),
        # Range starting at line 1
        ({1, 2, 4, 5, 6}, [{"start": 1, "end": 2}, {"start": 4, "end": 6}]),
    ],
)
def test_symbols_injectible_line_ranges(lines, expected):
    assert _line_ranges(lines) == expected


def test_scope_context_upload_skips_empty_batch():
    """Empty scope batches must not produce a SymDB upload request."""
    context = ScopeContext()

    with mock.patch("ddtrace.internal.symbol_db.symbols.build_symdb_sender") as mock_sender:
        context.upload()

    mock_sender.assert_not_called()


def _module_scope(name: str = "test") -> Scope:
    return Scope(
        scope_type=ScopeType.MODULE,
        name=name,
        source_file=__file__,
        start_line=0,
        end_line=0,
        symbols=[],
        scopes=[],
    )


def test_scope_context_add_scope_starts_no_thread():
    """Adding a scope runs on importing application threads, so it must not start a thread."""
    from ddtrace.internal._threads import periodic_threads

    context = ScopeContext()
    before = set(periodic_threads)

    with mock.patch.object(ScopeContext, "_send_batch"):
        context.add_scope(_module_scope())

    assert set(periodic_threads) == before


def test_scope_context_sends_size_limit_batch_without_the_lock():
    """Importing threads take the lock, so no thread may hold it while it sends a batch."""
    context = ScopeContext()
    context.__scope_limit__ = 1
    held = []

    def send_batch(batch):
        if batch is not None:
            held.append(context._scopes_lock._is_owned())

    with mock.patch.object(ScopeContext, "_send_batch", side_effect=send_batch):
        context.add_scope(_module_scope("first"))
        context.add_scope(_module_scope("second"))

    assert held == [False]


@pytest.mark.subprocess(timeout=30)
def test_symbols_uploader_debounces_uploads():
    """The installed uploader has the debouncer upload its scopes, and leaves it dormant when uninstalled."""
    from unittest import mock

    from ddtrace.internal.service import ServiceStatus
    from ddtrace.internal.symbol_db.symbols import Scope
    from ddtrace.internal.symbol_db.symbols import ScopeContext
    from ddtrace.internal.symbol_db.symbols import ScopeType
    from ddtrace.internal.symbol_db.symbols import SymbolDatabaseUploader

    with mock.patch.object(ScopeContext, "upload"):
        SymbolDatabaseUploader.install()
        uploader = SymbolDatabaseUploader._instance
        assert isinstance(uploader, SymbolDatabaseUploader)
        debouncer = SymbolDatabaseUploader._upload_debouncer
        assert debouncer is not None and debouncer.status is ServiceStatus.RUNNING
        assert debouncer.target == uploader._context.upload

        # Each added scope touches the debouncer.
        with mock.patch.object(debouncer, "touch") as touch, mock.patch.object(ScopeContext, "_send_batch"):
            uploader._add_scope(
                Scope(
                    scope_type=ScopeType.MODULE,
                    name="test",
                    source_file=__file__,
                    start_line=0,
                    end_line=0,
                    symbols=[],
                    scopes=[],
                )
            )
        touch.assert_called_once_with()

        # Uninstalling uploads what is pending, and leaves the debouncer dormant rather than stopped.
        with mock.patch.object(ScopeContext, "upload") as upload:
            SymbolDatabaseUploader.uninstall()
        upload.assert_called_once_with()
        assert uploader._context._closed
        assert debouncer.target is None
        assert debouncer.status is ServiceStatus.RUNNING

        # Imports still in flight add no scopes to an uninstalled uploader.
        pending = len(uploader._context)
        with mock.patch.object(ScopeContext, "_send_batch"):
            uploader._add_scope(
                Scope(
                    scope_type=ScopeType.MODULE,
                    name="late",
                    source_file=__file__,
                    start_line=0,
                    end_line=0,
                    symbols=[],
                    scopes=[],
                )
            )
        assert len(uploader._context) == pending

        # A new uploader reuses it.
        SymbolDatabaseUploader.install()
        reinstalled = SymbolDatabaseUploader._instance
        assert isinstance(reinstalled, SymbolDatabaseUploader) and reinstalled is not uploader
        assert SymbolDatabaseUploader._upload_debouncer is debouncer
        assert debouncer.target == reinstalled._context.upload
        SymbolDatabaseUploader.uninstall()


@pytest.mark.subprocess(timeout=30)
def test_symbols_uploader_collects_loaded_modules_when_installed():
    """install() makes the uploader the installed one only after its constructor collects loaded modules."""
    import sys
    from types import ModuleType
    from unittest import mock

    from ddtrace.internal.symbol_db import symbols
    from ddtrace.internal.symbol_db.symbols import Scope
    from ddtrace.internal.symbol_db.symbols import ScopeContext
    from ddtrace.internal.symbol_db.symbols import ScopeType
    from ddtrace.internal.symbol_db.symbols import SymbolDatabaseUploader

    loaded = sys.modules["loaded_before_install"] = ModuleType("loaded_before_install")
    scope = Scope(
        scope_type=ScopeType.MODULE,
        name="loaded_before_install",
        source_file=__file__,
        start_line=0,
        end_line=0,
        symbols=[],
        scopes=[],
    )

    with (
        mock.patch.object(symbols, "is_module_included", side_effect=lambda m: m is loaded),
        mock.patch.object(Scope, "from_module", return_value=scope),
        mock.patch.object(ScopeContext, "upload"),
        mock.patch.object(ScopeContext, "_send_batch"),
    ):
        SymbolDatabaseUploader.install()
        uploader = SymbolDatabaseUploader._instance
        assert isinstance(uploader, SymbolDatabaseUploader)
        assert len(uploader._context) == 1
        SymbolDatabaseUploader.uninstall()


def test_scope_context_upload_metadata():
    """ScopeContext exposes the upload metadata fields on the event envelope,
    and _take_batch_locked populates per-batch fields on both the event and the
    attachment payload, advancing batchNum across uploads.
    """
    from ddtrace.internal.symbol_db.symbols import ScopeContext

    def make_scope(name: str) -> Scope:
        return Scope(
            scope_type=ScopeType.MODULE,
            name=name,
            source_file=__file__,
            start_line=0,
            end_line=0,
            symbols=[],
            scopes=[],
        )

    ctx = ScopeContext()
    expected_upload_id = ctx._upload_id

    # Static fields on the event envelope, set at construction time.
    assert ctx._event_data["ddsource"] == "python"
    assert ctx._event_data["type"] == "symdb"
    assert ctx._event_data["language"] == "python"
    assert "runtimeId" in ctx._event_data
    assert "parentId" in ctx._event_data
    assert ctx._event_data["uploadId"] == expected_upload_id
    assert ctx._event_data["final"] is False

    def get_attachment() -> dict:
        # The compressed attachment is embedded verbatim in the multipart
        # body handed to the sender; extract it by its known size instead of
        # intercepting gzip.compress.
        body = sender_mock.return_value.send.call_args[0][0]
        size = ctx._event_data["attachmentSize"]
        start = body.index(b"\x1f\x8b")  # gzip magic number
        return t.cast(dict[str, t.Any], json.loads(gzip.decompress(body[start : start + size]).decode("utf-8")))

    with mock.patch("ddtrace.internal.symbol_db.symbols.build_symdb_sender") as sender_mock:
        sender_mock.return_value.send.return_value.accepted = True

        # First upload: batchNum starts at 1 and the attachment carries the
        # same upload metadata as the event envelope.
        with ctx._scopes_lock:
            ctx._scopes.append(make_scope("first"))
        ctx.upload()

        assert ctx._event_data["uploadId"] == expected_upload_id
        assert ctx._event_data["batchNum"] == 1
        size = ctx._event_data["attachmentSize"]
        assert isinstance(size, int)
        assert size > 0

        attachment = get_attachment()
        assert attachment["upload_id"] == expected_upload_id
        assert attachment["batch_num"] == 1
        assert attachment["final"] is False

        # Second upload: batchNum must increment on both the event envelope
        # and the attachment payload.
        with ctx._scopes_lock:
            ctx._scopes.append(make_scope("second"))
        ctx.upload()

        assert ctx._event_data["batchNum"] == 2
        attachment = get_attachment()
        assert attachment["batch_num"] == 2


@pytest.mark.subprocess(ddtrace_run=True, env=dict(DD_SYMBOL_DATABASE_UPLOAD_ENABLED="1"))
def test_symbols_upload_enabled():
    from ddtrace.internal.native import RemoteConfigProduct
    from ddtrace.internal.remoteconfig.worker import remoteconfig_poller
    from ddtrace.internal.symbol_db.symbols import SymbolDatabaseUploader

    assert not SymbolDatabaseUploader.is_installed()
    assert remoteconfig_poller.get_registered(RemoteConfigProduct.LiveDebuggingSymbolDb) is not None


@pytest.mark.subprocess(
    ddtrace_run=True,
    env=dict(DD_SYMBOL_DATABASE_INCLUDES="tests.submod.stuff,tests.submod.traced_stuff"),
    err=None,
)
def test_symbols_force_upload():
    import typing as t

    from ddtrace.internal.symbol_db.symbols import ScopeType
    from ddtrace.internal.symbol_db.symbols import SymbolDatabaseUploader

    SymbolDatabaseUploader.install()

    context = t.cast(SymbolDatabaseUploader, SymbolDatabaseUploader._instance)._context

    def get_scope(name: str) -> t.Optional[dict]:
        for scope in context.to_json()["scopes"]:
            if scope["name"] == name:
                return t.cast(dict[str, t.Any], scope)
        return None

    for name in ("tests.submod.stuff", "tests.submod.traced_stuff"):
        assert get_scope(name) is None

    import tests.submod.stuff  # noqa
    import tests.submod.traced_stuff  # noqa

    for name in ("tests.submod.stuff", "tests.submod.traced_stuff"):
        assert (scope := get_scope(name)) is not None
        assert scope["scope_type"] == ScopeType.MODULE
        assert scope["name"] == name


@pytest.mark.subprocess(
    ddtrace_run=True, env=dict(DD_SYMBOL_DATABASE_INCLUDES="tests.submod.stuff,tests.submod.traced_stuff"), err=None
)
def test_symbols_timeout_upload():
    from time import sleep
    import typing as t

    from ddtrace.internal.symbol_db.symbols import SymbolDatabaseUploader

    SymbolDatabaseUploader.install()
    assert SymbolDatabaseUploader.is_installed()

    context = t.cast(SymbolDatabaseUploader, SymbolDatabaseUploader._instance)._context

    import tests.submod.stuff  # noqa
    import tests.submod.traced_stuff  # noqa

    for _ in range(5):
        if not context:
            break
        sleep(1)
    else:
        raise AssertionError("Symbols not uploaded")


@pytest.mark.subprocess(ddtrace_run=True, err=None)
def test_symbols_fork_uploads():
    """
    Test that we disable Symbol DB on processes that are not the main one nor
    the first fork child.

    In the first fork child, where SymDB stays enabled, also verify that the
    ScopeContext's upload metadata (uploadId, runtimeId, parentId) is
    refreshed by the post-fork hook.
    """
    import os
    import typing as t

    from ddtrace.internal import forksafe
    from ddtrace.internal.remoteconfig import ConfigMetadata
    from ddtrace.internal.remoteconfig import Payload
    from ddtrace.internal.runtime import get_ancestor_runtime_id
    from ddtrace.internal.runtime import get_runtime_id
    from ddtrace.internal.symbol_db.remoteconfig import _rc_callback
    from ddtrace.internal.symbol_db.symbols import SymbolDatabaseUploader

    SymbolDatabaseUploader.install()

    parent_runtime_id = get_runtime_id()
    parent_context = t.cast(SymbolDatabaseUploader, SymbolDatabaseUploader._instance)._context
    parent_upload_id = parent_context._upload_id

    pids = []
    rc_data = [Payload(ConfigMetadata("test", "symdb", "hash", 0, 0), "test", None)]

    # Fork 10 children from the same parent. In each child, re-run the RC
    # callback and verify the install/uninstall invariant (SymDB stays
    # enabled only in the first fork child) and, where applicable, the
    # post-fork ScopeContext metadata refresh.
    for _ in range(10):
        if pid := os.fork():
            # Parent: record the child's pid and move on to the next fork.
            pids.append(pid)
            continue

        # Child path.
        try:
            # We're in a forked child, so the ancestor runtime id must
            # be set.
            assert get_ancestor_runtime_id() is not None
            # Call the RC callback multiple times to check for stability
            for i in range(10):
                _rc_callback(rc_data)
                # SymDB stays enabled in the first fork child and is
                # disabled in any other (subsequent or deeper) fork
                # child to avoid duplicate uploads.
                #
                # forksafe._forked flips to True in the parent via an
                # after_in_parent hook on the first fork, so children #2..N
                # of the same parent inherit _forked=True via the fork's
                # memory copy. Only the first child observes False here.
                first_child = not forksafe.has_forked()
                assert SymbolDatabaseUploader.is_installed() == first_child, f"iteration {i} is stable"

            if SymbolDatabaseUploader.is_installed():
                # First fork child: the ScopeContext forksafe hook must
                # have refreshed the upload metadata to reflect this
                # child's runtime rather than the parent's.
                child_context = t.cast(SymbolDatabaseUploader, SymbolDatabaseUploader._instance)._context
                assert child_context._event_data["runtimeId"] == get_runtime_id()
                assert child_context._event_data["runtimeId"] != parent_runtime_id
                assert child_context._event_data["parentId"] == parent_runtime_id
                assert child_context._upload_id != parent_upload_id
                assert child_context._event_data["uploadId"] == child_context._upload_id
                assert child_context._batch_counter == 0
        except BaseException:
            # Print the traceback before exiting: os._exit() bypasses the
            # normal interpreter shutdown, so an uncaught exception here
            # would otherwise vanish without a trace in the parent's
            # captured output.
            import traceback

            traceback.print_exc()
            os._exit(1)
        os._exit(0)

    for pid in pids:
        _, status = os.waitpid(pid, 0)
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, f"child {pid} exited with status {status}"


def test_symbols_rejected_fork_child_does_not_claim_uploader_slot():
    from ddtrace.internal.symbol_db import remoteconfig

    with (
        mock.patch.object(remoteconfig, "get_generation", return_value=1),
        mock.patch.object(remoteconfig, "get_ancestor_runtime_id", return_value="parent-runtime-id"),
        mock.patch.object(remoteconfig.SymbolDatabaseUploader, "is_installed", return_value=False),
        mock.patch.object(remoteconfig.remoteconfig_poller, "unregister_callback"),
        mock.patch.object(remoteconfig.remoteconfig_poller, "disable_product"),
    ):
        # A child that has forked children of its own is rejected before it
        # gets to the slot.
        with mock.patch.object(remoteconfig, "has_forked", return_value=True):
            remoteconfig._rc_callback([])

        assert remoteconfig._held_slot is None

        with mock.patch.object(remoteconfig, "has_forked", return_value=False):
            remoteconfig._rc_callback([])

        assert remoteconfig._held_slot is not None


@pytest.mark.subprocess(ddtrace_run=True, err=None)
def test_symbols_fork_forces_reenable_and_install():
    """
    Fork force-re-enables SymDB regardless of a prior disable, since
    ProductManager.restart_products runs on every fork child. The first fork
    child legitimately installs, but a generation-2+ descendant must stay
    blocked by the get_generation() > 1 guard, even though the pid file looks
    empty from its own point of view.

    Subprocess test: mutates global singleton state and calls os.fork()
    directly, and needs ddtrace_run=True to register the real forksafe hooks
    under test.
    """
    import os
    from unittest import mock

    from ddtrace.internal.native import RemoteConfigProduct
    from ddtrace.internal.remoteconfig import ConfigMetadata
    from ddtrace.internal.remoteconfig import Payload
    from ddtrace.internal.remoteconfig.worker import remoteconfig_poller
    from ddtrace.internal.symbol_db.remoteconfig import _rc_callback
    from ddtrace.internal.symbol_db.symbols import SymbolDatabaseUploader

    # Simulate that this process was already correctly disabled by the guard,
    # e.g. some ancestor already decided this branch shouldn't upload symbols.
    remoteconfig_poller.unregister_callback(RemoteConfigProduct.LiveDebuggingSymbolDb)
    remoteconfig_poller.disable_product(RemoteConfigProduct.LiveDebuggingSymbolDb)
    assert remoteconfig_poller.get_registered(RemoteConfigProduct.LiveDebuggingSymbolDb) is None

    upload_payload = [Payload(ConfigMetadata("test", "symdb", "hash", 0, 0), "test", {"upload_symbols": True})]

    with mock.patch.object(SymbolDatabaseUploader, "install", wraps=SymbolDatabaseUploader.install) as mock_install:
        if not (child := os.fork()):
            # The after-fork hook (ProductManager.restart_products -> symbol_db.restart())
            # has already run by this point, before any of our own code executes here.
            assert remoteconfig_poller.get_registered(RemoteConfigProduct.LiveDebuggingSymbolDb) is not None, (
                "fork should have force re-registered the RC callback despite the earlier disable"
            )

            # Nothing has polluted the shared pid file yet from this branch's point of
            # view, so the guard doesn't trip and SymDB actually installs -- proving
            # install() runs in a fork child that had just been explicitly disabled in
            # its parent moments before the fork.
            _rc_callback(upload_payload)
            assert SymbolDatabaseUploader.is_installed()
            assert mock_install.call_count == 1

            # This child spawns a sub-worker of its own. The grandchild is two fork
            # generations removed from the original process, so forksafe.get_generation()
            # is 2 there and the guard's "generation > 1" clause must block it outright,
            # regardless of the (still-empty, from the grandchild's point of view) shared
            # pid file. Note that neither SymbolDatabaseUploader.is_installed() nor
            # mock_install.call_count are reliable signals of what happens *in* the
            # grandchild: both are inherited via copy-on-write from the already-installed
            # child (call_count is already 1 before the grandchild runs any code of its
            # own), so a fresh install() call in the grandchild is only visible as an
            # *increment* from that inherited baseline, reported back through a pipe since
            # mock state doesn't cross the fork boundary any other way.
            baseline_install_calls = mock_install.call_count
            r, w = os.pipe()
            if not (grandchild := os.fork()):
                os.close(r)
                _rc_callback(upload_payload)
                os.write(w, str(mock_install.call_count).encode())
                os.close(w)
                os._exit(0)
            os.close(w)
            grandchild_install_calls = int(os.read(r, 8))
            os.close(r)
            _, status = os.waitpid(grandchild, 0)
            assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, f"grandchild failed with status {status}"
            assert grandchild_install_calls == baseline_install_calls, (
                "install() must not run in a generation-2+ fork descendant, even though the "
                "forced re-enablement fires there too"
            )

            # Second delivery to this *same* child: the grandchild's pid is now on the
            # shared pid file, so the guard trips and uninstalls SymDB again -- even
            # though this process had legitimately installed it moments ago in
            # response to the same forced re-enablement.
            _rc_callback(upload_payload)
            assert not SymbolDatabaseUploader.is_installed()
            assert mock_install.call_count == 1, "install() should not run again once disabled"

            os._exit(0)

        _, status = os.waitpid(child, 0)
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, f"child failed with status {status}"


@pytest.mark.subprocess(ddtrace_run=True, err=None)
def test_symbols_fork_sibling_workers_installs_at_most_twice():
    """
    The guard assumes a single long-lived parent forking worker children
    directly (e.g. a prefork server recycling workers one at a time), not
    workers that go on to fork their own descendants. Confirm SymDB installs
    in at most two processes total -- the parent and the first forked worker
    -- with every later sibling blocked, even after worker recycling.

    Subprocess test for the same reasons as
    test_symbols_fork_forces_reenable_and_install.
    """
    import os
    from unittest import mock

    from ddtrace.internal.remoteconfig import ConfigMetadata
    from ddtrace.internal.remoteconfig import Payload
    from ddtrace.internal.symbol_db.remoteconfig import _rc_callback
    from ddtrace.internal.symbol_db.symbols import SymbolDatabaseUploader

    upload_payload = [Payload(ConfigMetadata("test", "symdb", "hash", 0, 0), "test", {"upload_symbols": True})]

    with mock.patch.object(SymbolDatabaseUploader, "install", wraps=SymbolDatabaseUploader.install) as mock_install:
        # The parent installs first, as in the common case where SymDB is already
        # enabled in the main process before it starts forking worker children.
        _rc_callback(upload_payload)
        assert SymbolDatabaseUploader.is_installed()
        assert mock_install.call_count == 1

        NUM_WORKERS = 4
        install_flags = []
        for _ in range(NUM_WORKERS):
            r, w = os.pipe()
            if not (worker := os.fork()):
                os.close(r)
                _rc_callback(upload_payload)
                os.write(w, b"1" if SymbolDatabaseUploader.is_installed() else b"0")
                os.close(w)
                os._exit(0)
            os.close(w)
            install_flags.append(os.read(r, 1))
            os.close(r)
            _, status = os.waitpid(worker, 0)
            assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, f"worker failed with status {status}"

        installed_count = install_flags.count(b"1")
        assert installed_count == 1, (
            f"expected exactly one of {NUM_WORKERS} sequentially-forked sibling workers to install SymDB, "
            f"got {installed_count}: {install_flags}"
        )


@pytest.mark.subprocess(run_module=True, err=None)
def test_symbols_spawn_uploads():
    def spawn_target(results, done):
        from ddtrace.internal.remoteconfig import ConfigMetadata
        from ddtrace.internal.remoteconfig import Payload
        from ddtrace.internal.symbol_db.remoteconfig import _rc_callback
        from ddtrace.internal.symbol_db.symbols import SymbolDatabaseUploader

        SymbolDatabaseUploader.install()

        rc_data = [Payload(ConfigMetadata("test", "symdb", "hash", 0, 0), "test", None)]
        _rc_callback(rc_data)
        results.append(SymbolDatabaseUploader.is_installed())

        # The slot of a process that has exited is free again, so stay alive
        # until every process has decided.
        done.wait(timeout=30)

    if __name__ == "__main__":
        import multiprocessing

        multiprocessing.freeze_support()

        multiprocessing.set_start_method("spawn", force=True)
        mc_context = multiprocessing.get_context("spawn")
        manager = multiprocessing.Manager()
        returns = manager.list()
        done = manager.Event()
        jobs = []

        for _ in range(10):
            p = mc_context.Process(target=spawn_target, args=(returns, done))
            p.start()
            jobs.append(p)

        import time

        deadline = time.monotonic() + 30
        while len(returns) < len(jobs) and time.monotonic() < deadline:
            time.sleep(0.05)
        done.set()

        for p in jobs:
            p.join()

        assert sum(returns) == 1, returns


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.subprocess(timeout=30)
def test_scope_context_usable_in_child_when_forked_while_locks_held():
    """A fork while an importing thread holds the ScopeContext locks must not
    leave the child unable to add scopes.
    """
    import os
    from threading import Event
    from threading import Thread
    from unittest import mock

    from ddtrace.internal.symbol_db.symbols import Scope
    from ddtrace.internal.symbol_db.symbols import ScopeContext
    from ddtrace.internal.symbol_db.symbols import ScopeType

    context = ScopeContext()

    held = Event()
    release = Event()

    def hold():
        # Mirrors add_scope holding the lock on an importing thread.
        with context._scopes_lock:
            held.set()
            release.wait(timeout=10)

    holder = Thread(target=hold)
    holder.start()
    assert held.wait(timeout=5)

    pid = os.fork()
    if pid == 0:
        try:
            assert context._scopes_lock.acquire(timeout=2), "lock inherited locked"
            context._scopes_lock.release()

            scope = Scope(
                scope_type=ScopeType.MODULE,
                name="child",
                source_file=__file__,
                start_line=0,
                end_line=0,
                symbols=[],
                scopes=[],
            )
            with mock.patch.object(ScopeContext, "_send_batch"):
                context.add_scope(scope)
                assert len(context) == 1
        except BaseException:
            import traceback

            traceback.print_exc()
            os._exit(1)
        os._exit(0)

    release.set()
    holder.join()

    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, f"child exited with status {status}"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.subprocess(
    ddtrace_run=True,
    env=dict(DD_SYMBOL_DATABASE_INCLUDES="tests.submod.stuff"),
    err=None,
    timeout=60,
)
def test_symbols_fork_child_does_not_upload_inherited_scopes():
    """A fork child must not upload the scopes that were still pending in the
    parent's batch at fork time. The parent uploads them, so a child doing it
    too sends a duplicate, and this happens in every child, whatever the
    uploader limit says.

    This is the prefork server case: workers fork right after the application
    has loaded, so within the parent's 1s batch window.
    """
    import json
    import os
    import time
    import typing as t
    from unittest import mock

    from ddtrace.internal.remoteconfig import ConfigMetadata
    from ddtrace.internal.remoteconfig import Payload
    from ddtrace.internal.symbol_db.remoteconfig import _rc_callback
    from ddtrace.internal.symbol_db.symbols import ScopeContext
    from ddtrace.internal.symbol_db.symbols import SymbolDatabaseUploader

    NUM_WORKERS = 3

    # Scope names each process hands to the sender. The patch is in place
    # before the forks, so every child inherits it along with an empty list.
    uploaded: list[str] = []
    original_take_batch_locked = ScopeContext._take_batch_locked

    def record_upload(self):
        uploaded.extend(s.name for s in self._scopes)
        return original_take_batch_locked(self)

    upload_payload = [Payload(ConfigMetadata("test", "symdb", "hash", 0, 0), "test", {"upload_symbols": True})]

    with (
        mock.patch.object(ScopeContext, "_take_batch_locked", record_upload),
        mock.patch("ddtrace.internal.symbol_db.symbols.build_symdb_sender"),
    ):
        _rc_callback(upload_payload)
        assert SymbolDatabaseUploader.is_installed()

        import tests.submod.stuff  # noqa

        # The scope is pending in the batch and the debouncer is armed.
        context = t.cast(SymbolDatabaseUploader, SymbolDatabaseUploader._instance)._context
        assert "tests.submod.stuff" in {s.name for s in context._scopes}

        children = []
        for _ in range(NUM_WORKERS):
            r, w = os.pipe()
            if not (pid := os.fork()):
                os.close(r)
                try:
                    # Best case for the uploader gate: the child's RC subscriber
                    # delivers the inherited snapshot right after the fork.
                    _rc_callback(upload_payload)
                    # Long enough for the inherited debouncer deadline to pass
                    # in the child (1s, checked every 0.5s).
                    time.sleep(2.5)
                    os.write(w, json.dumps(uploaded).encode())
                except BaseException:
                    import traceback

                    traceback.print_exc()
                    os._exit(1)
                os._exit(0)
            os.close(w)
            children.append((pid, r))

        results = []
        for pid, r in children:
            with os.fdopen(r, "rb") as f:
                results.append(json.loads(f.read() or b"null"))
            _, status = os.waitpid(pid, 0)
            assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, f"child {pid} exited with status {status}"

    assert results == [[]] * NUM_WORKERS, f"fork children re-uploaded the parent's pending scopes: {results}"


@pytest.mark.skipif(sys.platform == "win32", reason="the slot holder uses fcntl")
def test_symbols_slot_is_free_once_its_holder_exits(symdb_slots):
    """A slot is taken for as long as its holder lives, and free again once it
    has exited, e.g. a previous run of the application or a recycled worker.
    """
    from ddtrace.internal.remoteconfig import ConfigMetadata
    from ddtrace.internal.remoteconfig import Payload
    from ddtrace.internal.symbol_db import remoteconfig

    # Another process holds the parent slot until told to exit.
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, os, sys; "
            "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT); "
            "fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); "
            "print('locked', flush=True); "
            "sys.stdin.read()",
            remoteconfig._slot_path(symdb_slots, "parent"),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline() == b"locked\n"

        upload_payload = [Payload(ConfigMetadata("test", "symdb", "hash", 0, 0), "test", {"upload_symbols": True})]

        with (
            mock.patch.object(remoteconfig, "get_generation", return_value=0),
            mock.patch.object(remoteconfig, "get_ancestor_runtime_id", return_value=None),
            mock.patch.object(remoteconfig, "has_forked", return_value=False),
            mock.patch.object(remoteconfig.SymbolDatabaseUploader, "is_installed", return_value=False),
            mock.patch.object(remoteconfig.SymbolDatabaseUploader, "install") as mock_install,
            mock.patch.object(remoteconfig.remoteconfig_poller, "unregister_callback"),
            mock.patch.object(remoteconfig.remoteconfig_poller, "disable_product") as mock_disable,
        ):
            remoteconfig._rc_callback(upload_payload)

            mock_disable.assert_called_once()
            mock_install.assert_not_called()

            holder.communicate(timeout=10)
            mock_disable.reset_mock()

            remoteconfig._rc_callback(upload_payload)

            mock_disable.assert_not_called()
            mock_install.assert_called_once()
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait()


def test_symbols_slot_path_accepts_surrogate_escaped_service(symdb_slots):
    """A service read from an environment variable that is not valid UTF-8
    holds surrogate-escaped bytes, and must still map to a slot.
    """
    from ddtrace import config
    from ddtrace.internal.symbol_db import remoteconfig

    with mock.patch.object(config, "service", "svc\udcff"):
        assert remoteconfig._slot_path(symdb_slots, "parent") != remoteconfig._slot_path(symdb_slots, "child")


@pytest.mark.skipif(sys.platform == "win32", reason="the slot holder uses fcntl")
def test_symbols_sibling_services_get_their_own_uploader_slots(tmp_path):
    """Processes that share a parent but run different services must not
    compete for the same slot, e.g. the Python agents and workers that Ray's
    native raylet spawns. Each service still gets a single uploader.
    """
    import select

    child = (
        "import sys\n"
        "from unittest import mock\n"
        "from ddtrace.internal.remoteconfig import ConfigMetadata\n"
        "from ddtrace.internal.remoteconfig import Payload\n"
        "from ddtrace.internal.symbol_db import remoteconfig\n"
        "installed = []\n"
        "with mock.patch.object(remoteconfig.SymbolDatabaseUploader, 'is_installed', return_value=False), "
        "mock.patch.object(remoteconfig.SymbolDatabaseUploader, 'install', side_effect=lambda: installed.append(1)), "
        "mock.patch.object(remoteconfig.SymbolDatabaseUploader, 'uninstall'):\n"
        "    remoteconfig._rc_callback("
        "[Payload(ConfigMetadata('test', 'symdb', 'hash', 0, 0), 'test', {'upload_symbols': True})])\n"
        "print(int(bool(installed)), flush=True)\n"
        # The slot of a process that has exited is free again, so stay alive
        # until every process has decided.
        "sys.stdin.read()\n"
    )

    def decision(p: subprocess.Popen) -> int:
        stdout = t.cast(t.IO[bytes], p.stdout)
        if not select.select([stdout], [], [], 30)[0]:
            return -1
        return int(stdout.readline() or b"-1")

    services = ["agent", "worker"]
    procs: dict[str, list[subprocess.Popen]] = {service: [] for service in services}
    try:
        for _ in range(3):
            for service in services:
                procs[service].append(
                    subprocess.Popen(
                        [sys.executable, "-c", child],
                        # The slot files are created in the temp directory.
                        env=dict(os.environ, DD_SERVICE=service, TMPDIR=str(tmp_path)),
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                    )
                )

        decisions = {service: [decision(p) for p in ps] for service, ps in procs.items()}
    finally:
        for ps in procs.values():
            for p in ps:
                try:
                    p.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.communicate()

    # One uploader per service.
    assert all(sorted(d) == [0, 0, 1] for d in decisions.values()), decisions


@pytest.mark.subprocess(
    ddtrace_run=True,
    env=dict(DD_SYMBOL_DATABASE_INCLUDES="tests.submod.stuff"),
    err=None,
)
def test_symbols_update_does_not_duplicate_imported_modules():
    """A module collected on import must not be collected again by update(),
    which the RC callback calls on every enablement signal after the first.
    """
    import typing as t

    from ddtrace.internal.symbol_db.symbols import SymbolDatabaseUploader

    SymbolDatabaseUploader.install()
    context = t.cast(SymbolDatabaseUploader, SymbolDatabaseUploader._instance)._context

    import tests.submod.stuff  # noqa

    SymbolDatabaseUploader.update()

    names = [s.name for s in context._scopes]
    assert names.count("tests.submod.stuff") == 1, names


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.subprocess(ddtrace_run=True, err=None)
def test_symbols_parent_keeps_uploader_slot_after_first_child():
    """The parent must keep Symbol DB enabled on later deliveries after its
    first fork child has claimed the child slot.
    """
    import os

    from ddtrace.internal.remoteconfig import ConfigMetadata
    from ddtrace.internal.remoteconfig import Payload
    from ddtrace.internal.symbol_db.remoteconfig import _rc_callback
    from ddtrace.internal.symbol_db.symbols import SymbolDatabaseUploader

    upload_payload = [Payload(ConfigMetadata("test", "symdb", "hash", 0, 0), "test", {"upload_symbols": True})]

    _rc_callback(upload_payload)
    assert SymbolDatabaseUploader.is_installed()

    # The child claims the child slot and stays alive until the parent has
    # received another delivery.
    claimed_r, claimed_w = os.pipe()
    done_r, done_w = os.pipe()
    if not (child := os.fork()):
        os.close(claimed_r)
        os.close(done_w)
        _rc_callback(upload_payload)
        os.write(claimed_w, b"1" if SymbolDatabaseUploader.is_installed() else b"0")
        os.close(claimed_w)
        os.read(done_r, 1)
        os._exit(0)
    os.close(claimed_w)
    os.close(done_r)

    try:
        assert os.read(claimed_r, 1) == b"1", "the first child should claim the child slot"

        _rc_callback(upload_payload)
        assert SymbolDatabaseUploader.is_installed(), "the parent gave up its slot to its first child"
    finally:
        os.write(done_w, b"1")
        os.close(done_w)
        os.close(claimed_r)
        _, status = os.waitpid(child, 0)

    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, f"child exited with status {status}"


def test_scope_context_close_drops_later_scopes():
    """A scope added after the context is closed, e.g. by an import that was
    in progress when the uploader was uninstalled, must not be uploaded.
    """
    context = ScopeContext()
    context.close()

    context.add_scope(
        Scope(
            scope_type=ScopeType.MODULE,
            name="late",
            source_file=__file__,
            start_line=0,
            end_line=0,
            symbols=[],
            scopes=[],
        )
    )

    assert context._scopes == []


def test_scope_context_close_releases_fork_hook():
    """Closing a context unregisters its fork hook, which would otherwise keep
    every uninstalled context alive.
    """
    import gc
    import weakref

    context = ScopeContext()
    ref = weakref.ref(context)

    context.close()
    context.close()  # idempotent
    del context
    gc.collect()

    assert ref() is None
