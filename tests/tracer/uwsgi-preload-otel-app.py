"""WSGI app used by test_uwsgi_preload_otel_context.py.

Non-lazy uWSGI loads this module once, in the master, before any worker is
forked, and ``--import=ddtrace.auto`` has the same ordering there: integration
patching runs in the master while the products are deferred to the workers
(ddtrace.internal.uwsgi.check_uwsgi), so the asyncio integration is patched
before the OTel thread context product registers its listeners.

Each request runs two interleaved traced asyncio tasks and records which span
the OpenTelemetry thread context holds each time a task enters and resumes.
The fallback that the listeners' registration installs must republish the
resuming task's span, not leave the other task's span, or none, in the record
that external tools such as the OpenTelemetry eBPF Profiler read.
"""

import asyncio
from collections.abc import Iterable
import ctypes
import os
from typing import Any
from typing import Callable

from ddtrace import tracer
from ddtrace.internal.native import _native


class _ThreadContextRecord(ctypes.Structure):
    _fields_ = [
        ("trace_id", ctypes.c_ubyte * 16),
        ("span_id", ctypes.c_ubyte * 8),
        ("valid", ctypes.c_ubyte),
        ("trace_flags", ctypes.c_ubyte),
        ("attrs_data_size", ctypes.c_ushort),
        ("attrs_data", ctypes.c_ubyte * 612),
    ]


_NATIVE_LIBRARY = ctypes.CDLL(_native.__file__)


def _published_span_id():
    slot = ctypes.c_void_p.in_dll(_NATIVE_LIBRARY, "otel_thread_ctx_v1")
    if slot.value is None:
        return None

    record = _ThreadContextRecord.from_address(slot.value)
    if not record.valid:
        return None
    return int.from_bytes(record.span_id, byteorder="big")


_output_dir = os.environ["DD_TEST_PRELOAD_OTEL_OUTPUT_DIR"]


def _write(line: str) -> None:
    with open(os.path.join(_output_dir, "worker-%d.log" % os.getpid()), "a") as f:
        f.write(line + "\n")


def _run_scenario() -> None:
    """Two interleaved traced tasks; each records the published span id on entry and resume."""

    async def task(name: str, other_started: asyncio.Event, my_started: asyncio.Event) -> None:
        with tracer.trace("uwsgi-preload-otel-" + name) as span:
            _write("%s_span_id %d" % (name, span.span_id))
            _write("%s_on_entry %s" % (name, _published_span_id()))
            my_started.set()
            # While this task is suspended, the other task runs and publishes its own span.
            await other_started.wait()
            # The fallback must republish this span when this task resumes.
            _write("%s_on_resume %s" % (name, _published_span_id()))

    async def main() -> None:
        a_started = asyncio.Event()
        b_started = asyncio.Event()
        await asyncio.gather(
            task("a", b_started, a_started),
            task("b", a_started, b_started),
        )

    asyncio.run(main())


def application(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
    start_response("200 OK", [("Content-Type", "text/plain")])
    try:
        _run_scenario()
        _write("ok true")
    except Exception as e:  # noqa: BLE001
        _write("error %r" % (e,))
    return [b"ok"]
