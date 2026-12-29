from __future__ import annotations

import _thread
import glob
import os
import pickle
import sys
import threading
import time
from typing import Callable
from typing import Optional
from typing import Union
from typing import cast
from unittest import mock
import uuid

import pytest

from ddtrace import ext
from ddtrace._trace.span import Span
from ddtrace._trace.tracer import Tracer
from ddtrace.internal.datadog.profiling import ddup
from ddtrace.profiling.collector._lock import _LockAllocatorWrapper as LockAllocatorWrapper
from ddtrace.profiling.collector._lock import _ProfiledLock
from ddtrace.profiling.collector.threading import ThreadingBoundedSemaphoreCollector
from ddtrace.profiling.collector.threading import ThreadingConditionCollector
from ddtrace.profiling.collector.threading import ThreadingLockCollector
from ddtrace.profiling.collector.threading import ThreadingRLockCollector
from ddtrace.profiling.collector.threading import ThreadingSemaphoreCollector
from tests.profiling.collector import pprof_utils
from tests.profiling.collector import test_collector
from tests.profiling.collector.lock.lock_test_common import assert_pep604_type_union_syntax
from tests.profiling.collector.lock_utils import LineNo
from tests.profiling.collector.lock_utils import get_lock_linenos
from tests.profiling.collector.lock_utils import init_linenos
from tests.profiling.collector.pprof_utils import pprof_pb2
from tests.profiling.collector.test_utils import init_ddup


PY_311_OR_ABOVE = sys.version_info[:2] >= (3, 11)

# threading.Lock and threading.RLock are factory functions that return _thread types.
# We reference the underlying _thread types directly to avoid creating instances at import time.
# threading.Semaphore, threading.BoundedSemaphore, and threading.Condition are Python classes, not factory functions.
LockTypeInst = Union[
    _thread.LockType, _thread.RLock, threading.Semaphore, threading.BoundedSemaphore, threading.Condition
]
LockTypeClass = type[LockTypeInst]

# type alias for collector instances
CollectorTypeInst = Union[
    ThreadingLockCollector,
    ThreadingRLockCollector,
    ThreadingSemaphoreCollector,
    ThreadingBoundedSemaphoreCollector,
    ThreadingConditionCollector,
]
CollectorTypeClass = type[CollectorTypeInst]


# Module-level globals for testing global lock profiling
_test_global_lock: LockTypeInst


class TestBar:
    pass


_test_global_bar_instance: TestBar

init_linenos(__file__)


# Helper classes for testing lock collector
class Foo:
    def __init__(self, lock_class: LockTypeClass) -> None:
        self.foo_lock: LockTypeInst = lock_class()  # !CREATE! foolock

    def foo(self) -> None:
        with self.foo_lock:  # !RELEASE! !ACQUIRE! foolock
            pass


class Bar:
    def __init__(self, lock_class: LockTypeClass) -> None:
        self.foo: Foo = Foo(lock_class)

    def bar(self) -> None:
        self.foo.foo()


@pytest.mark.parametrize(
    "collector_class,expected_repr",
    [
        (
            ThreadingLockCollector,
            "ThreadingLockCollector(status=<ServiceStatus.STOPPED: 'stopped'>, capture_pct=1.0, tracer=None)",
        ),
        (
            ThreadingRLockCollector,
            "ThreadingRLockCollector(status=<ServiceStatus.STOPPED: 'stopped'>, capture_pct=1.0, tracer=None)",
        ),
        (
            ThreadingSemaphoreCollector,
            "ThreadingSemaphoreCollector(status=<ServiceStatus.STOPPED: 'stopped'>, capture_pct=1.0, tracer=None)",
        ),
        (
            ThreadingBoundedSemaphoreCollector,
            "ThreadingBoundedSemaphoreCollector(status=<ServiceStatus.STOPPED: 'stopped'>, capture_pct=1.0, tracer=None)",  # noqa: E501
        ),
        (
            ThreadingConditionCollector,
            "ThreadingConditionCollector(status=<ServiceStatus.STOPPED: 'stopped'>, capture_pct=1.0, tracer=None)",
        ),
    ],
)
def test_collector_repr(
    collector_class: CollectorTypeClass,
    expected_repr: str,
) -> None:
    test_collector._test_repr(collector_class, expected_repr, module=threading)


@pytest.mark.parametrize(
    "collector_class,lock_class_name,expected_pattern",
    [
        (
            ThreadingLockCollector,
            "Lock",
            r"<_ProfiledLock\(<unlocked _thread\.lock object at 0x[0-9a-f]+>\) at test_threading\.py:{lineno}>",
        ),
        (
            ThreadingRLockCollector,
            "RLock",
            r"<_ProfiledLock\(<unlocked _thread\.RLock object owner=0 count=0 at 0x[0-9a-f]+>\) at test_threading\.py:{lineno}>",  # noqa: E501
        ),
        (
            ThreadingSemaphoreCollector,
            "Semaphore",
            # Multiple possible formats across Python versions:
            # 1. <unlocked _thread.Semaphore object owner=0 count=0 at 0x...> (pre-3.10)
            # 2. <threading.Semaphore object at 0x...> (3.10-3.12)
            # 3. <threading.Semaphore at 0x...: value=1> (3.13+)
            r"<_ProfiledLock\((<unlocked _thread\.Semaphore object owner=0 count=0 at 0x[0-9a-f]+>|<threading\.Semaphore( object)? at 0x[0-9a-f]+(: value=\d+)?>)\) at test_threading\.py:{lineno}>",  # noqa: E501
        ),
        (
            ThreadingBoundedSemaphoreCollector,
            "BoundedSemaphore",
            # Multiple possible formats across Python versions:
            # 1. <unlocked _thread.BoundedSemaphore object owner=0 count=0 at 0x...> (pre-3.10)
            # 2. <threading.BoundedSemaphore object at 0x...> (3.10-3.12)
            # 3. <threading.BoundedSemaphore at 0x...: value=1/1> (3.13+)
            r"<_ProfiledLock\((<unlocked _thread\.BoundedSemaphore object owner=0 count=0 at 0x[0-9a-f]+>|<threading\.BoundedSemaphore( object)? at 0x[0-9a-f]+(: value=\d+/\d+)?>)\) at test_threading\.py:{lineno}>",  # noqa: E501
        ),
    ],
)
def test_lock_repr(
    collector_class: CollectorTypeClass,
    lock_class_name: str,
    expected_pattern: str,
) -> None:
    """Test that __repr__ shows correct format with profiling info."""
    import re

    collector: CollectorTypeInst = collector_class(module=threading, capture_pct=100)
    collector.start()
    try:
        # Get the lock class from threading module AFTER patching
        lock_class: LockTypeClass = getattr(threading, lock_class_name)
        lock: LockTypeInst = lock_class()  # !CREATE! test_lock_repr
    finally:
        collector.stop()

    repr_str: str = repr(lock)
    linenos: LineNo = get_lock_linenos("test_lock_repr")
    pattern: str = expected_pattern.format(lineno=linenos.create)
    assert re.match(pattern, repr_str), f"repr {repr_str!r} didn't match pattern {pattern!r}"


def test_patch() -> None:
    lock = threading.Lock
    collector = ThreadingLockCollector(module=threading)
    collector.start()
    assert lock == collector._original_lock
    # After patching, threading.Lock is replaced with our wrapper
    # The old reference (lock) points to the original builtin Lock class
    assert lock != threading.Lock  # They're different after patching
    assert isinstance(threading.Lock, LockAllocatorWrapper)  # threading.Lock is now wrapped
    assert callable(threading.Lock)  # and it's callable
    collector.stop()
    # After stopping, everything is restored
    assert lock == threading.Lock
    assert collector._original_lock == threading.Lock


# Run in a subprocess: pops threading from sys.modules to simulate gevent's
# cleanup_loaded_modules(), which would corrupt ModuleWatchdog state in-process.
@pytest.mark.subprocess(err=lambda s: "re-applying lock profiling patches" in s)
def test_lock_patching_survives_module_reimport() -> None:
    """Test that lock patches are re-applied when threading is re-imported.

    This simulates what cleanup_loaded_modules() does when gevent is installed:
    it removes 'threading' from sys.modules, causing the next import to load a
    fresh, unpatched module. Without the fix, user code would get native locks.
    """
    import importlib
    import sys
    import threading

    from ddtrace.profiling.collector._lock import _LockAllocatorWrapper as LockAllocatorWrapper
    from ddtrace.profiling.collector._lock import _ProfiledLock
    from ddtrace.profiling.collector.threading import ThreadingLockCollector

    collector = ThreadingLockCollector(module=threading)
    collector.start()

    assert isinstance(threading.Lock, LockAllocatorWrapper)

    # Simulate cleanup_loaded_modules(): remove threading from sys.modules
    old_threading = sys.modules.pop("threading")
    # Re-import threading — this is what user code does after cloning
    new_threading = importlib.import_module("threading")
    assert new_threading is not old_threading, "Should be a different module object"

    # The fix: patches should have been re-applied to the new module
    assert isinstance(new_threading.Lock, LockAllocatorWrapper), (
        "Lock on re-imported threading module should be patched. "
        "This fails without the ModuleWatchdog re-import hook fix."
    )

    # User-created locks from the new module should be profiled
    lock = new_threading.Lock()
    assert isinstance(lock, _ProfiledLock), "Locks created from re-imported threading should be profiled"

    collector.stop()


# Run in a subprocess: pops threading from sys.modules to simulate gevent's
# cleanup_loaded_modules(), which would corrupt ModuleWatchdog state in-process.
@pytest.mark.subprocess(err=lambda s: "re-applying lock profiling patches" in s)
def test_lock_unpatch_after_module_reimport() -> None:
    """Test that stop/unpatch works correctly after module has been swapped."""
    import importlib
    import sys
    import threading

    from ddtrace.profiling.collector._lock import _LockAllocatorWrapper as LockAllocatorWrapper
    from ddtrace.profiling.collector.threading import ThreadingLockCollector

    collector = ThreadingLockCollector(module=threading)
    collector.start()
    assert isinstance(threading.Lock, LockAllocatorWrapper)

    # Simulate module swap
    sys.modules.pop("threading")
    new_threading = importlib.import_module("threading")
    assert isinstance(new_threading.Lock, LockAllocatorWrapper)

    # Stop should unpatch the current (new) module
    collector.stop()
    assert not isinstance(new_threading.Lock, LockAllocatorWrapper), (
        "After stop, the new threading module should be unpatched"
    )


@pytest.mark.parametrize(
    "collector_class,lock_name",
    [
        (ThreadingLockCollector, "Lock"),
        (ThreadingRLockCollector, "RLock"),
        (ThreadingSemaphoreCollector, "Semaphore"),
        (ThreadingBoundedSemaphoreCollector, "BoundedSemaphore"),
        (ThreadingConditionCollector, "Condition"),
    ],
)
def test_all_threading_collectors_survive_module_reimport(
    collector_class: CollectorTypeClass,
    lock_name: str,
) -> None:
    """Test that all threading lock collector types re-patch after module re-import."""
    import importlib

    collector_inst = collector_class(module=threading)
    collector_inst.start()

    assert isinstance(getattr(threading, lock_name), LockAllocatorWrapper)

    old_threading = sys.modules.pop("threading")
    try:
        new_threading = importlib.import_module("threading")
        assert isinstance(getattr(new_threading, lock_name), LockAllocatorWrapper), (
            f"{collector_class.__name__} should re-patch {lock_name} on the re-imported module"
        )
    finally:
        sys.modules["threading"] = old_threading
        collector_inst.stop()


@pytest.mark.subprocess()
def test_lock_patching_survives_simulated_gevent_monkey_patch() -> None:
    """Test that lock patches are re-applied after gevent-style in-place attribute replacement.

    Exercises the full _ensure_gevent_monkey_hook path by injecting a fake
    gevent.monkey into sys.modules before starting the collector, so the hook
    registration in _start_service wraps patch_all/patch_thread automatically.
    """
    import sys
    import threading
    import types

    from ddtrace.profiling.collector._lock import _LockAllocatorWrapper as LockAllocatorWrapper
    from ddtrace.profiling.collector._lock import _ProfiledLock
    from ddtrace.profiling.collector.threading import ThreadingLockCollector

    fake_lock_type = type("FakeLockType", (), {"acquire": lambda self: None, "release": lambda self: None})

    class _FakeGeventMonkey(types.ModuleType):
        def patch_all(self) -> None:
            setattr(threading, "Lock", fake_lock_type)

        def patch_thread(self) -> None:
            setattr(threading, "Lock", fake_lock_type)

        def is_module_patched(self, mod: str) -> bool:
            return False

    fake_monkey: _FakeGeventMonkey = _FakeGeventMonkey("gevent.monkey")

    sys.modules["gevent.monkey"] = fake_monkey

    collector = ThreadingLockCollector(module=threading)
    collector.start()
    assert isinstance(threading.Lock, LockAllocatorWrapper)

    fake_monkey.patch_all()

    assert isinstance(threading.Lock, LockAllocatorWrapper), (
        "Lock wrapper should be re-applied after gevent monkey-patching"
    )

    lock = threading.Lock()
    assert isinstance(lock, _ProfiledLock), "Locks created after re-patch should be profiled"

    collector.stop()


@pytest.mark.subprocess()
def test_lock_patching_survives_simulated_gevent_monkey_patch_thread() -> None:
    """Test that direct gevent.monkey.patch_thread() calls also trigger re-patching."""
    import sys
    import threading
    import types

    from ddtrace.profiling.collector._lock import _LockAllocatorWrapper as LockAllocatorWrapper
    from ddtrace.profiling.collector.threading import ThreadingLockCollector

    fake_lock_type = type("FakeLockType", (), {"acquire": lambda self: None, "release": lambda self: None})

    class _FakeGeventMonkey(types.ModuleType):
        def patch_all(self) -> None:
            pass

        def patch_thread(self) -> None:
            setattr(threading, "Lock", fake_lock_type)

        def is_module_patched(self, mod: str) -> bool:
            return False

    fake_monkey: _FakeGeventMonkey = _FakeGeventMonkey("gevent.monkey")

    sys.modules["gevent.monkey"] = fake_monkey

    collector = ThreadingLockCollector(module=threading)
    collector.start()
    assert isinstance(threading.Lock, LockAllocatorWrapper)

    fake_monkey.patch_thread()

    assert isinstance(threading.Lock, LockAllocatorWrapper), (
        "Lock wrapper should be re-applied after direct patch_thread() call"
    )

    collector.stop()


@pytest.mark.subprocess(err=lambda s: "re-applying lock profiling patches" in s)
def test_lock_patching_full_sequence_cleanup_reimport_gevent() -> None:
    """Test the full ddtrace-run + gevent worker sequence:
    1. Profiler patches threading.Lock (gevent hook also registered)
    2. cleanup_loaded_modules() removes threading from sys.modules
    3. threading is re-imported (ModuleWatchdog fires, re-patches)
    4. gevent.monkey.patch_all() overwrites the re-patched wrapper
    5. Our gevent hook fires, re-patches again
    """
    import importlib
    import sys
    import threading
    import types

    from ddtrace.profiling.collector._lock import _LockAllocatorWrapper as LockAllocatorWrapper
    from ddtrace.profiling.collector._lock import _ProfiledLock
    from ddtrace.profiling.collector.threading import ThreadingLockCollector

    fake_lock_type = type("GeventLockType", (), {"acquire": lambda self: None, "release": lambda self: None})

    class _FakeGeventMonkey(types.ModuleType):
        def patch_all(self) -> None:
            mod: Optional[types.ModuleType] = sys.modules.get("threading")
            if mod is not None:
                setattr(mod, "Lock", fake_lock_type)

        def patch_thread(self) -> None:
            pass

        def is_module_patched(self, mod: str) -> bool:
            return False

    fake_monkey: _FakeGeventMonkey = _FakeGeventMonkey("gevent.monkey")

    sys.modules["gevent.monkey"] = fake_monkey

    collector = ThreadingLockCollector(module=threading)
    collector.start()
    assert isinstance(threading.Lock, LockAllocatorWrapper)

    # Step 2: simulate cleanup_loaded_modules()
    sys.modules.pop("threading")

    # Step 3: re-import triggers ModuleWatchdog hook
    new_threading = importlib.import_module("threading")
    assert isinstance(new_threading.Lock, LockAllocatorWrapper), "Re-import should trigger re-patch"

    # Step 4+5: calling patch_all should overwrite then re-patch
    fake_monkey.patch_all()

    assert isinstance(new_threading.Lock, LockAllocatorWrapper), (
        "Lock wrapper should survive the full cleanup -> reimport -> gevent monkey-patch sequence"
    )

    lock = new_threading.Lock()
    assert isinstance(lock, _ProfiledLock), "Locks should be profiled after the full sequence"

    collector.stop()


@pytest.mark.subprocess()
def test_all_collectors_survive_simulated_gevent_monkey_patch() -> None:
    """Test that all lock collector types (Lock, RLock, Semaphore, etc.) re-patch after
    simulated gevent monkey-patching.
    """
    import sys
    import threading
    import types

    from ddtrace.profiling.collector._lock import _LockAllocatorWrapper as LockAllocatorWrapper
    from ddtrace.profiling.collector.threading import ThreadingBoundedSemaphoreCollector
    from ddtrace.profiling.collector.threading import ThreadingConditionCollector
    from ddtrace.profiling.collector.threading import ThreadingLockCollector
    from ddtrace.profiling.collector.threading import ThreadingRLockCollector
    from ddtrace.profiling.collector.threading import ThreadingSemaphoreCollector

    collector_pairs = [
        (ThreadingLockCollector, "Lock"),
        (ThreadingRLockCollector, "RLock"),
        (ThreadingSemaphoreCollector, "Semaphore"),
        (ThreadingBoundedSemaphoreCollector, "BoundedSemaphore"),
        (ThreadingConditionCollector, "Condition"),
    ]

    fake_types = {name: type("Fake" + name, (), {}) for _, name in collector_pairs}

    class _FakeGeventMonkey(types.ModuleType):
        def patch_all(self) -> None:
            for _, lock_name in collector_pairs:
                setattr(threading, lock_name, fake_types[lock_name])

        def patch_thread(self) -> None:
            pass

        def is_module_patched(self, mod: str) -> bool:
            return False

    fake_monkey: _FakeGeventMonkey = _FakeGeventMonkey("gevent.monkey")

    sys.modules["gevent.monkey"] = fake_monkey

    collectors = []
    for cls, _ in collector_pairs:
        c = cls(module=threading)
        c.start()
        collectors.append(c)

    for (_, lock_name), c in zip(collector_pairs, collectors):
        assert isinstance(getattr(threading, lock_name), LockAllocatorWrapper)

    fake_monkey.patch_all()

    for (_, lock_name), c in zip(collector_pairs, collectors):
        assert isinstance(getattr(threading, lock_name), LockAllocatorWrapper), (
            f"{type(c).__name__} should re-patch {lock_name} after gevent monkey-patching"
        )

    for c in collectors:
        c.stop()


@pytest.mark.skipif(not os.getenv("DD_PROFILE_TEST_GEVENT"), reason="gevent is not available")
@pytest.mark.subprocess()
def test_lock_patching_survives_real_gevent_monkey_patch() -> None:
    """Integration test: verify lock profiler survives real gevent.monkey.patch_all().

    Imports gevent.monkey before starting the collector so _ensure_gevent_monkey_hook
    finds it in sys.modules and wraps patch_all/patch_thread automatically.
    """
    import threading

    from gevent import monkey  # noqa: F811

    from ddtrace.profiling.collector._lock import _LockAllocatorWrapper as LockAllocatorWrapper
    from ddtrace.profiling.collector._lock import _ProfiledLock
    from ddtrace.profiling.collector.threading import ThreadingLockCollector

    collector = ThreadingLockCollector(module=threading)
    collector.start()
    assert isinstance(threading.Lock, LockAllocatorWrapper)

    monkey.patch_all()

    assert isinstance(threading.Lock, LockAllocatorWrapper), (
        "Lock wrapper should survive real gevent.monkey.patch_all()"
    )

    lock = threading.Lock()
    assert isinstance(lock, _ProfiledLock), "Locks should still be profiled after real gevent monkey-patching"

    collector.stop()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only works on linux")
@pytest.mark.subprocess(err=None)
# For macOS: Could print 'Error uploading' but okay to ignore since we are checking if native_id is set
def test_user_threads_have_native_id() -> None:
    from os import getpid
    from threading import Thread
    from threading import _MainThread  # type: ignore[attr-defined]
    from threading import current_thread
    from time import sleep
    from typing import Optional  # noqa: F401

    from ddtrace.profiling import profiler

    p = profiler.Profiler()
    p.start()

    main = current_thread()
    assert isinstance(main, _MainThread)
    # We expect the current thread to have the same ID as the PID
    assert main.native_id == getpid(), (main.native_id, getpid())

    t = Thread(target=lambda: None)
    t.start()

    for _ in range(10):
        try:
            # The TID should be higher than the PID, but not too high
            native_id: Optional[int] = t.native_id
            assert native_id is not None
            assert 0 < native_id - getpid() < 100, (native_id, getpid())
        except AttributeError:
            # The native_id attribute is set by the thread so we might have to
            # wait a bit for it to be set.
            sleep(0.1)
        else:
            break
    else:
        raise AssertionError("Thread.native_id not set")

    t.join()

    p.stop()


# This test has to be run in a subprocess because it calls gevent.monkey.patch_all()
# which affects the whole process.
@pytest.mark.skipif(not os.getenv("DD_PROFILE_TEST_GEVENT"), reason="gevent is not available")
@pytest.mark.subprocess(
    env=dict(DD_PROFILING_FILE_PATH=__file__),
)
def test_lock_gevent_tasks() -> None:
    from gevent import monkey

    monkey.patch_all()

    import glob
    import os
    import threading

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector.threading import ThreadingLockCollector
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.lock_utils import get_lock_linenos
    from tests.profiling.collector.lock_utils import init_linenos

    assert ddup.is_available, "ddup is not available"

    # Set up the ddup exporter
    test_name: str = "test_lock_gevent_tasks"
    pprof_prefix: str = "/tmp" + os.sep + test_name
    output_filename: str = pprof_prefix + "." + str(os.getpid())
    ddup.config(
        env="test",
        service=test_name,
        version="my_version",
        output_filename=pprof_prefix,
    )  # pyright: ignore[reportCallIssue]
    ddup.start()

    init_linenos(os.environ["DD_PROFILING_FILE_PATH"])

    def play_with_lock() -> None:
        lock: threading.Lock = threading.Lock()  # !CREATE! test_lock_gevent_tasks
        lock.acquire()  # !ACQUIRE! test_lock_gevent_tasks
        lock.release()  # !RELEASE! test_lock_gevent_tasks

    def validate_and_cleanup() -> None:
        ddup.upload()  # pyright: ignore[reportCallIssue]

        expected_filename: str = "test_threading.py"
        linenos: LineNo = get_lock_linenos(test_name)

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(  # pyright: ignore[reportInvalidTypeForm]
            output_filename
        )
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name="play_with_lock",
                    filename=expected_filename,
                    linenos=linenos,
                    lock_name="lock",
                    task_id=t.ident,
                    task_name="foobar",
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name="play_with_lock",
                    filename=expected_filename,
                    linenos=linenos,
                    lock_name="lock",
                    task_id=t.ident,
                    task_name="foobar",
                ),
            ],
        )

        for f in glob.glob(pprof_prefix + ".*"):
            try:
                os.remove(f)
            except Exception as e:
                print(f"Error removing file: {e}")

    with ThreadingLockCollector(module=threading, capture_pct=100):
        t: threading.Thread = threading.Thread(name="foobar", target=play_with_lock)
        t.start()
        t.join()

    validate_and_cleanup()


# This test has to be run in a subprocess because it calls gevent.monkey.patch_all()
# which affects the whole process.
@pytest.mark.skipif(not os.getenv("DD_PROFILE_TEST_GEVENT"), reason="gevent is not available")
@pytest.mark.subprocess(
    env=dict(DD_PROFILING_FILE_PATH=__file__),
)
def test_rlock_gevent_tasks() -> None:
    from gevent import monkey

    monkey.patch_all()

    import glob
    import os
    import threading

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector.threading import ThreadingRLockCollector
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.lock_utils import get_lock_linenos
    from tests.profiling.collector.lock_utils import init_linenos

    assert ddup.is_available, "ddup is not available"

    # Set up the ddup exporter
    test_name: str = "test_rlock_gevent_tasks"
    pprof_prefix: str = "/tmp" + os.sep + test_name
    output_filename: str = pprof_prefix + "." + str(os.getpid())
    ddup.config(
        env="test",
        service=test_name,
        version="my_version",
        output_filename=pprof_prefix,
    )  # pyright: ignore[reportCallIssue]
    ddup.start()

    init_linenos(os.environ["DD_PROFILING_FILE_PATH"])

    def play_with_lock() -> None:
        lock: threading.RLock = threading.RLock()  # !CREATE! test_rlock_gevent_tasks
        lock.acquire()  # !ACQUIRE! test_rlock_gevent_tasks
        lock.release()  # !RELEASE! test_rlock_gevent_tasks

    def validate_and_cleanup() -> None:
        ddup.upload()  # pyright: ignore[reportCallIssue]

        expected_filename: str = "test_threading.py"
        linenos: LineNo = get_lock_linenos(test_name)

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name="play_with_lock",
                    filename=expected_filename,
                    linenos=linenos,
                    lock_name="lock",
                    task_id=t.ident,
                    task_name="foobar",
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name="play_with_lock",
                    filename=expected_filename,
                    linenos=linenos,
                    lock_name="lock",
                    task_id=t.ident,
                    task_name="foobar",
                ),
            ],
        )

        for f in glob.glob(pprof_prefix + ".*"):
            try:
                os.remove(f)
            except Exception as e:
                print(f"Error removing file: {e}")

    with ThreadingRLockCollector(module=threading, capture_pct=100):
        t: threading.Thread = threading.Thread(name="foobar", target=play_with_lock)
        t.start()
        t.join()

    validate_and_cleanup()


@pytest.mark.subprocess(env=dict(DD_PROFILING_ENABLE_ASSERTS="true"))
def test_assertion_error_raised_with_enable_asserts() -> None:
    """Ensure that AssertionError is propagated when config.enable_asserts=True."""
    import threading
    from unittest import mock

    import pytest

    from ddtrace.profiling.collector.threading import ThreadingLockCollector
    from tests.profiling.collector.test_utils import init_ddup

    init_ddup("test_asserts")

    with ThreadingLockCollector(module=threading, capture_pct=100):
        lock = threading.Lock()

        # Patch _update_name to raise AssertionError
        lock._update_name = mock.Mock(side_effect=AssertionError("test: unexpected frame in stack"))  # type: ignore[attr-defined]

        with pytest.raises(AssertionError):
            # AssertionError should be propagated when enable_asserts=True
            lock.acquire()


@pytest.mark.subprocess(env=dict(DD_PROFILING_ENABLE_ASSERTS="true"))
def test_acquire_after_stop_with_outstanding_sample_skips_asserts() -> None:
    import threading

    from ddtrace.profiling.collector.threading import ThreadingRLockCollector
    from tests.profiling.collector.test_utils import init_ddup

    init_ddup("test_acquire_after_stop_with_outstanding_sample_skips_asserts")

    with ThreadingRLockCollector(module=threading, capture_pct=100):
        lock: threading.RLock = threading.RLock()
        lock.acquire()

    # acquired_time is still set from the sampled acquire; this must not raise.
    lock.acquire()
    lock.release()
    lock.release()


@pytest.mark.subprocess(env=dict(DD_PROFILING_ENABLE_ASSERTS="true"), timeout=30)
def test_internal_lock_skips_asserts() -> None:
    """Ensure internal locks don't trigger assert failures when asserts are enabled."""
    import threading

    from ddtrace.profiling.collector.threading import ThreadingConditionCollector
    from ddtrace.profiling.collector.threading import ThreadingLockCollector
    from tests.profiling.collector.test_utils import init_ddup

    init_ddup("test_internal_lock_skips_asserts")

    with (
        ThreadingLockCollector(module=threading, capture_pct=100),
        ThreadingConditionCollector(module=threading, capture_pct=100),
    ):
        cond = threading.Condition()
        # Acquire/release uses the internal lock created inside threading.py.
        error: list[BaseException] = []

        def _run() -> None:
            try:
                cond.acquire()
                cond.release()
            except BaseException as exc:
                error.append(exc)

        t = threading.Thread(target=_run, name="internal-lock-check")
        t.start()
        t.join(5.0)
        if t.is_alive():
            raise AssertionError(
                "internal lock acquisition hung; likely assert in _update_name with DD_PROFILING_ENABLE_ASSERTS"
            )
        if error:
            raise error[0]


@pytest.mark.subprocess(env=dict(DD_PROFILING_ENABLE_ASSERTS="false"))
def test_profiled_lock_ctor_handles_shallow_stack() -> None:
    """Test that _ProfiledLock.__init__ handles shallow stacks gracefully.

    Direct instantiation of _ProfiledLock creates a shallower stack than normal usage
    through the allocator wrapper, which can trigger ValueError from sys._getframe(3).
    """
    import threading

    from ddtrace.profiling import collector
    from ddtrace.profiling.collector._lock import _ProfiledLock
    from tests.profiling.collector.test_utils import init_ddup

    init_ddup("test_profiled_lock_ctor_shallow")

    # Direct instantiation creates shallow stack: only this function -> _ProfiledLock.__init__
    # Normal path: caller -> Lock() -> _LockAllocatorWrapper.__call__ -> _profiled_allocate_lock -> __init__
    real_lock = threading.Lock()
    capture_sampler = collector.CaptureSampler(capture_pct=100)

    # This should NOT crash even though sys._getframe(3) might fail in some contexts
    profiled_lock = _ProfiledLock(
        wrapped=real_lock,
        tracer=None,
        capture_sampler=capture_sampler,
    )

    # Lock should be functional regardless of init_location
    assert profiled_lock.acquire()
    profiled_lock.release()


@pytest.mark.subprocess(env=dict(DD_PROFILING_ENABLE_ASSERTS="false"))
def test_flush_sample_handles_shallow_stack() -> None:
    """Test that _flush_sample doesn't crash when call stack is too shallow.

    This can happen during atexit callbacks (e.g., Cassandra cluster shutdown).
    """
    import threading
    import time
    from typing import cast

    from ddtrace.profiling.collector._lock import _ProfiledLock
    from ddtrace.profiling.collector.threading import ThreadingLockCollector
    from tests.profiling.collector.test_utils import init_ddup

    init_ddup("test_flush_sample_shallow")

    # Create lock normally to get proper init_location
    with ThreadingLockCollector(module=threading, capture_pct=100):
        lock = threading.Lock()

    # Access the wrapped _ProfiledLock
    profiled_lock = cast(_ProfiledLock, lock)

    # Simulate acquired state
    profiled_lock.acquired_time = time.monotonic_ns()
    profiled_lock.name = "test_lock"

    # Direct call to _flush_sample creates shallow stack
    # Normal path: caller -> release -> _release -> _flush_sample (4 frames)
    # This path: test function -> _flush_sample (2 frames)
    # sys._getframe(3) in _flush_sample will fail, but should be caught
    start = time.monotonic_ns()
    end = time.monotonic_ns()

    # Should NOT crash
    profiled_lock._flush_sample(start, end, is_acquire=False)


@pytest.mark.subprocess(env=dict(DD_PROFILING_ENABLE_ASSERTS="false"))
def test_update_name_handles_shallow_stack() -> None:
    """Test that _update_name doesn't crash when call stack is too shallow.

    This can happen when _update_name is called from contexts with fewer than 4 frames.
    """
    import threading

    from ddtrace.profiling import collector
    from ddtrace.profiling.collector._lock import _ProfiledLock
    from tests.profiling.collector.test_utils import init_ddup

    init_ddup("test_update_name_shallow")

    # Create lock with direct instantiation (shallow stack)
    real_lock = threading.Lock()
    capture_sampler = collector.CaptureSampler(capture_pct=100)
    profiled_lock = _ProfiledLock(
        wrapped=real_lock,
        tracer=None,
        capture_sampler=capture_sampler,
    )

    assert profiled_lock.name is None

    # Direct call to _update_name creates shallow stack or wrong call pattern
    # Normal path: caller -> acquire -> _acquire -> _update_name (4+ frames with specific function names)
    # This path: test function -> _update_name (wrong pattern)
    # The assertion checks or sys._getframe(3) will fail, but should be caught
    profiled_lock._update_name()

    # Should not crash, name may or may not be set depending on stack depth
    # but we shouldn't assert a specific value


@pytest.mark.subprocess()
def test_acquire_from_destructor_during_frame_teardown() -> None:
    """Regression test for #21320: a profiled lock acquired while a C-called frame is torn down.

    When a Python function called from C returns, Python 3.12+ unlinks its frame before clearing
    its locals, leaving the C entry frame (with uninitialized fields) as the current frame. A lock
    acquired by a dying local's destructor, with no Python frame in between, must not read it.
    grpc.aio hits this when an _AioCall is deallocated as a coroutine driven by uvloop returns.
    """
    import threading
    from typing import Any
    from typing import cast

    from ddtrace.profiling.collector._lock import _ProfiledLock
    from ddtrace.profiling.collector.threading import ThreadingLockCollector
    from tests.profiling.collector.test_utils import init_ddup

    init_ddup("test_acquire_from_destructor_during_frame_teardown")

    def victim(lock: Any) -> None:
        # The finalizer calls the Cython lock's acquire from C, with no arguments and no Python frame.
        node = type("Node", (), {"__del__": staticmethod(lock.acquire)})()  # noqa: F841

    with ThreadingLockCollector(module=threading, capture_pct=100):
        for _ in range(100):
            lock = threading.Lock()
            # map calls victim from C, so node dies after victim's frame is unlinked.
            list(map(victim, [lock]))
            assert lock.locked()
            # The name comes from the nearest complete frame, this function's.
            assert cast(_ProfiledLock, lock).name == "lock"
            lock.release()


@pytest.mark.subprocess()
def test_acquire_without_python_frame_is_not_sampled() -> None:
    """A lock acquired by a thread with no Python frame is dropped, not exported without a stack."""
    import _thread
    import os
    import threading
    import time

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector.threading import ThreadingLockCollector
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.test_utils import init_ddup

    test_name = "test_acquire_without_python_frame_is_not_sampled"
    init_ddup(test_name)

    with ThreadingLockCollector(module=threading, capture_pct=100):
        lock = threading.Lock()
        # The new thread runs the Cython acquire directly, so it has no Python frame.
        _thread.start_new_thread(lock.acquire, ())
        deadline = time.monotonic() + 10
        while (not lock.locked() or _thread._count()) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert lock.locked() and not _thread._count()
        lock.release()

    ddup.upload()

    profile = pprof_utils.parse_newest_profile("/tmp/" + test_name + "." + str(os.getpid()))
    assert pprof_utils.get_samples_with_value_type(profile, "lock-release")
    assert not pprof_utils.get_samples_with_value_type(profile, "lock-acquire")


@pytest.mark.subprocess(env=dict(DD_PROFILING_ENABLE_ASSERTS="false"))
def test_all_exceptions_suppressed_by_default() -> None:
    """
    Ensure that exceptions are silently suppressed in the `_acquire` method
    when config.enable_asserts=False (default).
    """
    import threading
    from unittest import mock

    from ddtrace.profiling.collector.threading import ThreadingLockCollector
    from tests.profiling.collector.test_utils import init_ddup

    init_ddup("test_exceptions")

    with ThreadingLockCollector(module=threading, capture_pct=100):
        lock = threading.Lock()

        # Patch _update_name to raise AssertionError
        lock._update_name = mock.Mock(  # type: ignore[attr-defined]
            side_effect=AssertionError("Unexpected frame in stack: 'fubar'")
        )
        lock.acquire()
        lock.release()

        # Patch _update_name to raise RuntimeError
        lock._update_name = mock.Mock(side_effect=RuntimeError("Some profiling error"))  # type: ignore[attr-defined]
        lock.acquire()
        lock.release()

        # Patch _update_name to raise Exception
        lock._update_name = mock.Mock(side_effect=Exception("Wut happened?!?!"))  # type: ignore[attr-defined]
        lock.acquire()
        lock.release()


def test_flush_sample_uses_push_monotonic_ns() -> None:
    """Verify _flush_sample always uses push_monotonic_ns on all platforms.

    The clock mismatch between Python's time.monotonic_ns() and the C++ offset
    computation is fixed at the C++ layer (sample.cpp uses mach_absolute_time() on
    macOS to match Python's clock source), so no platform-specific workaround is
    needed here.
    """
    import threading
    import time
    from unittest import mock

    import ddtrace.profiling.collector._lock as _lock_module
    from ddtrace.profiling.collector.threading import ThreadingLockCollector
    from tests.profiling.collector.test_utils import init_ddup

    init_ddup("test_flush_sample_push_monotonic_ns")

    mock_handle: mock.MagicMock = mock.MagicMock()

    before: int = time.monotonic_ns()
    with (
        mock.patch.object(_lock_module, "ddup") as mock_ddup,
        ThreadingLockCollector(module=threading, capture_pct=100),
    ):
        mock_ddup.SampleHandle.return_value = mock_handle

        lock: threading.Lock = threading.Lock()
        lock.acquire()
        lock.release()
    after: int = time.monotonic_ns()

    assert not mock_handle.push_absolute_ns.called, "push_absolute_ns should not be called"
    assert mock_handle.push_monotonic_ns.called, "push_monotonic_ns should be called"
    for call in mock_handle.push_monotonic_ns.call_args_list:
        ts: int = call[0][0]
        assert isinstance(ts, int), f"Expected int timestamp, got {type(ts)}"
        assert before <= ts <= after, f"Expected monotonic timestamp in [{before}, {after}], got {ts}"


def test_flush_sample_never_passes_zero_to_push_monotonic_ns() -> None:
    """Verify _flush_sample never passes 0 to push_monotonic_ns.

    push_monotonic_ns returns False and skips the sample when given 0.
    time.monotonic_ns() returns ns since boot, so 0 is only possible at
    the exact instant of boot — never in practice, but guard it anyway.
    """
    import threading
    from unittest import mock

    import ddtrace.profiling.collector._lock as _lock_module
    from ddtrace.profiling.collector.threading import ThreadingLockCollector
    from tests.profiling.collector.test_utils import init_ddup

    init_ddup("test_flush_sample_zero_guard")

    mock_handle: mock.MagicMock = mock.MagicMock()

    with (
        mock.patch.object(_lock_module, "ddup") as mock_ddup,
        mock.patch.object(_lock_module, "time") as mock_time,
        ThreadingLockCollector(module=threading, capture_pct=100),
    ):
        mock_ddup.SampleHandle.return_value = mock_handle
        mock_time.monotonic_ns.return_value = 0

        lock: threading.Lock = threading.Lock()
        lock.acquire()
        lock.release()

    for call in mock_handle.push_monotonic_ns.call_args_list:
        ts: int = call[0][0]
        assert ts == 0, f"Expected 0 to be passed through to push_monotonic_ns (guard is in C++), got {ts}"


def test_semaphore_and_bounded_semaphore_collectors_coexist() -> None:
    """Test that Semaphore and BoundedSemaphore collectors can run simultaneously.

    Tests proper patching where inheritance is involved if both parent and child classes are patched,
    e.g. when BoundedSemaphore's c-tor calls Semaphore c-tor.
    We expect that the call to Semaphore c-tor goes to the unpatched version, and NOT our patched version.
    """
    init_ddup("test_semaphore_and_bounded_semaphore_collectors_coexist")

    # Both collectors active at the same time - this triggers the inheritance case
    with (
        ThreadingSemaphoreCollector(module=threading, capture_pct=100),
        ThreadingBoundedSemaphoreCollector(module=threading, capture_pct=100),
    ):
        sem = threading.Semaphore(2)
        sem.acquire()
        sem.release()

        bsem = threading.BoundedSemaphore(3)
        bsem.acquire()
        bsem.release()

        # If inheritance delegation failed, these attributes will be missing.
        wrapped_bsem = bsem.__wrapped__  # type: ignore[attr-defined]
        assert hasattr(wrapped_bsem, "_cond"), "BoundedSemaphore._cond not initialized (inheritance bug)"
        assert hasattr(wrapped_bsem, "_value"), "BoundedSemaphore._value not initialized (inheritance bug)"
        assert hasattr(wrapped_bsem, "_initial_value"), "BoundedSemaphore._initial_value not initialized"

        # Verify BoundedSemaphore behavior is preserved (i.e. it raises on over-release)
        bsem2 = threading.BoundedSemaphore(1)
        bsem2.acquire()
        bsem2.release()
        with pytest.raises(ValueError, match="Semaphore released too many times"):
            bsem2.release()


class LockCollectorTestBase:
    """Minimal base class providing ddup setup/teardown for lock collector tests.

    Subclasses must define:
    - collector_class: The collector class to use (e.g., ThreadingLockCollector)
    - lock_class: The lock class to use (e.g., threading.Lock)
    """

    @property
    def collector_class(self) -> CollectorTypeClass:
        raise NotImplementedError("Child classes must implement collector_class")

    @property
    def lock_class(self) -> LockTypeClass:
        raise NotImplementedError("Child classes must implement lock_class")

    # setup_method and teardown_method which will be called before and after
    # each test method, respectively, part of pytest api.
    def setup_method(self, method: Callable[..., None]) -> None:
        self.test_name: str = method.__qualname__ if PY_311_OR_ABOVE else method.__name__
        self.pprof_prefix: str = "/tmp" + os.sep + self.test_name
        # The output filename will be /tmp/method_name.<pid>.<counter>.
        # The counter number is incremented for each test case, as the tests are
        # all run in a single process and share the same exporter.
        self.output_filename: str = self.pprof_prefix + "." + str(os.getpid())

        # ddup is available when the native module is compiled
        assert ddup.is_available, "ddup is not available"
        ddup.config(
            env="test",
            service=self.test_name,
            version="my_version",
            output_filename=self.pprof_prefix,
        )  # pyright: ignore[reportCallIssue]
        ddup.start()

        # Clear any accumulated samples that have been created by other unrelated tests
        # and that may interfere with our tests.
        ddup.upload()

    def teardown_method(self) -> None:
        # Clear any accumulated samples that have not been uploaded and may interfere
        # with subsequent tests.
        ddup.upload()

        # might be unnecessary but this will ensure that the file is removed
        # after each successful test, and when a test fails it's easier to
        # pinpoint and debug.
        for f in glob.glob(self.output_filename + ".*"):
            try:
                os.remove(f)
            except Exception as e:
                print(f"Error removing file: {e}")

    @pytest.mark.skipif(sys.version_info < (3, 10), reason="PEP 604 type union syntax requires Python 3.10+")
    def test_pep604_type_union_syntax(self) -> None:
        """Test that PEP 604 type union syntax works with wrapped lock classes.

        Reproduces https://github.com/DataDog/dd-trace-py/issues/16375
        Skips when the lock is a factory function (e.g., threading.Lock) rather than a type.
        """
        with self.collector_class(module=threading, capture_pct=100):
            assert_pep604_type_union_syntax(self.lock_class)  # type: ignore[arg-type]


class TestGenericLockProfiling(LockCollectorTestBase):
    """Generic lock profiling tests that run once with threading.Lock.

    These tests verify the core profiling infrastructure which is shared across
    all lock types. Running them once with Lock is sufficient since:
    - All lock types use the same _ProfiledLock wrapper
    - The profiling logic (sampling, stack traces, ddup integration) is identical
    - Lock-type-specific behavior is tested in dedicated test classes
    """

    @property
    def collector_class(self) -> type[ThreadingLockCollector]:
        return ThreadingLockCollector

    @property
    def lock_class(self) -> type[threading.Lock]:
        return threading.Lock

    def test_wrapper(self) -> None:
        with self.collector_class(module=threading):

            class Foobar:
                def __init__(self, lock_class: LockTypeClass) -> None:
                    lock: LockTypeInst = lock_class()
                    assert lock.acquire()
                    lock.release()

            lock: LockTypeInst = self.lock_class()
            assert lock.acquire()
            lock.release()

            # Try this way too
            Foobar(self.lock_class)

    def _assert_pickle_roundtrip(self, obj: object, wrapped_type: type) -> Union[LockTypeClass, LockTypeInst]:
        """Helper to verify an object can be pickled and unwraps correctly."""
        assert isinstance(obj, wrapped_type)
        unpickled = pickle.loads(pickle.dumps(obj))
        assert not isinstance(unpickled, wrapped_type)
        return unpickled  # type: ignore[no-any-return]

    def test_lock_class_pickle(self) -> None:
        """Test that the wrapped lock class can be pickled (Python 3.14+ forkserver compat)."""
        with self.collector_class(module=threading, capture_pct=100):
            self._assert_pickle_roundtrip(self.lock_class, LockAllocatorWrapper)

    def test_lock_instance_pickle(self) -> None:
        """Test that profiled lock instances can be pickled (Python 3.14+ forkserver compat)."""
        with self.collector_class(module=threading, capture_pct=100):
            self._assert_pickle_roundtrip(self.lock_class(), _ProfiledLock)

    def test_lock_events(self) -> None:
        # The first argument is the recorder.Recorder which is used for the
        # v1 exporter. We don't need it for the v2 exporter.
        with self.collector_class(module=threading, capture_pct=100):
            lock: LockTypeInst = self.lock_class()  # !CREATE! test_lock_events
            lock.acquire()  # !ACQUIRE! test_lock_events
            lock.release()  # !RELEASE! test_lock_events
        # Calling upload will trigger the exporter to write to a file
        ddup.upload()

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        linenos: LineNo = get_lock_linenos("test_lock_events")
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos,
                    lock_name="lock",
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos,
                    lock_name="lock",
                ),
            ],
        )

    def test_lock_events_truncate_frames(self) -> None:
        """Ensure lock samples keep leaf callsite and use an omitted-frames root when truncated.

        This builds a call stack deeper than max frames, then verifies that for both
        lock-acquire and lock-release samples we can still find the expected callsite
        as the leaf frame, while the root frame is the synthetic
        "<N frame(s) omitted>" marker.
        """
        from ddtrace.internal.settings.profiling import config

        # Force a deeper stack than configured max frames so truncation always happens.
        recursion_depth = config.max_frames + 50

        def deep_lock_ops(depth: int, lock: LockTypeInst) -> None:
            if depth == 0:
                lock.acquire()  # !ACQUIRE! test_lock_events_truncate_frames
                lock.release()  # !RELEASE! test_lock_events_truncate_frames
                return
            deep_lock_ops(depth - 1, lock)

        with self.collector_class(module=threading, capture_pct=100):
            lock: LockTypeInst = self.lock_class()  # !CREATE! test_lock_events_truncate_frames
            deep_lock_ops(recursion_depth, lock)

        ddup.upload()

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        linenos: LineNo = get_lock_linenos("test_lock_events_truncate_frames")
        caller_name = deep_lock_ops.__qualname__ if PY_311_OR_ABOVE else deep_lock_ops.__name__

        def _assert_callsite_sample_is_truncated(sample_type: str, expected_line: int) -> None:
            samples = pprof_utils.get_samples_with_value_type(profile, sample_type)
            assert len(samples) > 0

            found_callsite_sample = False
            for sample_idx, sample in enumerate(samples):
                # Stack export allows one extra frame for the omitted-frames marker.
                assert len(sample.location_id) <= config.max_frames + 1, (
                    f"sample index={sample_idx} has too many locations: {len(sample.location_id)}"
                )

                leaf_location = pprof_utils.get_location_with_id(profile, sample.location_id[0])
                leaf_line = leaf_location.line[0]
                leaf_function = pprof_utils.get_function_with_id(profile, leaf_line.function_id)
                leaf_function_name = profile.string_table[leaf_function.name]
                if leaf_function_name == caller_name and leaf_line.line == expected_line:
                    found_callsite_sample = True

                    root_location = pprof_utils.get_location_with_id(profile, sample.location_id[-1])
                    root_line = root_location.line[0]
                    root_function = pprof_utils.get_function_with_id(profile, root_line.function_id)
                    root_function_name = profile.string_table[root_function.name]
                    assert root_function_name.startswith("<") and "omitted>" in root_function_name, (
                        f"expected {sample_type} callsite sample root frame to be omitted marker, got"
                        f" {root_function_name!r}"
                    )
                    break

            assert found_callsite_sample, f"expected to find {sample_type} callsite sample"

        _assert_callsite_sample_is_truncated("lock-acquire", linenos.acquire)
        _assert_callsite_sample_is_truncated("lock-release", linenos.release)

    def test_lock_acquire_events_class(self) -> None:
        # Store reference to class for later qualname access
        foobar_class: Optional[type] = None

        with self.collector_class(module=threading, capture_pct=100):
            lock_class: LockTypeClass = self.lock_class  # Capture for inner class

            class Foobar:
                def lockfunc(self) -> None:
                    lock: LockTypeInst = lock_class()  # !CREATE! test_lock_acquire_events_class
                    lock.acquire()  # !ACQUIRE! test_lock_acquire_events_class

            # Capture reference before context manager exits
            foobar_class = Foobar
            Foobar().lockfunc()

        ddup.upload()  # pyright: ignore[reportCallIssue]

        linenos: LineNo = get_lock_linenos("test_lock_acquire_events_class")

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        assert foobar_class is not None
        caller_name = foobar_class.lockfunc.__qualname__ if PY_311_OR_ABOVE else foobar_class.lockfunc.__name__
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=caller_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos,
                    lock_name="lock",
                ),
            ],
        )

    def test_lock_events_tracer(self, tracer: Tracer) -> None:
        tracer._endpoint_call_counter_span_processor.enable()
        resource: str = str(uuid.uuid4())
        span_type: str = ext.SpanTypes.WEB
        with self.collector_class(
            module=threading,
            tracer=tracer,
            capture_pct=100,
        ):
            lock1: LockTypeInst = self.lock_class()  # !CREATE! test_lock_events_tracer_1
            lock1.acquire()  # !ACQUIRE! test_lock_events_tracer_1
            with tracer.trace("test", resource=resource, span_type=span_type) as t:
                lock2: LockTypeInst = self.lock_class()  # !CREATE! test_lock_events_tracer_2
                lock2.acquire()  # !ACQUIRE! test_lock_events_tracer_2
                lock1.release()  # !RELEASE! test_lock_events_tracer_1
                span_id: int = t.span_id

            lock2.release()  # !RELEASE! test_lock_events_tracer_2
        ddup.upload(tracer=tracer)

        linenos1: LineNo = get_lock_linenos("test_lock_events_tracer_1")
        linenos2: LineNo = get_lock_linenos("test_lock_events_tracer_2")

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos1,
                    lock_name="lock1",
                ),
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos2,
                    lock_name="lock2",
                    span_id=span_id,
                    trace_endpoint=resource,
                    trace_type=span_type,
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos1,
                    lock_name="lock1",
                    span_id=span_id,
                    trace_endpoint=resource,
                    trace_type=span_type,
                ),
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos2,
                    lock_name="lock2",
                ),
            ],
        )

    def test_lock_events_tracer_non_web(self, tracer: Tracer) -> None:
        tracer._endpoint_call_counter_span_processor.enable()
        resource: str = str(uuid.uuid4())
        span_type: str = ext.SpanTypes.SQL
        with self.collector_class(
            module=threading,
            tracer=tracer,
            capture_pct=100,
        ):
            with tracer.trace("test", resource=resource, span_type=span_type) as t:
                lock2: LockTypeInst = self.lock_class()  # !CREATE! test_lock_events_tracer_non_web
                lock2.acquire()  # !ACQUIRE! test_lock_events_tracer_non_web
                span_id: int = t.span_id

            lock2.release()  # !RELEASE! test_lock_events_tracer_non_web
        ddup.upload(tracer=tracer)

        linenos2: LineNo = get_lock_linenos("test_lock_events_tracer_non_web")

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos2,
                    lock_name="lock2",
                    span_id=span_id,
                    # no trace endpoint for non-web spans
                    trace_type=span_type,
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos2,
                    lock_name="lock2",
                ),
            ],
        )

    def test_lock_events_tracer_late_finish(self, tracer: Tracer) -> None:
        tracer._endpoint_call_counter_span_processor.enable()
        resource: str = str(uuid.uuid4())
        span_type: str = ext.SpanTypes.WEB
        with self.collector_class(
            module=threading,
            tracer=tracer,
            capture_pct=100,
        ):
            lock1: LockTypeInst = self.lock_class()  # !CREATE! test_lock_events_tracer_late_finish_1
            lock1.acquire()  # !ACQUIRE! test_lock_events_tracer_late_finish_1
            span: Span = tracer.start_span(name="test", span_type=span_type)  # pyright: ignore[reportCallIssue]
            lock2: LockTypeInst = self.lock_class()  # !CREATE! test_lock_events_tracer_late_finish_2
            lock2.acquire()  # !ACQUIRE! test_lock_events_tracer_late_finish_2
            lock1.release()  # !RELEASE! test_lock_events_tracer_late_finish_1
            lock2.release()  # !RELEASE! test_lock_events_tracer_late_finish_2
        span.resource = resource
        span.finish()
        ddup.upload(tracer=tracer)

        linenos1: LineNo = get_lock_linenos("test_lock_events_tracer_late_finish_1")
        linenos2: LineNo = get_lock_linenos("test_lock_events_tracer_late_finish_2")

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos1,
                    lock_name="lock1",
                ),
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos2,
                    lock_name="lock2",
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos1,
                    lock_name="lock1",
                ),
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos2,
                    lock_name="lock2",
                ),
            ],
        )

    def test_resource_not_collected(self, tracer: Tracer) -> None:
        tracer._endpoint_call_counter_span_processor.enable()
        resource: str = str(uuid.uuid4())
        span_type: str = ext.SpanTypes.WEB
        with self.collector_class(
            module=threading,
            tracer=tracer,
            capture_pct=100,
        ):
            lock1: LockTypeInst = self.lock_class()  # !CREATE! test_resource_not_collected_1
            lock1.acquire()  # !ACQUIRE! test_resource_not_collected_1
            with tracer.trace("test", resource=resource, span_type=span_type) as t:
                lock2: LockTypeInst = self.lock_class()  # !CREATE! test_resource_not_collected_2
                lock2.acquire()  # !ACQUIRE! test_resource_not_collected_2
                lock1.release()  # !RELEASE! test_resource_not_collected_1
                span_id: int = t.span_id
            lock2.release()  # !RELEASE! test_resource_not_collected_2
        ddup.upload(tracer=tracer)

        linenos1: LineNo = get_lock_linenos("test_resource_not_collected_1")
        linenos2: LineNo = get_lock_linenos("test_resource_not_collected_2")

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos1,
                    lock_name="lock1",
                ),
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos2,
                    lock_name="lock2",
                    span_id=span_id,
                    trace_endpoint=None,
                    trace_type=span_type,
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos1,
                    lock_name="lock1",
                    span_id=span_id,
                    trace_endpoint=None,
                    trace_type=span_type,
                ),
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos2,
                    lock_name="lock2",
                ),
            ],
        )

    def test_lock_enter_exit_events(self) -> None:
        with self.collector_class(module=threading, capture_pct=100):
            th_lock: LockTypeInst = self.lock_class()  # !CREATE! test_lock_enter_exit_events
            with th_lock:  # !ACQUIRE! !RELEASE! test_lock_enter_exit_events
                pass

        ddup.upload()  # pyright: ignore[reportCallIssue]

        # for enter/exits, we need to update the lock_linenos for versions >= 3.10
        linenos: LineNo = get_lock_linenos("test_lock_enter_exit_events", with_stmt=True)

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos,
                    lock_name="th_lock",
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos,
                    lock_name="th_lock",
                ),
            ],
        )

    @pytest.mark.parametrize(
        "inspect_dir_enabled",
        [True, False],
    )
    def test_class_member_lock(self, inspect_dir_enabled: bool) -> None:
        with mock.patch(
            "ddtrace.internal.settings.profiling.config.lock.name_inspect_dir",
            inspect_dir_enabled,
        ):
            expected_lock_name: Optional[str] = "foo_lock" if inspect_dir_enabled else None

            with self.collector_class(module=threading, capture_pct=100):
                foobar: Foo = Foo(self.lock_class)
                foobar.foo()
                bar: Bar = Bar(self.lock_class)
                bar.bar()

            ddup.upload()  # pyright: ignore[reportCallIssue]

            linenos: LineNo = get_lock_linenos("foolock", with_stmt=True)
            profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
            acquire_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "lock-acquire")
            assert len(acquire_samples) >= 2, "Expected at least 2 lock-acquire samples"
            release_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "lock-release")
            assert len(release_samples) >= 2, "Expected at least 2 lock-release samples"

            caller_name = Foo.foo.__qualname__ if PY_311_OR_ABOVE else Foo.foo.__name__

            pprof_utils.assert_lock_events(
                profile,
                expected_acquire_events=[
                    pprof_utils.LockAcquireEvent(
                        caller_name=caller_name,
                        filename=os.path.basename(__file__),
                        linenos=linenos,
                        lock_name=expected_lock_name,
                    ),
                ],
                expected_release_events=[
                    pprof_utils.LockReleaseEvent(
                        caller_name=caller_name,
                        filename=os.path.basename(__file__),
                        linenos=linenos,
                        lock_name=expected_lock_name,
                    ),
                ],
            )

    # ---- _find_name safety and name-resolution tests ----
    #
    # _find_name runs while the profiled lock is held.  Every test below
    # holds the underlying lock via __wrapped__.acquire() to simulate
    # the state during _acquire, unless noted otherwise.

    def _find_holding_lock(self, lock: _ProfiledLock, var_dict: dict[str, object]) -> Optional[str]:
        """Call _find_name while the underlying lock is held, as _acquire does."""
        lock.__wrapped__.acquire()
        try:
            return lock._find_name(var_dict)
        finally:
            lock.__wrapped__.release()

    # -- Deadlock safety --

    def test_find_name_dict_property_not_invoked(self) -> None:
        """__dict__ as a property that acquires the same lock must not be invoked."""
        property_called: bool = False

        class DictProperty:
            def __init__(self, lock_class: LockTypeClass) -> None:
                self.lock: LockTypeInst = lock_class()

            @property
            def __dict__(self):
                nonlocal property_called
                property_called = True
                # Non-blocking so the test worker does not hang on regression.
                self.lock.__wrapped__.acquire(blocking=False)
                return {"lock": self.lock}

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = DictProperty(self.lock_class)
                found = self._find_holding_lock(holder.lock, {"holder": holder})
                assert not property_called, "__dict__ property was invoked while the lock was held."
                assert found is None

    def test_find_name_getattr_not_invoked_on_slots_only(self) -> None:
        """__getattr__ on a __slots__-only class must not be invoked.

        Regression for TVM's DictAttrs: __getattr__ acquires the same lock.
        """

        class GetAttrLock:
            __slots__ = ("lock",)

            def __init__(self, lock_class: LockTypeClass) -> None:
                self.lock: LockTypeInst = lock_class()

            def __getattr__(self, name: str) -> object:
                # Would deadlock if invoked while the lock is held.
                self.lock.__wrapped__.acquire(blocking=False)
                raise AttributeError(name)

            def run(self) -> None:
                with self.lock:
                    pass

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = GetAttrLock(self.lock_class)
                # Full end-to-end: _acquire calls _update_name calls _find_name.
                holder.run()

    def test_find_name_property_shadowing_slot_not_invoked(self) -> None:
        """A property that shadows an inherited slot must not be invoked.

        The slot scan reads through the member_descriptor directly.
        """

        class SlotBase:
            __slots__ = ("lock",)

        class PropShadow(SlotBase):
            @property
            def lock(self) -> object:
                raise RuntimeError("property must not be called")

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = PropShadow.__new__(PropShadow)
                lock: LockTypeInst = self.lock_class()
                found = lock._find_name({"holder": holder})
                assert found is None

    def test_find_name_metaclass_hooks_not_invoked(self) -> None:
        """Metaclass __getattribute__ must not be invoked during name lookup."""
        calls: list[str] = []

        class TrackingMeta(type):
            def __getattribute__(cls, name: str) -> object:
                calls.append(name)
                return super().__getattribute__(name)

        class MetaHolder(metaclass=TrackingMeta):
            def __init__(self, lock_class: LockTypeClass) -> None:
                self.my_lock: LockTypeInst = lock_class()

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = MetaHolder(self.lock_class)
                calls.clear()
                found = self._find_holding_lock(holder.my_lock, {"holder": holder})
                assert found == "my_lock"
                assert not calls, f"Metaclass hooks invoked: {calls}"

    def test_find_name_metaclass_dict_property_not_invoked(self) -> None:
        """A metaclass __dict__ property must not be invoked."""

        class DictMeta(type):
            @property
            def __dict__(cls):  # type: ignore[override]
                raise RuntimeError("metaclass __dict__ must not be called")

        class MetaDictHolder(metaclass=DictMeta):
            def __init__(self, lock_class: LockTypeClass) -> None:
                self.my_lock: LockTypeInst = lock_class()

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = MetaDictHolder(self.lock_class)
                # Must not raise.
                self._find_holding_lock(holder.my_lock, {"holder": holder})

    def test_find_name_python_getattribute_does_not_clear_rejection(self) -> None:
        """A Python __getattribute__ override must not bypass the __dict__ property guard.

        Only C-level tp_getattro (like threading.local) can bypass descriptors.
        """

        class PythonGA:
            def __getattribute__(self, name: str) -> object:
                return super().__getattribute__(name)

            @property
            def __dict__(self):
                raise RuntimeError("should not be called")

            def __init__(self, lock_class: LockTypeClass) -> None:
                object.__setattr__(self, "lock", lock_class())

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = PythonGA(self.lock_class)
                lock = cast(_ProfiledLock, object.__getattribute__(holder, "lock"))
                found = self._find_holding_lock(lock, {"holder": holder})
                assert found is None

    def test_find_name_list_subclass_dict_property_not_invoked(self) -> None:
        """A list subclass with a __dict__ property must not have it invoked.

        list has a C-level __getattribute__ (wrapper_descriptor), but it is
        NOT _thread._local's local_getattro, so it must not clear the guard.
        """

        class ListDictProp(list):
            @property
            def __dict__(self):
                raise RuntimeError("should not be called")

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = ListDictProp([self.lock_class()])
                lock = cast(_ProfiledLock, holder[0])
                found = lock._find_name({"holder": holder})
                assert found is None

    def test_find_name_custom_descriptor_metaclass_eq_not_invoked(self) -> None:
        """A custom __dict__ descriptor whose metaclass overrides __eq__ must not trigger it.

        The descriptor type check uses identity (is), not equality (==).
        """

        class DescMeta(type):
            def __eq__(cls, other: object) -> bool:
                raise RuntimeError("metaclass __eq__ must not be called")

            def __hash__(cls) -> int:
                return id(cls)

        class CustomDesc(metaclass=DescMeta):
            def __get__(self, obj: object, objtype: Optional[type] = None) -> object:
                raise RuntimeError("descriptor __get__ must not be called")

        class DescHolder:
            __slots__ = ("lock",)
            __dict__ = CustomDesc()  # type: ignore[assignment]

            def __init__(self, lock_class: LockTypeClass) -> None:
                self.lock: LockTypeInst = lock_class()

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = DescHolder(self.lock_class)
                found = self._find_holding_lock(holder.lock, {"holder": holder})
                assert found == "lock"

    # -- Name resolution --

    def test_find_name_normal_class(self) -> None:
        """Lock stored as an instance attribute on a regular class."""

        class Normal:
            def __init__(self, lock_class: LockTypeClass) -> None:
                self.my_lock: LockTypeInst = lock_class()

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = Normal(self.lock_class)
                found = self._find_holding_lock(holder.my_lock, {"holder": holder})
                assert found == "my_lock"

    def test_find_name_slots_object(self) -> None:
        """Lock stored in a __slots__ attribute."""

        class SlottedHolder:
            __slots__ = ("my_lock",)

            def __init__(self, lock_class: LockTypeClass) -> None:
                self.my_lock: LockTypeInst = lock_class()

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = SlottedHolder(self.lock_class)
                found = self._find_holding_lock(holder.my_lock, {"holder": holder})
                assert found == "my_lock"

    def test_find_name_simple_namespace(self) -> None:
        """SimpleNamespace exposes __dict__ via member_descriptor (C-level)."""
        import types as stdtypes

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                ns = stdtypes.SimpleNamespace()
                ns.my_lock = self.lock_class()
                found = self._find_holding_lock(ns.my_lock, {"ns": ns})
                assert found == "my_lock"

    def test_find_name_threading_local(self) -> None:
        """threading.local has no __dict__ descriptor; dict comes from tp_getattro."""
        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                local = threading.local()
                local.my_lock = self.lock_class()
                found = self._find_holding_lock(local.my_lock, {"local": local})
                assert found == "my_lock"

    def test_find_name_threading_local_subclass(self) -> None:
        """threading.local subclass stores attributes in a per-thread dict."""

        class MyLocal(threading.local):
            pass

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                local = MyLocal()
                local.my_lock = self.lock_class()
                found = self._find_holding_lock(local.my_lock, {"local": local})
                assert found == "my_lock"

    def test_find_name_threading_local_subclass_with_dict_property(self) -> None:
        """threading.local subclass with __dict__ property: local_getattro bypasses it."""

        class LocalWithDictProp(threading.local):
            @property
            def __dict__(self):
                raise RuntimeError("should not be called")

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                local = LocalWithDictProp()
                local.my_lock = self.lock_class()
                found = self._find_holding_lock(local.my_lock, {"local": local})
                assert found == "my_lock"

    def test_find_name_slotted_with_dict_none(self) -> None:
        """__dict__ = None is a non-descriptor; slot scan must still find the lock."""

        class SlottedNoneDict:
            __slots__ = ("my_lock",)
            __dict__ = None  # type: ignore[assignment]

            def __init__(self, lock_class: LockTypeClass) -> None:
                self.my_lock: LockTypeInst = lock_class()

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = SlottedNoneDict(self.lock_class)
                found = self._find_holding_lock(holder.my_lock, {"holder": holder})
                assert found == "my_lock"

    def test_find_name_slotted_with_dict_int(self) -> None:
        """__dict__ = 42 is a non-descriptor, non-dict; slot scan must still find the lock."""

        class SlottedIntDict:
            __slots__ = ("my_lock",)
            __dict__ = 42  # type: ignore[assignment]

            def __init__(self, lock_class: LockTypeClass) -> None:
                self.my_lock: LockTypeInst = lock_class()

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = SlottedIntDict(self.lock_class)
                found = self._find_holding_lock(holder.my_lock, {"holder": holder})
                assert found == "my_lock"

    def test_find_name_multi_level_slot_inheritance(self) -> None:
        """Lock in a slot defined on a middle class in a three-level hierarchy."""

        class Base:
            __slots__ = ("a",)

        class Mid(Base):
            __slots__ = ("my_lock",)

        class Leaf(Mid):
            __slots__ = ("b",)

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = Leaf()
                holder.my_lock = self.lock_class()
                found = self._find_holding_lock(holder.my_lock, {"holder": holder})
                assert found == "my_lock"

    def test_find_name_unset_slots_do_not_crash(self) -> None:
        """Unset slots raise AttributeError from member_descriptor; must not crash."""

        class PartialSlots:
            __slots__ = ("unset", "my_lock")

            def __init__(self, lock_class: LockTypeClass) -> None:
                # 'unset' is intentionally not assigned.
                self.my_lock: LockTypeInst = lock_class()

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = PartialSlots(self.lock_class)
                found = self._find_holding_lock(holder.my_lock, {"holder": holder})
                assert found == "my_lock"

    def test_find_name_direct_variable_reference(self) -> None:
        """Lock referenced directly by a local variable (value is self)."""
        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                my_lock: LockTypeInst = self.lock_class()
                found = self._find_holding_lock(my_lock, {"my_lock": my_lock})
                assert found == "my_lock"

    def test_find_name_search_continues_past_non_matching(self) -> None:
        """An object without the lock must not stop the search."""

        class Innocent:
            def __init__(self) -> None:
                self.x: int = 42

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                inn = Innocent()
                my_lock: LockTypeInst = self.lock_class()
                found = self._find_holding_lock(my_lock, {"inn": inn, "my_lock": my_lock})
                assert found == "my_lock"

    def test_find_name_c_extension_type_in_var_dict(self) -> None:
        """A C extension type (int) in the var_dict must not block the search."""
        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                my_lock: LockTypeInst = self.lock_class()
                found = self._find_holding_lock(my_lock, {"x": 42, "my_lock": my_lock})
                assert found == "my_lock"

    def test_find_name_list_subclass_getattr_slots(self) -> None:
        """A list subclass with __getattr__ and __slots__: slot scan must find the lock."""

        class ListSlotGA(list):
            __slots__ = ("my_lock",)

            def __getattr__(self, name: str) -> object:
                raise RuntimeError("should not be called: " + name)

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = ListSlotGA()
                holder.my_lock = self.lock_class()
                found = self._find_holding_lock(holder.my_lock, {"holder": holder})
                assert found == "my_lock"

    def test_find_name_dict_property_with_slots_still_finds_slot(self) -> None:
        """When __dict__ is a property (rejected), the slot scan must still find the lock."""

        class DictPropSlots:
            __slots__ = ("my_lock",)

            @property
            def __dict__(self):
                raise RuntimeError("should not be called")

            def __init__(self, lock_class: LockTypeClass) -> None:
                self.my_lock: LockTypeInst = lock_class()

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = DictPropSlots(self.lock_class)
                found = self._find_holding_lock(holder.my_lock, {"holder": holder})
                assert found == "my_lock"

    def test_find_name_getattr_with_normal_dict(self) -> None:
        """__getattr__ with a standard __dict__: data descriptor satisfies lookup before __getattr__."""

        class GAWithDict:
            def __init__(self, lock_class: LockTypeClass) -> None:
                self.my_lock: LockTypeInst = lock_class()

            def __getattr__(self, name: str) -> object:
                raise RuntimeError("should not be called for __dict__: " + name)

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = GAWithDict(self.lock_class)
                found = self._find_holding_lock(holder.my_lock, {"holder": holder})
                assert found == "my_lock"

    def test_crashing_descriptor_does_not_crash(self) -> None:
        """_find_name must not crash when an object has a descriptor that raises.

        Ray's get_actor_name descriptor crashes when accessed from a non-actor
        worker context. The fix uses __dict__ to avoid invoking class-level descriptors.
        """

        class CrashingDescriptor:
            def __get__(self, obj: object, objtype: Optional[type] = None) -> object:
                raise RuntimeError("Simulated Ray descriptor crash")

        class HolderWithCrashingDescriptor:
            dangerous_attr = CrashingDescriptor()

            def __init__(self, lock_class: LockTypeClass) -> None:
                self.my_lock: LockTypeInst = lock_class()

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = HolderWithCrashingDescriptor(self.lock_class)
                # Must not raise.
                found = holder.my_lock._find_name({"holder": holder})
                assert found == "my_lock"

    def test_find_name_class_attribute_via_mappingproxy(self) -> None:
        """A lock stored as a class attribute is reachable via mappingproxy."""

        class Holder:
            shared_lock: LockTypeInst  # set below after collector starts

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                Holder.shared_lock = self.lock_class()
                found = self._find_holding_lock(Holder.shared_lock, {"Holder": Holder})
                assert found == "shared_lock", (
                    f"Expected 'shared_lock' but got {found!r}. "
                    "Class mappingproxy must be accepted alongside instance dict."
                )

    def test_find_name_slot_scan_does_not_iterate_slots(self) -> None:
        """The slot scan must enumerate class dict member_descriptors, not iterate __slots__.

        __slots__ can be a custom iterable (e.g. a tuple subclass with an
        overridden __iter__) which could execute application code.
        """
        _iterated_during_find: list[bool] = [False]

        class TrackingSlots(tuple):
            def __iter__(self):
                _iterated_during_find[0] = True
                return super().__iter__()

        class TrackedSlotClass:
            __slots__ = TrackingSlots(("my_lock",))

            def __init__(self, lock_class: LockTypeClass) -> None:
                self.my_lock: LockTypeInst = lock_class()

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = TrackedSlotClass(self.lock_class)
                _iterated_during_find[0] = False  # reset after class creation
                found = self._find_holding_lock(holder.my_lock, {"holder": holder})
                assert found == "my_lock"
                assert not _iterated_during_find[0], (
                    "__slots__ was iterated during _find_name. "
                    "The slot scan must enumerate member_descriptors from the class dict."
                )

    def test_find_name_dict_found_skips_slot_scan(self) -> None:
        """When the dict scan finds a usable dict, the slot scan must not run."""
        _iterated_during_find: list[bool] = [False]

        class TrackingSlots(tuple):
            def __iter__(self):
                _iterated_during_find[0] = True
                return super().__iter__()

        class DictBase:
            pass  # provides __dict__

        class Derived(DictBase):
            __slots__ = TrackingSlots(("extra",))

            def __init__(self, lock_class: LockTypeClass) -> None:
                self.my_lock: LockTypeInst = lock_class()

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = Derived(self.lock_class)
                _iterated_during_find[0] = False
                found = self._find_holding_lock(holder.my_lock, {"holder": holder})
                assert found == "my_lock"

    def test_find_name_no_getattr_no_dict_descriptor(self) -> None:
        """A __slots__-only class without __getattr__: getattr safely returns None."""

        class NoGA:
            __slots__ = ("my_lock",)

            def __init__(self, lock_class: LockTypeClass) -> None:
                self.my_lock: LockTypeInst = lock_class()

        with mock.patch("ddtrace.internal.settings.profiling.config.lock.name_inspect_dir", True):
            with self.collector_class(module=threading, capture_pct=100):
                holder = NoGA(self.lock_class)
                found = self._find_holding_lock(holder.my_lock, {"holder": holder})
                assert found == "my_lock"

    def test_private_lock(self) -> None:
        # Store reference to class for later qualname access
        foo_class: Optional[type] = None

        class Foo:
            def __init__(self, lock_class: LockTypeClass) -> None:
                self.__lock: LockTypeInst = lock_class()  # !CREATE! test_private_lock

            def foo(self) -> None:
                with self.__lock:  # !RELEASE! !ACQUIRE! test_private_lock
                    pass

        # Capture reference before context manager
        foo_class = Foo

        with self.collector_class(module=threading, capture_pct=100):
            foo: Foo = Foo(self.lock_class)
            foo.foo()

        ddup.upload()  # pyright: ignore[reportCallIssue]

        linenos: LineNo = get_lock_linenos("test_private_lock", with_stmt=True)

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)

        assert foo_class is not None
        caller_name = foo_class.foo.__qualname__ if PY_311_OR_ABOVE else foo_class.foo.__name__
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=caller_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos,
                    lock_name="_Foo__lock",
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name=caller_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos,
                    lock_name="_Foo__lock",
                ),
            ],
        )

    def test_inner_lock(self) -> None:
        # Store reference to class for later qualname access
        bar_class: Optional[type] = None

        class Bar:
            def __init__(self, lock_class: LockTypeClass) -> None:
                self.foo: Foo = Foo(lock_class)

            def bar(self) -> None:
                with self.foo.foo_lock:  # !RELEASE! !ACQUIRE! test_inner_lock
                    pass

        # Capture reference before context manager
        bar_class = Bar

        with self.collector_class(module=threading, capture_pct=100):
            bar: Bar = Bar(self.lock_class)
            bar.bar()

        ddup.upload()  # pyright: ignore[reportCallIssue]

        linenos_foo: LineNo = get_lock_linenos("foolock")
        linenos_bar: LineNo = get_lock_linenos("test_inner_lock", with_stmt=True)
        linenos_bar = linenos_bar._replace(
            create=linenos_foo.create,
        )

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        assert bar_class is not None
        caller_name = bar_class.bar.__qualname__ if PY_311_OR_ABOVE else bar_class.bar.__name__
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=caller_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos_bar,
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name=caller_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos_bar,
                ),
            ],
        )

    def test_anonymous_lock(self) -> None:
        with self.collector_class(module=threading, capture_pct=100):
            with self.lock_class():  # !CREATE! !ACQUIRE! !RELEASE! test_anonymous_lock
                pass
        ddup.upload()  # pyright: ignore[reportCallIssue]

        linenos: LineNo = get_lock_linenos("test_anonymous_lock", with_stmt=True)

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos,
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos,
                ),
            ],
        )

    def test_global_locks(self) -> None:
        global _test_global_lock, _test_global_bar_instance

        # Store references to functions/classes for later qualname access
        foo_func: Optional[Callable[[], None]] = None
        test_bar_class: Optional[type] = None

        with self.collector_class(module=threading, capture_pct=100):
            # Create true module-level globals
            _test_global_lock = self.lock_class()  # !CREATE! _test_global_lock

            class TestBar:
                def __init__(self, lock_class: LockTypeClass) -> None:
                    self.bar_lock: LockTypeInst = lock_class()  # !CREATE! bar_lock

                def bar(self) -> None:
                    with self.bar_lock:  # !ACQUIRE! !RELEASE! bar_lock
                        pass

            def foo() -> None:
                global _test_global_lock
                assert _test_global_lock is not None
                with _test_global_lock:  # !ACQUIRE! !RELEASE! _test_global_lock
                    pass

            # Capture references before context manager exits
            foo_func = foo
            test_bar_class = TestBar

            _test_global_bar_instance = TestBar(self.lock_class)  # type: ignore[assignment]

            # Use the locks
            foo()
            _test_global_bar_instance.bar()  # type: ignore[attr-defined]

        ddup.upload()  # pyright: ignore[reportCallIssue]

        # Process this file to get the correct line numbers for our !CREATE! comments
        init_linenos(__file__)

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        linenos_global: LineNo = get_lock_linenos("_test_global_lock", with_stmt=True)
        linenos_bar: LineNo = get_lock_linenos("bar_lock", with_stmt=True)

        assert foo_func is not None
        assert test_bar_class is not None
        caller_name_foo = foo_func.__qualname__ if PY_311_OR_ABOVE else foo_func.__name__
        caller_name_bar = test_bar_class.bar.__qualname__ if PY_311_OR_ABOVE else test_bar_class.bar.__name__

        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=caller_name_foo,
                    filename=os.path.basename(__file__),
                    linenos=linenos_global,
                    lock_name="_test_global_lock",
                ),
                pprof_utils.LockAcquireEvent(
                    caller_name=caller_name_bar,
                    filename=os.path.basename(__file__),
                    linenos=linenos_bar,
                    lock_name="bar_lock",
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name=caller_name_foo,
                    filename=os.path.basename(__file__),
                    linenos=linenos_global,
                    lock_name="_test_global_lock",
                ),
                pprof_utils.LockReleaseEvent(
                    caller_name=caller_name_bar,
                    filename=os.path.basename(__file__),
                    linenos=linenos_bar,
                    lock_name="bar_lock",
                ),
            ],
        )

    def test_upload_resets_profile(self) -> None:
        # This test checks that the profile is cleared after each upload() call
        # It is added in test_threading.py as LockCollector can easily be
        # configured to be deterministic with capture_pct=100.
        with self.collector_class(module=threading, capture_pct=100):
            with self.lock_class():  # !CREATE! !ACQUIRE! !RELEASE! test_upload_resets_profile
                pass

        ddup.upload()  # pyright: ignore[reportCallIssue]

        linenos: LineNo = get_lock_linenos("test_upload_resets_profile", with_stmt=True)

        pprof: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        pprof_utils.assert_lock_events(
            pprof,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos,
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos,
                ),
            ],
        )

        # Now we call upload() again, and we expect the profile to be empty
        num_files_before_second_upload: int = len(glob.glob(self.output_filename + ".*.pprof"))

        ddup.upload()  # pyright: ignore[reportCallIssue]

        num_files_after_second_upload: int = len(glob.glob(self.output_filename + ".*.pprof"))

        # A new profile file should always be created (upload_seq increments)
        assert num_files_after_second_upload - num_files_before_second_upload == 1, (
            f"Expected 1 new file, got {num_files_after_second_upload - num_files_before_second_upload}."
        )

        # The newest profile file should be empty (no samples), which causes an AssertionError
        with pytest.raises(AssertionError, match="No samples found in profile"):
            pprof_utils.parse_newest_profile(self.output_filename)

    def test_lock_hash(self) -> None:
        """Test that __hash__ allows profiled locks to be used in sets and dicts."""
        with self.collector_class(module=threading, capture_pct=100):
            lock1: LockTypeInst = self.lock_class()
            lock2: LockTypeInst = self.lock_class()

            # Different locks should have different hashes
            assert hash(lock1) != hash(lock2)

            # Same lock should have consistent hash
            assert hash(lock1) == hash(lock1)

            # Should be usable in a set
            lock_set: set[LockTypeInst] = {lock1, lock2}
            assert len(lock_set) == 2
            assert lock1 in lock_set
            assert lock2 in lock_set

            # Should be usable as dict keys
            lock_dict: dict[LockTypeInst, str] = {lock1: "first", lock2: "second"}
            assert lock_dict[lock1] == "first"
            assert lock_dict[lock2] == "second"

    def test_lock_equality(self) -> None:
        """Test that __eq__ compares locks correctly."""
        with self.collector_class(module=threading, capture_pct=100):
            lock1: LockTypeInst = self.lock_class()
            lock2: LockTypeInst = self.lock_class()

            # Different locks should not be equal
            assert lock1 != lock2

            # Same lock should be equal to itself
            assert lock1 == lock1

            # A profiled lock should be comparable with its wrapped lock
            from ddtrace.profiling.collector._lock import _ProfiledLock

            assert isinstance(lock1, _ProfiledLock)
            # The wrapped lock can be accessed via __wrapped__ attribute
            # Note: We access it directly as a public attribute, not via name mangling
            wrapped: object = lock1.__wrapped__
            assert lock1 == wrapped
            assert wrapped == lock1

    def test_lock_getattr_nonexistent(self) -> None:
        """Test that __getattr__ raises AttributeError for non-existent attributes."""
        with self.collector_class(module=threading, capture_pct=100):
            lock: LockTypeInst = self.lock_class()
            with pytest.raises(AttributeError):
                _ = lock.this_attribute_does_not_exist  # type: ignore[union-attr]

    def test_lock_slots_enforced(self) -> None:
        """Test that __slots__ is defined on _ProfiledLock for memory efficiency."""
        with self.collector_class(module=threading, capture_pct=100):
            lock: LockTypeInst = self.lock_class()
            from ddtrace.profiling.collector._lock import _ProfiledLock

            assert isinstance(lock, _ProfiledLock)
            # Verify __slots__ is defined on the base class (for memory efficiency)
            assert hasattr(_ProfiledLock, "__slots__")
            # Verify all expected attributes are in __slots__
            expected_slots: set[str] = {
                "__wrapped__",
                "tracer",
                "capture_sampler",
                "init_location",
                "acquired_time",
                "acquired_generation",
                "name",
            }
            assert set(_ProfiledLock.__slots__) == expected_slots

    def test_lock_profiling_overhead_reasonable(self) -> None:
        """Test that profiling overhead with 0% capture is bounded."""
        iterations: int = 10000  # More iterations for stable measurement
        repeats: int = 3

        def time_acquire_release(lock: LockTypeInst) -> float:
            start: float = time.process_time()
            for _ in range(iterations):
                lock.acquire()
                lock.release()
            return time.process_time() - start

        def best_time(lock: LockTypeInst) -> float:
            # warm up run first
            time_acquire_release(lock)
            return min(time_acquire_release(lock) for _ in range(repeats))

        # Measure without profiling (collector stopped)
        regular_time: float = best_time(self.lock_class())

        # Measure with profiling at 0% capture (should skip profiling logic)
        with self.collector_class(module=threading, capture_pct=0):
            profiled_time_zero: float = best_time(self.lock_class())

        # With 0% capture, there's still wrapper overhead but should be reasonable
        # This is a smoke test to catch egregious performance issues, not a precise benchmark
        # Allow up to 50x overhead since lock operations are extremely fast (microseconds)
        # and wrapper overhead is constant per call
        overhead_multiplier: float = profiled_time_zero / regular_time if regular_time > 0 else 1
        assert overhead_multiplier < 50, (
            f"Overhead too high: {overhead_multiplier}x (regular: {regular_time:.6f}s, "
            f"profiled: {profiled_time_zero:.6f}s)"
        )

    def test_release_not_sampled_when_acquire_not_sampled(self) -> None:
        """Test that lock release events are NOT sampled if their corresponding acquire was not sampled."""
        # Use capture_pct=0 to ensure acquire is NEVER sampled
        with self.collector_class(module=threading, capture_pct=0):
            lock: LockTypeInst = self.lock_class()
            # Do multiple acquire/release cycles
            for _ in range(10):
                lock.acquire()
                assert cast(_ProfiledLock, lock).acquired_time is None
                time.sleep(0.001)
                lock.release()

        ddup.upload()

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename, assert_samples=False)
        release_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "lock-release")

        # release samples should NOT be generated when acquire wasn't sampled
        assert len(release_samples) == 0, (
            f"Expected no release samples when acquire wasn't sampled, got {len(release_samples)}"
        )

    def test_failed_acquire_produces_no_sample(self) -> None:
        """Test that a failed non-blocking acquire produces no acquire/release samples.

        When acquire(blocking=False) returns False (lock unavailable), acquired_time
        must NOT be set. Setting it would produce a spurious acquire sample and corrupt
        the hold-time of the thread that actually holds the lock.
        """
        with self.collector_class(module=threading, capture_pct=100):
            lock: LockTypeInst = self.lock_class()
            lock.acquire()
            profiled = cast(_ProfiledLock, lock)
            acquired_time_after_success = profiled.acquired_time
            assert acquired_time_after_success is not None, "acquired_time must be set after successful acquire"

            result = lock.acquire(blocking=False)
            assert result is False, "Non-blocking acquire on held lock must return False"
            assert profiled.acquired_time == acquired_time_after_success, (
                "acquired_time must not change after a failed acquire"
            )

            lock.release()

        ddup.upload()

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        acquire_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "lock-acquire")
        release_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "lock-release")

        assert len(acquire_samples) == 1, (
            f"Expected exactly 1 acquire sample (the successful one), got {len(acquire_samples)}"
        )
        assert len(release_samples) == 1, f"Expected exactly 1 release sample, got {len(release_samples)}"

    def test_lock_not_sampled_after_collector_stop(self) -> None:
        """A lock created while the collector ran must not sample once the collector is stopped."""
        with self.collector_class(module=threading, capture_pct=100):
            lock: LockTypeInst = self.lock_class()

        lock.acquire()
        lock.release()
        with lock:
            pass

        ddup.upload()

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename, assert_samples=False)
        acquire_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "lock-acquire")
        release_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "lock-release")
        assert len(acquire_samples) == 0, f"Expected no acquire samples after stop, got {len(acquire_samples)}"
        assert len(release_samples) == 0, f"Expected no release samples after stop, got {len(release_samples)}"

    def test_lock_not_sampled_on_release_after_collector_stop(self) -> None:
        """A lock acquired before stop and released after stop must not produce a release sample."""
        with self.collector_class(module=threading, capture_pct=100):
            lock: LockTypeInst = self.lock_class()
            lock.acquire()

        lock.release()

        ddup.upload()

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        release_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "lock-release")
        assert len(release_samples) == 0, f"Expected no release samples after stop, got {len(release_samples)}"

    def test_blocked_acquire_finishing_after_collector_stop_not_sampled(self) -> None:
        """An acquire that blocks across collector stop must not be sampled when it completes."""
        acquired: threading.Event = threading.Event()

        def _contend(lock: LockTypeInst) -> None:
            lock.acquire()
            acquired.set()
            lock.release()

        with self.collector_class(module=threading, capture_pct=100):
            lock: LockTypeInst = self.lock_class()
            lock.acquire()
            t: threading.Thread = threading.Thread(target=_contend, args=(lock,))
            t.start()
            # Give the thread time to block on the held lock.
            time.sleep(0.1)
            assert not acquired.is_set()

        lock.release()
        t.join(5.0)
        assert acquired.is_set()

        ddup.upload()

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        acquire_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "lock-acquire")
        release_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "lock-release")
        # Only the main thread's acquire, made while the collector ran, is recorded.
        assert len(acquire_samples) == 1, f"Expected 1 acquire sample, got {len(acquire_samples)}"
        assert len(release_samples) == 0, f"Expected no release samples after stop, got {len(release_samples)}"

    def test_blocked_acquire_finishing_after_collector_restart_not_sampled(self) -> None:
        """An acquire that blocks across collector stop and restart must not be sampled when it completes."""
        acquired: threading.Event = threading.Event()

        def _contend(lock: LockTypeInst) -> None:
            lock.acquire()
            acquired.set()
            lock.release()

        with self.collector_class(module=threading, capture_pct=100):
            lock: LockTypeInst = self.lock_class()
            lock.acquire()
            t: threading.Thread = threading.Thread(target=_contend, args=(lock,))
            t.start()
            # Give the thread time to block on the held lock.
            time.sleep(0.1)
            assert not acquired.is_set()

        with self.collector_class(module=threading, capture_pct=100):
            lock.release()
            t.join(5.0)
            assert acquired.is_set()

        ddup.upload()

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        acquire_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "lock-acquire")
        release_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "lock-release")
        # Only the main thread's acquire, made under the first collector run, is recorded.
        assert len(acquire_samples) == 1, f"Expected 1 acquire sample, got {len(acquire_samples)}"
        assert len(release_samples) == 0, f"Expected no release samples, got {len(release_samples)}"

    def test_hold_spanning_collector_restart_not_sampled_on_release(self) -> None:
        """A lock acquired before stop and released after restart must not produce a release sample."""
        with self.collector_class(module=threading, capture_pct=100):
            lock: LockTypeInst = self.lock_class()
            lock.acquire()

        with self.collector_class(module=threading, capture_pct=100):
            lock.release()

        ddup.upload()

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        acquire_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "lock-acquire")
        release_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "lock-release")
        assert len(acquire_samples) == 1, f"Expected 1 acquire sample, got {len(acquire_samples)}"
        assert len(release_samples) == 0, f"Expected no release samples, got {len(release_samples)}"

    def test_lock_sampled_by_new_collector_after_restart(self) -> None:
        """A lock created under a stopped collector samples again when a new collector starts."""
        with self.collector_class(module=threading, capture_pct=100):
            lock: LockTypeInst = self.lock_class()

        with self.collector_class(module=threading, capture_pct=100):
            lock.acquire()
            lock.release()

        ddup.upload()

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        acquire_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "lock-acquire")
        release_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "lock-release")
        assert len(acquire_samples) == 1, f"Expected 1 acquire sample, got {len(acquire_samples)}"
        assert len(release_samples) == 1, f"Expected 1 release sample, got {len(release_samples)}"


class TestThreadingLockCollector(LockCollectorTestBase):
    """Test Lock-specific profiling behavior.

    Generic profiling tests are in TestGenericLockProfiling.
    This class only tests Lock-specific behavior (e.g., acquire_lock/release_lock aliases).
    """

    @property
    def collector_class(self) -> type[ThreadingLockCollector]:
        return ThreadingLockCollector

    @property
    def lock_class(self) -> type[threading.Lock]:
        return threading.Lock

    @pytest.mark.skipif(sys.version_info < (3, 10), reason="PEP 604 type union syntax requires Python 3.10+")
    def test_pep604_skips_for_lock(self) -> None:
        """Assert PEP 604 test skips for Lock when it's a factory (Python < 3.14), or runs when it's a type (3.14+)."""
        with self.collector_class(module=threading, capture_pct=100):
            try:
                assert_pep604_type_union_syntax(self.lock_class)  # type: ignore[arg-type]
            except pytest.skip.Exception:
                pass  # Expected when Lock is a factory function (Python < 3.14)

    def test_lock_getattr(self) -> None:
        """Test that __getattr__ delegates Lock-specific attributes."""
        with self.collector_class(module=threading, capture_pct=100):
            lock: LockTypeInst = self.lock_class()
            from ddtrace.profiling.collector._lock import _ProfiledLock

            assert isinstance(lock, _ProfiledLock)

            # acquire_lock and release_lock are aliases that exist on _thread.lock
            # but are not explicitly defined on _ProfiledLock, so they should be delegated
            assert hasattr(lock, "acquire_lock")
            assert callable(lock.acquire_lock)
            assert "acquire_lock" not in _ProfiledLock.__dict__

            # Test that they work
            assert lock.acquire_lock()
            lock.release_lock()


class TestThreadingRLockCollector(LockCollectorTestBase):
    """Test RLock-specific profiling behavior.

    Generic profiling tests are in TestGenericLockProfiling.
    This class only tests RLock-specific behavior (e.g., _is_owned method).
    """

    @property
    def collector_class(self) -> type[ThreadingRLockCollector]:
        return ThreadingRLockCollector

    @property
    def lock_class(self) -> type[threading.RLock]:
        return threading.RLock

    @pytest.mark.skipif(sys.version_info < (3, 10), reason="PEP 604 type union syntax requires Python 3.10+")
    def test_pep604_skips_for_rlock(self) -> None:
        """Assert PEP 604 test skips for RLock when it's a factory, or runs when it's a type."""
        with self.collector_class(module=threading, capture_pct=100):
            try:
                assert_pep604_type_union_syntax(self.lock_class)  # type: ignore[arg-type]
            except pytest.skip.Exception:
                pass  # Expected when RLock is a factory function

    def test_lock_getattr(self) -> None:
        """Test that __getattr__ delegates RLock-specific attributes."""
        with self.collector_class(module=threading, capture_pct=100):
            lock: LockTypeInst = self.lock_class()
            from ddtrace.profiling.collector._lock import _ProfiledLock

            assert isinstance(lock, _ProfiledLock)

            # _is_owned() is an RLock-specific method that should be delegated via __getattr__
            assert hasattr(lock, "_is_owned")
            assert callable(lock._is_owned)
            assert "_is_owned" not in _ProfiledLock.__dict__

            # Initially lock should not be owned
            assert not lock._is_owned()

            # After acquiring, it should be owned
            lock.acquire()
            assert lock._is_owned()

            # After releasing, it should not be owned
            lock.release()
            assert not lock._is_owned()


class BaseSemaphoreTest(LockCollectorTestBase):
    """Base test class for Semaphore-like locks (Semaphore and BoundedSemaphore).

    Contains tests that apply to both regular Semaphore and BoundedSemaphore,
    particularly those related to internal lock detection and Condition-based implementation.
    Generic profiling tests are in TestGenericLockProfiling.
    """

    def test_subclassing_wrapped_lock(self) -> None:
        """Test that subclassing of a wrapped lock type works when profiling is active.

        This test is only valid for Semaphore-like types (pure Python classes).
        threading.Lock and threading.RLock are C types that don't support subclassing
        through __mro_entries__.
        """
        with self.collector_class(module=threading):
            assert isinstance(self.lock_class, LockAllocatorWrapper)

            # This should NOT raise TypeError
            class CustomLock(self.lock_class):  # type: ignore[unreachable, name-defined]
                def __init__(self) -> None:
                    super().__init__()

            # Verify subclassing and functionality
            custom_lock: CustomLock = CustomLock()
            assert custom_lock.acquire()
            custom_lock.release()

    def _verify_no_double_counting(self, marker_name: str, lock_var_name: str) -> None:
        """Helper method to verify no double-counting in profile output.

        Args:
            marker_name: The marker name used in !CREATE! comments (e.g., "test_no_double_counting")
            lock_var_name: The lock variable name to check in profile (e.g., "sem")
        """
        ddup.upload()

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)

        # Count lock events (we expect 1 and only 1 acquire / release pair of samples.)
        acquire_samples_count: int = len(pprof_utils.get_samples_with_value_type(profile, "lock-acquire"))
        release_samples_count: int = len(pprof_utils.get_samples_with_value_type(profile, "lock-release"))

        # Should have exactly 1 event!
        # 1 event = Semaphore-like lock profiled, internal Lock skipped (correct)
        # 2+ events = Both Semaphore-like AND internal Lock profiled (double-counting bug)
        lock_type_name: str = self.lock_class.__name__
        assert acquire_samples_count == 1, (
            f"Expected 1 acquire event ({lock_type_name} only), got {acquire_samples_count}."
        )
        assert release_samples_count == 1, (
            f"Expected 1 release event ({lock_type_name} only), got {release_samples_count}."
        )

        # Verify the single event is the Semaphore-like lock (not the internal Lock)
        linenos: LineNo = get_lock_linenos(marker_name)
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos,
                    lock_name=lock_var_name,
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos,
                    lock_name=lock_var_name,
                ),
            ],
        )

    def _verify_stack_trace_to_user_code(self, marker_name: str, lock_var_name: str) -> None:
        """Helper method to verify stack traces point to user code, not threading.py internals.

        Args:
            marker_name: The marker name used in !CREATE! comments
            lock_var_name: The lock variable name to check in profile
        """
        ddup.upload()

        linenos: LineNo = get_lock_linenos(marker_name)
        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)

        # stack traces should show test_threading.py (this file),
        # not threading.py (where Condition/Semaphore internals live)
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos,
                    lock_name=lock_var_name,
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos,
                    lock_name=lock_var_name,
                ),
            ],
        )

    def test_stdlib_internal_lock_is_native(self) -> None:
        """Locks created internally by threading.py (e.g., inside Condition/Semaphore) must be
        native (not _ProfiledLock), because threading/asyncio are always excluded from profiling.
        """
        from ddtrace.profiling.collector._lock import _ProfiledLock
        from ddtrace.profiling.collector.threading import ThreadingLockCollector

        with (
            ThreadingLockCollector(module=threading, capture_pct=100),
            self.collector_class(module=threading, capture_pct=100),
        ):
            regular_lock: LockTypeInst = threading.Lock()
            assert isinstance(regular_lock, _ProfiledLock), "User lock should be profiled"

            sem: LockTypeInst = self.lock_class(1)  # type: ignore[call-arg, arg-type]
            assert isinstance(sem, _ProfiledLock), "User semaphore should be profiled"

            # Internal lock (Semaphore -> Condition -> Lock, allocated inside threading.py)
            # must be a native lock, NOT a _ProfiledLock
            internal_lock = sem._cond._lock
            assert not isinstance(internal_lock, _ProfiledLock), (
                f"Lock created by threading.py (inside Condition) should be native, got {type(internal_lock).__name__}"
            )

    def test_acquire_return_values_preserved(self) -> None:
        """Test that profiling wrapper preserves acquire() return values (transparency test).

        This verifies the wrapper doesn't break different acquire() modes.
        Both Semaphore and BoundedSemaphore have identical acquire() behavior.

        Note: We use capture_pct=0 because we only care about behavior, not profile output.
        """
        with self.collector_class(module=threading, capture_pct=0):
            sem: LockTypeInst = self.lock_class(1)  # type: ignore[call-arg, arg-type]

            # Test that blocking acquire succeeds
            result1 = sem.acquire(blocking=True)
            assert result1 in (True, None), "Wrapper must preserve blocking acquire return value"

            # Test that non-blocking acquire on unavailable semaphore returns False
            result2 = sem.acquire(blocking=False)
            assert result2 is False, "Wrapper must preserve non-blocking acquire return value (False when unavailable)"

            sem.release()

            # Test that non-blocking acquire on available semaphore returns True
            result3 = sem.acquire(blocking=False)
            assert result3 is True, "Wrapper must preserve non-blocking acquire return value (True when available)"

            sem.release()


class TestThreadingSemaphoreCollector(BaseSemaphoreTest):
    """Test Semaphore profiling"""

    @property
    def collector_class(self) -> type[ThreadingSemaphoreCollector]:
        return ThreadingSemaphoreCollector

    @property
    def lock_class(self) -> type[threading.Semaphore]:
        return threading.Semaphore

    def test_stack_trace_points_to_user_code(self) -> None:
        """Verify Semaphore stack traces point to user code (uses Semaphore-specific markers)."""
        with self.collector_class(module=threading, capture_pct=100):
            sem: LockTypeInst = self.lock_class(2)  # !CREATE! test_stack_trace_sem
            sem.acquire()  # !ACQUIRE! test_stack_trace_sem
            sem.release()  # !RELEASE! test_stack_trace_sem

        self._verify_stack_trace_to_user_code("test_stack_trace_sem", "sem")

    def test_no_double_counting_with_lock_collector(self) -> None:
        """Verify no double-counting with Semaphore (uses Semaphore-specific markers)."""
        from ddtrace.profiling.collector.threading import ThreadingLockCollector

        with (
            ThreadingLockCollector(module=threading, capture_pct=100),
            self.collector_class(module=threading, capture_pct=100),
        ):
            sem: LockTypeInst = self.lock_class(1)  # !CREATE! test_no_double_counting
            sem.acquire()  # !ACQUIRE! test_no_double_counting
            sem.release()  # !RELEASE! test_no_double_counting

        self._verify_no_double_counting("test_no_double_counting", "sem")

    def test_unbounded_behavior_preserved(self) -> None:
        """Test that profiling wrapper preserves Semaphore's unbounded behavior (transparency test).

        Unlike BoundedSemaphore, regular Semaphore allows unlimited releases (no ValueError).
        This verifies our profiling wrapper preserves this behavior.

        Note: We use capture_pct=0 because we only care about behavior, not profile output.
        """
        with self.collector_class(module=threading, capture_pct=0):
            sem: LockTypeInst = self.lock_class(1)

            # Acquire and release normally
            sem.acquire()
            sem.release()

            # Regular Semaphore allows releasing beyond initial value (no exception)
            # This is the key difference from BoundedSemaphore
            sem.release()  # Should NOT raise ValueError
            sem.release()  # Can keep releasing

            # Verify we can still acquire (value has increased)
            assert sem.acquire(blocking=False) is True, "Semaphore should allow acquire after extra releases"


class TestThreadingBoundedSemaphoreCollector(BaseSemaphoreTest):
    """Test BoundedSemaphore profiling"""

    @property
    def collector_class(self) -> type[ThreadingBoundedSemaphoreCollector]:
        return ThreadingBoundedSemaphoreCollector

    @property
    def lock_class(self) -> type[threading.BoundedSemaphore]:
        return threading.BoundedSemaphore

    def test_stack_trace_points_to_user_code(self) -> None:
        """Verify BoundedSemaphore stack traces point to user code (uses BoundedSemaphore-specific markers)."""
        with self.collector_class(module=threading, capture_pct=100):
            bsem: LockTypeInst = self.lock_class(2)  # !CREATE! test_stack_trace_bsem
            bsem.acquire()  # !ACQUIRE! test_stack_trace_bsem
            bsem.release()  # !RELEASE! test_stack_trace_bsem

        self._verify_stack_trace_to_user_code("test_stack_trace_bsem", "bsem")

    def test_no_double_counting_with_lock_collector(self) -> None:
        """Verify no double-counting with BoundedSemaphore (uses BoundedSemaphore-specific markers)."""
        from ddtrace.profiling.collector.threading import ThreadingLockCollector

        with (
            ThreadingLockCollector(module=threading, capture_pct=100),
            self.collector_class(module=threading, capture_pct=100),
        ):
            bsem: LockTypeInst = self.lock_class(1)  # !CREATE! test_no_double_counting_bounded
            bsem.acquire()  # !ACQUIRE! test_no_double_counting_bounded
            bsem.release()  # !RELEASE! test_no_double_counting_bounded

        self._verify_no_double_counting("test_no_double_counting_bounded", "bsem")

    def test_bounded_behavior_preserved(self) -> None:
        """Test that profiling wrapper preserves BoundedSemaphore's bounded behavior (transparency test).

        This verifies the wrapper doesn't interfere with BoundedSemaphore's unique characteristic:
        raising ValueError when releasing beyond the initial value.

        Note: We use capture_pct=0 because we only care about behavior, not profile output.
        """
        with self.collector_class(module=threading, capture_pct=0):
            sem: LockTypeInst = self.lock_class(1)
            sem.acquire()
            sem.release()
            # BoundedSemaphore should raise ValueError when releasing more than initial value
            # This proves our profiling wrapper doesn't break BoundedSemaphore's behavior
            with pytest.raises(ValueError, match="Semaphore released too many times"):
                sem.release()


class TestThreadingConditionCollector(LockCollectorTestBase):
    """Test threading.Condition-specific profiling behavior.

    Generic profiling tests are in TestGenericLockProfiling.
    This class can be extended with Condition-specific tests (e.g., wait/notify behavior).
    """

    @property
    def collector_class(self) -> type[ThreadingConditionCollector]:
        return ThreadingConditionCollector

    @property
    def lock_class(self) -> type[threading.Condition]:
        return threading.Condition


@pytest.mark.subprocess(env=dict(DD_PROFILING_ENABLE_ASSERTS="true"))
def test_rlock_reentrant_acquire_no_assert() -> None:
    """RLock re-entrant acquire must not assert when one acquire is sampled and the other is not."""
    import threading

    from ddtrace.profiling.collector.threading import ThreadingRLockCollector
    from tests.profiling.collector.test_utils import init_ddup

    init_ddup("test_rlock_reentrant")

    # 1% capture: acquire/release pairs get independent sampling. Re-entrant acquires
    # can have acquired_time set from outer acquire while inner acquire is not sampled.
    with ThreadingRLockCollector(module=threading, capture_pct=1):
        lock = threading.RLock()
        for _ in range(200):
            lock.acquire()
            lock.acquire()  # re-entrant
            lock.release()
            lock.release()


# -- Per-module lock filtering (DD_PROFILING_LOCK_EXCLUDE_MODULES) -----------


@pytest.mark.subprocess(env=dict(DD_PROFILING_LOCK_EXCLUDE_MODULES="__main__"))
def test_exclude_modules_skips_wrapping() -> None:
    """Locks created from an excluded module are native (not _ProfiledLock)."""
    import threading

    from ddtrace.profiling.collector._lock import _ProfiledLock
    from ddtrace.profiling.collector.threading import ThreadingLockCollector
    from tests.profiling.collector.test_utils import init_ddup

    init_ddup("test_exclude_modules")

    with ThreadingLockCollector(module=threading, capture_pct=100):
        lock = threading.Lock()
        assert not isinstance(lock, _ProfiledLock)  # type: ignore[unreachable]


@pytest.mark.subprocess(env=dict(DD_PROFILING_LOCK_EXCLUDE_MODULES="some.nonexistent.module"))
def test_exclude_modules_wraps_non_excluded() -> None:
    """Locks from non-excluded modules are still profiled."""
    import threading

    from ddtrace.profiling.collector._lock import _ProfiledLock
    from ddtrace.profiling.collector.threading import ThreadingLockCollector
    from tests.profiling.collector.test_utils import init_ddup

    init_ddup("test_exclude_modules_wraps")

    with ThreadingLockCollector(module=threading, capture_pct=100):
        lock = threading.Lock()
        assert isinstance(lock, _ProfiledLock)  # type: ignore[unreachable]


@pytest.mark.subprocess()
def test_exclude_modules_empty_is_backward_compatible() -> None:
    """Empty exclude list wraps all locks (backward compatible)."""
    import os
    import threading

    from ddtrace.profiling.collector._lock import _ProfiledLock
    from ddtrace.profiling.collector.threading import ThreadingLockCollector
    from tests.profiling.collector.test_utils import init_ddup

    assert not os.environ.get("DD_PROFILING_LOCK_EXCLUDE_MODULES")

    init_ddup("test_exclude_modules_empty")

    with ThreadingLockCollector(module=threading, capture_pct=100):
        lock = threading.Lock()
        assert isinstance(lock, _ProfiledLock)  # type: ignore[unreachable]


@pytest.mark.subprocess(env=dict(DD_PROFILING_LOCK_EXCLUDE_MODULES="__main"))
def test_exclude_modules_prefix_requires_dot_boundary() -> None:
    """'__main' must NOT match '__main__' — prefix matching requires a dot boundary."""
    import threading

    from ddtrace.profiling.collector._lock import _ProfiledLock
    from ddtrace.profiling.collector.threading import ThreadingLockCollector
    from tests.profiling.collector.test_utils import init_ddup

    init_ddup("test_exclude_prefix")

    with ThreadingLockCollector(module=threading, capture_pct=100):
        lock = threading.Lock()
        assert isinstance(lock, _ProfiledLock)  # type: ignore[unreachable]


@pytest.mark.subprocess(env=dict(DD_PROFILING_LOCK_EXCLUDE_MODULES="__main__,some.other.module"))
def test_exclude_modules_multiple() -> None:
    """Multiple comma-separated modules are all excluded."""
    import threading

    from ddtrace.profiling.collector._lock import _ProfiledLock
    from ddtrace.profiling.collector.threading import ThreadingLockCollector
    from tests.profiling.collector.test_utils import init_ddup

    init_ddup("test_exclude_multiple")

    with ThreadingLockCollector(module=threading, capture_pct=100):
        lock = threading.Lock()
        assert not isinstance(lock, _ProfiledLock)  # type: ignore[unreachable]
