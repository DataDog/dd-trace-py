import types

import bm

from ddtrace.trace import Span


def _raise_leaf():
    raise ValueError("boom")


def _recurse(depth, fn):
    if depth == 0:
        return fn()
    return _recurse(depth - 1, fn)


def _chain():
    try:
        _raise_leaf()
    except ValueError as e:
        raise RuntimeError("wrapped") from e


def _dynamic_leaf():
    raise ValueError("boom")


class SpanErrorTraceback(bm.Scenario):
    """Cost of ``Span.set_exc_info`` (formatting ``error.stack``) for different exception shapes.

    - ``same_site``: raised from the same place at ``depth`` frames, over and over.
    - ``many_callers``: a shared stack of ``depth`` frames reached from ``ncallers`` distinct call sites.
    - ``dynamic_leaf``: a stable stack of ``depth`` frames whose leaf is a code object that is new on every error.
    - ``chained``: ``raise ... from ...`` (uses the stdlib formatting path).
    """

    kind: str
    depth: int
    ncallers: int

    def run(self):
        kind = self.kind
        depth = self.depth
        ncallers = self.ncallers

        # distinct code objects: give each caller a different constant
        callers = []
        for i in range(ncallers):
            namespace = {}
            exec(compile("def caller(fn):\n    return fn() or %d\n" % i, __file__, "exec"), namespace)
            callers.append(namespace["caller"])

        # Template for the dynamic leaf. Every error gets a fresh copy of its code object (``code.replace()``), which
        # is what code compiled at runtime looks like to the cache, without paying for ``compile`` in the timings
        base_code = _dynamic_leaf.__code__

        def fresh_leaf():
            return types.FunctionType(base_code.replace(), globals())

        def raise_once(i):
            if kind == "same_site":
                _recurse(depth, _raise_leaf)
            elif kind == "many_callers":
                callers[i % ncallers](lambda: _recurse(depth, _raise_leaf))
            elif kind == "dynamic_leaf":
                leaf = fresh_leaf()
                _recurse(depth, leaf)
            elif kind == "chained":
                _recurse(depth, _chain)

        def _(loops):
            import sys

            for i in range(loops):
                span = Span("test.span")
                try:
                    raise_once(i)
                except Exception:
                    span.set_exc_info(*sys.exc_info())

        yield _
