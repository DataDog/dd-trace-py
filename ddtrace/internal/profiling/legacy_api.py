"""Support for the profiler classes that ddtrace keeps under their old public names and signatures.

datadog-profiling's collectors and scheduler take callables instead of the tracer. ddtrace keeps the old
constructors, which take the tracer, as subclasses that turn it into these callables once, at construction.
The profiler creates the datadog-profiling classes, so each subclass also stands for its base in isinstance and
issubclass checks.
"""

import abc
from types import ModuleType
import typing as t

from _datadog_profiling.collector import _lock


class LegacyClassMeta(abc.ABCMeta):
    """Metaclass of a legacy class that stands for the datadog-profiling class it extends.

    The legacy class sets _legacy_base to that class. Its own subclasses are checked as usual.
    """

    def __instancecheck__(cls, instance: t.Any) -> bool:
        base = cls.__dict__.get("_legacy_base")
        if base is None:
            return super().__instancecheck__(instance)
        # type's checks follow the MRO only. ABCMeta's checks on the base would visit its subclasses, this class
        # among them, and come back here.
        return type.__instancecheck__(base, instance)

    def __subclasscheck__(cls, subclass: type) -> bool:
        base = cls.__dict__.get("_legacy_base")
        if base is None:
            return super().__subclasscheck__(subclass)
        return type.__subclasscheck__(base, subclass)


class LegacyLockCollector(_lock.LockCollector):
    """Mixin for a legacy lock collector, which takes the tracer as its first argument.

    The lock collectors call current_span for each sampled lock event. The tracer's bound method is that
    callable, so the tracer adds no call per event.
    """

    tracer: t.Any

    def __init__(self, tracer: t.Any = None, *args: t.Any, **kwargs: t.Any) -> None:
        current_span = kwargs.pop("current_span", None)
        if tracer is not None:
            if current_span is not None:
                raise TypeError("pass tracer or current_span, not both")
            current_span = tracer.current_span
        # The positional arguments that follow are the same in both signatures.
        super().__init__(current_span, *args, **kwargs)
        self.tracer = tracer


def module_getattr(name: str, shared: ModuleType) -> t.Callable[[str], t.Any]:
    """Return a module __getattr__ that reads the names a legacy module does not define from shared.

    The names are read on each access, so the legacy module sees the current state of the shared module.
    """

    def __getattr__(attribute: str) -> t.Any:
        try:
            return getattr(shared, attribute)
        except AttributeError:
            raise AttributeError(f"module {name!r} has no attribute {attribute!r}") from None

    return __getattr__
