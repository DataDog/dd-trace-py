import gc
import io
import sys
import traceback
from types import TracebackType
from typing import Any
from typing import Callable

import pytest

from ddtrace._trace import _traceback
from ddtrace._trace._traceback import format_exception


def _expected(exc: BaseException, limit: int) -> str:
    buff = io.StringIO()
    traceback.print_exception(type(exc), exc, exc.__traceback__, file=buff, limit=limit)
    return buff.getvalue()


def _catch(fn: Callable[..., Any], *args: Any) -> BaseException:
    try:
        fn(*args)
    except BaseException as e:  # noqa: B902
        return e
    raise AssertionError("did not raise")


def _raise_value_error(msg: str = "boom") -> None:
    raise ValueError(msg)


def _recurse(depth: int) -> None:
    if depth == 0:
        _raise_value_error()
    _recurse(depth - 1)


def _via_a() -> None:
    _raise_value_error()


def _via_b() -> None:
    _raise_value_error()


def _chained_cause() -> None:
    try:
        _raise_value_error("inner")
    except ValueError as e:
        raise RuntimeError("outer") from e


def _chained_context() -> None:
    try:
        _raise_value_error("inner")
    except ValueError:
        raise RuntimeError("outer")


def _suppressed_context() -> None:
    try:
        _raise_value_error("inner")
    except ValueError:
        raise RuntimeError("outer") from None


def _empty_message() -> None:
    raise KeyError()


def _multiline_message() -> None:
    raise ValueError("line one\nline two")


def _syntax_error() -> None:
    compile("a b", "<string>", "exec")


def _generator() -> None:
    def gen() -> Any:
        yield 1
        raise ValueError("in generator")

    list(gen())


def _lambda() -> None:
    (lambda: _raise_value_error())()


RAISERS = [
    (_raise_value_error, ()),
    (_recurse, (3,)),
    (_recurse, (10,)),
    (_recurse, (200,)),
    (_via_a, ()),
    (_via_b, ()),
    (_chained_cause, ()),
    (_chained_context, ()),
    (_suppressed_context, ()),
    (_empty_message, ()),
    (_multiline_message, ()),
    (_syntax_error, ()),
    (_generator, ()),
    (_lambda, ()),
]


@pytest.mark.parametrize("raiser,args", RAISERS)
@pytest.mark.parametrize("limit", [0, -1, -3, -30, -1000, 2])
def test_format_exception_matches_stdlib(raiser: Callable[..., Any], args: tuple[Any, ...], limit: int) -> None:
    # twice: the first call fills the cache, the second one is served from it
    for _ in range(2):
        exc = _catch(raiser, *args)
        assert format_exception(type(exc), exc, exc.__traceback__, limit) == _expected(exc, limit)


@pytest.mark.skipif(sys.version_info < (3, 11), reason="ExceptionGroup requires Python 3.11+")
def test_format_exception_exception_group() -> None:
    def raiser() -> None:
        raise ExceptionGroup("group", [ValueError("a"), KeyError("b")])  # noqa: F821

    exc = _catch(raiser)
    assert format_exception(type(exc), exc, exc.__traceback__, -30) == _expected(exc, -30)


def test_format_exception_without_traceback() -> None:
    exc = ValueError("never raised")
    assert format_exception(type(exc), exc, None, -30) == "ValueError: never raised\n"


def test_frames_are_shared_between_call_paths() -> None:
    """A helper reached through different callers is cached once, the text still differs per path."""
    _traceback._FRAME_CACHE.clear()
    exc_a = _catch(_via_a)
    exc_b = _catch(_via_b)
    out_a = format_exception(type(exc_a), exc_a, exc_a.__traceback__, -30)
    out_b = format_exception(type(exc_b), exc_b, exc_b.__traceback__, -30)
    assert out_a != out_b
    assert "_via_a" in out_a and "_via_b" not in out_a
    assert "_via_b" in out_b and "_via_a" not in out_b
    assert id(_raise_value_error.__code__) in _traceback._FRAME_CACHE
    assert out_a == _expected(exc_a, -30)
    assert out_b == _expected(exc_b, -30)


def test_message_is_not_part_of_the_cache() -> None:
    first = _catch(_raise_value_error, "first")
    second = _catch(_raise_value_error, "second")
    assert "first" in format_exception(type(first), first, first.__traceback__, -30)
    out = format_exception(type(second), second, second.__traceback__, -30)
    assert "second" in out and "first" not in out


def test_identical_code_in_different_files_does_not_collide() -> None:
    """code objects compare equal across filenames, the cache must still tell them apart."""
    source = "def raiser():\n    raise ValueError('x')\n"
    outputs: list[str] = []
    for filename in ("/some/path/one.py", "/other/path/two.py"):
        namespace: dict[str, Any] = {}
        exec(compile(source, filename, "exec"), namespace)
        exc = _catch(namespace["raiser"])
        outputs.append(format_exception(type(exc), exc, exc.__traceback__, -30))
    assert "/some/path/one.py" in outputs[0] and "/other/path/two.py" not in outputs[0]
    assert "/other/path/two.py" in outputs[1] and "/some/path/one.py" not in outputs[1]


def test_cache_does_not_keep_code_objects_alive() -> None:
    _traceback._FRAME_CACHE.clear()
    for i in range(50):
        namespace: dict[str, Any] = {}
        exec(compile("def raiser():\n    raise ValueError(%d)\n" % i, "<generated>", "exec"), namespace)
        exc = _catch(namespace["raiser"])
        format_exception(type(exc), exc, exc.__traceback__, -30)
        del exc, namespace
    gc.collect()
    generated = [
        entry
        for entry in _traceback._FRAME_CACHE.values()
        if (entry[0]() is not None and entry[0]().co_filename == "<generated>")
    ]
    assert generated == []


def test_cache_entry_is_replaced_when_id_is_reused() -> None:
    code_id = id(_raise_value_error.__code__)
    _traceback._FRAME_CACHE[code_id] = (_traceback.ref(_recurse.__code__), {(0, 0): "stale"})
    exc = _catch(_raise_value_error)
    assert format_exception(type(exc), exc, exc.__traceback__, -30) == _expected(exc, -30)


def _reraise() -> None:
    try:
        _raise_value_error()
    except ValueError as e:
        raise e


def _bare_reraise() -> None:
    try:
        _raise_value_error()
    except ValueError:
        raise


def _async_raiser() -> None:
    import asyncio

    async def inner() -> None:
        await asyncio.sleep(0)
        raise ValueError("async")

    async def outer() -> None:
        await inner()

    asyncio.run(outer())


@pytest.mark.parametrize("raiser", [_reraise, _bare_reraise, _async_raiser])
@pytest.mark.parametrize("limit", [-1, -30])
def test_format_exception_reraise_and_async(raiser: Callable[[], None], limit: int) -> None:
    for _ in range(2):
        exc = _catch(raiser)
        assert format_exception(type(exc), exc, exc.__traceback__, limit) == _expected(exc, limit)


def test_dynamic_leaf_frame_with_stable_callers(tmp_path: Any) -> None:
    """Generated code (here with a real source file) at the leaf of a stable stack: the stable frames are shared."""
    path = tmp_path / "generated.py"
    path.write_text("def leaf(i):\n    return {}[i] + 1\n")
    source = path.read_text()
    _traceback._FRAME_CACHE.clear()
    for i in range(5):
        namespace: dict[str, Any] = {}
        exec(compile(source.replace("+ 1", "+ %d" % i), str(path), "exec"), namespace)
        exc = _catch(_recurse_into, 5, namespace["leaf"], i)
        assert format_exception(type(exc), exc, exc.__traceback__, -30) == _expected(exc, -30)
    del exc, namespace
    gc.collect()
    # the generated code is gone from the cache, the stable frames stay
    assert id(_recurse_into.__code__) in _traceback._FRAME_CACHE
    assert not [e for e in _traceback._FRAME_CACHE.values() if e[0]() is not None and e[0]().co_filename == str(path)]


def _recurse_into(depth: int, fn: Callable[[Any], Any], arg: Any) -> Any:
    if depth == 0:
        return fn(arg)
    return _recurse_into(depth - 1, fn, arg)


def test_synthetic_traceback_entries() -> None:
    """Libraries that rewrite tracebacks (template engines) build entries with their own lineno."""
    exc = _catch(_raise_value_error)
    tb = exc.__traceback__
    assert tb is not None and tb.tb_next is not None
    inner = tb.tb_next
    fake = TracebackType(None, inner.tb_frame, inner.tb_lasti, 1)
    exc.__traceback__ = fake
    assert format_exception(type(exc), exc, fake, -30) == _expected(exc, -30)


def test_concurrent_formatting() -> None:
    import threading

    errors: list[str] = []

    def work() -> None:
        try:
            for _ in range(200):
                exc = _catch(_recurse, 8)
                if format_exception(type(exc), exc, exc.__traceback__, -30) != _expected(exc, -30):
                    errors.append("mismatch")
        except Exception as e:  # noqa: B902
            errors.append(repr(e))

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


def test_traceback_proxy_falls_back_to_stdlib() -> None:
    """Celery (billiard) passes a pure Python proxy that claims ``__class__ is TracebackType``."""

    class _Code:
        def __init__(self, code: Any) -> None:
            self.co_filename = code.co_filename
            self.co_name = code.co_name
            self.co_firstlineno = code.co_firstlineno
            self._code = code

        def __getattr__(self, name: str) -> Any:
            # e.g. ``co_positions`` and ``co_qualname``, which newer Pythons read
            return getattr(self._code, name)

    class _Frame:
        def __init__(self, frame: Any) -> None:
            self.f_code = _Code(frame.f_code)
            self.f_globals = frame.f_globals
            self.f_locals: dict[str, Any] = {}

    class _Traceback:
        def __init__(self, tb: Any) -> None:
            self.tb_frame = _Frame(tb.tb_frame)
            self.tb_lineno = tb.tb_lineno
            self.tb_lasti = tb.tb_lasti
            self.tb_next = _Traceback(tb.tb_next) if tb.tb_next is not None else None

        @property  # type: ignore[misc]
        def __class__(self) -> type:
            return TracebackType

    exc = _catch(_recurse, 3)
    proxy: Any = _Traceback(exc.__traceback__)
    assert isinstance(proxy, TracebackType)
    expected = "".join(traceback.format_exception(type(exc), exc, proxy, limit=-30))
    assert format_exception(type(exc), exc, proxy, -30) == expected
    assert "_recurse" in expected
