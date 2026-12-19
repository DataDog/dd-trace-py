# cython: annotation_typing=False
# ^^^ Prevents Cython from interpreting Python type annotations (e.g., `x: int`, `-> str`)
# as C type declarations. Without this, annotations like `Optional[str]` or `Callable[..., Any]`
# would cause Cython compilation errors since they aren't valid C types.

from __future__ import annotations

import _thread
import functools
import os.path
import sys
import time
from types import CodeType
from types import FrameType
from types import ModuleType
from types import TracebackType
from typing import Any
from typing import Callable
from typing import ClassVar
from typing import Optional
from typing import Union
from typing import cast

from ddtrace.internal import forksafe
from ddtrace.internal.datadog.profiling import ddup
from ddtrace.internal.module import ModuleWatchdog
from ddtrace.internal.settings.profiling import config
from ddtrace.profiling import collector
from ddtrace.trace import Tracer

from cpython.object cimport PyObject
from cpython.pystate cimport PyFrameObject

from ddtrace.profiling._threading import get_thread_name, get_thread_native_id
from ddtrace.profiling.collector._sampler cimport CaptureSampler
from ddtrace.profiling.collector._task cimport (
    get_task as _c_get_task,
    initialize_gevent_support as _c_initialize_gevent_support,
)
from ddtrace.internal.logger import get_logger

from types import GetSetDescriptorType as _GETSET_DESCRIPTOR_TYPE
from types import MappingProxyType as _MAPPING_PROXY_TYPE
from types import MemberDescriptorType as _MEMBER_DESCRIPTOR_TYPE

# C-level descriptors for type.__dict__ and type.__mro__.  Using these directly
# bypasses metaclass __getattribute__ / __dict__ overrides, so the MRO walk and
# class-dict lookups in _find_name never execute application code.
_type_dict_descriptor = type.__dict__['__dict__']
_type_mro_descriptor = type.__dict__['__mro__']

# The __getattribute__ descriptor from _thread._local (local_getattro).
# This is the only tp_getattro known to bypass __dict__ descriptors and
# supply the per-thread dictionary directly.  Captured once at import so
# that _find_name can use an identity check instead of a type check.
_local_ga_descriptor = None
try:
    import _thread as _local_thread_mod
    _local_dict = _type_dict_descriptor.__get__(getattr(_local_thread_mod, '_local', type))
    _local_ga_descriptor = _local_dict.get('__getattribute__')
    del _local_thread_mod, _local_dict
except Exception:
    pass


log = get_logger(__name__)


ACQUIRE_RELEASE_CO_NAMES: frozenset[str] = frozenset(["_acquire", "_release"])
ENTER_EXIT_CO_NAMES: frozenset[str] = frozenset(
    ["acquire", "release", "__enter__", "__exit__", "__aenter__", "__aexit__"]
)

# Modules whose internal lock allocations are always excluded from profiling,
# regardless of user config. Do NOT remove stdlib entries — they prevent double-counting when
# multiple collectors (Lock + Semaphore + Condition) are active simultaneously.
_ALWAYS_EXCLUDED_MODULES: frozenset = frozenset({
    "threading",
    "asyncio",
    "concurrent",
})

cdef extern from "Python.h":
    PyFrameObject* PyEval_GetFrame()

# Source of _ProfiledLock._profiling_generation values; never reused, so 0 always means stopped.
cdef unsigned long long _last_profiling_generation = 0

# Telemetry counters for lock profiler overhead, reset on each read.
cdef long long _telemetry_events_sampled = 0
cdef long long _telemetry_acquire_overhead_total_ns = 0
cdef long long _telemetry_acquire_overhead_count = 0


@forksafe.register
def _reset_telemetry_after_fork():
    global _telemetry_events_sampled, _telemetry_acquire_overhead_total_ns, _telemetry_acquire_overhead_count
    _telemetry_events_sampled = 0
    _telemetry_acquire_overhead_total_ns = 0
    _telemetry_acquire_overhead_count = 0


def _get_and_reset_lock_telemetry():
    """Return accumulated lock telemetry counters and reset them.

    Called once per flush cycle from the scheduler.
    Returns (events_sampled, acquire_overhead_total_ns, acquire_overhead_count).
    """
    global _telemetry_events_sampled, _telemetry_acquire_overhead_total_ns, _telemetry_acquire_overhead_count
    cdef long long events = _telemetry_events_sampled
    cdef long long overhead_ns = _telemetry_acquire_overhead_total_ns
    cdef long long overhead_count = _telemetry_acquire_overhead_count
    _telemetry_events_sampled = 0
    _telemetry_acquire_overhead_total_ns = 0
    _telemetry_acquire_overhead_count = 0
    return events, overhead_ns, overhead_count


cdef tuple _current_thread():
    thread_id: int = _thread.get_ident()
    return thread_id, get_thread_name(thread_id)


cdef object _caller_frame():
    """Return the innermost complete Python frame, or None if there is none.

    Cython functions push no frames, so this is the frame of the Python code that called into this
    module. Unlike sys._getframe(0), PyEval_GetFrame() skips incomplete frames on Python 3.12+.
    When a Python function called from C returns, its frame is unlinked before its locals are
    cleared, so a lock acquired by a dying local's destructor would otherwise see the C entry
    frame, whose fields are uninitialized.
    """
    cdef PyFrameObject* frame = PyEval_GetFrame()
    if frame is NULL:
        return None
    return <object><PyObject*>frame


def _get_original_lock_class(module_name: str, class_name: str) -> Callable[..., Any]:
    """Reconstruct the original lock class when unpickling. Since this is a module-level function, it can be pickled."""
    import importlib

    module: ModuleType = importlib.import_module(module_name)
    obj: Union[_LockAllocatorWrapper, Callable[..., Any]] = getattr(module, class_name)

    # If the object is still wrapped (profiling active in this process), unwrap it. Else, return the original object.
    if isinstance(obj, _LockAllocatorWrapper) and obj._original_class:
        return obj._original_class

    return obj


def _create_original_lock_instance(module_name: str, class_name: str) -> Any:
    """Create an instance of the original lock class when unpickling a _ProfiledLock."""
    # Map internal _thread types to their threading module counterparts, as they're not directly accessible.
    if module_name == "_thread":
        if class_name == "lock":
            module_name, class_name = "threading", "Lock"
        elif class_name == "RLock":
            module_name, class_name = "threading", "RLock"

    lock_class: Callable[..., Any] = _get_original_lock_class(module_name, class_name)
    return lock_class()


class _ProfiledLock:
    """
    Lightweight lock wrapper that profiles lock acquire/release operations.
    It intercepts lock methods without the overhead of a full proxy object.
    """

    __slots__ = (
        "__wrapped__",
        "tracer",
        "capture_sampler",
        "init_location",
        "acquired_time",
        "acquired_generation",
        "name",
    )

    # Set on subclassses by LockCollector start/stop.
    # Locks may outlive the collector that created them, and Locks need to know
    # that they should not emit samples after the Profiler has stopped.
    # 0 means stopped; each start sets a new value, so an operation that began under
    # a previous collector run is not recorded after a restart.
    _profiling_generation: ClassVar[int] = 0

    def __init__(
        self,
        wrapped: Any,
        tracer: Optional[Tracer],
        capture_sampler: collector.CaptureSampler,
    ) -> None:
        self.__wrapped__: Any = wrapped
        self.tracer: Optional[Tracer] = tracer
        self.capture_sampler: collector.CaptureSampler = capture_sampler
        frame: Optional[FrameType] = _caller_frame()
        if frame is None:
            # Shallow call stacks can happen in edge cases (e.g., interpreter bootstrap).
            if config.enable_asserts:
                raise ValueError("call stack is not deep enough")
            self.init_location = "unknown:0"
        else:
            code: CodeType = frame.f_code
            self.init_location = "%s:%d" % (os.path.basename(code.co_filename), frame.f_lineno)
        self.acquired_time: Optional[int] = None
        self.acquired_generation: int = 0
        self.name: Optional[str] = None

    # gevent compatibility — gevent's _patch_existing_locks calls
    # type(threading.RLock()) to determine the RLock type, then scans gc.get_objects()
    # for instances of that type. When our wrapper is on threading.RLock, the type is
    # _ProfiledLock, so ALL profiled lock instances match. gevent then checks each for
    # _owner/_RLock__owner; without this property, non-RLock wrappers (e.g. Lock) fail
    # the check, causing AssertionError("Found unknown lock implementation").
    @property
    def _owner(self) -> int | None:
        return getattr(self.__wrapped__, "_owner", None)

    @_owner.setter
    def _owner(self, value: int) -> None:
        try:
            self.__wrapped__._owner = value
        except (AttributeError, TypeError):
            pass

    # DUNDER methods

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _ProfiledLock):
            return bool(self.__wrapped__ == other.__wrapped__)
        return bool(self.__wrapped__ == other)

    def __getattr__(self, name: str) -> Any:
        # Delegates acquire_lock, release_lock, locked_lock, and any future methods
        return getattr(self.__wrapped__, name)

    def __hash__(self) -> int:
        return hash(self.__wrapped__)

    def __repr__(self) -> str:
        return "<_ProfiledLock(%r) at %s>" % (self.__wrapped__, self.init_location)

    def __reduce__(self) -> tuple[Callable[[str, str], Any], tuple[str, str]]:
        """Support pickling by returning the wrapped lock.

        In the context of multiprocessing, the child process will get the unwrapped lock class, which will be re-wrapped
        if profiling is enabled there.
        """
        wrapped_type: type[Any] = type(self.__wrapped__)
        return (
            _create_original_lock_instance,
            (wrapped_type.__module__, wrapped_type.__qualname__),
        )

    # Regular methods

    def locked(self) -> bool:
        """Return True if lock is currently held."""
        return bool(self.__wrapped__.locked())

    def acquire(self, *args: Any, **kwargs: Any) -> Any:
        return self._acquire(self.__wrapped__.acquire, *args, **kwargs)

    def __enter__(self, *args: Any, **kwargs: Any) -> Any:
        return self._acquire(self.__wrapped__.__enter__, *args, **kwargs)

    def __aenter__(self, *args: Any, **kwargs: Any) -> Any:
        return self._acquire(self.__wrapped__.__aenter__, *args, **kwargs)

    def _acquire(self, inner_func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        global _telemetry_acquire_overhead_total_ns, _telemetry_acquire_overhead_count
        cdef CaptureSampler sampler = <CaptureSampler>self.capture_sampler
        cdef unsigned long long generation = self._profiling_generation
        if generation == 0:
            # acquired_time may still be set by an acquire sampled before stop, so skip the assert below.
            return inner_func(*args, **kwargs)

        if not sampler.capture():
            if config.enable_asserts:
                # Ensure acquired_time is not set when acquire is not sampled
                # (else a bogus release sample is produced)
                assert self.acquired_time is None or self.acquired_generation != generation, (
                    "Expected acquired_time to be None when acquire is not sampled, got %r" % (self.acquired_time,)
                )  # nosec

            return inner_func(*args, **kwargs)

        cdef long long start = time.monotonic_ns()
        cdef long long after_lock
        cdef long long end
        result: Any = None
        error_info: Optional[tuple[BaseException, Optional[TracebackType]]] = None
        try:
            result = inner_func(*args, **kwargs)
        except BaseException as exc:
            error_info = (exc, exc.__traceback__)

        after_lock = time.monotonic_ns()

        if result is False and error_info is None:
            return result

        # A blocking acquire can finish after the collector stopped (or stopped and
        # restarted), so check that the same collector run is still active.
        if self._profiling_generation == generation:
            self.acquired_time = after_lock
            self.acquired_generation = generation
            try:
                self._update_name()
                self._flush_sample(start, after_lock, True)
            except AssertionError:
                if config.enable_asserts:
                    raise
            except Exception:
                pass  # nosec

            end = time.monotonic_ns()
            # Overhead is the time spent in instrumentation (after the lock was acquired),
            # regardless of whether a sample was produced.
            _telemetry_acquire_overhead_total_ns += end - after_lock
            _telemetry_acquire_overhead_count += 1

        if error_info is not None:
            err: BaseException
            tb: Optional[TracebackType]
            err, tb = error_info
            raise err.with_traceback(tb)

        return result

    def release(self, *args: Any, **kwargs: Any) -> Any:
        return self._release(self.__wrapped__.release, *args, **kwargs)

    def __exit__(self, *args: Any, **kwargs: Any) -> None:
        self._release(self.__wrapped__.__exit__, *args, **kwargs)

    def __aexit__(self, *args: Any, **kwargs: Any) -> Any:
        return self._release(self.__wrapped__.__aexit__, *args, **kwargs)

    def _release(self, inner_func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        start: Optional[int] = getattr(self, "acquired_time", None)
        self.acquired_time = None

        # Note: this can raise an exception. We don't catch it because we
        # want to be transparent about errors (for obvious reasons) and we
        # don't need to "look" at the errors because we're not capturing them
        # anywhere.
        # What comes next in the function is only code for sampling the lock
        # release, so it is irrelevant if it fails.
        result = inner_func(*args, **kwargs)

        # Skip holds that began under a previous collector run: the duration would span the stopped interval.
        if start is None or self.acquired_generation != self._profiling_generation:
            return result

        try:
            self._flush_sample(start, time.monotonic_ns(), False)
        except AssertionError:
            if config.enable_asserts:
                raise
        except Exception:
            pass  # nosec

        return result

    def _flush_sample(self, long long start, long long end, bint is_acquire) -> None:
        """Push lock profiling data to ddup."""
        global _telemetry_events_sampled
        cdef long long duration_ns = end - start
        try:
            handle: ddup.SampleHandle = ddup.SampleHandle()

            handle.push_monotonic_ns(end)

            lock_name: str = "%s:%s" % (self.init_location, self.name) if self.name else self.init_location
            handle.push_lock_name(lock_name)

            if is_acquire:
                handle.push_acquire(duration_ns, 1)
            else:
                handle.push_release(duration_ns, 1)

            thread_id: int
            thread_name: str
            thread_id, thread_name = _current_thread()

            task_id: Optional[int]
            task_name: Optional[str]
            task_frame: Optional[FrameType]
            task_id, task_name, task_frame = _c_get_task()

            handle.push_task_id(task_id)
            handle.push_task_name(task_name)

            thread_native_id: int = get_thread_native_id(thread_id)
            handle.push_threadinfo(thread_id, thread_native_id, thread_name)

            if self.tracer is not None:
                handle.push_span(self.tracer.current_span())

            # If we can't get the task frame, we use the caller frame.
            frame: Optional[FrameType] = task_frame or _caller_frame()
            if frame is None:
                # No complete Python frame to attribute this sample to.
                return
            handle.push_pyframes(frame)

            handle.flush_sample()
            _telemetry_events_sampled += 1
        except AssertionError:
            if config.enable_asserts:
                raise
        except Exception:
            # Instrumentation must never crash user code
            pass  # nosec

    def _find_name(self, var_dict: dict[str, Any]) -> Optional[str]:
        """Search var_dict for the variable name that holds this lock.

        Called from _update_name while the profiled lock is already held by
        _acquire.  Every operation must be safe against re-entrant lock
        acquisition: no application-level __getattr__, __getattribute__,
        __dict__ property, metaclass hook, or descriptor __get__ may execute.

        For each (name, value) pair in var_dict (frame locals or globals):

        1. Skip dunder names and modules.
        2. If value is this lock, return name immediately (direct reference).
        3. If lock.name_inspect_dir is enabled, try to find this lock as an
           attribute of value.  The search has three tiers, tried in order:
           a) Instance dict scan — look for this lock in value's __dict__:
              - Walk type(value).__mro__ via C-level type descriptors
                (_type_mro_descriptor, _type_dict_descriptor) to find the
                __dict__ entry without invoking metaclass hooks.
              - If the __dict__ entry is a getset_descriptor or
                member_descriptor (C-level, standard for regular classes and
                types.SimpleNamespace), use getattr(value, "__dict__") to
                retrieve the instance dict.  The C descriptor satisfies the
                lookup before __getattr__ is considered.
              - If the __dict__ entry is a Python descriptor (has __get__,
                e.g. property): reject, unless the value inherits
                _thread._local's local_getattro (identity-checked against
                _local_ga_descriptor), which bypasses __dict__ descriptors and
                returns the per-thread dict directly.
              - If the __dict__ entry is a non-descriptor (e.g. __dict__ = None
                on a __slots__ class): getattr returns it; isinstance(dict)
                fails; fall through to the slot scan.
              - If no __dict__ entry exists in any MRO class: only call getattr
                if the type inherits _thread._local's local_getattro (same
                identity check).  Otherwise skip — getattr would invoke
                __getattr__ on slots-only types.
              - If the retrieved dict contains this lock, return the attribute
                name.
           b) Slot scan — for each __slots__ entry in each MRO class:
              - Get the slot descriptor from the class dict that defined it.
              - Only invoke it if it is a member_descriptor (C-level struct
                offset read).  This bypasses __getattr__ and any property that
                shadows an inherited slot name.
              - Catch AttributeError for unset slots.
              - If the slot value IS this lock, return the attribute name.
              The slot scan always runs (even when the dict scan was rejected),
              because member_descriptor.__get__ never executes application code.
        4. If no match is found across all var_dict entries, return None.
           _update_name calls _find_name on f_locals then f_globals; if both
           return None, the lock name is set to empty string.
        """
        cdef str name
        cdef str attribute
        cdef object value
        cdef object instance_dict
        cdef object klass
        cdef object attr_val
        for name, value in var_dict.items():
            if name.startswith("__") or isinstance(value, ModuleType):
                continue

            if value is self:
                return name

            if config.lock.name_inspect_dir:
                # Use __dict__ rather than dir + getattr to avoid invoking
                # arbitrary descriptors. Some third-party descriptors (e.g. Ray's get_actor_name)
                # crash the process when accessed from a non-actor worker context.
                instance_dict = None
                dict_rejected = False
                dict_found = False
                for klass in _type_mro_descriptor.__get__(type(value)):
                    class_dict = _type_dict_descriptor.__get__(klass)
                    if '__dict__' not in class_dict:
                        continue
                    dict_found = True
                    dict_descriptor = class_dict['__dict__']
                    desc_type = type(dict_descriptor)
                    if desc_type is not _GETSET_DESCRIPTOR_TYPE and desc_type is not _MEMBER_DESCRIPTOR_TYPE:
                        for desc_klass in _type_mro_descriptor.__get__(desc_type):
                            if '__get__' in _type_dict_descriptor.__get__(desc_klass):
                                dict_rejected = True
                                break
                    break
                if dict_rejected and _local_ga_descriptor is not None:
                    for klass in _type_mro_descriptor.__get__(type(value)):
                        class_dict = _type_dict_descriptor.__get__(klass)
                        if '__getattribute__' in class_dict:
                            if class_dict['__getattribute__'] is _local_ga_descriptor:
                                dict_rejected = False
                            break
                if not dict_rejected:
                    if dict_found:
                        # Safe C descriptor exists; getattr respects
                        # __getattribute__ overrides (wrapt) and thread-
                        # local resolution.  The data descriptor satisfies
                        # the lookup before __getattr__ is considered.
                        instance_dict = getattr(value, "__dict__", None)
                    else:
                        # No __dict__ descriptor at all.  getattr is safe
                        # when __getattr__ is absent (returns None) or the
                        # type inherits _thread._local's local_getattro
                        # (supplies the per-thread dict natively).
                        has_getattr = False
                        for klass in _type_mro_descriptor.__get__(type(value)):
                            if '__getattr__' in _type_dict_descriptor.__get__(klass):
                                has_getattr = True
                                break
                        if not has_getattr:
                            instance_dict = getattr(value, "__dict__", None)
                        elif _local_ga_descriptor is not None:
                            for klass in _type_mro_descriptor.__get__(type(value)):
                                class_dict = _type_dict_descriptor.__get__(klass)
                                if '__getattribute__' in class_dict:
                                    if class_dict['__getattribute__'] is _local_ga_descriptor:
                                        instance_dict = getattr(value, "__dict__", None)
                                    break
                    # Accept both dict (instance) and mappingproxy (class
                    # object, e.g. cls.lock in a classmethod).
                    if isinstance(instance_dict, (dict, _MAPPING_PROXY_TYPE)):
                        for attribute, attr_val in instance_dict.items():
                            if not attribute.startswith("__") and attr_val is self:
                                return attribute
                        # Dict found and scanned; skip the slot scan to
                        # avoid iterating a potentially custom __slots__
                        # iterable that could execute application code.
                        continue

                # Slot scan: enumerate member_descriptors from each class
                # dict directly rather than iterating __slots__ (which
                # could be a custom iterable).  member_descriptor.__get__
                # is a C-level struct offset read.
                for klass in _type_mro_descriptor.__get__(type(value)):
                    class_dict = _type_dict_descriptor.__get__(klass)
                    for attribute, slot_desc in class_dict.items():
                        if attribute.startswith("__"):
                            continue
                        if type(slot_desc) is not _MEMBER_DESCRIPTOR_TYPE:
                            continue
                        try:
                            if slot_desc.__get__(value) is self:
                                return attribute
                        except AttributeError:
                            pass
        return None

    def _update_name(self) -> None:
        """Get lock variable name from the caller's frame."""
        if self.name is not None:
            return

        try:
            frame: Optional[FrameType] = _caller_frame()
            if frame is None:
                return
            self.name = self._find_name(frame.f_locals) or self._find_name(frame.f_globals) or ""
        except AssertionError:
            if config.enable_asserts:
                raise
        except Exception:
            # Instrumentation must never crash user code
            pass  # nosec


class _LockAllocatorWrapper:
    """Wrapper for lock allocator functions that prevents method binding.

    For simple locks (Lock, RLock), this wrapper just intercepts instantiation.

    For class-based locks with inheritance (Semaphore, BoundedSemaphore), this wrapper
    also handles the case where a subclass calls Parent.__init__(self, value). Example:

        # In Python's threading.py:
        class BoundedSemaphore(Semaphore):
            def __init__(self, value=1):
                Semaphore.__init__(self, value)  # <-- We intercept this!
                self._initial_value = value

    When we patch threading.Semaphore with this wrapper, the call to Semaphore.__init__
    goes to our __init__, which detects the inheritance case and delegates to the
    original Semaphore.__init__.
    """

    __slots__ = ("_func", "_original_class")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # This __init__ handles TWO different cases:
        #
        # Case 1 - Normal wrapper initialization (most common):
        #   Called when setting up the profiling wrapper.
        #
        # Case 2 - Inheritance delegation (Semaphore/BoundedSemaphore only):
        #   We detect this by checking if args[0] is an instance of the original class.

        # Case 2: inheritance call where first arg is an instance being initialized
        # This happens when BoundedSemaphore.__init__ calls Semaphore.__init__(self, value)
        if args and hasattr(self, "_original_class") and self._original_class is not None:
            first_arg: Any = args[0]
            if isinstance(first_arg, self._original_class):
                # Delegate to the real Semaphore.__init__
                self._original_class.__init__(*args, **kwargs)
                return

        # Case 1: Normal wrapper initialization
        self._func: Callable[..., Any]
        self._original_class: Optional[type[Any]]
        if args:
            self._func = args[0]
            self._original_class = kwargs.get("original_class") or (args[1] if len(args) > 1 else None)
        else:
            self._func = kwargs.get("func")  # type: ignore[assignment]
            self._original_class = kwargs.get("original_class")

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._func(*args, **kwargs)

    def __get__(self, instance: Any, owner: Optional[type[Any]] = None) -> _LockAllocatorWrapper:
        # Prevent automatic method binding (e.g., Foo.lock_class = threading.Lock)
        return self

    def __getattr__(self, name: str) -> Any:
        # Delegate attribute access to the original class.
        # This is needed for Semaphore/BoundedSemaphore inheritance where code accesses
        # Semaphore.__init__ c-tor through our wrapper.
        original_class: Optional[type[Any]] = object.__getattribute__(self, "_original_class")
        if original_class is not None:
            return getattr(original_class, name)
        raise AttributeError("'%s' object has no attribute '%s'" % (type(self).__name__, name))

    def __or__(self, other: Optional[type[Any]]) -> Any:
        """Support PEP 604 type union syntax (e.g., asyncio.Condition | None)."""
        return (self._original_class | other) if isinstance(self._original_class, type) else NotImplemented

    def __ror__(self, other: Optional[type[Any]]) -> Any:
        """Support PEP 604 type union syntax (e.g., None | asyncio.Condition)."""
        return (other | self._original_class) if isinstance(self._original_class, type) else NotImplemented

    def __mro_entries__(self, bases: tuple[Any, ...]) -> tuple[type[Any], ...]:
        """Support subclassing the wrapped lock type (PEP 560).

        When custom lock types inherit from a wrapped lock
        (e.g. neo4j's AsyncRLock that inherits from asyncio.Lock), program error with:
        > TypeError: _LockAllocatorWrapper.__init__() takes 2 positional arguments but 4 were given

        This method returns the actual object type to be used as the base class.
        """
        return (self._original_class,)  # type: ignore[return-value]

    def __reduce__(self) -> tuple[Callable[[str, str], Callable[..., Any]], tuple[str, str]]:
        """Support pickling by returning the original class.

        In the context of multiprocessing, the child process will get the unwrapped lock class, which will be re-wrapped
        if profiling is enabled there.
        """
        if self._original_class is None:
            raise TypeError("Cannot pickle uninitialized _LockAllocatorWrapper")

        return (
            _get_original_lock_class,
            (self._original_class.__module__, self._original_class.__qualname__),
        )


class LockCollector(collector.CaptureSamplerCollector):
    """Record lock usage."""

    PROFILED_LOCK_CLASS: type[_ProfiledLock]
    MODULE: ModuleType  # e.g., threading module
    PATCHED_LOCK_NAME: str  # e.g., "Lock", "RLock", "Semaphore"

    _active_collectors: ClassVar[set[LockCollector]] = set()
    _gevent_hook_registered: ClassVar[bool] = False
    _gevent_monkey_wrapped: ClassVar[bool] = False

    @classmethod
    def _ensure_gevent_monkey_hook(cls) -> None:
        """Register a one-time hook to detect gevent monkey-patching.

        When gevent.monkey.patch_all or patch_thread runs, it replaces
        threading lock primitives in-place, destroying our _LockAllocatorWrapper.
        This hook wraps those functions so we can re-apply lock profiling afterwards.
        """
        if cls._gevent_hook_registered:
            return

        cls._gevent_hook_registered = True

        if "gevent.monkey" in sys.modules:
            cls._wrap_gevent_monkey(sys.modules["gevent.monkey"])

        ModuleWatchdog.register_module_hook("gevent.monkey", cls._wrap_gevent_monkey)

    @classmethod
    def _wrap_gevent_monkey(cls, gevent_monkey: ModuleType) -> None:
        """Wrap gevent.monkey.patch_all and patch_thread with a post-callback."""
        if cls._gevent_monkey_wrapped:
            return

        cls._gevent_monkey_wrapped = True

        original_patch_all: Callable[..., Any] = gevent_monkey.patch_all
        original_patch_thread: Callable[..., Any] = gevent_monkey.patch_thread

        @functools.wraps(original_patch_all)
        def _wrapped_patch_all(*args: Any, **kwargs: Any) -> Any:
            result: Any = original_patch_all(*args, **kwargs)
            cls._repatch_after_gevent_monkey()
            return result

        @functools.wraps(original_patch_thread)
        def _wrapped_patch_thread(*args: Any, **kwargs: Any) -> Any:
            result: Any = original_patch_thread(*args, **kwargs)
            cls._repatch_after_gevent_monkey()
            return result

        gevent_monkey.patch_all = _wrapped_patch_all
        gevent_monkey.patch_thread = _wrapped_patch_thread

        if hasattr(gevent_monkey, "is_module_patched") and gevent_monkey.is_module_patched("threading"):
            cls._repatch_after_gevent_monkey()

    @classmethod
    def _repatch_after_gevent_monkey(cls) -> None:
        """Re-apply lock profiling patches on any collector whose wrapper was overwritten."""
        collector: LockCollector
        for collector in list(cls._active_collectors):
            current: Callable[..., Any] = collector._get_patch_target()
            if not isinstance(current, _LockAllocatorWrapper):
                log.debug(
                    "[profiling] %s: gevent monkey-patching overwrote lock profiler wrapper on %s.%s; re-applying.",
                    type(collector).__name__,
                    collector.MODULE.__name__,
                    collector.PATCHED_LOCK_NAME,
                )
                collector.patch()

    def __init__(
        self,
        tracer: Optional[Tracer] = None,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.tracer: Optional[Tracer] = tracer
        self._original_lock: Optional[Callable[..., Any]] = None
        self._reimport_hook: Optional[Callable[[ModuleType], None]] = None

    def _get_patch_target(self) -> Callable[..., Any]:
        return cast(Callable[..., Any], getattr(self.MODULE, self.PATCHED_LOCK_NAME))

    def _set_patch_target(self, value: Union[_LockAllocatorWrapper, Callable[..., Any], None]) -> None:
        setattr(self.MODULE, self.PATCHED_LOCK_NAME, value)

    def _start_service(self) -> None:
        """Start collecting lock usage."""
        _c_initialize_gevent_support()
        self.patch()
        global _last_profiling_generation
        _last_profiling_generation += 1
        self.PROFILED_LOCK_CLASS._profiling_generation = _last_profiling_generation

        LockCollector._active_collectors.add(self)
        LockCollector._ensure_gevent_monkey_hook()

        # Register a hook to re-apply patches if the target module is
        # re-imported after cleanup_loaded_modules() discards it from sys.modules.
        # Without this, ddtrace-run + gevent installed = lock profiling silently broken.
        module_name: str = self.MODULE.__name__
        patched_module_id: int = id(self.MODULE)

        def _on_module_reimport(new_module: ModuleType) -> None:
            nonlocal patched_module_id
            if id(new_module) == patched_module_id:
                return
            log.warning(
                (
                    "%s: target module %r was re-imported (id %#x -> %#x); "
                    "re-applying lock profiling patches. "
                    "This typically happens when gevent is installed and cleanup_loaded_modules() "
                    "discards the previously-patched module from sys.modules."
                ),
                type(self).__name__,
                module_name,
                patched_module_id,
                id(new_module),
            )
            self.unpatch()
            self.MODULE = new_module
            self.patch()
            patched_module_id = id(new_module)

        self._reimport_hook = _on_module_reimport
        ModuleWatchdog.register_module_hook(module_name, self._reimport_hook)

        super(LockCollector, self)._start_service()  # type: ignore[safe-super]

    def _stop_service(self) -> None:
        """Stop collecting lock usage."""
        super(LockCollector, self)._stop_service()  # type: ignore[safe-super]
        self.PROFILED_LOCK_CLASS._profiling_generation = 0
        self.unpatch()
        LockCollector._active_collectors.discard(self)
        if self._reimport_hook is not None:
            ModuleWatchdog.unregister_module_hook(self.MODULE.__name__, self._reimport_hook)
            self._reimport_hook = None

    def patch(self) -> None:
        """Patch the module for tracking lock allocation."""
        original_lock: Callable[..., Any] = self._get_patch_target()
        if isinstance(original_lock, _LockAllocatorWrapper):
            log.debug(
                "[profiling] %s: %s.%s is already patched, skipping to avoid double-wrapping.",
                type(self).__name__,
                self.MODULE.__name__,
                self.PATCHED_LOCK_NAME,
            )

            # preserve for unpatch()
            self._original_lock = original_lock._original_class
            return
        self._original_lock = original_lock

        # Merge user-configured exclusions with the always-excluded stdlib modules.
        # _ALWAYS_EXCLUDED_MODULES prevents double-counting when multiple collectors
        # (Lock + Semaphore + Condition) are active.
        exclude_exact: frozenset[str] = (
            config.lock.exclude_modules | _ALWAYS_EXCLUDED_MODULES
        )
        exclude_dotted: tuple[str, ...] = tuple(p + "." for p in exclude_exact)

        def _profiled_allocate_lock(*args: Any, **kwargs: Any) -> Any:
            """Return a profiled lock, or a native lock for excluded modules."""
            cdef str caller_module
            try:
                caller_frame: Optional[FrameType] = _caller_frame()
                caller_module = caller_frame.f_globals.get("__name__", "") if caller_frame is not None else ""
                if caller_module in exclude_exact or caller_module.startswith(exclude_dotted):
                    return original_lock(*args, **kwargs)
            except (ValueError, AttributeError, OSError):
                pass

            return self.PROFILED_LOCK_CLASS(
                wrapped=original_lock(*args, **kwargs),
                tracer=self.tracer,
                capture_sampler=self._capture_sampler,
            )

        self._set_patch_target(_LockAllocatorWrapper(_profiled_allocate_lock, original_class=original_lock))

    def unpatch(self) -> None:
        """Unpatch the threading module for tracking lock allocation."""
        # If _start_service failed before patch ran (e.g. _c_initialize_gevent_support raised),
        # _original_lock is still None; restoring it would set the module attribute to None.
        if self._original_lock is None:
            return

        self._set_patch_target(self._original_lock)
