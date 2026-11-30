"""Fast paths of the native line collector on CPython 3.12+, each of which must give what the path it shortcuts
gives: the LINE callback for one active context, the file names the exec callback skips, and the import hooks'
path check answered by directory.
"""

import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


if sys.version_info < (3, 12):
    pytest.skip("native line coverage needs sys.monitoring", allow_module_level=True)
pytest.importorskip("ddtrace.internal.coverage._linecov")

SOURCE = '''
import types


def cond(c, a, b):
    x = a if c else b
    return x


def loop(xs):
    t = 0
    for v in xs:
        if v % 2:
            t += v
        else:
            t -= v
    return t


def comp(xs):
    return [v * 2 for v in xs if v], {v: v for v in xs}


def try_except(a):
    try:
        b = 1 / a
    except ZeroDivisionError:
        b = 0
    finally:
        b += 1
    return b


def generator(n):
    for i in range(n):
        yield i


@types.coroutine
def sleep0():
    yield


async def coro(n):
    t = 0
    for i in range(n):
        await sleep0()
        t += i
    return t


class Point:
    def __init__(self, x, y):
        self.x = x
        self.y = y

    def norm(self):
        return abs(self.x) + abs(self.y)


def matcher(v):
    match v:
        case 0:
            return "zero"
        case [x, *rest]:
            return "list"
        case {"k": k}:
            return "dict"
        case _:
            return "other"
'''

HARNESS = '''
import contextvars
import sys
import threading

from ddtrace.internal.coverage import _linecov
from ddtrace.internal.coverage import native_lines

TOOL = 5
ROOT = "/ddtrace-fast-path-test"
EVENTS = sys.monitoring.events
FAST = _linecov.line_event_one_context
FULL = _linecov.line_event


def long_source():
    """A function with lines past 256 and past what a context's first bitset holds."""
    lines = ["", "def long_function(a):", "    t = 0", "    if a:"]
    lines += ["        t += %d" % k for k in range(300)]
    lines += ["    else:", "        t = -1"]
    lines += [""] * 2000
    lines += ["    for i in range(a):", "        t += i", "    return t"]
    return "\\n".join(lines) + "\\n"


FULL_SOURCE = SOURCE + long_source()


def start():
    sys.monitoring.use_tool_id(TOOL, "test")
    assert native_lines.init(TOOL)
    native_lines.set_report_root(ROOT)


def use(callback):
    sys.monitoring.register_callback(TOOL, EVENTS.LINE, callback)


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
    r.append(ns["loop"]([1, 2, 3, 4]))
    r.append(ns["comp"]([0, 1, 2]))
    for a in (0, 2):
        r.append(ns["try_except"](a))
    r.append(list(ns["generator"](3)))
    r.append(drive(ns["coro"](3)))
    r.append(ns["Point"](3, -4).norm())
    for v in (0, [1, 2], {"k": 1}, "s"):
        r.append(ns["matcher"](v))
    r.append(ns["long_function"](3))
    r.append(ns["long_function"](0))
    return r


def load(name):
    """Compiles, instruments and runs a copy of the source as ROOT/name.py."""
    path = ROOT + "/" + name + ".py"
    code = compile(FULL_SOURCE, path, "exec", dont_inherit=True)
    native_lines.instrument(code, path)
    namespace = {"__name__": name}
    exec(code, namespace)
    return path, namespace


def line_set(bitmap):
    if bitmap is None:
        return set()
    return {i * 8 + b for i, byte in enumerate(bitmap) for b in range(8) if byte & (0x80 >> b)}


def in_window(run):
    """Runs run() in one new window; returns its result and the window's lines by path."""
    window = native_lines.new_context()
    previous = window.enter()
    try:
        result = run()
    finally:
        window.exit(previous)
    return result, {path: line_set(bitmap) for path, bitmap in window.covered().items()}


def shared_lines(part, path):
    return line_set(dict(_linecov.shared()[part]).get(path[len(ROOT):]))


def assert_same(label, lines_a, lines_b, least=300):
    assert lines_a == lines_b, "%s: missing %s, extra %s" % (label, sorted(lines_a - lines_b), sorted(lines_b - lines_a))
    assert len(lines_a) >= least, (label, len(lines_a))
'''


def _run_isolated(script: str) -> None:
    # A subprocess: the collector registers a sys.monitoring tool and process-wide state.
    source = "SOURCE = %r\n" % SOURCE + HARNESS + textwrap.dedent(script)
    result = subprocess.run(
        [sys.executable, "-c", source],
        env={**os.environ, "_DD_COVERAGE_NATIVE_LINES": "true"},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_one_context_callback_records_what_the_full_callback_records() -> None:
    """Copies of the same source run under the LINE callback for one context taking lines and under the full
    callback record the same lines: on first sight and after re-arming, at import, in a copied context, on a thread
    that runs for no window, while two windows are active on two threads, where the fast callback hands every event
    to the full one, and in a window nested over another, with and without a thread running for the outer one.
    """
    _run_isolated(
        """
        start()
        use(FAST)
        path_a, ns_a = load("a")
        use(FULL)
        path_b, ns_b = load("b")
        assert_same("import", shared_lines("init", path_a), shared_lines("init", path_b), least=5)

        for label, first, second in (("first sight", FAST, FULL), ("re-armed", FULL, FAST), ("again", FAST, FAST)):
            use(first)
            results_a, lines_a = in_window(lambda: calls(ns_a))
            use(second)
            results_b, lines_b = in_window(lambda: calls(ns_b))
            assert results_a == results_b, label
            assert_same(label, lines_a[path_a], lines_b[path_b])
            assert path_b not in lines_a and path_a not in lines_b, label

        for label, callback in (("copied context, fast", FAST), ("copied context, full", FULL)):
            use(callback)
            _, lines = in_window(lambda: contextvars.copy_context().run(calls, ns_a))
            assert_same(label, lines[path_a], lines_b[path_b])

        # Without the threading patches the coverage install adds, a thread runs for no window: its lines are unowned.
        use(FAST)
        path_c, ns_c = load("c")
        path_d, ns_d = load("d")
        for path, ns, callback in ((path_c, ns_c, FAST), (path_d, ns_d, FULL)):
            use(callback)
            go = threading.Event()
            thread = threading.Thread(target=lambda: (go.wait(10), calls(ns)))
            thread.start()
            _, lines = in_window(lambda: (go.set(), thread.join()))
            assert path not in lines, (path, sorted(lines))
        assert_same("unowned", shared_lines("unowned", path_c), shared_lines("unowned", path_d))

        # Two windows at once, each on its own thread.
        use(FAST)
        path_e, ns_e = load("e")
        path_f, ns_f = load("f")
        both_in, both_done = threading.Barrier(2), threading.Barrier(2)
        found = {}

        def run(name, ns):
            def body():
                both_in.wait(10)
                r = calls(ns)
                both_done.wait(10)
                return r
            found[name] = in_window(body)

        threads = [threading.Thread(target=run, args=("e", ns_e)), threading.Thread(target=run, args=("f", ns_f))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        (results_e, lines_e), (results_f, lines_f) = found["e"], found["f"]
        assert results_e == results_f == results_b
        assert set(lines_e) == {path_e} and set(lines_f) == {path_f}, (sorted(lines_e), sorted(lines_f))
        assert_same("two windows", lines_e[path_e], lines_b[path_b])
        assert_same("two windows", lines_f[path_f], lines_b[path_b])

        # A window opened over another on the same thread suspends the outer one, as an execution's window does
        # inside its test's window. The fast callback takes those events: it hands over only the first line of
        # each file, which allocates the inner window's bitmap. A thread that runs for the suspended window
        # meanwhile keeps its lines armed, so the fast callback hands all of them over.
        path_g, ns_g = load("g")
        path_h, ns_h = load("h")
        for label, callback, path, ns in (("nested, fast", FAST, path_g, ns_g), ("nested, full", FULL, path_h, ns_h)):
            use(callback)
            outer = native_lines.new_context()
            outer_previous = outer.enter()
            try:
                for_outer = contextvars.copy_context()
                bails = _linecov.stats()["fast_callback_bails"]
                _, lines = in_window(lambda: calls(ns_a))
                taken = _linecov.stats()["fast_callback_bails"] - bails

                def run_for_outer():
                    thread = threading.Thread(target=for_outer.run, args=(calls, ns))
                    thread.start()
                    thread.join()

                _, inner_lines = in_window(run_for_outer)
            finally:
                outer.exit(outer_previous)
            outer_lines = {p: line_set(bitmap) for p, bitmap in outer.covered().items()}
            assert_same(label, lines[path_a], lines_b[path_b])
            if callback is FAST:
                assert taken <= len(lines), (label, taken, _linecov.stats())
            assert path not in inner_lines, (label, sorted(inner_lines))
            assert set(outer_lines) == {path}, (label, sorted(outer_lines))
            assert_same(label + ", thread for the outer window", outer_lines[path], lines_b[path_b])

        stats = _linecov.stats()
        assert stats["errors"] == 0 and stats["fast_callback_bails"] > 0, stats
        """
    )


def test_exec_callback_skips_the_files_it_is_told_to_skip() -> None:
    """The exec wrapper does not call the exec callback for code of a file in the skip set, reads the set as it is
    when exec() runs, and calls it again for every file once the set is removed.
    """
    _run_isolated(
        """
        import builtins

        builtins.exec = _linecov.wrap_exec(builtins.exec)
        seen = []
        _linecov.set_exec_callback(seen.append)
        skipped = compile("x = 1", "/nonexistent/skipped.py", "exec")
        kept = compile("y = 2", "/nonexistent/kept.py", "exec")
        names = {"/nonexistent/skipped.py"}
        _linecov.set_exec_skip(names)
        exec(skipped)
        exec(kept)
        assert seen == [kept], seen
        assert _linecov.stats()["exec_skipped"] == 1, _linecov.stats()
        names.add("/nonexistent/kept.py")
        exec(kept)
        assert seen == [kept], seen
        assert _linecov.stats()["exec_skipped"] == 2, _linecov.stats()
        _linecov.set_exec_skip(None)
        exec(skipped)
        exec(kept)
        assert seen == [kept, skipped, kept], seen
        for wrong in (["/nonexistent/skipped.py"], frozenset(names), "/nonexistent/skipped.py"):
            try:
                _linecov.set_exec_skip(wrong)
            except TypeError:
                pass
            else:
                raise AssertionError("set_exec_skip accepted %r" % (wrong,))
        exec(skipped)
        assert seen == [kept, skipped, kept, skipped], seen
        """
    )


def test_rejected_files_go_to_the_exec_skip_set(tmp_path) -> None:
    """A file the import hooks reject, and a module run from a file that is not Python source, join the set of
    names the exec wrapper skips; a file they instrument does not.
    """
    root = tmp_path / "repo"
    root.mkdir()
    (root / "inside.py").write_text("VALUE = 1\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "elsewhere.py").write_text("VALUE = 2\n")
    _run_isolated(
        f"""
        import os
        from pathlib import Path

        from ddtrace.internal.coverage.code import ModuleCodeCollector
        from ddtrace.testing.internal.tracer_api import coverage

        root = os.path.realpath({str(root)!r})
        outside = os.path.realpath({str(outside)!r})
        coverage.install_coverage(Path(root))
        assert coverage.native_line_coverage_enabled()
        collector = ModuleCodeCollector._instance
        sys.path[:0] = [root, outside]
        import inside
        import elsewhere

        skip = collector._exec_skip_files
        assert os.path.join(outside, "elsewhere.py") in skip, sorted(skip)
        assert os.path.join(root, "inside.py") not in skip, sorted(skip)
        template = compile("z = 3", os.path.join(root, "page.html"), "exec")
        exec(template, {{}})
        assert os.path.join(root, "page.html") in skip, sorted(skip)
        coverage.uninstall_coverage()
        """
    )


def test_directory_memo_gives_the_path_check_answer(tmp_path) -> None:
    """The import hooks' path check, answered once per directory, gives what the check gives for each path: under
    and beside the include root, in site-packages, on a root itself, and with exclude roots that are a directory
    and a file.
    """
    root = tmp_path / "repo"
    root.mkdir()
    _run_isolated(
        f"""
        import os
        from pathlib import Path
        import random

        from ddtrace.internal.coverage.code import ModuleCodeCollector
        from ddtrace.testing.internal.tracer_api import coverage

        root = os.path.realpath({str(root)!r})
        coverage.install_coverage(Path(root))
        collector = ModuleCodeCollector._instance
        assert native_lines._hook_memo_requested

        def paths():
            names = ["a.py", "b.py", "site-packages", "dist-packages", "conftest.py", "skip.py", "x"]
            directories = [
                root,
                root + "/pkg",
                root + "/pkg/sub",
                root + "/excluded",
                root + "/excluded/deeper",
                root + "/.venv/lib/python3.12/site-packages",
                root + "/.venv/lib/python3.12/site-packages/pkg",
                root + "/dist-packages/pkg",
                root + "x",
                os.path.dirname(root),
                os.path.dirname(os.__file__),
                "",
            ]
            found = [d + "/" + n for d in directories for n in names]
            found += [str(p) for p in collector._include_paths + collector._exclude_paths]
            return found

        def check(label):
            all_paths = paths()
            for order in range(3):
                collector._directory_decisions.clear()
                random.Random(order).shuffle(all_paths)
                for path in all_paths + all_paths:
                    memo, plain = collector._is_instrumentable_file(path), collector._check_instrumentable_file(path)
                    assert memo == plain, (label, path, memo, plain)
            assert collector._directory_decisions, label

        check("installed")
        assert collector._is_instrumentable_file(root + "/pkg/a.py")
        assert not collector._is_instrumentable_file(root + "/.venv/lib/python3.12/site-packages/pkg/a.py")
        assert not collector._is_instrumentable_file(root + "x/a.py")

        # Exclude roots that are directories and a file, with the root strings in step, as install() keeps them.
        collector._exclude_paths += [Path(root + "/excluded"), Path(root + "/pkg/skip.py"), Path(root + "/pkg/sub")]
        collector._root_strings = frozenset(str(p) for p in collector._include_paths + collector._exclude_paths)
        check("exclude roots")
        assert not collector._is_instrumentable_file(root + "/pkg/skip.py")
        assert collector._is_instrumentable_file(root + "/pkg/a.py")
        assert not collector._is_instrumentable_file(root + "/excluded/deeper/a.py")
        coverage.uninstall_coverage()
        """
    )
