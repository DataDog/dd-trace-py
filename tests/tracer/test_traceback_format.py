import gc
import io
import sys
import traceback

import pytest

from ddtrace._trace import _traceback
from ddtrace._trace._traceback import format_exception


def _expected(exc, limit):
    buff = io.StringIO()
    traceback.print_exception(type(exc), exc, exc.__traceback__, file=buff, limit=limit)
    return buff.getvalue()


def _catch(fn, *args):
    try:
        fn(*args)
    except BaseException as e:  # noqa: B902
        return e
    raise AssertionError("did not raise")


def _raise_value_error(msg="boom"):
    raise ValueError(msg)


def _recurse(depth):
    if depth == 0:
        _raise_value_error()
    _recurse(depth - 1)


def _via_a():
    _raise_value_error()


def _via_b():
    _raise_value_error()


def _chained_cause():
    try:
        _raise_value_error("inner")
    except ValueError as e:
        raise RuntimeError("outer") from e


def _chained_context():
    try:
        _raise_value_error("inner")
    except ValueError:
        raise RuntimeError("outer")


def _suppressed_context():
    try:
        _raise_value_error("inner")
    except ValueError:
        raise RuntimeError("outer") from None


def _empty_message():
    raise KeyError()


def _multiline_message():
    raise ValueError("line one\nline two")


def _syntax_error():
    compile("a b", "<string>", "exec")


def _generator():
    def gen():
        yield 1
        raise ValueError("in generator")

    list(gen())


def _lambda():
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
def test_format_exception_matches_stdlib(raiser, args, limit):
    # twice: the first call fills the cache, the second one is served from it
    for _ in range(2):
        exc = _catch(raiser, *args)
        assert format_exception(type(exc), exc, exc.__traceback__, limit) == _expected(exc, limit)


@pytest.mark.skipif(sys.version_info < (3, 11), reason="ExceptionGroup requires Python 3.11+")
def test_format_exception_exception_group():
    def raiser():
        raise ExceptionGroup("group", [ValueError("a"), KeyError("b")])  # noqa: F821

    exc = _catch(raiser)
    assert format_exception(type(exc), exc, exc.__traceback__, -30) == _expected(exc, -30)


def test_format_exception_without_traceback():
    exc = ValueError("never raised")
    assert format_exception(type(exc), exc, None, -30) == "ValueError: never raised\n"


def test_frames_are_shared_between_call_paths():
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


def test_message_is_not_part_of_the_cache():
    first = _catch(_raise_value_error, "first")
    second = _catch(_raise_value_error, "second")
    assert "first" in format_exception(type(first), first, first.__traceback__, -30)
    out = format_exception(type(second), second, second.__traceback__, -30)
    assert "second" in out and "first" not in out


def test_identical_code_in_different_files_does_not_collide():
    """code objects compare equal across filenames, the cache must still tell them apart."""
    source = "def raiser():\n    raise ValueError('x')\n"
    outputs = []
    for filename in ("/some/path/one.py", "/other/path/two.py"):
        namespace = {}
        exec(compile(source, filename, "exec"), namespace)
        exc = _catch(namespace["raiser"])
        outputs.append(format_exception(type(exc), exc, exc.__traceback__, -30))
    assert "/some/path/one.py" in outputs[0] and "/other/path/two.py" not in outputs[0]
    assert "/other/path/two.py" in outputs[1] and "/some/path/one.py" not in outputs[1]


def test_cache_does_not_keep_code_objects_alive():
    _traceback._FRAME_CACHE.clear()
    for i in range(50):
        namespace = {}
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


def test_cache_entry_is_replaced_when_id_is_reused():
    code_id = id(_raise_value_error.__code__)
    _traceback._FRAME_CACHE[code_id] = (_traceback.ref(_recurse.__code__), {(0, 0): "stale"})
    exc = _catch(_raise_value_error)
    assert format_exception(type(exc), exc, exc.__traceback__, -30) == _expected(exc, -30)
