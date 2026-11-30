"""First sight of the native line collector on CPython 3.12: instrument() sets up LINE events on a code object no
tool has instrumented yet with a port of CPython's own set-up, instead of calling sys.monitoring.set_local_events().

The port must build what CPython builds, the collector must record the same lines with the port as without it, and
the self-check must turn the port off when what it builds differs from what CPython builds.
"""

import os
import subprocess
import sys
import textwrap

import pytest


if sys.version_info[:2] != (3, 12):
    pytest.skip("the port is of CPython 3.12's set-up", allow_module_level=True)
pytest.importorskip("ddtrace.internal.coverage._linecov")

# Code shapes whose set-up differs: line deltas, jump targets, exception handlers, superinstructions, inline caches,
# generators, coroutines and pattern matching.
BATTERY = '''
import contextlib
import types

G = 3


@types.coroutine
def sleep0():
    yield


def cond(c, a, b):
    x = a if c else b
    return x


def either(a, b):
    y = a or b
    return y


def comp(xs):
    z = [v * 2 for v in xs]
    return z


def nested_comp(xss):
    return [v for xs in xss for v in xs if v > 1]


def dict_set_comp(xs):
    d = {v: v for v in xs if v}; s = {v for v in xs if not v}
    return d, s


def chained(a, b, c):
    return a < b < c


def one_line_loop(xs):
    t = 0
    for v in xs: t += v
    return t


def while_loop(n):
    i = 0
    while i < n:
        i += 1
        if i == 1000:
            break
    else:
        i = -i
    return i


def try_except(a):
    try:
        r = 1 // a
    except ZeroDivisionError:
        r = -1
    except (TypeError, ValueError) as e:
        r = str(e)
    else:
        r += 1
    finally:
        done = 1
    return r


def try_star(a):
    try:
        if a:
            raise ExceptionGroup("g", [ValueError(1), TypeError(2)])
    except* ValueError:
        r = 1
    except* TypeError:
        r = 2
    else:
        r = 0
    return r


def with_block(a):
    with contextlib.nullcontext(a) as v, contextlib.suppress(KeyError):
        if v:
            raise KeyError(v)
    return a


def matcher(v):
    match v:
        case 0:
            return "zero"
        case [x, y, *rest] if x > y:
            return "seq"
        case {"k": k, **kw}:
            return k
        case Point(x=0, y=yy):
            return yy
        case str() | bytes():
            return "text"
        case _:
            return None


class Point:
    __match_args__ = ("x", "y")

    def __init__(self, x=0, y=0):
        self.x = x
        self.y = y

    @property
    def norm(self):
        return (self.x ** 2 + self.y ** 2) ** 0.5

    def __repr__(self):
        return f"Point({self.x!r}, {self.y:>4})"


def closure(a):
    b = a + 1

    def inner(c):
        nonlocal b
        b += c
        return b

    return inner(1) + (lambda q: q * b)(2)


def generator(n):
    for i in range(n):
        x = yield i
        if x:
            return x
    yield from range(2)


async def coro(n):
    await sleep0()
    async with ACM() as a:
        pass
    total = 0
    async for v in AIter(n):
        total += v
    return total


class ACM:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class AIter:
    def __init__(self, n):
        self.n = n

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.n <= 0:
            raise StopAsyncIteration
        self.n -= 1
        return self.n


def multi_line_call(a,
                    b,
                    c=3):
    return max(
        a,
        b,
        c,
    )


def walrus_star(xs, *args, **kwargs):
    if (n := len(xs)) > 1:
        first, *middle, last = xs
        return n, first, middle, last, args, kwargs
    return n


def specialise(n):
    p = Point(1, 2)
    t = 0
    d = {"a": 1}
    l = [1, 2, 3]
    for i in range(n):
        t += p.x + p.y + d["a"] + l[1] + len(l) + G
        s = str(i) + "x"
        if isinstance(s, str) and s.startswith("1"):
            t -= 1
    return t
'''

HARNESS = '''
import sys
import types

from ddtrace.internal.coverage import _linecov
from ddtrace.internal.coverage import native_lines

TOOL, OTHER_TOOL = 5, 3
ROOT = "/ddtrace-first-sight-test"


def long_source():
    """A function whose line deltas leave int8, whose jumps need EXTENDED_ARG and whose line table needs long
    entries."""
    lines = ["", "", "def long_function(a):", "    t = 0", "    if a:"]
    lines += ["        t += %d" % k for k in range(400)]
    lines += ["    else:", "        t = -1"]
    lines += [""] * 300
    lines += ["    for i in range(a):", "        t += i", "    return t"]
    return "\\n".join(lines) + "\\n"


SOURCE = BATTERY + long_source()


def start():
    sys.monitoring.use_tool_id(TOOL, "test")
    assert native_lines.init(TOOL)
    native_lines.set_report_root(ROOT)


def code_tree(root):
    out, stack = [], [root]
    while stack:
        code = stack.pop()
        out.append(code)
        stack.extend(c for c in code.co_consts if isinstance(c, types.CodeType))
    return out


def drive(coroutine):
    try:
        while True:
            coroutine.send(None)
    except StopIteration as e:
        return e.value


def calls(ns):
    r = []
    for c in (0, 1):
        r.append(ns["cond"](c, 1, 2))
        r.append(ns["either"](c, 5))
    r.append(ns["comp"]([1, 2, 3]))
    r.append(ns["nested_comp"]([[1, 2], [3]]))
    r.append(ns["dict_set_comp"]([0, 1, 2]))
    r.append(ns["chained"](1, 2, 3))
    r.append(ns["one_line_loop"]([1, 2, 3]))
    r.append(ns["while_loop"](5))
    for a in (0, 1, "x"):
        r.append(ns["try_except"](a))
    for a in (0, 1):
        r.append(ns["try_star"](a))
        r.append(ns["with_block"](a))
    point = ns["Point"]
    for v in (0, [3, 1, 2], {"k": 5, "j": 1}, point(0, 7), "s", 2.5):
        r.append(ns["matcher"](v))
    p = point(3, 4)
    r.append((p.norm, repr(p)))
    r.append(ns["closure"](1))
    g = ns["generator"](3)
    r.append((next(g), g.send(None), list(g)))
    r.append(drive(ns["coro"](3)))
    r.append(ns["multi_line_call"](1, 2))
    r.append(ns["walrus_star"]([1, 2, 3, 4], 5, k=6))
    r.append(ns["walrus_star"]([1]))
    r.append(ns["specialise"](50))
    r.append(ns["long_function"](3))
    r.append(ns["long_function"](0))
    return r


def load(name):
    """Compiles, instruments and runs a copy of the source as ROOT/name.py."""
    path = ROOT + "/" + name + ".py"
    code = compile(SOURCE, path, "exec", dont_inherit=True)
    n = native_lines.instrument(code, path)
    namespace = {"__name__": name}
    exec(code, namespace)
    return path, code, n, namespace


def line_set(bitmap):
    if bitmap is None:
        return set()
    return {i * 8 + b for i, byte in enumerate(bitmap) for b in range(8) if byte & (0x80 >> b)}


def run_in_window(*namespaces):
    """Runs the calls of each namespace in one new window; returns the results and the lines by path."""
    window = native_lines.new_context()
    previous = window.enter()
    try:
        results = [calls(ns) for ns in namespaces]
    finally:
        window.exit(previous)
    return results, {path: line_set(bitmap) for path, bitmap in window.covered().items()}


def shared_lines(part, path):
    """The lines of one part of the shared record ("init", "suiteSetup" or "unowned") for a path."""
    return line_set(dict(_linecov.shared()[part]).get(path[len(ROOT):]))


def first_sight_stats():
    return {k: v for k, v in _linecov.stats().items() if k.startswith("first_sight")}
'''


def _run_isolated(script: str, first_sight: str = "true") -> None:
    # A subprocess: the collector registers a sys.monitoring tool and process-wide state.
    source = "BATTERY = %r\n" % BATTERY + HARNESS + textwrap.dedent(script)
    result = subprocess.run(
        [sys.executable, "-c", source],
        env={**os.environ, "_DD_COVERAGE_NATIVE_LINES": "true", "_DD_COVERAGE_FIRST_SIGHT": first_sight},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_port_builds_what_cpython_builds() -> None:
    """Each code object of the battery, never run and then run until specialised, is set up by CPython and by the
    port from the same bytecode, and the two set-ups are byte-equal. A code object is not the port's while another
    tool has global events, and is again once they end.
    """
    _run_isolated(
        """
        start()
        assert native_lines.self_tests()["first_sight"] == "on", native_lines.self_tests()
        cold = compile(SOURCE, ROOT + "/cold.py", "exec", dont_inherit=True)
        differences = {(c.co_name, c.co_firstlineno): _linecov.first_sight_check(c) for c in code_tree(cold)}
        assert all(v is None for v in differences.values()), differences
        assert len(differences) > 30, differences

        warm = compile(SOURCE, ROOT + "/warm.py", "exec", dont_inherit=True)
        namespace = {"__name__": "warm"}
        exec(warm, namespace)
        expected = calls(namespace)
        for _ in range(30):
            calls(namespace)
        codes = [c for c in code_tree(warm) if c.co_name != "<module>"]
        differences = {(c.co_name, c.co_firstlineno): _linecov.first_sight_check(c) for c in codes}
        assert all(v is None for v in differences.values()), differences
        assert calls(namespace) == expected

        other = compile("def f():\\n    return 1\\n", ROOT + "/other.py", "exec")
        sys.monitoring.use_tool_id(OTHER_TOOL, "other")
        sys.monitoring.set_events(OTHER_TOOL, sys.monitoring.events.PY_START)
        try:
            _linecov.first_sight_check(other)
            raise AssertionError("checked while another tool has global events")
        except ValueError:
            pass
        sys.monitoring.set_events(OTHER_TOOL, 0)
        sys.monitoring.free_tool_id(OTHER_TOOL)
        assert _linecov.first_sight_check(other) is None
        assert _linecov.stats()["errors"] == 0, _linecov.stats()
        """
    )


def test_lines_are_the_same_with_and_without_the_port() -> None:
    """Copy A is set up by CPython and copy B by the port. Each run records the same lines for both, in the window
    and outside it: the first run, after re-arming, while another tool has LINE events on both (CPython then
    takes the port's set-up over) and after that tool leaves.
    """
    _run_isolated(
        """
        start()
        assert _linecov.set_first_sight(False) is False
        path_a, code_a, n_a, ns_a = load("a")
        assert _linecov.set_first_sight(True) is True
        # The self-check sends the first 64 code objects through CPython: a module of 80 functions uses them up.
        warm_up = compile("".join("def w%d():\\n    return %d\\n" % (k, k) for k in range(80)), ROOT + "/w.py", "exec")
        native_lines.instrument(warm_up, ROOT + "/w.py")
        before = first_sight_stats()
        assert before["first_sight_checked"] == 64 and before["first_sight_ported"] == 17, before
        path_b, code_b, n_b, ns_b = load("b")
        after = first_sight_stats()
        ported = after["first_sight_ported"] - before["first_sight_ported"]
        checked = after["first_sight_checked"] - before["first_sight_checked"]
        assert n_a == n_b and ported + checked == n_b and checked <= 1, (n_a, n_b, before, after)
        init_a, init_b = shared_lines("init", path_a), shared_lines("init", path_b)
        assert init_a == init_b and init_a, (sorted(init_a), sorted(init_b))

        def same_lines(label):
            (results_a, results_b), lines = run_in_window(ns_a, ns_b)
            assert results_a == results_b, label
            assert lines[path_a] == lines[path_b], "%s: missing %s, extra %s" % (
                label, sorted(lines[path_a] - lines[path_b]), sorted(lines[path_b] - lines[path_a])
            )
            assert len(lines[path_a]) > 150, (label, len(lines[path_a]))

        same_lines("first run")
        same_lines("again")

        seen = {path_a: set(), path_b: set()}

        def on_line(code, line):
            if code.co_filename in seen:
                seen[code.co_filename].add((code.co_qualname, line))

        events = sys.monitoring.events
        sys.monitoring.use_tool_id(OTHER_TOOL, "other")
        sys.monitoring.register_callback(OTHER_TOOL, events.LINE, on_line)
        trees = code_tree(code_a) + code_tree(code_b)
        for c in trees:
            sys.monitoring.set_local_events(OTHER_TOOL, c, events.LINE)
        same_lines("another tool")
        assert seen[path_a] == seen[path_b] and len(seen[path_a]) > 150, (len(seen[path_a]), len(seen[path_b]))
        for c in trees:
            sys.monitoring.set_local_events(OTHER_TOOL, c, 0)
        sys.monitoring.register_callback(OTHER_TOOL, events.LINE, None)
        sys.monitoring.free_tool_id(OTHER_TOOL)
        same_lines("the other tool gone")

        stats = _linecov.stats()
        assert stats["first_sight"] == 1 and "first_sight_failure" not in stats, stats
        assert stats["errors"] == 0, stats
        """
    )


def test_a_difference_turns_the_port_off() -> None:
    """With a wrong inline cache table the port builds line data CPython would not. The self-check finds it on the
    first code object it compares and turns the port off before the port sets anything up, so the lines recorded
    are those CPython's set-up gives.
    """
    _run_isolated(
        """
        kinds, cache_entries = native_lines._block_tables()
        native_lines._block_tables = lambda: (kinds, bytes(len(cache_entries)))
        start()
        assert native_lines.self_tests()["first_sight"] == "on", native_lines.self_tests()
        path_b, code_b, n_b, ns_b = load("b")
        stats = first_sight_stats()
        assert stats["first_sight"] == 0 and stats["first_sight_ported"] == 0, stats
        assert stats.get("first_sight_failure"), stats
        assert native_lines.self_tests()["first_sight"].startswith("stopped: "), native_lines.self_tests()
        path_a, code_a, n_a, ns_a = load("a")
        assert first_sight_stats()["first_sight_ported"] == 0, first_sight_stats()
        (results_a, results_b), lines = run_in_window(ns_a, ns_b)
        assert results_a == results_b
        assert lines[path_a] == lines[path_b] and len(lines[path_a]) > 150, (lines[path_a] ^ lines[path_b])
        """
    )


def test_the_port_stays_off_when_switched_off() -> None:
    """_DD_COVERAGE_FIRST_SIGHT=false leaves every set-up to CPython."""
    _run_isolated(
        """
        start()
        assert native_lines.self_tests()["first_sight"] == "off", native_lines.self_tests()
        path_a, code_a, n_a, ns_a = load("a")
        stats = first_sight_stats()
        assert stats["first_sight_seen"] == 0 and stats["first_sight_ported"] == 0, stats
        (results,), lines = run_in_window(ns_a)
        assert len(lines[path_a]) > 150, len(lines[path_a])
        """,
        first_sight="false",
    )
