from collections.abc import Iterable
import inspect
from itertools import chain
import os
from typing import Any
from typing import Optional

from ddtrace.internal import core
from ddtrace.internal.native._native import SpanData
from ddtrace.internal.security._constants import STACK_TRACE
from ddtrace.internal.security._context import _SECURITY_STACKS
from ddtrace.internal.security._context import get_entry_span
from ddtrace.internal.settings.asm import config as asm_config


_INTERNAL_FRAMES = tuple(
    os.path.sep + "ddtrace" + os.path.sep + sub + os.path.sep for sub in ("contrib", "internal", "appsec")
) + (os.path.sep + "wrapt" + os.path.sep,)


# A None value for a span_id marks that span as already flushed so late reports
# cannot trigger a second _set_struct_tag() that overwrites _dd.stack.
StackBuffer = dict[int, Optional[dict[str, list[dict[str, Any]]]]]


def _find_request_stack_buffer() -> Optional[StackBuffer]:
    """Find an existing stack buffer on the current context or a non-root ancestor."""
    ctx: Optional[core.ExecutionContext[Any]] = core.current
    if ctx is not None and ctx.identifier == core.ROOT_CONTEXT_ID:
        root_stacks: Optional[StackBuffer] = ctx.get_item(_SECURITY_STACKS)
        return root_stacks
    while ctx is not None and ctx.identifier != core.ROOT_CONTEXT_ID:
        stacks: Optional[StackBuffer] = ctx.get_item(_SECURITY_STACKS)
        if stacks is not None:
            return stacks
        ctx = ctx._parent
    return None


def init_stack_traces() -> StackBuffer:
    """Return the shared per-request stack-trace buffer on the active ExecutionContext."""
    stacks = _find_request_stack_buffer()
    if stacks is None:
        stacks = {}
        core.set_item(_SECURITY_STACKS, stacks)
    return stacks


def flush_stack_traces(span: SpanData, stacks: Optional[StackBuffer] = None) -> None:
    """Commit any buffered stack traces for span to _dd.stack in a single write."""
    if stacks is None:
        stacks = _find_request_stack_buffer()
    if stacks is None:
        return
    traces = stacks.get(span.span_id)
    if stacks is core.root.get_item(_SECURITY_STACKS):
        stacks.pop(span.span_id, None)
        if not stacks:
            core.root.discard_local_item(_SECURITY_STACKS)
    elif span.span_id in stacks:
        stacks[span.span_id] = None
    if traces:
        span._set_struct_tag(STACK_TRACE.TAG, traces)


def discard_stack_traces(span: SpanData, stacks: Optional[StackBuffer] = None, namespace: Optional[str] = None) -> None:
    """Drop buffered stack traces (or one namespace) for span without writing to it."""
    if stacks is None:
        stacks = _find_request_stack_buffer()
    if stacks is None:
        return
    traces = stacks.get(span.span_id)
    if traces is not None:
        if namespace is None:
            stacks.pop(span.span_id, None)
        else:
            traces.pop(namespace, None)
            if not traces:
                stacks.pop(span.span_id, None)
    if not stacks and stacks is core.root.get_item(_SECURITY_STACKS):
        core.root.discard_local_item(_SECURITY_STACKS)


def report_stack(
    message: Optional[str] = None,
    span: Optional[SpanData] = None,
    crop_stack: Optional[str] = None,
    stack_id: Optional[str] = None,
    namespace: str = STACK_TRACE.RASP,
    stacks: Optional[StackBuffer] = None,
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

    if stacks is None:
        stacks = _find_request_stack_buffer()
        if stacks is None:
            return False
    if span.span_id in stacks:
        appsec_traces = stacks[span.span_id]
        if appsec_traces is None:
            # Already flushed for this span; do not queue a second write.
            return False
    else:
        appsec_traces = None
    current_list = appsec_traces.get(namespace, []) if appsec_traces is not None else []

    # Do not report more than the maximum number of stack traces
    if asm_config._ep_max_stack_traces and len(current_list) >= asm_config._ep_max_stack_traces:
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
    if appsec_traces is None:
        appsec_traces = {}
        stacks[span.span_id] = appsec_traces
    current_list.append(res)
    appsec_traces[namespace] = current_list
    return True
