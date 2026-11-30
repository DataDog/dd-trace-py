"""Submission of log events to the Datadog logs intake, shared by the products that send logs.

LogsIntakeWriter batches events and POSTs them to /api/v2/logs with an API key, without going
through the Datadog Agent; LogsIntakeHandler turns logging records into those events. Only
ddtrace.internal is imported here, so products other than tracing can use it.
"""

from __future__ import annotations

import copy
import gzip
import json
import logging
import time
from types import ModuleType
import typing as t
from urllib.parse import urlsplit
import weakref

from ddtrace.internal import atexit
from ddtrace.internal import forksafe
from ddtrace.internal.constants import LOG_ATTR_SPAN_ID
from ddtrace.internal.constants import LOG_ATTR_TRACE_ID
from ddtrace.internal.constants import LOG_ATTR_VALUE_ZERO
from ddtrace.internal.logger import get_logger
from ddtrace.internal.module import ModuleWatchdog
from ddtrace.internal.periodic import ForksafeAwakeablePeriodicService
from ddtrace.internal.service import ServiceStatusError
from ddtrace.internal.utils.http import get_connection


logger = get_logger(__name__)

_TRUNCATION_SUFFIX = "... [truncated]"

# The limits the Datadog logs intake enforces on each request; the buffer cap is ours, so a slow
# or unreachable intake is survived for a while instead of dropping everything immediately.
# See https://docs.datadoghq.com/api/latest/logs/#send-logs
MAX_EVENTS_PER_REQUEST = 1000
MAX_REQUEST_BYTES = 5 * 1024 * 1024
MAX_BUFFER_EVENTS = 10_000


def default_intake_url(site: str) -> str:
    """The base URL of the logs intake for a Datadog site."""
    return "https://http-intake.logs.%s" % site


def encode_batches(
    events: list[dict[str, t.Any]],
    max_events: int = MAX_EVENTS_PER_REQUEST,
    max_bytes: int = MAX_REQUEST_BYTES,
    deadline: t.Optional[float] = None,
) -> t.Generator[tuple[bytes, int], None, None]:
    """Yield JSON request bodies for events, one at a time and within the request limits, with their event counts.

    Events that cannot be serialized, or that are too large for a request on their own, are dropped with a
    warning. With a deadline (a time.monotonic() value), encoding stops once it has passed.
    """
    current: list[bytes] = []
    size = 2  # the enclosing brackets
    dropped = 0
    try:
        for event in events:
            if deadline is not None and time.monotonic() >= deadline:
                # Checked for every event, as one rejected for its size yields nothing.
                return
            try:
                # Plain UTF-8 rather than \uXXXX escapes, which take 6 bytes per non-ASCII character.
                encoded = json.dumps(event, ensure_ascii=False).encode("utf-8", "replace")
            except (TypeError, ValueError):
                # Raising would end a periodic sender's thread, and with it every later send.
                logger.warning("dropping log event that cannot be serialized", exc_info=True)
                continue
            if len(encoded) + 2 > max_bytes:
                # Possible despite message truncation when JSON escapes expand it (control characters).
                dropped += 1
                continue
            if current and (len(current) >= max_events or size + len(encoded) + 1 > max_bytes):
                yield b"[" + b",".join(current) + b"]", len(current)
                current, size = [], 2
            current.append(encoded)
            size += len(encoded) + 1
        if current:
            yield b"[" + b",".join(current) + b"]", len(current)
    finally:
        # Also runs when the consumer stops early, so that what was dropped so far is reported.
        if dropped:
            logger.warning("dropped %d log(s) larger than the %d byte request limit", dropped, max_bytes)


class LogsIntakeWriter(ForksafeAwakeablePeriodicService):
    """Buffers log events and periodically sends them to the logs intake.

    Requests respect the intake limits of 1000 entries and 5MB each; an event too large to fit
    in a request on its own is dropped. A batch that fails to send is dropped too: log
    submission is best-effort.
    """

    # Kept as attributes so subclasses can override a limit (e.g. a tighter buffer) and callers
    # can use it on an instance.
    _MAX_EVENTS_PER_REQUEST = MAX_EVENTS_PER_REQUEST
    _MAX_REQUEST_BYTES = MAX_REQUEST_BYTES
    _MAX_BUFFER_EVENTS = MAX_BUFFER_EVENTS
    # One deadline for the whole exit flush, waiting for a send in progress included. A send to a
    # reachable intake takes well under a second; without a deadline, a slow or unreachable one would
    # hold up the exit for the 10s request timeout of every batch.
    _EXIT_FLUSH_SECONDS = 1.0

    def __init__(self, api_key: str, intake_url: str, interval: float = 5.0, timeout: float = 10.0) -> None:
        super().__init__(interval=interval)
        # Application threads enqueue under this lock, so it must be reset on fork: a
        # thread holding it when another one forks would otherwise deadlock the child.
        self._lock = forksafe.RLock()
        self._buffer: list[dict[str, t.Any]] = []
        self._timeout = timeout
        self._intake_url = intake_url
        # get_connection() keeps only scheme, host and port, so carry any path prefix in the endpoint.
        self._endpoint = urlsplit(intake_url).path.rstrip("/") + "/api/v2/logs"
        self._url = intake_url.rstrip("/") + "/api/v2/logs"
        self._headers = {"DD-API-KEY": api_key, "Content-Type": "application/json", "Content-Encoding": "gzip"}
        logger.debug("started log writer to %r", self._url)

    def start(self, *args: t.Any, **kwargs: t.Any) -> None:
        super().start(*args, **kwargs)
        _started_writers.add(self)
        _install_exit_flush()

    def flush_and_stop(self) -> None:
        """Send what is buffered at process exit, after any send in progress, within _EXIT_FLUSH_SECONDS."""
        deadline = time.monotonic() + self._EXIT_FLUSH_SECONDS
        try:
            self.stop()
        except ServiceStatusError:
            pass
        else:
            self.join(self._EXIT_FLUSH_SECONDS)
        self._flush(deadline)

    def enqueue(self, event: dict[str, t.Any]) -> None:
        with self._lock:
            if len(self._buffer) >= self._MAX_BUFFER_EVENTS:
                logger.warning("log buffer full (limit is %d), dropping log", self._MAX_BUFFER_EVENTS)
                return
            self._buffer.append(event)

    def reset(self) -> None:
        # The child inherits the parent's buffer; the parent submits those events.
        with self._lock:
            self._buffer = []

    def discard(self) -> None:
        """Stop, dropping what is buffered, and leave the exit flush."""
        self.reset()
        _started_writers.discard(self)
        try:
            self.stop()
        except ServiceStatusError:
            pass

    def periodic(self) -> None:
        self._flush()

    def _flush(self, deadline: t.Optional[float] = None) -> None:
        with self._lock:
            events, self._buffer = self._buffer, []
        # Packs are built lazily, one at a time, and the encoder checks the deadline between events, so an
        # exit deadline also bounds the encoding and compression work, which can take long for a full
        # buffer of large events.
        packs = self._encode_packs(events, deadline)
        sent = 0
        try:
            for pack, count in packs:
                body = gzip.compress(pack)
                timeout = self._timeout if deadline is None else min(self._timeout, deadline - time.monotonic())
                if timeout <= 0:
                    break
                self._post(body, count, timeout)
                sent += count
        finally:
            packs.close()
        if deadline is not None and sent < len(events) and time.monotonic() >= deadline:
            # Events dropped while encoding, which are reported on their own, are counted here too.
            logger.warning("dropped %d log(s) not sent before the process exit deadline", len(events) - sent)

    def _encode_packs(
        self, events: list[dict[str, t.Any]], deadline: t.Optional[float] = None
    ) -> t.Generator[tuple[bytes, int], None, None]:
        return encode_batches(events, self._MAX_EVENTS_PER_REQUEST, self._MAX_REQUEST_BYTES, deadline)

    def _post(self, body: bytes, count: int, timeout: float) -> None:
        conn = get_connection(self._intake_url, timeout)
        try:
            conn.request("POST", self._endpoint, body, self._headers)
            resp = conn.getresponse()
            if resp.status >= 300:
                logger.error(
                    "failed to send %d logs to %r, got response code %r, status: %r",
                    count,
                    self._url,
                    resp.status,
                    resp.read(),
                    extra={"send_to_telemetry": False},
                )
            else:
                logger.debug("sent %d logs to %r", count, self._url)
        except Exception:
            logger.error(
                "failed to send %d logs to %r", count, self._url, exc_info=True, extra={"send_to_telemetry": False}
            )
        finally:
            conn.close()


_started_writers: weakref.WeakSet[LogsIntakeWriter] = weakref.WeakSet()
_exit_flush_installed = False


def _flush_started_writers() -> None:
    for writer in list(_started_writers):
        try:
            writer.flush_and_stop()
        except Exception:
            logger.debug("failed to flush logs at process exit", exc_info=True)


def _patch_process_bootstrap(process: ModuleType) -> None:
    bootstrap = process.BaseProcess._bootstrap
    if getattr(bootstrap, "_dd_log_intake_flush", False):
        # Never wrap the same bootstrap twice: flushing twice per worker is harmless but wasteful.
        return

    def _bootstrap(process_self: t.Any, *args: t.Any, **kwargs: t.Any) -> t.Any:
        try:
            return bootstrap(process_self, *args, **kwargs)
        finally:
            # The bootstrap has run threading's shutdown, which joins the child's non-daemon
            # threads, so nothing is logged after this flush.
            _flush_started_writers()

    _bootstrap._dd_log_intake_flush = True  # type: ignore[attr-defined]
    process.BaseProcess._bootstrap = _bootstrap


def _install_exit_flush() -> None:
    """Flush every started writer when the process exits normally.

    multiprocessing children started with fork or forkserver leave through os._exit() as soon as their
    bootstrap returns, skipping atexit, so the process bootstrap flushes the writers too. With the
    module watchdog installed, module cloning may give the application its own copy of
    multiprocessing, and the module hook patches every copy; without it there is a single copy,
    patched in place. Nothing is flushed when a signal ends the process: a slow or unreachable
    intake must not delay its shutdown.
    """
    global _exit_flush_installed
    if _exit_flush_installed:
        return
    _exit_flush_installed = True
    if ModuleWatchdog.is_installed():
        ModuleWatchdog.register_module_hook("multiprocessing.process", _patch_process_bootstrap)
    else:
        # Registering the module hook instead would install the watchdog, a process-wide import
        # hook, in every process that only submits logs (e.g. the extracted testing package).
        # Without the watchdog there is no module cloning, so importing multiprocessing here
        # yields the one copy the application will use; any process that runs multiprocessing
        # workers imports it anyway.
        import multiprocessing.process

        _patch_process_bootstrap(multiprocessing.process)
    atexit.register(_flush_started_writers)


class LogsIntakeHandler(logging.Handler):
    """Turns log records into logs intake events; subclasses decide where _submit() sends them."""

    # Larger entries are accepted and truncated by the intake, but they must still fit in a request.
    _MAX_MESSAGE_BYTES = 1024 * 1024

    # A fixed formatter keeps the message free of any layout set with setFormatter(); it
    # only appends the traceback (or stack) when the record carries exc_info (or stack_info).
    _FORMATTER = logging.Formatter()

    def __init__(self, service: str, ddtags: str, hostname: str) -> None:
        super().__init__()
        self._service = service
        self._ddtags = ddtags
        self._hostname = hostname

    def emit(self, record: logging.LogRecord) -> None:
        try:
            # Records rebuilt from another process (e.g. by SocketHandler) carry only `exc_text`.
            if record.exc_info or record.exc_text or record.stack_info:
                # Formatting caches the traceback in `record.exc_text`, which would then be reused,
                # instead of their own `formatException()`, by the application's handlers that run
                # after this one (e.g. to redact it). Format a shallow copy to leave the record
                # untouched; unlike `logging.makeLogRecord()`, it does not call the application's
                # log record factory again.
                message = self._FORMATTER.format(copy.copy(record))
            else:
                message = record.getMessage()
            # A character takes at most 4 bytes in UTF-8, so only longer messages can exceed the limit.
            if len(message) > self._MAX_MESSAGE_BYTES // 4:
                encoded = message.encode("utf-8", "replace")
                if len(encoded) > self._MAX_MESSAGE_BYTES:
                    kept = encoded[: self._MAX_MESSAGE_BYTES - len(_TRUNCATION_SUFFIX)]
                    message = kept.decode("utf-8", "ignore") + _TRUNCATION_SUFFIX

            service, ddtags = self._service_and_tags(record)
            self._submit(
                {
                    "date": int(record.created * 1000),
                    "ddsource": "python",
                    "ddtags": ddtags,
                    "hostname": self._hostname,
                    "message": message,
                    "service": service,
                    "status": record.levelname.lower(),
                    # Injected by the logging integration when the record is created (DD_LOGS_INJECTION),
                    # but an application can also pass them, as any object, through `extra`.
                    LOG_ATTR_TRACE_ID: str(getattr(record, LOG_ATTR_TRACE_ID, LOG_ATTR_VALUE_ZERO)),
                    LOG_ATTR_SPAN_ID: str(getattr(record, LOG_ATTR_SPAN_ID, LOG_ATTR_VALUE_ZERO)),
                }
            )
        except Exception:
            self.handleError(record)

    def _service_and_tags(self, record: logging.LogRecord) -> tuple[str, str]:
        """The service and ddtags to submit the record under.

        Called once per record from emit(), which threads that log run concurrently: subclasses
        whose service or tags can change compute them here instead of writing them to the
        handler, where one record could pick up another's.
        """
        return self._service, self._ddtags

    def _submit(self, event: dict[str, t.Any]) -> None:
        raise NotImplementedError
