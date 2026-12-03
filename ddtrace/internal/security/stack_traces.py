from collections.abc import Iterable
import inspect
from itertools import chain
import os
from typing import Any
from typing import Optional

from ddtrace.internal import core
from ddtrace.internal import forksafe
from ddtrace.internal.native._native import SpanData
from ddtrace.internal.security._constants import STACK_TRACE
from ddtrace.internal.security._context import get_entry_span
from ddtrace.internal.security._span_map import WeakSpanMap
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.span_processor import SpanProcessor


_INTERNAL_FRAMES = tuple(
    os.path.sep + "ddtrace" + os.path.sep + sub + os.path.sep for sub in ("contrib", "internal", "appsec")
) + (os.path.sep + "wrapt" + os.path.sep,)

_pending_stacks: WeakSpanMap[dict[str, list[dict[str, Any]]]] = WeakSpanMap()
_processor_lock = forksafe.Lock()
_processor: Optional["StackTraceSpanProcessor"] = None
_active_producers = 0


class StackTraceSpanProcessor(SpanProcessor[SpanData]):
    # Run after product processors (default _order = 0) so stack traces reported
    # during on_span_finish are included in the single _dd.stack write.
    _order = 100

    def on_span_start(self, span: SpanData) -> None:
        pass

    def on_span_finish(self, span: SpanData) -> None:
        flush_stack_traces(span)


def flush_stack_traces(span: SpanData) -> None:
    """Commit any buffered stack traces for span to _dd.stack in a single write."""
    traces = _pending_stacks.pop(span)
    if traces:
        span._set_struct_tag(STACK_TRACE.TAG, traces)


def discard_stack_traces(span: SpanData) -> None:
    """Drop buffered stack traces for a discarded span without writing to it."""
    _pending_stacks.pop(span)


def _register_processor_locked() -> None:
    global _processor
    if _processor is None:
        processor = StackTraceSpanProcessor()
        processor.register()
        core.on("trace.span_discard", discard_stack_traces)
        _processor = processor


def enable_stack_traces() -> None:
    """Acquire the shared stack-trace processor for a producing security product."""
    global _active_producers
    with _processor_lock:
        _active_producers += 1
        _register_processor_locked()


def disable_stack_traces() -> None:
    """Release the shared stack-trace processor when a producing product disables."""
    global _processor, _active_producers
    with _processor_lock:
        if _active_producers > 0:
            _active_producers -= 1
        if _active_producers == 0 and _processor is not None:
            _processor.unregister()
            core.reset_listeners("trace.span_discard", discard_stack_traces)
            _pending_stacks.clear()
            _processor = None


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

    max_traces = asm_config._ep_max_stack_traces
    # Avoid capturing the Python stack when this span/namespace is already at its limit
    # or the pending map is at capacity for a new span.
    if (
        max_traces
        and _pending_stacks.read(span, lambda traces: len(traces.get(namespace, ())) if traces else 0) >= max_traces
    ):
        return False
    if _pending_stacks.is_full_for(span):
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

    def _append(appsec_traces: dict[str, list[dict[str, Any]]]) -> bool:
        current_list = appsec_traces.get(namespace)
        if current_list is None:
            current_list = []
            appsec_traces[namespace] = current_list
        if max_traces and len(current_list) >= max_traces:
            return False
        current_list.append(res)
        return True

    recorded = _pending_stacks.mutate(span, dict, _append)
    return bool(recorded)
