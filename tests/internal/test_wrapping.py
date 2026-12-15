from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import contextvars
import copy
import gc
import inspect
import sys
from types import CoroutineType
from types import FunctionType
from typing import Any
from typing import cast
import weakref

import pytest

from ddtrace.internal.compat import is_at_least_py
from ddtrace.internal.wrapping import get_wrapped
from ddtrace.internal.wrapping import is_wrapped
from ddtrace.internal.wrapping import is_wrapped_with
from ddtrace.internal.wrapping import unwrap
from ddtrace.internal.wrapping import wrap
from ddtrace.internal.wrapping.context import LazyWrappingContext
from ddtrace.internal.wrapping.context import WrappingContext
from ddtrace.internal.wrapping.context import _UniversalWrappingContext
from ddtrace.internal.wrapping.context import wrapping_context_for


def assert_stack(expected):
    stack = []
    frame = sys._getframe(1)
    for _ in range(len(expected)):
        stack.append(frame)
        frame = frame.f_back

    assert [f.f_code.co_name for f in stack] == expected


async def async_func():
    return 42


def test_wrap_unwrap():
    channel = []

    def wrapper(f, args, kwargs):
        channel.append((args, kwargs))
        retval = f(*args, **kwargs)
        channel.append(retval)
        return retval

    def f(a, b, c=None):
        return (a, b, c)

    wrap(f, wrapper)

    assert f(1, 2, 3) == (1, 2, 3)
    assert channel == [((1, 2, 3), {}), (1, 2, 3)]

    assert f(1, b=2, c=3) == (1, 2, 3)
    assert channel == [((1, 2, 3), {}), (1, 2, 3), ((1, 2, 3), {}), (1, 2, 3)]

    channel[:] = []

    unwrap(f, wrapper)

    assert f(1, 2, 3) == (1, 2, 3)
    assert not channel


def test_mutiple_wrap():
    channel1, channel2 = [], []

    def wrapper_maker(channel):
        def wrapper(f, args, kwargs):
            channel[:] = []
            channel.append((args, kwargs))
            retval = f(*args, **kwargs)
            channel.append(retval)
            return retval

        return wrapper

    wrapper1, wrapper2 = (wrapper_maker(_) for _ in (channel1, channel2))

    def f(a, b, c=None):
        return (a, b, c)

    wrap(f, wrapper1)
    wrap(f, wrapper2)

    f(1, 2, 3)

    assert channel1 == channel2 == [((1, 2, 3), {}), (1, 2, 3)]

    channel1[:] = []
    channel2[:] = []

    unwrap(f, wrapper1)
    f(1, 2, 3)

    assert not channel1 and channel2 == [((1, 2, 3), {}), (1, 2, 3)]

    channel2[:] = []

    unwrap(f, wrapper2)
    f(1, 2, 3)

    assert not channel1 and not channel2


def test_is_wrapped():
    """Test that `is_wrapped` and `is_wrapped_with` work as expected."""

    def first_wrapper(f, args, kwargs):
        return f(*args, **kwargs)

    def second_wrapper(f, args, kwargs):
        return f(*args, **kwargs)

    def f(a, b, c=None):
        return (a, b, c)

    # Function works
    assert f(1, 2) == (1, 2, None)

    # Not wrapped yet
    assert not is_wrapped(f)
    assert not is_wrapped_with(f, first_wrapper)
    assert not is_wrapped_with(f, second_wrapper)

    # Wrap with first wrapper
    wrap(f, first_wrapper)

    # Function still works
    assert f(1, 2) == (1, 2, None)

    # Only wrapped with first_wrapper
    assert is_wrapped(f)
    assert is_wrapped_with(f, first_wrapper)
    assert not is_wrapped_with(f, second_wrapper)

    # Wrap with second wrapper
    wrap(f, second_wrapper)

    # Function still works
    assert f(1, 2) == (1, 2, None)

    # Wrapped with everything
    assert is_wrapped(f)
    assert is_wrapped_with(f, first_wrapper)
    assert is_wrapped_with(f, second_wrapper)

    # Unwrap first wrapper
    unwrap(f, first_wrapper)

    # Function still works
    assert f(1, 2) == (1, 2, None)

    # Still wrapped with second_wrapper
    assert is_wrapped(f)
    assert not is_wrapped_with(f, first_wrapper)
    assert is_wrapped_with(f, second_wrapper)

    # Unwrap second wrapper
    unwrap(f, second_wrapper)

    # Function still works
    assert f(1, 2) == (1, 2, None)

    # Not wrapped anymore
    assert not is_wrapped(f)
    assert not is_wrapped_with(f, first_wrapper)
    assert not is_wrapped_with(f, second_wrapper)


def test_wrap_generator():
    channel = []

    def wrapper(f, args, kwargs):
        channel[:] = []
        for _ in f(*args, **kwargs):
            channel.append(_)
            yield _

    def g():
        assert_stack(["g", "wrapper", "g"])

        for _ in range(10):
            yield _
        return

    wrap(g, wrapper)

    assert list(g()) == list(range(10)) == channel


def test_wrap_generator_send():
    def wrapper(f, args, kwargs):
        return f(*args, **kwargs)

    def g():
        yield 0
        for _ in range(1, 10):
            n = yield _
            assert _ == n
        return

    wrap(g, wrapper)

    gen = g()
    n = next(gen)
    channel = [n]
    try:
        while True:
            n = gen.send(n)
            channel.append(n)
    except StopIteration:
        pass

    assert list(range(10)) == channel


def test_wrap_generator_throw_close():
    def wrapper_maker(channel):
        def wrapper(f, args, kwargs):
            channel.append(True)

            __ddgen = f(*args, **kwargs)
            __ddgensend = __ddgen.send
            try:
                value = next(__ddgen)
                channel.append(value)
            except StopIteration:
                return
            while True:
                try:
                    tosend = yield value
                except GeneratorExit:
                    channel.append("GeneratorExit")
                    __ddgen.close()
                    raise GeneratorExit()
                except:  # noqa
                    channel.append(sys.exc_info()[0])
                    value = __ddgen.throw(*sys.exc_info())
                    channel.append(value)
                else:
                    try:
                        value = __ddgensend(tosend)
                        channel.append(value)
                    except StopIteration:
                        return

        return wrapper

    channel = []

    def g():
        while True:
            try:
                yield 0
            except ValueError:
                yield 1

    wrap(g, wrapper_maker(channel))
    assert inspect.isgeneratorfunction(g)

    gen = g()
    assert inspect.isgenerator(gen)

    for _ in range(10):
        assert next(gen) == 0
        assert gen.throw(ValueError) == 1

    gen.close()

    assert channel == [True] + [0, ValueError, 1] * 10 + ["GeneratorExit"]


def test_wrap_stack():
    def wrapper(f, args, kwargs):
        return f(*args, **kwargs)

    def f():
        stack = []
        frame = sys._getframe()
        while frame:
            stack.append(frame)
            frame = frame.f_back
        return stack

    wrap(f, wrapper)

    assert [frame.f_code.co_name for frame in f()[:4]] == ["f", "wrapper", "f", "test_wrap_stack"]


@pytest.mark.asyncio
async def test_wrap_async_context_manager_exception_on_exit():
    def wrapper(f, args, kwargs):
        return f(*args, **kwargs)

    @asynccontextmanager
    async def g():
        yield 0

    wrap(g.__wrapped__, wrapper)

    acm = g()
    assert 0 == await acm.__aenter__()
    await acm.__aexit__(ValueError, None, None)


def test_wrap_generator_yield_from():
    channel = []

    def wrapper(f, args, kwargs):
        channel[:] = []
        for _ in f(*args, **kwargs):
            channel.append(_)
            yield _

    def g():
        yield from range(10)

    wrap(g, wrapper)

    assert list(g()) == list(range(10)) == channel


@pytest.mark.asyncio
async def test_wrap_coroutine():
    channel = []

    def wrapper(f, args, kwargs):
        async def _handle_coroutine(c):
            retval = await c
            channel.append(retval)
            return retval

        channel[:] = []
        retval = f(*args, **kwargs)
        if isinstance(retval, CoroutineType):
            return _handle_coroutine(retval)
        else:
            channel.append(retval)
            return retval

    async def c():
        return await async_func()

    wrap(c, wrapper)

    assert await c() == 42

    assert channel == [42]


def test_wrap_args_kwarg():
    def f(*args, path=None):
        return (args, path)

    def wrapper(f, args, kwargs):
        return f(*args, **kwargs)

    wrap(f, wrapper)

    assert f(1, 2) == ((1, 2), None)


def test_wrap_arg_args_kwarg_kwargs():
    def f(posarg, *args, path=None, **kwargs):
        return (posarg, args, path, kwargs)

    def wrapper(f, args, kwargs):
        return f(*args, **kwargs)

    wrap(f, wrapper)

    assert f(1, 2) == (1, (2,), None, {})
    assert f(1, 2, 3, foo="bar") == (1, (2, 3), None, {"foo": "bar"})
    assert f(1, 2, 3, path="bar") == (1, (2, 3), "bar", {})
    assert f(1, 2, 3, 4, path="bar", foo="baz") == (1, (2, 3, 4), "bar", {"foo": "baz"})
    assert f(1, path="bar", foo="baz") == (1, (), "bar", {"foo": "baz"})


def test_wrap_kwargs_captured_by_closure():
    """Regression: **kwargs captured as a cell var by an inner closure must be
    loaded via LOAD_DEREF (not LOAD_FAST) on Python 3.11+, otherwise the call
    site receives a raw cell object instead of the dict.
    """

    def outer(a, b, **kwargs):
        def inner():
            return kwargs

        return inner()

    def wrapper(f, args, kwgs):
        return f(*args, **kwgs)

    wrap(outer, wrapper)

    assert outer(1, 2, x=3, y=4) == {"x": 3, "y": 4}


def test_wrap_kwonly_captured_by_closure():
    """Regression: keyword-only args captured as cell vars must also use LOAD_DEREF."""

    def outer(a, *, key=None, **kwargs):
        def inner():
            return (key, kwargs)

        return inner()

    def wrapper(f, args, kwgs):
        return f(*args, **kwgs)

    wrap(outer, wrapper)

    assert outer(1, key="k", x=3) == ("k", {"x": 3})


@pytest.mark.asyncio
async def test_async_generator():
    async def stream():
        assert_stack(["stream", "agwrapper", "stream", "body", "wrapper", "body"])
        yield b"hello"
        yield b""
        return

    async def body():
        chunks = []
        async for chunk in stream():
            chunks.append(chunk)
        _body = b"".join(chunks)
        return _body

    wrapper_called = awrapper_called = False

    async def wrapper(f, args, kwargs):
        nonlocal wrapper_called
        wrapper_called = True
        return await f(*args, **kwargs)

    async def agwrapper(f, args, kwargs):
        nonlocal awrapper_called
        awrapper_called = True
        async for _ in f(*args, **kwargs):
            yield _

    wrap(stream, agwrapper)
    wrap(body, wrapper)

    assert await body() == b"hello"
    assert wrapper_called
    assert awrapper_called


@pytest.mark.asyncio
async def test_wrap_async_generator_send():
    def wrapper(f, args, kwargs):
        return f(*args, **kwargs)

    async def g():
        yield 0
        for _ in range(1, 10):
            n = yield _
            assert _ == n
        return

    wrap(g, wrapper)

    channel = []

    async def consume():
        agen = g()
        n = await agen.__anext__()
        channel.append(n)
        try:
            while True:
                n = await agen.asend(n)
                channel.append(n)
        except StopAsyncIteration:
            pass

        assert list(range(10)) == channel

    await consume()


@pytest.mark.asyncio
async def test_double_async_for_with_exception():
    channel = None

    class StreamConsumed(Exception):
        pass

    class AsyncIteratorByteStream:
        def __init__(self, stream):
            self._stream = stream
            self._is_stream_consumed = False

        async def __aiter__(self):
            if self._is_stream_consumed:
                raise StreamConsumed()

            self._is_stream_consumed = True
            async for part in self._stream:
                yield part

    async def wrapper(f, args, kwargs):
        nonlocal channel

        channel = [_ async for _ in f(*args, **kwargs)]
        for _ in channel:
            yield _
        return

    async def stream():
        yield b"hello"
        yield b""
        return

    wrap(stream, wrapper)
    wrap(AsyncIteratorByteStream.__aiter__, wrapper)

    s = AsyncIteratorByteStream(stream())

    assert b"".join([_ async for _ in s]) == b"hello"
    assert channel == [b"hello", b""]
    with pytest.raises(StreamConsumed):
        b"".join([_ async for _ in s])


@pytest.mark.asyncio
async def test_wrap_async_generator_awaits_suspending_coroutine():
    # Regression test for the async-generator trampoline await loop.
    # The body awaits a coroutine that suspends to the event loop multiple
    # times before the first yield. This drives the SEND/YIELD/RESUME cycle
    # more than once; the loop previously jumped back to GET_AWAITABLE
    # instead of SEND, which eventually awaited None and raised
    # "object NoneType can't be used in 'await' expression".
    def wrapper(f, args, kwargs):
        return f(*args, **kwargs)

    async def suspends():
        for _ in range(3):
            await asyncio.sleep(0)
        return "ready"

    async def g():
        value = await suspends()
        yield value
        yield value + "!"

    wrap(g, wrapper)

    out = []
    async for item in g():
        out.append(item)

    assert out == ["ready", "ready!"]


@pytest.mark.asyncio
async def test_wrap_async_generator_throw_close():
    channel = []

    async def wrapper(f, args, kwargs):
        nonlocal channel

        channel.append(True)

        __ddgen = f(*args, **kwargs)
        __ddgensend = __ddgen.asend
        try:
            value = await __ddgen.__anext__()
            channel.append(value)
        except StopAsyncIteration:
            return
        while True:
            try:
                tosend = yield value
            except GeneratorExit:
                channel.append("GeneratorExit")
                await __ddgen.aclose()
                raise
            except:  # noqa
                channel.append(sys.exc_info()[0])
                value = await __ddgen.athrow(*sys.exc_info())
                channel.append(value)
            else:
                try:
                    value = await __ddgensend(tosend)
                    channel.append(value)
                except StopAsyncIteration:
                    return

    async def g():
        while True:
            try:
                yield 0
            except ValueError:
                yield 1

    wrap(g, wrapper)
    assert inspect.isasyncgenfunction(g)

    gen = g()
    assert inspect.isasyncgen(gen)

    for _ in range(10):
        assert await gen.__anext__() == 0
        assert await gen.athrow(ValueError) == 1

    await gen.aclose()

    assert channel == [True] + [0, ValueError, 1] * 10 + ["GeneratorExit"]


def test_wrap_closure():
    channel = []

    def wrapper(f, args, kwargs):
        channel.append((args, kwargs))
        retval = f(*args, **kwargs)
        channel.append(retval)
        return retval

    def outer(answer=42):
        def f(a, b, c=None):
            return (a, b, c, answer)

        return f

    wrap(outer, wrapper)

    closure = outer()
    wrap(closure, wrapper)

    assert closure(1, 2, 3) == (1, 2, 3, 42)
    assert channel == [((42,), {}), closure, ((1, 2, 3), {}), (1, 2, 3, 42)]


NOTSET = object()


class DummyWrappingContext(WrappingContext):
    def __init__(self, f):
        super().__init__(f)

        self.entered = False
        self.exited = False
        self.return_value = NOTSET
        self.exc_info = None
        self.frame = None

    def __enter__(self):
        self.entered = True
        self.frame = self.__frame__
        return super().__enter__()

    def __exit__(self, exc_type, exc_value, traceback):
        self.exited = True
        if exc_value is not None:
            self.exc_info = (exc_type, exc_value, traceback)
        super().__exit__(exc_type, exc_value, traceback)

    def __return__(self, value):
        self.return_value = value
        return super().__return__(value)


def test_wrapping_context_happy():
    def foo():
        return 42

    wc = DummyWrappingContext(foo)
    wc.wrap()

    assert foo() == 42

    assert wc.entered
    assert wc.return_value == 42
    assert not wc.exited
    assert wc.exc_info is None

    assert wc.frame.f_code.co_name == "foo"
    assert wc.frame.f_code.co_filename == __file__


def test_wrapping_context_unwrapping():
    def foo():
        return 42

    wc = DummyWrappingContext(foo)
    wc.wrap()
    assert _UniversalWrappingContext.is_wrapped(foo)

    wc.unwrap()
    assert not _UniversalWrappingContext.is_wrapped(foo)

    assert foo() == 42

    assert not wc.entered
    assert wc.return_value is NOTSET
    assert not wc.exited
    assert wc.exc_info is None


def test_wrapping_context_shared_code_object_closures():
    """Closures sharing the same code object reuse a cached bytecode template
    (see _UniversalWrappingContext._build_template), but each wrapped closure
    must still be instrumented with its own, independent enter/return/exit
    callables.
    """

    def make_closure(answer):
        def f(a, b, c=None):
            return (a, b, c, answer)

        return f

    closure1 = make_closure(1)
    closure2 = make_closure(2)
    assert closure1.__code__ is closure2.__code__

    wc1 = DummyWrappingContext(closure1)
    wc2 = DummyWrappingContext(closure2)
    wc1.wrap()
    wc2.wrap()

    # Each closure gets its own _UniversalWrappingContext despite sharing the
    # same cached bytecode template.
    uwc1 = _UniversalWrappingContext.extract(closure1)
    uwc2 = _UniversalWrappingContext.extract(closure2)
    assert uwc1 is not uwc2

    assert closure1(1, 2, 3) == (1, 2, 3, 1)
    assert wc1.entered
    assert wc1.return_value == (1, 2, 3, 1)
    assert not wc2.entered
    assert wc2.return_value is NOTSET

    assert closure2(4, 5, 6) == (4, 5, 6, 2)
    assert wc2.entered
    assert wc2.return_value == (4, 5, 6, 2)
    # wc1 state from the first call must be untouched by wrapping/calling closure2
    assert wc1.return_value == (1, 2, 3, 1)


def test_wrapping_context_deepcopy_with_lock():
    """Deepcopy of a route decorated with functools.wraps over a wrapped endpoint must not raise.

    Regression for: https://github.com/DataDog/dd-trace-py/issues/16443 (follow-up: _thread.lock).

    Cadwyn's _versioned() uses @functools.wraps(endpoint) which copies endpoint.__dict__ into
    the decorator. Previously, __dd_context_wrapped__ would be set on endpoint.__dict__ and
    propagated by functools.wraps. Deepcopy of a plain function is atomic, but deepcopy of an
    object whose __dict__ was updated from a function (e.g. a route that does
    self.__dict__.update(endpoint.__dict__)) would traverse the wrapping context. The
    _UniversalWrappingContext holds registered WrappingContext instances that may have
    _thread.lock attributes, causing deepcopy to fail. Wrapping metadata is now kept off the
    function's __dict__ entirely, so decorated.__dict__ stays clean and deepcopy succeeds.
    """
    import functools
    import threading

    class LockHoldingWrappingContext(WrappingContext):
        def __init__(self, f):
            super().__init__(f)
            self._lock = threading.Lock()

        def __enter__(self):
            return super().__enter__()

        def __return__(self, value):
            return super().__return__(value)

    def endpoint():
        return 1

    wc = LockHoldingWrappingContext(endpoint)
    wc.wrap()

    @functools.wraps(endpoint)
    def decorated(*args, **kwargs):
        return endpoint(*args, **kwargs)

    # A route that does self.__dict__.update(endpoint.__dict__) copies whatever
    # is in decorated.__dict__ onto the route instance. With the registry-based
    # approach, decorated.__dict__ is clean, so deepcopy of the route succeeds.
    class Route:
        def __init__(self, f):
            self.__dict__.update(f.__dict__)

    copy.deepcopy(Route(decorated))


def test_wrapping_context_no_memory_leak():
    """Ephemeral functions wrapped with a wrapping context must be garbage-collected.

    Regression for: https://github.com/DataDog/dd-trace-py/issues/16443.

    The registry must not keep functions alive via the value chain:
      _registry -> _ContextRecord -> uwc -> uwc.__wrapped__ -> function
    Wrapping-context metadata is stored as weak references so the cycle
    function <-> uwc is isolated and collected by the cyclic GC.
    """
    import gc
    import weakref as wr

    dead_refs = []

    def make_and_wrap():
        def ephemeral():
            return 42

        wc = DummyWrappingContext(ephemeral)
        wc.wrap()
        return wr.ref(ephemeral)

    for _ in range(5):
        dead_refs.append(make_and_wrap())

    gc.collect()

    alive = sum(1 for r in dead_refs if r() is not None)
    assert alive == 0, f"{alive} wrapped ephemeral function(s) were not garbage collected"


def _passthrough(f, args, kwargs):
    return f(*args, **kwargs)


def _make_cycle(kind):
    """Wrap a closure that is part of a reference cycle: f -> closure cell -> a -> f."""

    class A:
        pass

    a = A()

    if kind == "generator":

        def f():
            yield a

    elif kind == "coroutine":

        async def f():
            return a

    elif kind == "async-generator":

        async def f():
            yield a

    else:

        def f():
            return a

    a.f = f

    if kind == "lazy":
        LazyWrappingContext(f).wrap()
    elif kind == "lazy-called":
        LazyWrappingContext(f).wrap()
        f()
    elif kind == "double":
        wrap(f, _passthrough)
        wrap(f, lambda w, args, kwargs: w(*args, **kwargs))
    elif kind == "unwrapped":
        wrap(f, _passthrough)
        unwrap(f, _passthrough)
    elif kind == "unwrapped-inner":
        outer = lambda w, args, kwargs: w(*args, **kwargs)  # noqa: E731
        wrap(f, _passthrough)
        wrap(f, outer)
        unwrap(f, _passthrough)
        assert is_wrapped_with(f, outer) and not is_wrapped_with(f, _passthrough)
    else:
        wrap(f, _passthrough)

    return weakref.ref(a)


@pytest.mark.parametrize(
    "kind",
    [
        "function",
        "generator",
        "coroutine",
        "async-generator",
        "double",
        "unwrapped",
        "unwrapped-inner",
        "lazy",
        "lazy-called",
    ],
)
def test_wrap_reference_cycle_collected(kind):
    """A wrapped function that is part of a reference cycle must be collectable.

    Regression for: https://github.com/DataDog/dd-trace-py/issues/22164.

    Code objects are not tracked by the cyclic GC, so the trampoline constants
    must not reach the wrapped function, e.g. through the inner copy that shares
    its closure.
    """
    ref = _make_cycle(kind)
    gc.collect()
    assert ref() is None


def test_unwrap_keeps_removed_layer_for_inflight_trampoline():
    """A call that entered a trampoline before its layer was removed must still work."""
    calls = []

    def wrapper(f, args, kwargs):
        calls.append(args)
        return f(*args, **kwargs)

    def f(a, b=2):
        return a + b

    wrap(f, wrapper)
    trampoline = f.__code__
    unwrap(f, wrapper)
    assert f.__code__ is not trampoline
    assert not is_wrapped(f)

    # Simulate a thread that entered the old trampoline before the code swap.
    late = FunctionType(trampoline, f.__globals__, "late", f.__defaults__, f.__closure__)
    gc.collect()
    assert late(1) == 3
    assert calls == [(1, 2)]


def test_wrapped_generator_outlives_function():
    """A generator created by a wrapped function must run after the function is freed.

    Before Python 3.11 the trampoline of a generator function only runs on the
    first resume, and frames do not reference their function, so the link may
    have been released by then.
    """

    def make():
        x = 1

        def g():
            yield x

        wrap(g, _passthrough)
        return g()

    gen = make()
    gc.collect()
    assert list(gen) == [1]


def test_wrapped_coroutine_outlives_function():
    def make():
        x = 1

        async def c():
            return x

        wrap(c, _passthrough)
        return c()

    coro = make()
    gc.collect()
    assert asyncio.run(coro) == 1


def test_unwrap_inner_layer_releases_it():
    """Removing a layer below another one must release it once its trampoline is gone."""

    def f(a):
        return a

    inner = lambda w, args, kwargs: w(*args, **kwargs) + 1  # noqa: E731
    outer = lambda w, args, kwargs: w(*args, **kwargs) * 10  # noqa: E731
    inner_ref = weakref.ref(inner)

    wrap(f, inner)
    wrap(f, outer)
    assert f(1) == 20

    unwrap(f, inner)
    del inner
    gc.collect()

    assert f(1) == 10
    assert inner_ref() is None
    assert not any(fn.__dict__.get("__dd_wrapping_retired__") for fn in (f, get_wrapped(f)))

    unwrap(f, outer)
    assert f(1) == 1
    assert not is_wrapped(f)


def test_unwrap_inner_layer_returns_holder():
    """unwrap() returns the function the layer was removed from, which runs only the layers below it."""

    def f(a):
        return a

    inner = lambda w, args, kwargs: w(*args, **kwargs) + 1  # noqa: E731
    outer = lambda w, args, kwargs: w(*args, **kwargs) * 10  # noqa: E731

    wrap(f, inner)
    wrap(f, outer)

    holder = unwrap(f, inner)
    assert holder is not f
    assert holder(1) == 1
    assert f(1) == 10

    assert unwrap(f, outer) is f
    assert unwrap(f, outer) is f  # not wrapped with outer anymore


def test_lazy_wrapping_context_under_outer_layer_runs_outer_once():
    calls = []

    def outer(w, args, kwargs):
        calls.append(args)
        return w(*args, **kwargs)

    def f(a):
        return a

    lazy = LazyWrappingContext(f)
    lazy.wrap()
    wrap(f, outer)

    assert f(1) == 1
    assert calls == [(1,)]
    assert f(2) == 2
    assert calls == [(1,), (2,)]

    if not is_at_least_py(3, 15):
        # The first call replaced the lazy layer with the context wrapping, which
        # must be reflected in the registry of the wrapped function.
        assert not LazyWrappingContext.is_wrapped(f)
        assert _UniversalWrappingContext.extract(f).is_registered(lazy)
        lazy.unwrap()
        uwc = wrapping_context_for(f)
        assert uwc is None or not uwc.is_registered(lazy)
        assert f(3) == 3
        assert calls == [(1,), (2,), (3,)]


def test_wrapper_equality_may_use_wrapping():
    """Wrappers are compared without holding the wrapping lock."""

    def g():
        return 1

    class Wrapper:
        def __call__(self, w, args, kwargs):
            return w(*args, **kwargs)

        def __eq__(self, other):
            # Re-entering the wrapping API would deadlock if the lock was held.
            is_wrapped(g)
            return self is other

        __hash__ = object.__hash__

    def f():
        return 42

    first, second = Wrapper(), Wrapper()
    wrap(f, first)
    wrap(f, second)

    assert is_wrapped_with(f, first)
    assert unwrap(f, first) is get_wrapped(f)
    assert not is_wrapped_with(f, first)
    assert unwrap(f, second) is f
    assert f() == 42
    assert not is_wrapped(f)


def test_wrapped_copy_outlives_original_multiple_layers():
    """With several layers, the fallback runs the original code without any wrapper."""

    def make():
        def f(a):
            return a

        wrap(f, lambda w, args, kwargs: w(*args, **kwargs) + 1)
        wrap(f, lambda w, args, kwargs: w(*args, **kwargs) * 10)
        assert f(1) == 20
        return weakref.ref(f), FunctionType(f.__code__, f.__globals__, "copy", f.__defaults__, f.__closure__)

    ref, copy_ = make()
    gc.collect()
    assert ref() is None
    assert copy_(1) == 1


def test_wrapped_copy_outlives_original():
    """A copy of a wrapped function made from its code object must keep working.

    The copy shares the trampoline but not the link, so once the original is
    freed the call proceeds without the wrapper, with the closure of the copy.
    """
    calls = []

    def wrapper(f, args, kwargs):
        calls.append(args)
        return f(*args, **kwargs)

    def make():
        counter = [0]

        def f(a, b=2):
            nonlocal counter
            counter[0] += a + b
            return counter[0]

        wrap(f, wrapper)
        copy_ = FunctionType(f.__code__, f.__globals__, "copy", f.__defaults__, f.__closure__)
        copy_.__kwdefaults__ = f.__kwdefaults__
        return weakref.ref(f), copy_, counter

    ref, copy_, counter = make()
    gc.collect()
    assert ref() is None
    assert copy_(1) == 3
    assert copy_(1, b=0) == 4
    assert counter == [4]
    assert calls == []

    # The trampoline code stays hashable once the link is released.
    hash(copy_.__code__)
    assert copy_.__code__ == copy_.__code__

    # The copy can still be pickled by value, and the unpickled copy takes the
    # same fallback, with its own copy of the closure.
    cloudpickle = pytest.importorskip("cloudpickle")
    unpickled = cloudpickle.loads(cloudpickle.dumps(copy_))
    assert unpickled(1) == 7
    assert counter == [4]
    assert calls == []


def test_wrap_dict_copy_is_not_wrapped():
    """Copies of the __dict__ of a wrapped function must not carry the wrapping layer."""
    import functools
    import pickle

    def f():
        return 42

    wrap(f, _passthrough)
    assert is_wrapped(f)

    @functools.wraps(f)
    def decorated():
        return f()

    assert not is_wrapped(decorated)
    assert not is_wrapped_with(decorated, _passthrough)
    assert unwrap(decorated, _passthrough) is decorated
    assert decorated() == 42

    # functools.wraps also copies __wrapped__ (a local function, not picklable
    # by reference), so only the copied wrapping state is checked here.
    copied = {k: v for k, v in decorated.__dict__.items() if k != "__wrapped__"}
    assert copied
    assert copy.deepcopy(copied) == copied
    assert set(pickle.loads(pickle.dumps(copied)).values()) == {None}


def _add_one(f, args, kwargs):
    return f(*args, **kwargs) + 1


def _make_nested_wrapped(kind):
    if kind == "generator":

        def endpoint(a):
            yield a

        # The wrapper receives the generator, so it can only pass it through.
        wrap(endpoint, _passthrough)

    else:

        def endpoint(a):
            return a

        wrap(endpoint, _add_one)

    return endpoint


def _call(kind, f, a):
    if kind == "generator":
        return [_ + 1 for _ in f(a)]
    return f(a)


@pytest.mark.parametrize("kind", ["function", "generator"])
def test_wrap_cloudpickle_by_value_roundtrip(kind):
    """A wrapped function that cloudpickle serializes by value must survive the round trip.

    The trampoline holds a weak reference, which is not picklable; it must be
    rebuilt on unpickling (e.g. Ray Serve shipping apps with nested endpoints).
    """
    cloudpickle = pytest.importorskip("cloudpickle")

    f = _make_nested_wrapped(kind)
    expected = _call(kind, f, 1)

    g = cloudpickle.loads(cloudpickle.dumps(f))
    assert _call(kind, g, 1) == expected
    # The original is unaffected and the copy can be pickled again.
    assert _call(kind, f, 1) == expected
    assert _call(kind, cloudpickle.loads(cloudpickle.dumps(g)), 1) == expected


def _module_level_target(a):
    return a


def test_wrap_pickle_by_reference_roundtrip():
    import pickle

    wrap(_module_level_target, _add_one)
    try:
        assert pickle.loads(pickle.dumps(_module_level_target)) is _module_level_target
        assert _module_level_target(1) == 2
    finally:
        unwrap(_module_level_target, _add_one)


def test_wrapping_context_exc():
    def foo():
        raise ValueError("foo")

    wc = DummyWrappingContext(foo)
    wc.wrap()

    with pytest.raises(ValueError):
        foo()

    assert wc.entered
    assert wc.return_value is NOTSET
    assert wc.exited

    _type, exc, _ = wc.exc_info
    assert _type == ValueError
    assert exc.args == ("foo",)


def test_wrapping_context_exc_on_exit():
    class BrokenExitWrappingContext(DummyWrappingContext):
        def __exit__(self, exc_type, exc_value, traceback):
            super().__exit__(exc_type, exc_value, traceback)
            raise RuntimeError("broken")

    def foo():
        raise ValueError("foo")

    wc = BrokenExitWrappingContext(foo)
    wc.wrap()

    with pytest.raises(RuntimeError):
        foo()

    assert wc.entered
    assert wc.return_value is NOTSET
    assert wc.exited

    _type, exc, _ = wc.exc_info
    assert _type == ValueError
    assert exc.args == ("foo",)


def test_wrapping_context_exc_on_enter():
    """A raising __enter__ must not prevent the wrapped body from running.

    A single misbehaving context must not take down the wrapped call itself, nor any other
    context registered on the same function, so the exception is logged and swallowed.
    """

    ran = False

    class BrokenEnterWrappingContext(DummyWrappingContext):
        def __enter__(self):
            super().__enter__()
            raise RuntimeError("broken enter")

    def foo():
        nonlocal ran
        ran = True
        return 42

    wc = BrokenEnterWrappingContext(foo)
    wc.wrap()

    assert foo() == 42

    assert ran
    assert wc.entered
    assert not wc.exited
    assert wc.return_value is NOTSET


def test_wrapping_context_exc_on_return():
    """A raising __return__ must override the wrapped function's return value.

    __exit__ must not run either, on any version: __return__ failing means the
    wrapped function's own body never got a chance to raise, so this is not the
    exception __exit__ exists to observe. See _SKIP_EXIT_KEY in context.py.
    """

    class BrokenReturnWrappingContext(DummyWrappingContext):
        def __return__(self, value):
            super().__return__(value)
            raise RuntimeError("broken return")

    def foo():
        return 42

    wc = BrokenReturnWrappingContext(foo)
    wc.wrap()

    with pytest.raises(RuntimeError):
        foo()

    assert wc.entered
    assert wc.return_value == 42
    assert not wc.exited, "__exit__ must not run when __return__ itself is the failure"


def test_wrapping_context_mid_call_registration():
    """Registering a new context on a function while a call is in flight must not crash that call.

    Regression for: https://github.com/DataDog/dd-trace-py/issues/19372

    _UniversalWrappingContext used to read its (mutable) list of contexts twice per call: once on
    entry, once on exit/return. register() can mutate that list in between if a new context is
    wrapped onto the same function while a call is in flight. A context added this way was never
    entered for that call, so exiting it crashed with AttributeError in _pop_storage. The fix
    freezes the list of contexts on entry so that exit/return only ever see contexts that were
    actually entered.
    """
    import threading

    class WrappingContextA(DummyWrappingContext):
        pass

    class WrappingContextB(DummyWrappingContext):
        pass

    in_call = threading.Event()
    released = threading.Event()

    def foo(x):
        in_call.set()
        released.wait(5)
        return x * 2

    wc_a = WrappingContextA(foo)
    wc_a.wrap()

    results = []

    def call():
        results.append(foo(21))

    thread = threading.Thread(target=call)
    thread.start()
    in_call.wait(5)

    # Register a second context while the call above is still in flight.
    wc_b = WrappingContextB(foo)
    wc_b.wrap()

    released.set()
    thread.join()

    assert results == [42]
    assert wc_a.entered
    assert wc_a.return_value == 42
    assert not wc_a.exited

    # wc_b was registered after the in-flight call had already taken its snapshot of contexts, so
    # it must not have taken part in that call.
    assert not wc_b.entered
    assert wc_b.return_value is NOTSET
    assert not wc_b.exited


def test_wrapping_context_mid_call_registration_does_not_mask_exception():
    """A real exception from the wrapped function must not be replaced by an AttributeError.

    Regression for: https://github.com/DataDog/dd-trace-py/issues/19372

    Same root cause as test_wrapping_context_mid_call_registration, but on the exception path: the
    AttributeError raised while exiting an un-entered context used to shadow the application's own
    exception.
    """
    import threading

    class WrappingContextA(DummyWrappingContext):
        pass

    class WrappingContextB(DummyWrappingContext):
        pass

    in_call = threading.Event()
    released = threading.Event()

    def foo(x):
        in_call.set()
        released.wait(5)
        raise ValueError("the real error")

    wc_a = WrappingContextA(foo)
    wc_a.wrap()

    errors = []

    def call():
        try:
            foo(21)
        except BaseException as e:
            errors.append(e)

    thread = threading.Thread(target=call)
    thread.start()
    in_call.wait(5)

    # Register a second context while the call above is still in flight.
    WrappingContextB(foo).wrap()

    released.set()
    thread.join()

    assert len(errors) == 1
    assert isinstance(errors[0], ValueError)
    assert errors[0].args == ("the real error",)


def test_wrapping_context_priority():
    class HighPriorityWrappingContext(DummyWrappingContext):
        def __enter__(self):
            nonlocal mutated

            mutated = True

            return super().__enter__()

        def __return__(self, value):
            nonlocal mutated

            assert not mutated

            return super().__return__(value)

    class LowPriorityWrappingContext(DummyWrappingContext):
        __priority__ = 99

        def __enter__(self):
            nonlocal mutated

            assert mutated

            return super().__enter__()

        def __return__(self, value):
            nonlocal mutated

            mutated = False

            return super().__return__(value)

    mutated = False

    def foo():
        return 42

    hwc = HighPriorityWrappingContext(foo)
    lwc = LowPriorityWrappingContext(foo)

    # Wrap low first. We want to make sure that hwc is entered first
    lwc.wrap()
    hwc.wrap()

    foo()

    assert lwc.entered
    assert hwc.return_value == 42


def test_wrapping_context_recursive():
    values = []

    class RecursiveWrappingContext(DummyWrappingContext):
        def __enter__(self):
            nonlocal values
            super().__enter__()

            n = self.__frame__.f_locals["n"]
            self.set("n", n)
            values.append(n)

            return self

        def __return__(self, value):
            nonlocal values
            n = self.__frame__.f_locals["n"]
            assert self.get("n") == n
            values.append(n)

            return super().__return__(value)

    def factorial(n):
        if n == 0:
            return 1
        return n * factorial(n - 1)

    wc = RecursiveWrappingContext(factorial)
    wc.wrap()

    assert factorial(5) == 120
    assert values == [5, 4, 3, 2, 1, 0, 0, 1, 2, 3, 4, 5]


@pytest.mark.asyncio
async def test_wrapping_context_async_storage_isolation():
    """Storage set in one coroutine must not bleed into a concurrent sibling."""
    barrier = asyncio.Event()

    class StorageIsolationContext(WrappingContext):
        pass

    async def coro(value, *, first: bool):
        ctx = StorageIsolationContext.extract(cast(FunctionType, coro))
        ctx.set("value", value)
        if first:
            # Yield control so the second task runs and sets its own value.
            await barrier.wait()
        return ctx.get("value")

    wc = StorageIsolationContext(coro)
    wc.wrap()

    task1 = asyncio.create_task(coro(1, first=True))
    # Let task1 reach the barrier before starting task2.
    await asyncio.sleep(0)
    task2 = asyncio.create_task(coro(2, first=False))
    await task2
    barrier.set()
    result1 = await task1

    # task1 set "value" to 1; even though task2 ran in between and set its own
    # "value" to 2, task1 should still read back 1.
    assert result1 == 1


def test_wrapping_context_generator():
    def foo():
        yield from range(10)
        return 42

    wc = DummyWrappingContext(foo)
    wc.wrap()

    assert list(foo()) == list(range(10))

    assert wc.entered
    assert wc.return_value == 42
    assert not wc.exited
    assert wc.exc_info is None


@pytest.mark.asyncio
async def test_wrapping_context_async_generator():
    async def arange(count):
        for i in range(count):
            yield (i)
            await asyncio.sleep(0.0)

    wc = DummyWrappingContext(arange)
    wc.wrap()

    a = []
    async for _ in arange(10):
        a.append(_)

    assert a == list(range(10))

    assert wc.entered
    assert wc.return_value is None
    assert not wc.exited
    assert wc.exc_info is None


@pytest.mark.asyncio
async def test_wrapping_context_async_generator_exc():
    # On Python 3.10 the context head must be placed after GEN_START, otherwise
    # GEN_START pops the __exit__ method and the exception surfaces as a
    # TypeError instead of the original one.
    async def arange(count):
        for i in range(count):
            yield i
            await asyncio.sleep(0.0)
        raise ValueError("foo")

    wc = DummyWrappingContext(arange)
    wc.wrap()

    a = []
    with pytest.raises(ValueError, match="foo"):
        async for _ in arange(3):
            a.append(_)

    assert a == list(range(3))

    assert wc.entered
    assert wc.return_value is NOTSET
    assert wc.exited

    assert wc.exc_info is not None
    _type, exc, _ = wc.exc_info
    assert _type is ValueError
    assert exc.args == ("foo",)


@pytest.mark.asyncio
async def test_wrapping_context_async_generator_aclose():
    async def arange(count):
        for i in range(count):
            yield i

    wc = DummyWrappingContext(arange)
    wc.wrap()

    agen = arange(10)
    assert await agen.__anext__() == 0
    await agen.aclose()

    assert wc.entered
    assert wc.exited
    assert wc.exc_info[0] is GeneratorExit


@pytest.mark.asyncio
async def test_wrapping_context_async_happy() -> None:
    async def coro():
        return 1

    wc = DummyWrappingContext(coro)
    wc.wrap()

    assert await coro() == 1

    assert wc.entered
    assert wc.return_value == 1
    assert not wc.exited
    assert wc.exc_info is None


@pytest.mark.asyncio
async def test_wrapping_context_async_exc() -> None:
    async def coro():
        raise ValueError("foo")

    wc = DummyWrappingContext(coro)
    wc.wrap()

    with pytest.raises(ValueError):
        await coro()

    assert wc.entered
    assert wc.return_value is NOTSET
    assert wc.exited

    _type, exc, _ = wc.exc_info
    assert _type is ValueError
    assert exc.args == ("foo",)


@pytest.mark.asyncio
async def test_wrapping_context_async_concurrent() -> None:
    values = []

    class ConcurrentWrappingContext(DummyWrappingContext):
        def __enter__(self):
            super().__enter__()

            self.set("n", self.__frame__.f_locals["n"])

            return self

        def __return__(self, value):
            nonlocal values

            values.append((self.get("n"), self.__frame__.f_locals["n"]))

            return super().__return__(value)

    async def fibonacci(n):
        if n <= 1:
            return 1
        return sum(await asyncio.gather(fibonacci(n - 1), fibonacci(n - 2)))

    wc = ConcurrentWrappingContext(fibonacci)
    wc.wrap()

    N = 20

    await asyncio.gather(*[fibonacci(n) for n in range(1, N)])

    assert set(values) == {(n, n) for n in range(0, N)}


# DEV: Since this test relies on `gc`, run this test as a subprocess and avoid over-importing
# too many modules to avoid outside impact on `gc` causing flakiness
@pytest.mark.subprocess()
def test_wrapping_context_method_leaks():
    import gc

    from ddtrace.internal.wrapping.context import WrappingContext
    from ddtrace.internal.wrapping.context import _UniversalWrappingContext

    NOTSET = object()

    # DEV: Redefine this module level class to avoid importing `tests.internal.test_wrapping`
    # to help reduce flakiness caused by outside impact on `gc`
    class DummyWrappingContext(WrappingContext):
        def __init__(self, f):
            super().__init__(f)

            self.entered = False
            self.exited = False
            self.return_value = NOTSET
            self.exc_info = None
            self.frame = None

        def __enter__(self):
            self.entered = True
            self.frame = self.__frame__
            return super().__enter__()

        def __exit__(self, exc_type, exc_value, traceback):
            self.exited = True
            if exc_value is not None:
                self.exc_info = (exc_type, exc_value, traceback)
            super().__exit__(exc_type, exc_value, traceback)

        def __return__(self, value):
            self.return_value = value
            return super().__return__(value)

    def foo():
        return 42

    wc = DummyWrappingContext(foo)
    wc.wrap()

    # Disable auto-GC to prevent non-deterministic collection between measurements,
    # and narrow to bound methods of _UniversalWrappingContext (the __enter__,
    # __return__, and _exit bound methods injected into the wrapped bytecode) to
    # avoid counting unrelated method objects from background threads or imports.
    def is_wrapping_method(obj):
        return type(obj).__name__ == "method" and isinstance(getattr(obj, "__self__", None), _UniversalWrappingContext)

    gc.disable()
    gc.collect()
    # Store only IDs before the run — no object references held, so nothing is kept alive artificially.
    before_ids = {id(obj) for obj in gc.get_objects() if is_wrapping_method(obj)}

    for _ in range(10000):
        foo()

    gc.collect()

    # After measurement is complete it is safe to hold references for inspection.
    after_objects = [obj for obj in gc.get_objects() if is_wrapping_method(obj)]
    gc.enable()

    new_objects = [obj for obj in after_objects if id(obj) not in before_ids]
    assert len(after_objects) <= len(before_ids) + 1, (
        f"Expected at most {len(before_ids) + 1} wrapping methods, got {len(after_objects)}.\n"
        + "\n".join(
            f"  NEW {obj!r} __func__={getattr(obj, '__func__', None)!r} referrers={gc.get_referrers(obj)!r}"
            for obj in new_objects
        )
    )


class DummyLazyWrappingContext(LazyWrappingContext):
    def __init__(self, f):
        super().__init__(f)

        self.count = 0

    def __enter__(self):
        self.count += 1
        return super().__enter__()


@pytest.mark.skipif(is_at_least_py(3, 15), reason="LazyWrappingContext is eager on 3.15+")
def test_wrapping_context_lazy():
    free = 42

    def foo():
        return free

    (wc := DummyLazyWrappingContext(foo)).wrap()

    assert DummyLazyWrappingContext.is_wrapped(foo)
    assert not _UniversalWrappingContext.is_wrapped(foo)

    for _ in range(n := 10):
        assert foo() == free

        assert not DummyLazyWrappingContext.is_wrapped(foo)
        assert _UniversalWrappingContext.is_wrapped(foo)

    assert wc.count == n

    wc.count = 0

    wc.unwrap()

    for _ in range(10):
        assert not DummyLazyWrappingContext.is_wrapped(foo)
        assert not _UniversalWrappingContext.is_wrapped(foo)

        assert foo() == free

    assert wc.count == 0


def test_wrapping_context_lazy_multiple_wrappers():
    free = 42

    def foo():
        return free

    class Context1(LazyWrappingContext):
        def __init__(self, f):
            super().__init__(f)

            self.count = 0

        def __enter__(self):
            self.count += 1
            return super().__enter__()

    class Context2(LazyWrappingContext):
        def __init__(self, f):
            super().__init__(f)

            self.count = 0

        def __enter__(self):
            self.count += 1
            return super().__enter__()

    (c1 := Context1(foo)).wrap()
    (c2 := Context2(foo)).wrap()

    for _ in range(n := 10):
        assert foo() == free

    assert c1.count == c2.count == n

    c1.count = c2.count = 0

    c1.unwrap()
    c2.unwrap()

    for _ in range(10):
        assert foo() == free

    assert c1.count == c2.count == 0


@pytest.mark.skipif(is_at_least_py(3, 15), reason="LazyWrappingContext is eager on 3.15+")
def test_wrapping_context_lazy_unwrap_before_call():
    free = 42

    def foo():
        return free

    (wc := DummyLazyWrappingContext(foo)).wrap()

    assert DummyLazyWrappingContext.is_wrapped(foo)
    assert not _UniversalWrappingContext.is_wrapped(foo)

    wc.unwrap()

    assert not DummyLazyWrappingContext.is_wrapped(foo)
    assert not _UniversalWrappingContext.is_wrapped(foo)

    for _ in range(10):
        assert foo() == free

        assert not DummyLazyWrappingContext.is_wrapped(foo)
        assert not _UniversalWrappingContext.is_wrapped(foo)

    assert wc.count == 0


def test_wrapping_context_lazy_no_memory_leak_uncalled():
    """Ephemeral functions lazily wrapped but never invoked (trampoline installed,
    permanent wrapping never triggered) must not leak the function or its context
    once all external references drop.
    """
    import gc
    import weakref as wr

    refs = []

    def make_and_wrap():
        def ephemeral():
            return 42

        wc = DummyLazyWrappingContext(ephemeral)
        wc.wrap()
        return wr.ref(ephemeral), wr.ref(wc)

    for _ in range(5):
        refs.append(make_and_wrap())

    gc.collect()

    alive_functions = sum(1 for f_ref, _ in refs if f_ref() is not None)
    alive_contexts = sum(1 for _, c_ref in refs if c_ref() is not None)
    assert alive_functions == 0, f"{alive_functions} lazily-wrapped, never-invoked function(s) leaked"
    assert alive_contexts == 0, f"{alive_contexts} lazily-wrapped, never-invoked context(s) leaked"


@pytest.mark.subprocess(err=None)
def test_wrapping_context_lazy_no_memory_leak_invoked():
    """Ephemeral functions lazily wrapped and then invoked (promoted to universal
    wrapping) must still be garbage-collected, along with their context, once all
    external references drop.
    """
    import gc
    import weakref as wr

    from tests.internal.test_wrapping import DummyLazyWrappingContext

    refs = []

    def make_wrap_and_call():
        def ephemeral():
            return 42

        wc = DummyLazyWrappingContext(ephemeral)
        wc.wrap()
        assert ephemeral() == 42
        return wr.ref(ephemeral), wr.ref(wc)

    for _ in range(5):
        refs.append(make_wrap_and_call())

    gc.collect()

    alive_functions = sum(1 for f_ref, _ in refs if f_ref() is not None)
    alive_contexts = sum(1 for _, c_ref in refs if c_ref() is not None)
    assert alive_functions == 0, f"{alive_functions} lazily-wrapped, invoked function(s) leaked"
    assert alive_contexts == 0, f"{alive_contexts} lazily-wrapped, invoked context(s) leaked"


@pytest.mark.subprocess(err=None, timeout=60)
def test_wrapping_context_gc_during_wrap_does_not_deadlock():
    """A GC pass triggered while wrap() holds the registry lock can collect other
    wrapped functions and run their finalizers on the same thread, which take the
    same lock. Methods of local classes are only freed by the cyclic GC, so they
    make reliable garbage for this.
    """
    import faulthandler
    import gc

    import ddtrace.internal.wrapping.context as context
    from tests.internal.test_wrapping import DummyWrappingContext

    # Dump the stack instead of hanging until the subprocess timeout.
    faulthandler.dump_traceback_later(30, exit=True)

    def make_garbage():
        class App:
            def method(self):
                pass

        DummyWrappingContext(App.method).wrap()

    gc.disable()
    for _ in range(5):
        make_garbage()

    link_function_to_code = context.link_function_to_code

    def link_and_collect(*args, **kwargs):
        gc.collect()
        return link_function_to_code(*args, **kwargs)

    context.link_function_to_code = link_and_collect

    def target():
        return 42

    DummyWrappingContext(target).wrap()
    assert target() == 42


@pytest.mark.subprocess(err=None)
def test_wrapping_context_storage_vars_are_recycled():
    """A ContextVar that has been set is retained by the running Context for the
    lifetime of the thread. Wrapping ephemeral functions must therefore recycle
    the storage variables of collected contexts, or the thread's context grows
    without bound (two entries per wrapped function).
    """
    import contextvars
    import gc

    from tests.internal.test_wrapping import DummyLazyWrappingContext

    def make_wrap_and_call() -> contextvars.ContextVar:
        def ephemeral() -> int:
            return 42

        wc = DummyLazyWrappingContext(ephemeral)
        wc.wrap()
        assert ephemeral() == 42

        # Collect eagerly so that the number of storage variables in flight does
        # not depend on when the garbage collector happens to run.
        var = wc._storage
        del wc, ephemeral
        gc.collect()

        return var

    # The storage variable of a collected context is handed straight back out.
    assert make_wrap_and_call() is make_wrap_and_call()

    for _ in range(20):
        make_wrap_and_call()
    baseline = len(contextvars.copy_context())

    for _ in range(n := 200):
        make_wrap_and_call()

    growth = len(contextvars.copy_context()) - baseline
    assert growth == 0, f"{growth} context variables pinned by {n} ephemeral wrapped functions"


@pytest.mark.subprocess(err=None)
def test_wrapping_context_recycled_storage_var_drops_stale_value():
    """A context that is collected without exiting leaves its storage set, and the
    finalizer cannot reset it because it runs in an unrelated Context. The next
    owner of the recycled variable must drop the leftover value rather than chain
    it into its own prev, which would restore it on every exit from then on.
    """
    import gc
    import weakref as wr

    from tests.internal.test_wrapping import DummyLazyWrappingContext

    class Payload:
        pass

    def abandoned_function():
        pass

    def heir_function():
        pass

    abandoned = DummyLazyWrappingContext(abandoned_function)
    abandoned.__enter__()
    abandoned.set("payload", payload := Payload())
    var = abandoned._storage

    del abandoned
    gc.collect()

    # The variable went back to the pool with the stale storage still in it.
    assert var.get() is not None, "expected the abandoned context to leave its storage set"

    heir = DummyLazyWrappingContext(heir_function)
    assert heir._storage is var, "expected the recycled variable to be handed back out"

    heir.__enter__()
    assert heir._storage.get()["__dd_wrapping_context_prev__"] is None, "stale storage chained into the new context"

    heir._pop_storage()
    assert heir._storage.get() is None, "storage variable not restored to its default"

    # Overwriting the variable released the stale storage, so nothing keeps the
    # payload it held alive.
    payload_ref = wr.ref(payload)
    del payload
    gc.collect()
    assert payload_ref() is None, "stale storage is still reachable"


@pytest.mark.subprocess(err=None)
def test_wrapping_context_storage_var_pool_is_thread_safe():
    """Storage variables are released from a finalizer, which can run on any thread,
    including while another thread is acquiring one. No variable may be handed out
    to two live contexts.
    """
    import threading

    from tests.internal.test_wrapping import DummyLazyWrappingContext

    def f():
        pass

    live = set()
    live_lock = threading.Lock()
    errors = []

    def churn():
        try:
            for _ in range(200):
                contexts = [DummyLazyWrappingContext(f) for _ in range(8)]
                acquired = {c._storage for c in contexts}
                assert len(acquired) == len(contexts), "storage variable handed out twice on one thread"

                with live_lock:
                    assert not live & acquired, "storage variable handed out to two live contexts"
                    live.update(acquired)

                for context in contexts:
                    context.__enter__()
                for context in reversed(contexts):
                    context._pop_storage()

                # Stop advertising the variables before dropping the contexts, so
                # that they are never reported as live once the finalizers have
                # handed them back to the pool.
                with live_lock:
                    live.difference_update(acquired)
                del contexts, acquired
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=churn) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, errors


@pytest.mark.asyncio
async def test_async_wrapper_frames_have_valid_linenos():
    """Regression test: async wrapping must not inject instructions with lineno=None.

    When wrap() is applied to an async function, the injected COROUTINE_ASSEMBLY
    instructions (GET_AWAITABLE, SEND, YIELD_VALUE, RESUME, ...) were previously
    emitted without line-number information, leaving f_lineno=None on the
    suspended trampoline frame.  inspect.stack() / inspect.getframeinfo() does
    ``lineno - 1 - context//2`` and raises TypeError when lineno is None.  Any
    code that inspects the call stack from inside or above a wrapped coroutine
    (e.g. IAST's report_stack) would therefore crash silently.
    """
    stack_from_inside = []

    def wrapper(f, args, kwargs):
        return f(*args, **kwargs)

    async def coro(x):
        # Capture the full call stack from inside the coroutine body.
        stack_from_inside.extend(inspect.stack())
        return x + 1

    wrap(coro, wrapper)

    result = await coro(41)
    assert result == 42

    # Every frame captured while the wrapped coroutine was running must have a
    # valid (non-None) line number so that inspect.getframeinfo() cannot crash.
    for frame_info in stack_from_inside:
        lineno = frame_info.lineno
        assert lineno is not None, (
            f"Frame {frame_info.filename}:{frame_info.function} has lineno=None — "
            "async wrapping injected instructions without line-number information"
        )


def _lines_at_enter(base):
    seen = []

    class LinesAtEnter(base):
        def __enter__(self):
            seen.extend((frame_info.function, frame_info.lineno) for frame_info in inspect.stack())
            return super().__enter__()

    return LinesAtEnter, seen


def _assert_entry_lines(seen, f, calls=None):
    assert seen
    assert all(lineno is not None for _, lineno in seen), seen
    entry_lines = [lineno for function, lineno in seen if function == f.__name__]
    assert entry_lines, seen
    if calls is not None:
        assert entry_lines == [f.__code__.co_firstlineno] * calls


@pytest.mark.asyncio
@pytest.mark.parametrize("base", [WrappingContext, LazyWrappingContext])
async def test_wrapping_context_enter_on_coroutine_has_valid_lineno(base):
    context, seen = _lines_at_enter(base)

    async def coro(x):
        await asyncio.sleep(0)
        return x + 1

    context(coro).wrap()

    assert await coro(41) == 42
    assert await coro(41) == 42
    _assert_entry_lines(seen, coro, None if base is LazyWrappingContext else 2)


def test_wrapping_context_enter_on_generator_has_valid_lineno():
    context, seen = _lines_at_enter(WrappingContext)

    def gen():
        yield 1

    context(gen).wrap()

    assert list(gen()) == [1]
    _assert_entry_lines(seen, gen, 1)


@pytest.mark.asyncio
async def test_wrapping_context_enter_on_async_generator_has_valid_lineno():
    context, seen = _lines_at_enter(WrappingContext)

    async def agen():
        yield 1

    context(agen).wrap()

    assert [x async for x in agen()] == [1]
    _assert_entry_lines(seen, agen, 1)


@pytest.mark.skipif(sys.version_info[:2] != (3, 10), reason="GEN_START only exists on Python 3.10")
def test_wrapping_context_unwrap_restores_coroutine_line_table():
    async def coro():
        return 1

    before = list(coro.__code__.co_lines())
    (wc := WrappingContext(coro)).wrap()
    wc.unwrap()

    assert list(coro.__code__.co_lines()) == before


@pytest.mark.skipif(sys.version_info[:2] != (3, 10), reason="GEN_START only exists on Python 3.10")
def test_wrapping_context_unwrap_one_line_coroutine_keeps_line_numbers():
    async def coro(): return [(frame_info.function, frame_info.lineno) for frame_info in inspect.stack()]  # fmt: skip

    (wc := WrappingContext(coro)).wrap()
    wc.unwrap()

    lines = asyncio.run(coro())
    assert ("coro", coro.__code__.co_firstlineno) in lines, lines


@pytest.mark.asyncio
async def test_lazy_async_wrapper_frames_have_valid_linenos():
    """Same lineno regression check for LazyWrappingContext on async functions.

    LazyWrappingContext applies a trampoline on first call, then promotes to
    full UniversalWrappingContext bytecode wrapping.  Both phases must produce
    frames with valid linenos.
    """
    for call_index in range(2):
        stack_from_inside = []

        async def coro(x):
            stack_from_inside.extend(inspect.stack())
            return x + 1

        DummyLazyWrappingContext(coro).wrap()

        result = await coro(41)
        assert result == 42

        for frame_info in stack_from_inside:
            lineno = frame_info.lineno
            assert lineno is not None, (
                f"[call {call_index}] Frame {frame_info.filename}:{frame_info.function} "
                f"has lineno=None — async wrapping injected instructions without "
                f"line-number information"
            )


@pytest.mark.asyncio
async def test_async_wrapper_throw_forwarding():
    """Regression test: throw() on a wrapped coroutine must be forwarded to the inner.

    Python 3.12+ uses CLEANUP_THROW bytecode in compiled ``return await sub_coro``
    to forward exceptions thrown into the outer coroutine to the inner one.  For
    Python's own ``_PyGen_yf`` mechanism to work correctly, the wrapping bytecode
    (COROUTINE_ASSEMBLY) must keep the inner coroutine as the top-of-stack iterator
    so that a ``throw()`` call on the wrapper is forwarded to the wrapped coroutine
    rather than absorbed by the wrapper frame.
    """
    received_cancel = []

    def wrapper(f, args, kwargs):
        return f(*args, **kwargs)

    async def inner():
        try:
            # Suspension point so throw() can be tested
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            received_cancel.append(True)
            raise

    wrap(inner, wrapper)

    # Advance wrapped coroutine to its first suspension point, then throw
    c = inner()
    try:
        c.send(None)
    except StopIteration:
        pass  # completed without suspending (shouldn't happen here)

    try:
        c.throw(asyncio.CancelledError())
    except (asyncio.CancelledError, StopIteration):
        pass

    assert received_cancel, (
        "CancelledError was not forwarded to the inner coroutine by the wrapper; throw() interception is broken"
    )


@pytest.mark.asyncio
async def test_lazy_async_wrapper_throw_forwarding():
    """Same throw-forwarding regression check for LazyWrappingContext."""
    for call_index in range(2):
        received_cancel = []

        async def inner():
            try:
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                received_cancel.append(True)
                raise

        DummyLazyWrappingContext(inner).wrap()

        c = inner()
        try:
            c.send(None)
        except StopIteration:
            pass

        try:
            c.throw(asyncio.CancelledError())
        except (asyncio.CancelledError, StopIteration):
            pass

        assert received_cancel, (
            f"[call {call_index}] CancelledError was not forwarded to the inner "
            "coroutine by the lazy wrapper; throw() interception is broken"
        )


# Thread-based concurrency: ContextVar storage must be isolated per thread.
# ---------------------------------------------------------------------------


def test_wrapping_context_thread_concurrent() -> None:
    """Storage set by one thread must not bleed into a concurrent thread."""
    import threading

    results: dict[int, int] = {}
    errors: list[str] = []

    class ThreadIsolationContext(DummyWrappingContext):
        def __enter__(self) -> ThreadIsolationContext:
            super().__enter__()
            self.set("tid", threading.get_ident())
            return self

        def __return__(self, value: Any) -> Any:
            stored = self.get("tid")
            current = threading.get_ident()
            if stored != current:
                errors.append(f"tid mismatch: stored={stored} current={current}")
            results[current] = stored
            return super().__return__(value)

    def foo():
        return threading.get_ident()

    wc = ThreadIsolationContext(foo)
    wc.wrap()

    barrier = threading.Barrier(10)

    def run() -> None:
        barrier.wait()
        foo()

    threads: list[threading.Thread] = [threading.Thread(target=run) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    # Each thread saw its own tid in storage.
    for tid, stored in results.items():
        assert tid == stored


# ---------------------------------------------------------------------------
# Async recursion: ContextVar stack must be correct for recursive coroutines.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wrapping_context_async_recursive() -> None:
    """Each recursive coroutine call must have its own isolated storage slot."""
    values: list[tuple[str, int]] = []

    class AsyncRecursiveContext(DummyWrappingContext):
        def __enter__(self) -> AsyncRecursiveContext:
            super().__enter__()
            n: int = self.__frame__.f_locals["n"]
            self.set("n", n)
            values.append(("enter", n))
            return self

        def __return__(self, value: Any) -> Any:
            n: int = self.__frame__.f_locals["n"]
            assert self.get("n") == n, f"storage mismatch: expected {n}, got {self.get('n')}"
            values.append(("return", n))
            return super().__return__(value)

    async def afactorial(n: int) -> int:
        if n == 0:
            return 1
        return n * await afactorial(n - 1)

    wc = AsyncRecursiveContext(afactorial)
    wc.wrap()

    result = await afactorial(5)
    assert result == 120

    entered = [n for ev, n in values if ev == "enter"]
    returned = [n for ev, n in values if ev == "return"]
    assert entered == [5, 4, 3, 2, 1, 0]
    assert returned == [0, 1, 2, 3, 4, 5]


_STORAGE_PREV = "__dd_wrapping_context_prev__"


def _storage_chain_length(storage):
    length = 0
    while isinstance(storage, dict):
        length += 1
        storage = storage.get(_STORAGE_PREV)
    return length


class _Blocked(BaseException):
    """BaseException-derived, like an AppSec blocking decision."""


def _storage_target(value):
    if value == "raise":
        raise ValueError("body failed")
    return value


@pytest.mark.parametrize(
    "where",
    [
        "enter",
        pytest.param("return", marks=pytest.mark.xfail(reason="APPSEC-69961", strict=True)),
        pytest.param("exit", marks=pytest.mark.xfail(reason="APPSEC-69961", strict=True)),
    ],
)
def test_a_raising_context_releases_its_storage(where):
    """A context that raises is skipped by the machinery that would have popped its storage.

    On __enter__ it never lands in the universal context's `entered` list, which this fixes. On
    __return__ and __exit__ the storage leaks too, but releasing it there would make _exit and
    on_py_unwind read the flag off the enclosing call's storage; tracked in APPSEC-69961.
    """

    class _Raiser(WrappingContext):
        def __enter__(self):
            result = super().__enter__()
            if where == "enter":
                raise _Blocked("blocked")
            return result

        def __return__(self, value):
            if where == "return":
                raise _Blocked("blocked")
            return super().__return__(value)

        def __exit__(self, *exc):
            if where == "exit":
                raise _Blocked("blocked")
            super().__exit__(*exc)

    context = _Raiser(_storage_target)
    context.wrap()
    universal = _UniversalWrappingContext.extract(_storage_target)
    try:
        for _ in range(5):
            with pytest.raises(BaseException):
                # __exit__ only runs when the wrapped body itself raises.
                _storage_target("raise" if where == "exit" else "ok")

        assert _storage_chain_length(context._storage.get()) == 0
        assert _storage_chain_length(universal._storage.get()) == 0
    finally:
        context.unwrap()


def test_a_baseexception_from_enter_still_reaches_the_caller():
    """Releasing the storage must not swallow the decision that caused the unwind."""

    class _Raiser(WrappingContext):
        def __enter__(self):
            super().__enter__()
            raise _Blocked("blocked")

    context = _Raiser(_storage_target)
    context.wrap()
    try:
        with pytest.raises(_Blocked):
            _storage_target("ok")
    finally:
        context.unwrap()


def test_an_exception_from_enter_is_still_swallowed():
    """An Exception-derived failure stays contained, so a broken context cannot break the call."""

    class _Broken(WrappingContext):
        def __enter__(self):
            super().__enter__()
            raise RuntimeError("bug in the hook")

    context = _Broken(_storage_target)
    context.wrap()
    try:
        assert _storage_target("ok") == "ok"
        assert _storage_chain_length(context._storage.get()) == 0
    finally:
        context.unwrap()


class _Payload:
    pass


class _Probe:
    """Record the locals and the Context copies of wrapped calls.

    The probe keeps every copied Context until the test ends, as the call
    credentials of a cached gRPC channel keep theirs for the life of the channel.
    """

    def __init__(self) -> None:
        self.refs: list = []
        self.copies: list = []

    def track(self, payload: object) -> None:
        self.refs.append(weakref.ref(payload))
        self.copies.append(contextvars.copy_context())

    def assert_released(self) -> None:
        gc.collect()
        assert self.refs, "the wrapped call never ran"
        assert all(r() is None for r in self.refs), "locals of a wrapped call are kept alive by a copied Context"


def _wrap(target):
    context = WrappingContext(target)
    context.wrap()
    return context


def _run_sync(f):
    return f()


def _run_async(f):
    return asyncio.run(f())


def _run_asyncgen(f):
    async def drain():
        return [_ async for _ in f()]

    return asyncio.run(drain())


def _make_sync(probe):
    def target():
        payload = _Payload()
        probe.track(payload)

    return target


def _make_async(probe):
    async def target():
        payload = _Payload()
        probe.track(payload)
        await asyncio.sleep(0)

    return target


def _make_asyncgen(probe):
    async def target():
        payload = _Payload()
        probe.track(payload)
        await asyncio.sleep(0)
        yield 1

    return target


@pytest.mark.parametrize(
    "make, run",
    [(_make_sync, _run_sync), (_make_async, _run_async), (_make_asyncgen, _run_asyncgen)],
    ids=["sync", "async", "asyncgen"],
)
def test_copied_context_does_not_retain_wrapped_frame(make, run):
    """A Context copied while a wrapped function runs must not keep that call's locals alive."""
    probe = _Probe()
    target = make(probe)

    context = _wrap(target)
    try:
        run(target)
    finally:
        context.unwrap()

    probe.assert_released()


def test_copied_context_does_not_retain_frame_after_exception():
    probe = _Probe()

    def target():
        payload = _Payload()
        probe.track(payload)
        raise ValueError("boom")

    context = _wrap(target)
    try:
        # Do not bind the exception: its traceback references the frame and would
        # keep the payload alive for the wrong reason.
        with pytest.raises(ValueError):
            target()
    finally:
        context.unwrap()

    probe.assert_released()


def test_copied_context_storage_lives_only_during_call():
    copies: list = []
    during: list = []

    def target():
        copy = contextvars.copy_context()
        copies.append(copy)
        during.append(copy[storage_var]["__frame__"].f_code.co_name)

    context = _wrap(target)
    storage_var = _UniversalWrappingContext.extract(target)._storage
    try:
        target()
    finally:
        context.unwrap()

    assert during == ["target"]
    (copy,) = copies
    assert copy[storage_var] == {}


def test_nested_calls_release_each_frame_and_restore_outer_storage():
    probe = _Probe()
    outer_frames: list = []

    def target(depth):
        payload = _Payload()
        probe.track(payload)
        if depth:
            target(depth - 1)
        # The inner pop must leave the outer call's storage populated.
        outer_frames.append(_UniversalWrappingContext.extract(target).get("__frame__").f_locals["depth"])

    context = _wrap(target)
    try:
        target(2)
    finally:
        context.unwrap()

    assert outer_frames == [0, 1, 2]
    probe.assert_released()


@pytest.mark.xfail(
    sys.version_info >= (3, 13),
    reason="Closing a suspended sync generator does not run the injected exit handler, so the call is never popped",
    strict=True,
)
def test_copied_context_does_not_retain_frame_on_early_generator_close():
    probe = _Probe()

    def target():
        payload = _Payload()
        probe.track(payload)
        yield 1
        yield 2

    context = _wrap(target)
    try:
        gen = target()
        next(gen)
        gen.close()
        del gen
    finally:
        context.unwrap()

    probe.assert_released()


def test_copied_context_does_not_retain_frame_on_async_generator_aclose():
    probe = _Probe()

    async def target():
        payload = _Payload()
        probe.track(payload)
        yield 1
        yield 2

    async def main():
        gen = target()
        await gen.__anext__()
        await gen.aclose()

    context = _wrap(target)
    try:
        asyncio.run(main())
    finally:
        context.unwrap()

    probe.assert_released()


def test_copied_context_does_not_retain_frame_on_cancellation():
    probe = _Probe()

    async def target():
        payload = _Payload()
        probe.track(payload)
        await asyncio.sleep(60)

    async def main():
        task = asyncio.ensure_future(target())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    context = _wrap(target)
    try:
        asyncio.run(main())
    finally:
        context.unwrap()

    probe.assert_released()


def test_concurrent_tasks_keep_separate_storage_and_release_all_frames():
    probe = _Probe()
    seen: dict = {}

    async def target(name):
        payload = _Payload()
        probe.track(payload)
        await asyncio.sleep(0.01 if name == "a" else 0)
        seen[name] = _UniversalWrappingContext.extract(target).get("__frame__").f_locals["name"]

    async def main():
        await asyncio.gather(target("a"), target("b"))

    context = _wrap(target)
    try:
        asyncio.run(main())
    finally:
        context.unwrap()

    assert seen == {"a": "a", "b": "b"}
    assert len(probe.refs) == 2
    probe.assert_released()
