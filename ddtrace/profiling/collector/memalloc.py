from __future__ import annotations

import logging
import os
import time
from types import TracebackType
from typing import TYPE_CHECKING
from typing import Optional
from typing import cast

from typing_extensions import Self


if TYPE_CHECKING:
    # We need the pyright: ignore because pprof_pb2 does not exist as a real module, only as a pyi.
    from tests.profiling.collector import pprof_pb2  # pyright: ignore[reportMissingModuleSource]

try:
    from ddtrace.profiling.collector import _memalloc
except ImportError:
    logging.getLogger(__name__).debug("[profiling] failed to import memalloc", exc_info=True)
    _memalloc = None  # type: ignore[assignment]

from ddtrace.internal import forksafe
from ddtrace.internal import service
from ddtrace.internal.datadog.profiling import ddup
from ddtrace.internal.settings.profiling import config
from ddtrace.profiling import collector


LOG = logging.getLogger(__name__)

# Telemetry: last snapshot wall time in nanoseconds, reset on each read.
_telemetry_snapshot_wall_time_ns: int = 0


@forksafe.register
def _reset_telemetry_after_fork() -> None:
    global _telemetry_snapshot_wall_time_ns
    _telemetry_snapshot_wall_time_ns = 0


def _get_and_reset_memalloc_telemetry() -> int:
    """Return the last snapshot wall time in nanoseconds and reset it."""
    global _telemetry_snapshot_wall_time_ns
    val = _telemetry_snapshot_wall_time_ns
    _telemetry_snapshot_wall_time_ns = 0
    return val


class MemoryCollector:
    """Memory allocation collector."""

    def __init__(
        self,
        max_nframe: Optional[int] = None,
        heap_sample_size: Optional[int] = None,
        ignore_profiler: Optional[bool] = None,
        mem_domain_enabled: Optional[bool] = None,
    ) -> None:
        self.max_nframe = cast(int, max_nframe if max_nframe is not None else config.max_frames)
        self.heap_sample_size = cast(
            int,
            heap_sample_size if heap_sample_size is not None else config.heap.sample_size,  # pyright: ignore
        )
        self.ignore_profiler = cast(bool, ignore_profiler if ignore_profiler is not None else config.ignore_profiler)
        mem_default: bool = config.memory.mem_domain_enabled
        self.mem_domain_enabled = mem_domain_enabled if mem_domain_enabled is not None else mem_default

    def __repr__(self) -> str:
        class_name = self.__class__.__name__
        attrs = {k: v for k, v in self.__dict__.items() if not k.startswith("_")}
        attrs_str = ", ".join(f"{k}={v!r}" for k, v in attrs.items())
        return f"{class_name}({attrs_str})"

    @property
    def status(self) -> service.ServiceStatus:
        if _memalloc is not None and _memalloc.is_started():
            return service.ServiceStatus.RUNNING

        return service.ServiceStatus.STOPPED

    def start(self) -> None:
        """Start collecting memory profiles."""
        if _memalloc is None:
            raise collector.CollectorUnavailable

        try:
            hooks_status = _memalloc.start(self.max_nframe, self.heap_sample_size, self.mem_domain_enabled)
        except RuntimeError:
            # This happens on fork because we don't call the shutdown hook since
            # the thread responsible for doing so is not running in the child
            # process. Therefore we stop and restart the collector instead.
            _memalloc.stop()
            hooks_status = _memalloc.start(self.max_nframe, self.heap_sample_size, self.mem_domain_enabled)
        for domain, status in hooks_status.items():
            if status == "partially_replaced":
                LOG.debug(
                    "[profiling] memalloc hooks for the %s allocator domain were partially replaced by another "
                    "allocator; the memory profile may be incomplete",
                    domain,
                )
            elif status == "unverified":
                LOG.debug(
                    "[profiling] memalloc could not check whether its hooks for the %s allocator domain are still "
                    "installed; they were not reinstalled and the memory profile may be incomplete",
                    domain,
                )

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc_value: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        self.stop()

    def join(self, timeout: Optional[float] = None) -> None:
        pass

    def stop(self) -> None:
        if _memalloc is not None:
            try:
                _memalloc.stop()
            except RuntimeError:
                LOG.debug("[profiling] Failed to stop memalloc profiling on shutdown", exc_info=True)

    def _rollback_start(self) -> None:
        if _memalloc is not None and _memalloc.is_started():
            _memalloc.stop()

    def snapshot(self) -> None:
        """Take a snapshot of collected data, to be exported."""
        global _telemetry_snapshot_wall_time_ns

        start = time.monotonic_ns()
        try:
            if _memalloc is None:
                raise ValueError("Memalloc is not initialized")
            _memalloc.heap()  # Samples are exported directly to pprof, no return value needed
        except (RuntimeError, ValueError):
            # DEV: This can happen if either _memalloc has not been started or has been stopped.
            LOG.debug("[profiling] Unable to collect heap events from process %d", os.getpid(), exc_info=True)
        finally:
            _telemetry_snapshot_wall_time_ns = time.monotonic_ns() - start

    def snapshot_and_parse_pprof(self, output_filename: str, assert_samples: bool = True) -> pprof_pb2.Profile:
        """Export samples to profile, upload, and parse the pprof profile.

        This is similar to test_snapshot() but exports to the profile and returns
        the parsed pprof profile instead of Python objects.

        Args:
            output_filename: The pprof output filename prefix (without .pid.counter suffix)
            assert_samples: Whether to assert that the profile contains samples

        Returns:
            Parsed pprof profile object (pprof_pb2.Profile)

        Raises:
            ImportError: If pprof_utils is not available (only available in test environment)
        """
        # Export samples to profile
        self.snapshot()

        # Upload to write profile to disk
        ddup.upload()

        # Parse the profile (only available in test environment)
        try:
            from tests.profiling.collector import pprof_utils
        except ImportError:
            raise ImportError(
                "pprof_utils is not available. snapshot_and_parse_pprof() is only available in test environment."
            )

        return pprof_utils.parse_newest_profile(output_filename, assert_samples=assert_samples)
