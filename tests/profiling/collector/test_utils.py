"""Shared utilities for profiling collector tests."""

import asyncio
from collections.abc import Coroutine
import os
import threading
import time
from types import TracebackType
from typing import Any
from typing import Optional
from typing import TypeVar

from ddtrace.internal import core
from ddtrace.internal.datadog.profiling import ddup
from ddtrace.internal.profiling.tracer_hooks import link_spans
from ddtrace.internal.profiling.tracer_hooks import profiler_hooks
from ddtrace.profiling import profiler
from ddtrace.trace import Tracer


T = TypeVar("T")


def init_ddup(test_name: str) -> None:
    """Initialize ddup for profiling tests.

    Must be called before using any lock collectors.

    Args:
        test_name: Name of the test, used for service name and output filename.
    """
    assert ddup.is_available, "ddup is not available"
    ddup.config(
        env="test",
        service=test_name,
        version="1.0",
        output_filename="/tmp/" + test_name,
    )
    ddup.start()


def upload(tracer: Optional[Tracer] = None) -> tuple[str, Optional[str]]:
    """Upload the profile with the agent URL and endpoint counts of tracer, as the profiler does."""
    hooks = profiler_hooks(tracer)
    return ddup.upload(agent_url=hooks["agent_url"], drain_endpoint_counts=hooks["drain_endpoint_counts"])


def activate_with_span_links(tracer: Tracer, span: Any) -> None:
    """Dispatch the activation of span in tracer while the stack collector links spans."""
    unlink = link_spans(tracer)()
    try:
        core.dispatch("ddtrace.context_provider.activate", (tracer.context_provider, span))
    finally:
        unlink()


def async_run(coro: Coroutine[Any, Any, T]) -> T:
    use_uvloop = os.environ.get("USE_UVLOOP", "0") == "1"

    if use_uvloop:
        import uvloop

        return uvloop.run(coro)  # type: ignore[no-any-return]
    else:
        return asyncio.run(coro)


def wait_for_fast_copy_state(stack_module: Any, want_active: bool, timeout: float = 10.0) -> bool:
    """Poll until fast_copy_memory_active() == want_active, or timeout.

    Waiting for False lands inside the startup warmup window.
    """
    deadline: float = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if stack_module.fast_copy_memory_active() is want_active:
            return True
        time.sleep(0.05)
    return False


def _main_thread_has_native_id() -> bool:
    """True if main thread has native_id (False for _DummyThread which lacks _native_id)."""
    return getattr(threading.main_thread(), "native_id", None) is not None


def uvloop_available() -> bool:
    try:
        import uvloop  # noqa: F401

        return True
    except ImportError:
        return False


class ProfilerContextManager:
    def __init__(self) -> None:
        self.profiler = profiler.Profiler()

    def __enter__(self) -> profiler.Profiler:
        self.profiler.start()
        return self.profiler

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc_value: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        self.profiler.stop()
