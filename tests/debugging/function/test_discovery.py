from types import ModuleType
from unittest import mock

import pytest

from ddtrace.debugging._function.discovery import FunctionDiscovery
from ddtrace.debugging._function.discovery import _FunctionCodePair
from ddtrace.internal.utils.inspection import ModuleCodeCollector
from ddtrace.internal.utils.inspection import collect_code_objects
import tests.submod.stuff as stuff


@pytest.fixture
def stuff_discovery():
    return FunctionDiscovery.from_module(stuff)


def test_abs_stuff():
    import tests.submod.absstuff as absstuff

    assert set(FunctionDiscovery.from_module(absstuff).keys()) >= {7, 11, 16, 19}


def test_function_discovery(stuff_discovery):
    assert len(stuff_discovery.at_line(11)) == 3
    assert len(stuff_discovery.at_line(69)) == 1
    assert len(stuff_discovery.at_line(71)) == 1
    assert not stuff_discovery.at_line(72)
    assert len(stuff_discovery.at_line(86)) == 1
    assert len(stuff_discovery.at_line(89)) == 1


@pytest.mark.parametrize(
    "alias",
    [
        "modulestuff",
        "__specialstuff__",
        "alias",
        "Stuff.propertystuff.getter",
        "Stuff.instancestuff",
        "Stuff.staticstuff",
        "Stuff.classstuff",
        "Stuff.decoratedstuff",
        "Stuff.doublydecoratedstuff",
        "Stuff.nestedstuff",
        "Stuff._Stuff__mangledstuff",
        "Stuff.__mangledstuff",
        "Stuff.generatorstuff",
    ],
)
def test_function_by_name(stuff_discovery, alias):
    assert stuff_discovery.by_name(alias)


@pytest.mark.parametrize(
    "orig,alias",
    [
        ("modulestuff", "alias"),
        ("AliasStuff.foo", "AliasStuff.bar"),
    ],
)
def test_function_aliasing(stuff_discovery, orig, alias):
    assert stuff_discovery.by_name(orig) == stuff_discovery.by_name(alias)


def test_function_property(stuff_discovery):
    original_property = stuff.Stuff.propertystuff
    assert isinstance(original_property, property)

    (original_fget,) = stuff_discovery.at_line(40)
    assert original_property.fget is original_fget


def test_function_staticmethod(stuff_discovery):
    original_sm = stuff.Stuff.staticstuff
    (original_func,) = stuff_discovery.at_line(29)
    assert original_sm is original_func


def test_function_classmethod(stuff_discovery):
    original_cm = stuff.Stuff.classstuff
    (original_func,) = stuff_discovery.at_line(33)
    assert original_cm.__func__ == original_func


def test_function_module_method(stuff_discovery):
    (original_func,) = stuff_discovery.at_line(6)
    assert stuff.modulestuff is original_func


def test_function_instance_method(stuff_discovery):
    cls = stuff.Stuff
    (original_func,) = stuff_discovery.at_line(36)
    assert cls.instancestuff is original_func


def test_function_header(stuff_discovery):
    (function,) = stuff_discovery.at_line(35)
    assert function is stuff.Stuff.instancestuff

    (function,) = stuff_discovery.at_line(28)
    assert function is stuff.Stuff.staticstuff


def test_nested_function_header():
    module = ModuleType("nested_header")
    module.__file__ = "nested_header.py"
    exec(
        compile(
            "def outer():\n    def inner():\n        return 42\n    return inner\nretained = outer()\n",
            module.__file__,
            "exec",
        ),
        vars(module),
    )

    functions = FunctionDiscovery(module).at_line(2)
    assert set(functions) == {module.outer, module.retained}


def test_unresolved_nested_function_header():
    module = ModuleType("unresolved_nested_header")
    module.__file__ = "unresolved_nested_header.py"
    code = compile("def outer():\n    def inner():\n        return 42\n    return inner\n", module.__file__, "exec")
    exec(code, vars(module))

    with mock.patch.object(ModuleCodeCollector, "get_code_objects", return_value=list(collect_code_objects(code))):
        (function,) = FunctionDiscovery(module).at_line(2)
    assert function is module.outer


def test_one_line_function_header():
    module = ModuleType("one_line_header")
    module.__file__ = "one_line_header.py"
    code = compile("def target(): return 42\n", module.__file__, "exec")
    exec(code, vars(module))

    with mock.patch.object(ModuleCodeCollector, "get_code_objects", return_value=list(collect_code_objects(code))):
        (function,) = FunctionDiscovery(module).at_line(1)
    assert function is module.target


def test_function_decorated_method(stuff_discovery):
    method = stuff.Stuff.decoratedstuff
    (original_func,) = stuff_discovery.at_line(48)
    assert original_func in {_.cell_contents for _ in method.__closure__}


def test_function_mangled(stuff_discovery):
    original_method = stuff.Stuff._Stuff__mangledstuff
    (original_func,) = stuff_discovery.at_line(75)
    assert original_method is original_func


@pytest.mark.subprocess
def test_discovery_after_external_wrapping():
    import wrapt

    from ddtrace.debugging._debugger import DebuggerModuleWatchdog
    from ddtrace.debugging._function.discovery import FunctionDiscovery
    from ddtrace.internal.utils.inspection import ModuleCodeCollector

    ModuleCodeCollector.register("di")
    DebuggerModuleWatchdog.install()

    import tests.submod.stuff as stuff

    def wrapper(wrapped, inst, args, kwargs):
        pass

    wrapt.wrap_function_wrapper(stuff, "Stuff.instancestuff", wrapper)
    assert isinstance(stuff.Stuff.instancestuff, (wrapt.BoundFunctionWrapper, wrapt.FunctionWrapper))

    code = stuff.Stuff.instancestuff.__code__
    f, *_ = FunctionDiscovery.from_module(stuff).at_line(36)

    assert f is stuff.Stuff.instancestuff.__wrapped__, (f, stuff.Stuff.instancestuff.__wrapped__)
    assert f.__code__ is code


def test_property_non_function_getter(stuff_discovery):
    with pytest.raises(ValueError):
        stuff_discovery.by_name("PropertyStuff.foo")


@pytest.mark.subprocess
def test_function_discovery_after_reload():
    from importlib import reload

    from ddtrace.debugging._debugger import DebuggerModuleWatchdog
    from ddtrace.debugging._function.discovery import FunctionDiscovery
    from ddtrace.internal.utils.inspection import ModuleCodeCollector

    ModuleCodeCollector.register("di")
    DebuggerModuleWatchdog.install()
    # The debugger registers this hook itself when enabled
    DebuggerModuleWatchdog.register_import_hook(FunctionDiscovery.invalidate)

    import tests.submod.stuff as stuff

    old_modulestuff = stuff.modulestuff
    fd = FunctionDiscovery.from_module(stuff)
    assert fd.by_name("modulestuff") is old_modulestuff

    reload(stuff)

    new_fd = FunctionDiscovery.from_module(stuff)
    assert new_fd is not fd
    assert new_fd.by_name("modulestuff") is stuff.modulestuff
    assert new_fd.by_name("modulestuff") is not old_modulestuff


@pytest.mark.subprocess
def test_custom_decorated_stuff():
    from ddtrace.debugging._function.discovery import FunctionDiscovery
    from ddtrace.internal.utils.inspection import ModuleCodeCollector

    ModuleCodeCollector.register("di")

    import tests.submod.custom_decorated_stuff as custom_decorated_stuff

    fd = FunctionDiscovery.from_module(custom_decorated_stuff)

    (home,) = fd.at_line(17)
    assert home.__qualname__ == "home"


@pytest.mark.subprocess
def test_discovery_after_external_wrapping_context():
    from ddtrace.debugging._debugger import DebuggerModuleWatchdog
    from ddtrace.debugging._function.discovery import FunctionDiscovery
    from ddtrace.internal.module import origin
    from ddtrace.internal.utils.inspection import ModuleCodeCollector
    from ddtrace.internal.wrapping.context import WrappingContext

    ModuleCodeCollector.register("di")
    DebuggerModuleWatchdog.install()

    import tests.submod.stuff as stuff

    f = stuff.modulestuff

    def hook(module):
        assert FunctionDiscovery.from_module(module).at_line(f.__code__.co_firstlineno + 1)

    WrappingContext(f).wrap()

    DebuggerModuleWatchdog.register_origin_hook(origin(stuff), hook)


def test_fallback_resolution_does_not_call_module_getattr():
    module = ModuleType("fallback_module")
    module.__file__ = "fallback_module.py"
    exec(
        compile(
            "class C:\n"
            "    def m(self):\n        return 1\n"
            "    @staticmethod\n    def s():\n        return 2\n"
            "    @classmethod\n    def c(cls):\n        return 3\n",
            module.__file__,
            "exec",
        ),
        vars(module),
    )
    module.__getattr__ = mock.Mock(side_effect=AssertionError("module __getattr__ called"))
    discovery = FunctionDiscovery(module)

    with mock.patch.object(_FunctionCodePair, "resolve", side_effect=ValueError("not found")):
        assert discovery.by_name("C.m") is vars(module.C)["m"]
        assert discovery.by_name("C.s") is vars(module.C)["s"].__func__
        assert discovery.by_name("C.c") is vars(module.C)["c"].__func__

    module.__getattr__.assert_not_called()


def test_discovery_cache_does_not_call_module_getattr():
    module = ModuleType("lazy_module")
    module.__file__ = "lazy_module.py"
    exec(compile("def f():\n    return 42\n", module.__file__, "exec"), vars(module))
    module.__getattr__ = mock.Mock(side_effect=AssertionError("module __getattr__ called"))

    assert FunctionDiscovery.cached(module) is None
    discovery = FunctionDiscovery.from_module(module)
    assert FunctionDiscovery.from_module(module) is discovery
    assert FunctionDiscovery.cached(module) is discovery
    FunctionDiscovery.invalidate(module)
    assert FunctionDiscovery.cached(module) is None

    module.__getattr__.assert_not_called()
