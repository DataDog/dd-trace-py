from collections.abc import Iterable
import inspect
from itertools import chain
import os
from typing import Any
from typing import Optional

from ddtrace.internal.native._native import SpanData
from ddtrace.internal.security._constants import STACK_TRACE
from ddtrace.internal.security._context import ctx_items
from ddtrace.internal.security._context import get_entry_span
from ddtrace.internal.settings.asm import config as asm_config


_INTERNAL_FRAMES = tuple(
    os.path.sep + "ddtrace" + os.path.sep + sub + os.path.sep for sub in ("contrib", "internal", "appsec")
) + (os.path.sep + "wrapt" + os.path.sep,)

# Stack traces collect in the span's ctx-item store so discarded or abandoned spans need
# no cleanup. Each report stores a new dict rather than mutating the stored one, so a
# dict passed to _set_struct_tag() is never modified and a report made after one
# finalizer's flush is written by the next.
_STACKS = "_dd.security.stacks"
_WRITTEN_STACKS = "_dd.security.stacks_written"


def flush_stack_traces(span: SpanData) -> None:
    """Write buffered stack traces for span to _dd.stack if any arrived since the last write."""
    store = ctx_items(span)
    stacks = store._get_ctx_item(_STACKS)
    if stacks and stacks is not store._get_ctx_item(_WRITTEN_STACKS):
        span._set_struct_tag(STACK_TRACE.TAG, stacks)
        store._set_ctx_item(_WRITTEN_STACKS, stacks)


def report_stack(
    message: Optional[str] = None,
    span: Optional[SpanData] = None,
    crop_stack: Optional[str] = None,
    stack_id: Optional[str] = None,
    namespace: str = STACK_TRACE.RASP,
) -> bool:
    """
    Report a stack trace to the current span.
    This is used to report stack traces for exploit prevention.
    Return the stack id for the reported stack trace to link it in triggers.
    """
    if not asm_config._ep_stack_trace_enabled:
        # stack trace report disabled
        return False
    if namespace == STACK_TRACE.RASP and not (asm_config._asm_enabled and asm_config._ep_enabled):
        # exploit prevention stack trace with ep disabled
        return False
    if namespace == STACK_TRACE.IAST and not (asm_config._iast_enabled):
        # iast stack trace with iast disabled
        return False

    if span is None:
        span = get_entry_span()

    if span is None or stack_id is None:
        return False

    store = ctx_items(span)
    max_stacks = asm_config._ep_max_stack_traces
    if max_stacks:
        existing = store._get_ctx_item(_STACKS)
        if existing is not None and len(existing.get(namespace, ())) >= max_stacks:
            return False

    stack = inspect.stack(0)
    crop_index = 0
    if crop_stack is not None:
        for i, frame in enumerate(stack):
            if frame.frame.f_code.co_name == crop_stack:
                crop_index = i + 1
                break
        strip_internal_frames = True
    else:
        strip_internal_frames = namespace == STACK_TRACE.RASP

    if strip_internal_frames:
        # Strip any remaining ddtrace/wrapt frames from the top of the stack
        while crop_index < len(stack) and any(d in stack[crop_index].filename for d in _INTERNAL_FRAMES):
            crop_index += 1
    if crop_index:
        stack = stack[crop_index:]
    res: dict[str, Any] = {
        "language": "python",
        "id": stack_id,
    }
    if message is not None:
        res["message"] = message
    if len(stack) > asm_config._ep_max_stack_trace_depth > 0:
        top_stack = int(asm_config._ep_max_stack_trace_depth * asm_config._ep_stack_top_percent / 100)
        bottom_stack = asm_config._ep_max_stack_trace_depth - top_stack
        iterator: Iterable[int] = chain(range(top_stack), range(len(stack) - bottom_stack, len(stack)))
    else:
        iterator = range(len(stack))
    frames = [
        {
            "id": i,
            "function": getattr(stack[i].frame.f_code, "co_qualname", stack[i].frame.f_code.co_name),
            "file": stack[i].filename,
            "line": stack[i].lineno,
        }
        for i in iterator
    ]
    res["frames"] = frames
    # Re-read after walking the stack: another thread may have reported on this span meanwhile.
    stacks = store._get_ctx_item(_STACKS) or {}
    current = stacks.get(namespace, [])
    if max_stacks and len(current) >= max_stacks:
        return False
    store._set_ctx_item(_STACKS, {**stacks, namespace: [*current, res]})
    return True
