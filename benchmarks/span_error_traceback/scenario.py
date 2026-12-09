from itertools import cycle
from itertools import islice
from typing import Any

import bm

from ddtrace.trace import Span


def _raise_leaf() -> None:
    raise ValueError("boom")


def _recurse(depth: int, fn: Any) -> Any:
    if depth == 0:
        return fn()
    return _recurse(depth - 1, fn)


def _chain() -> None:
    try:
        _raise_leaf()
    except ValueError as e:
        raise RuntimeError("wrapped") from e


def _capture(fn: Any) -> tuple[type, BaseException, Any]:
    """Run ``fn`` and return the ``(type, value, traceback)`` it raises."""
    try:
        fn()
    except Exception as e:
        return type(e), e, e.__traceback__
    raise AssertionError("did not raise")


class SpanErrorTraceback(bm.Scenario):
    """Cost of ``Span.set_exc_info`` (formatting ``error.stack`` and setting the error tags) in steady state.

    The span and the exceptions are created once, outside of the timed loop, so only ``set_exc_info`` is measured.

    - ``same_site``: an exception raised ``depth`` frames deep from the same place.
    - ``many_callers``: ``ncallers`` exceptions that share a ``depth`` frames stack but come from distinct call sites.
    - ``chained``: ``raise ... from ...`` (formatted by the stdlib).

    DEV: The first pass over the exceptions fills the traceback cache, so the numbers describe the cache-hit path.
    The cost of a miss is paid once per code location and is not measured here.
    """

    kind: str
    depth: int
    ncallers: int

    def run(self):
        depth = self.depth
        span = Span("test.span")

        if self.kind == "same_site":
            exceptions = [_capture(lambda: _recurse(depth, _raise_leaf))]
        elif self.kind == "many_callers":
            callers = []
            for i in range(self.ncallers):
                # a different constant per caller gives each one its own code object
                namespace: dict[str, Any] = {}
                exec(compile("def caller(fn):\n    return fn() or %d\n" % i, __file__, "exec"), namespace)
                callers.append(namespace["caller"])
            exceptions = [_capture(lambda c=c: c(lambda: _recurse(depth, _raise_leaf))) for c in callers]
        elif self.kind == "chained":
            exceptions = [_capture(lambda: _recurse(depth, _chain))]
        else:
            raise ValueError("unknown kind %r" % self.kind)

        def _(loops):
            set_exc_info = span.set_exc_info
            for exc_info in islice(cycle(exceptions), loops):
                set_exc_info(*exc_info)

        yield _
