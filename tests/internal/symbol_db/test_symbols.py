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
from ddtrace.internal.symbol_db.symbols import get_fields


@pytest.fixture(autouse=True, scope="function")
def pid_file_teardown():
    from ddtrace.internal.ipc import SharedStringFile
    from ddtrace.internal.symbol_db.remoteconfig import shared_pid_file

    yield

    shared_pid_file.clear()
    # pytest.mark.subprocess tests run their body in a child process, where
    # shared_pid_file is keyed by os.getppid() -- i.e. this worker's own pid, not
    # its ppid used above. Clear that file too, or pids leak across subprocess
    # tests scheduled on the same pytest-xdist worker.
    SharedStringFile(f"{os.getpid()}-symdb-pids").clear()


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
    module.Sym = Sym  # type: ignore[attr-defined]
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
        "return_type": "typing.Generator[int, NoneType, NoneType]",
        "function_type": "generator",
    }
    gen_line = Sym.gen.__code__.co_firstlineno + 1  # type: ignore[attr-defined]
    assert gen_scope.symbols == [
        Symbol(symbol_type=SymbolType.ARG, name="n", line=gen_line, type="int"),
        Symbol(symbol_type=SymbolType.ARG, name="_untyped", line=gen_line, type=None),
    ]

    assert next(_ for _ in class_scope.scopes if _.name == "foo").language_specifics == {"method_type": "property"}

    assert next(_ for _ in class_scope.scopes if _.name == "bar").language_specifics == {"method_type": "class"}

    assert next(_ for _ in class_scope.scopes if _.name == "me").language_specifics == {"return_type": "Sym"}


def test_symbols_decorators():
    """Test that we get the undecorated functions from a module scope."""

    def deco(f):
        return f

    @deco
    def foo():
        pass

    module = ModuleType("test")
    module.foo = foo  # type: ignore[attr-defined]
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
    module.deco = deco  # type: ignore[attr-defined]
    module.foo = foo  # type: ignore[attr-defined]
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

        # Uninstalling discards what is pending, and leaves the debouncer dormant rather than stopped.
        with mock.patch.object(ScopeContext, "upload") as upload:
            SymbolDatabaseUploader.uninstall()
        upload.assert_not_called()
        assert uploader._context._closed and len(uploader._context) == 0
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
        return json.loads(gzip.decompress(body[start : start + size]).decode("utf-8"))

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
    from ddtrace.internal.ipc import SharedStringFile
    from ddtrace.internal.symbol_db import remoteconfig

    # Sibling pytest-xdist workers share the controller-keyed pid file and clear
    # it on teardown, so this test asserts on a file that no other worker touches.
    pid_file = SharedStringFile(f"{os.getpid()}-symdb-pids-uploader-slot")
    pid_file.clear()

    with (
        mock.patch.object(remoteconfig, "shared_pid_file", pid_file),
        mock.patch.object(remoteconfig, "get_generation", return_value=1),
        mock.patch.object(remoteconfig, "get_ancestor_runtime_id", return_value="parent-runtime-id"),
        mock.patch.object(remoteconfig.SymbolDatabaseUploader, "is_installed", return_value=False),
        mock.patch.object(remoteconfig.remoteconfig_poller, "unregister_callback"),
        mock.patch.object(remoteconfig.remoteconfig_poller, "disable_product"),
    ):
        with (
            mock.patch.object(remoteconfig.os, "getpid", return_value=200),
            mock.patch.object(remoteconfig.os, "getppid", return_value=100),
            mock.patch.object(remoteconfig, "has_forked", return_value=True),
        ):
            remoteconfig._rc_callback([])

        assert pid_file.peekall() == []

        with (
            mock.patch.object(remoteconfig.os, "getpid", return_value=201),
            mock.patch.object(remoteconfig.os, "getppid", return_value=100),
            mock.patch.object(remoteconfig, "has_forked", return_value=False),
        ):
            remoteconfig._rc_callback([])

        assert pid_file.peekall() == ["201"]

    pid_file.clear()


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


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.subprocess(
    ddtrace_run=True,
    env=dict(DD_SYMBOL_DATABASE_INCLUDES="tests.submod.stuff"),
    err=None,
    timeout=60,
)
def test_symbols_disabled_fork_child_does_not_upload():
    """A fork child that the uploader gate rejects must not upload anything,
    including the scopes it collected between the fork and the moment the gate
    ran. In a real child that window lasts until the RC subscriber delivers its
    first snapshot.

    Only the first child is allowed to upload.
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

        # Flush what the parent collected on installation, so that the children
        # only have what they collect themselves.
        context = t.cast(SymbolDatabaseUploader, SymbolDatabaseUploader._instance)._context
        context.upload()
        del uploaded[:]

        children = []
        for _ in range(NUM_WORKERS):
            r, w = os.pipe()
            if not (pid := os.fork()):
                os.close(r)
                try:
                    # The worker imports application code before its first RC
                    # snapshot arrives.
                    import tests.submod.stuff  # noqa

                    _rc_callback(upload_payload)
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

    # The first child uploads what it imported, exactly once; the others upload
    # nothing at all.
    assert results[0].count("tests.submod.stuff") == 1, results
    assert results[1:] == [[]] * (NUM_WORKERS - 1), f"only the first fork child should upload: {results}"


def test_symbols_stale_pid_file_does_not_disable_root_process():
    """PIDs left in the shared file by a previous run must not disable Symbol DB
    in a fresh root process. Nothing removes the file, and its name comes from
    the parent PID, which is usually 1 in a container, so a restarted
    application finds the PIDs of its previous incarnation.
    """
    from ddtrace.internal.ipc import SharedStringFile
    from ddtrace.internal.remoteconfig import ConfigMetadata
    from ddtrace.internal.remoteconfig import Payload
    from ddtrace.internal.symbol_db import remoteconfig

    pid_file = SharedStringFile(f"{os.getpid()}-symdb-pids-stale")
    pid_file.clear()
    # Root process and first worker of the previous run. Use the PIDs of
    # processes that have exited and been reaped.
    for _ in range(2):
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait()
        pid_file.put(str(process.pid))

    upload_payload = [Payload(ConfigMetadata("test", "symdb", "hash", 0, 0), "test", {"upload_symbols": True})]

    try:
        with (
            mock.patch.object(remoteconfig, "shared_pid_file", pid_file),
            mock.patch.object(remoteconfig, "get_generation", return_value=0),
            mock.patch.object(remoteconfig, "get_ancestor_runtime_id", return_value=None),
            mock.patch.object(remoteconfig, "has_forked", return_value=False),
            mock.patch.object(remoteconfig.os, "getpid", return_value=400),
            mock.patch.object(remoteconfig.os, "getppid", return_value=1),
            mock.patch.object(remoteconfig.SymbolDatabaseUploader, "is_installed", return_value=False),
            mock.patch.object(remoteconfig.SymbolDatabaseUploader, "install") as mock_install,
            mock.patch.object(remoteconfig.remoteconfig_poller, "unregister_callback"),
            mock.patch.object(remoteconfig.remoteconfig_poller, "disable_product") as mock_disable,
        ):
            remoteconfig._rc_callback(upload_payload)

        mock_disable.assert_not_called()
        mock_install.assert_called_once()
    finally:
        pid_file.clear()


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


def test_symbols_is_alive():
    from ddtrace.internal.symbol_db.remoteconfig import _is_alive

    assert _is_alive(str(os.getpid()))

    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    assert not _is_alive(str(process.pid))

    assert not _is_alive("not-a-pid")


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
