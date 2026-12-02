"""Cached formatting of exception tracebacks for error spans.

``traceback.print_exception`` is the dominant cost of recording an error on a span: on Python 3.11+ it re-parses the
source of every frame to compute the caret markers. The text for one traceback entry is fully determined by the code
object and the instruction offset (``lasti``) of that frame (plus the source file contents), so it is cached per
frame and shared by every call path that goes through that frame.

The cache is keyed on ``id(code)`` and holds only a weak reference to the code object, so it never keeps code (for
example dynamically compiled code or unloaded modules) alive: the entry is dropped when the code object is collected.
Code objects are *not* used as keys directly because ``code.__eq__``/``hash`` ignore ``co_filename``, which would let
two different files with identical code share an entry.
"""

import builtins
from collections import deque
import traceback
from types import CodeType
from types import TracebackType
from typing import Callable
from typing import Optional
from weakref import ref


# id(code) -> (weakref to code, {(lasti, lineno): formatted frame text})
_FRAME_CACHE: dict[int, tuple["ref[CodeType]", dict[tuple[int, int], str]]] = {}
_BASE_EXCEPTION_GROUP = getattr(builtins, "BaseExceptionGroup", ())
# Same value as traceback._RECURSIVE_CUTOFF: more than this many identical consecutive frames are collapsed
_RECURSIVE_CUTOFF = 3


def _evict(code_id: int) -> Callable[["ref[CodeType]"], None]:
    def _callback(wr: "ref[CodeType]") -> None:
        entry = _FRAME_CACHE.get(code_id)
        # The id may have been reused by a newer code object: only drop our own entry
        if entry is not None and entry[0] is wr:
            _FRAME_CACHE.pop(code_id, None)

    return _callback


def _format_frame(tb: TracebackType) -> str:
    code = tb.tb_frame.f_code
    code_id = id(code)
    entry = _FRAME_CACHE.get(code_id)
    if entry is None or entry[0]() is not code:
        entry = (ref(code, _evict(code_id)), {})
        _FRAME_CACHE[code_id] = entry
    key = (tb.tb_lasti, tb.tb_lineno)
    text = entry[1].get(key)
    if text is None:
        # Format this single entry with the stdlib so the output is identical on every Python version
        text = "".join(traceback.format_tb(TracebackType(None, tb.tb_frame, tb.tb_lasti, tb.tb_lineno)))
        entry[1][key] = text
    return text


def _repeat_message(count: int) -> str:
    count -= _RECURSIVE_CUTOFF
    return "  [Previous line repeated {} more time{}]\n".format(count, "s" if count > 1 else "")


def format_exception(
    exc_type: type[BaseException], exc_val: BaseException, exc_tb: Optional[TracebackType], limit: int
) -> str:
    """Return the same text as ``traceback.print_exception(exc_type, exc_val, exc_tb, limit=limit)``."""
    if (
        # ``type()`` and not ``isinstance()``: proxies such as billiard's ``Traceback`` (used by Celery) report
        # ``TracebackType`` as their ``__class__`` but are not real tracebacks and cannot be handled below
        type(exc_tb) is not TracebackType
        or exc_val.__cause__ is not None
        or (exc_val.__context__ is not None and not exc_val.__suppress_context__)
        or isinstance(exc_val, _BASE_EXCEPTION_GROUP)
    ):
        # No traceback, chained exceptions and exception groups use the stdlib
        return "".join(traceback.format_exception(exc_type, exc_val, exc_tb, limit=limit))

    # A negative limit keeps the most recent frames, a positive one the oldest (same as the stdlib)
    entries: list[TracebackType] = []
    tb: Optional[TracebackType] = exc_tb
    if limit >= 0:
        while tb is not None and len(entries) < limit:
            entries.append(tb)
            tb = tb.tb_next
    else:
        recent: deque[TracebackType] = deque(maxlen=-limit)
        while tb is not None:
            recent.append(tb)
            tb = tb.tb_next
        entries = list(recent)

    out = []
    last = None
    count = 0
    for tb in entries:
        code = tb.tb_frame.f_code
        sig = (code.co_filename, tb.tb_lineno, code.co_name)
        if sig != last:
            if count > _RECURSIVE_CUTOFF:
                out.append(_repeat_message(count))
            last = sig
            count = 0
        count += 1
        if count > _RECURSIVE_CUTOFF:
            continue
        out.append(_format_frame(tb))
    if count > _RECURSIVE_CUTOFF:
        out.append(_repeat_message(count))

    if out:
        out.insert(0, "Traceback (most recent call last):\n")
    out.extend(traceback.format_exception_only(exc_type, exc_val))
    return "".join(out)
