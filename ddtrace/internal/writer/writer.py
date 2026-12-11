import abc
import binascii
from collections import defaultdict
from collections.abc import Sequence
import gzip
import os
import socket
import sys
import time
from typing import TYPE_CHECKING
from typing import Any
from typing import Callable
from typing import Optional
from typing import Protocol
from typing import TextIO
from typing import Union
from typing import cast
from urllib.parse import urlparse as _urlparse

from ddtrace.constants import _KEEP_SPANS_RATE_KEY
from ddtrace.constants import _SAMPLING_PRIORITY_KEY
from ddtrace.internal._runtime_id import get_runtime_id
from ddtrace.internal.dist_computing.utils import in_ray_job
from ddtrace.internal.hostname import get_hostname
import ddtrace.internal.native as native
from ddtrace.internal.native import AgentResponse
from ddtrace.internal.native._native import Context
from ddtrace.internal.native._native import SpanData
from ddtrace.internal.native_exceptions import is_panic_exception
from ddtrace.internal.native_runtime import get_native_runtime
from ddtrace.internal.settings import env
from ddtrace.internal.settings._agent import config as agent_config
from ddtrace.internal.settings._config import config
from ddtrace.internal.settings._opentelemetry import _is_otlp_traces_exporter_enabled
from ddtrace.internal.settings._opentelemetry import _targets_agentless_intake
from ddtrace.internal.settings._opentelemetry import otel_config
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.settings.standalone import standalone_config
from ddtrace.internal.telemetry import telemetry_writer
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
from ddtrace.internal.utils import _human_size
from ddtrace.internal.utils.retry import fibonacci_backoff_with_jitter
from ddtrace.version import __version__

from .. import compat
from .. import forksafe
from .. import periodic
from .. import process_tags
from .. import service
from .. import uwsgi
from .._encoding import BufferFull
from .._encoding import BufferItemTooLarge
from ..agent import get_connection
from ..constants import _HTTPLIB_NO_TRACE_REQUEST
from ..constants import DEFAULT_TIMEOUT
from ..constants import W3C_TRACESTATE_KEY
from ..dogstatsd import get_dogstatsd_client
from ..encoding import JSONEncoderV2
from ..gitmetadata import get_git_tags
from ..logger import get_logger
from ..serverless import has_aws_lambda_agent_extension
from ..serverless import in_aws_lambda
from ..serverless import in_azure_function
from ..serverless import in_gcp_function
from ..serverless import supports_runtime_identity_refresh
from ..service import ServiceStatusError
from ..sma import SimpleMovingAverage
from ..threads import RLock
from ..utils.formats import get_test_session_token
from ..utils.http import Response
from ..utils.http import verify_url
from ..utils.time import StopWatch
from .writer_client import WRITER_CLIENTS
from .writer_client import AgentWriterClientV4
from .writer_client import WriterClientBase


# Either native buffer class: the v0.4 `TraceBuffer` or its v1 twin `TraceBufferV1`.
NativeBuffer = Union[native.TraceBuffer, native.TraceBufferV1]

if TYPE_CHECKING:  # pragma: no cover
    from ddtrace.internal.http import HTTPConnection  # noqa:F401
    from ddtrace.vendor.dogstatsd import DogStatsd


class _SpanWithContext(Protocol):
    @property
    def context(self) -> Context: ...


log = get_logger(__name__)

LOG_ERR_INTERVAL = 60
_OTLP_TRACER_TAG_RESERVED_KEYS = frozenset({"service", "env", "version", "runtime_id", "runtime-id"})


def _safelog(log_func: Callable[..., None], msg: str, *args, **kwargs) -> None:
    """
    Safely log a message, handling closed I/O streams gracefully.

    During interpreter shutdown or when test frameworks (like pytest) close
    captured stdout/stderr streams, logging calls may fail with:
        ValueError: I/O operation on closed file

    This can happen when a background thread (e.g., the periodic writer thread)
    attempts to log after the main process has started shutting down but before
    the Python interpreter has begun finalization (Py_IsFinalizing()).

    This wrapper catches such errors and attempts to print to stderr as a
    fallback. If stderr is also closed, the message is silently dropped.

    Args:
        log_func: The logger method to call (e.g., log.debug, log.warning, log.error)
        msg: The log message format string
        *args: Arguments for the format string
        **kwargs: Keyword arguments passed to the logger (e.g., exc_info, extra)
    """
    try:
        log_func(msg, *args, **kwargs)
    except ValueError:
        try:
            formatted_msg = msg % args if args else msg
            print(f"[ddtrace] I/O closed, could not log: {formatted_msg}", file=sys.stderr)
        except ValueError:
            pass


class NoEncodableSpansError(Exception):
    pass


# The window size should be chosen so that the look-back period is
# greater-equal to the agent API's timeout. Although most tracers have a
# 2s timeout, the java tracer has a 10s timeout, so we set the window size
# to 10 buckets of 1s duration.
DEFAULT_SMA_WINDOW = 10


class TraceWriter(metaclass=abc.ABCMeta):
    # TODO: appsec_enabled / llmobs_enabled dynamically force api_version=v0.4 in NativeWriter;
    #       find a way to do this without recreating the writer.
    @abc.abstractmethod
    def recreate(
        self,
        appsec_enabled: Optional[bool] = None,
        llmobs_enabled: Optional[bool] = None,
        compute_stats_enabled: Optional[bool] = None,
        stats_opt_out: Optional[bool] = None,
    ) -> "TraceWriter":
        pass

    @abc.abstractmethod
    def stop(self, timeout: Optional[float] = None) -> None:
        pass

    @abc.abstractmethod
    def write(self, spans: Optional[Sequence[SpanData]] = None) -> None:
        pass

    @abc.abstractmethod
    def flush_queue(self) -> None:
        pass

    def drop_buffered_traces(self) -> None:
        """Discard traces buffered by the writer without flushing them."""
        pass


class LogWriter(TraceWriter):
    def __init__(
        self,
        out: TextIO = sys.stdout,
    ) -> None:
        self.encoder = JSONEncoderV2()
        self.out = out

    def recreate(
        self,
        appsec_enabled: Optional[bool] = None,
        llmobs_enabled: Optional[bool] = None,
        compute_stats_enabled: Optional[bool] = None,
        stats_opt_out: Optional[bool] = None,
    ) -> "LogWriter":
        """Create a new instance of :class:`LogWriter` using the same settings from this instance

        :rtype: :class:`LogWriter`
        :returns: A new :class:`LogWriter` instance
        """
        writer = self.__class__(out=self.out)
        return writer

    def stop(self, timeout: Optional[float] = None) -> None:
        return

    def write(self, spans: Optional[Sequence[SpanData]] = None) -> None:
        if not spans:
            return
        encoded = self.encoder.encode_traces([spans])
        self.out.write(encoded + "\n")
        self.out.flush()

    def flush_queue(self) -> None:
        pass


class HTTPWriter(periodic.PeriodicService, TraceWriter):
    """Writer to an arbitrary HTTP intake endpoint."""

    intake_url: str

    RETRY_ATTEMPTS = 3
    HTTP_METHOD = "PUT"
    STATSD_NAMESPACE = "tracer"
    # Whether this writer emits span/trace instrumentation telemetry (TRACERS namespace).
    # CI Visibility reuses this HTTP pipeline for event/coverage uploads but is not a trace
    # writer, so it opts out to avoid polluting tracer telemetry dashboards.
    _records_trace_telemetry = False

    def __init__(
        self,
        intake_url: str,
        clients: list[WriterClientBase],
        processing_interval: Optional[float] = None,
        # Match the payload size since there is no functionality
        # to flush dynamically.
        buffer_size: Optional[int] = None,
        max_payload_size: Optional[int] = None,
        timeout: Optional[float] = None,
        dogstatsd: Optional["DogStatsd"] = None,
        sync_mode: bool = False,
        reuse_connections: Optional[bool] = None,
        headers: Optional[dict[str, str]] = None,
        report_metrics: bool = True,
        use_gzip: bool = False,
    ) -> None:
        if processing_interval is None:
            processing_interval = config._trace_writer_interval_seconds
        if timeout is None:
            timeout = agent_config.trace_agent_timeout_seconds
        super().__init__(interval=processing_interval, autorestart=False)
        self.intake_url = intake_url
        self._intake_accepts_gzip = use_gzip
        self._buffer_size = buffer_size
        self._max_payload_size = max_payload_size
        self._headers = headers or {}
        self._timeout = timeout

        self._clients = clients
        self.dogstatsd = dogstatsd
        self._metrics: dict[str, int] = defaultdict(int)
        self._report_metrics = report_metrics
        self._drop_sma = SimpleMovingAverage(DEFAULT_SMA_WINDOW)
        self._sync_mode = sync_mode
        self._conn: Optional[HTTPConnection] = None
        # The connection has to be locked since there exists a race between
        # the periodic thread of HTTPWriter and other threads that might
        # force a flush with `flush_queue()`.
        self._conn_lck: RLock = RLock()
        self._writer_lock = forksafe.RLock() if supports_runtime_identity_refresh() else None
        self._accepting_writes = True

        self._send_payload_with_backoff = fibonacci_backoff_with_jitter(  # type ignore[assignment]
            attempts=self.RETRY_ATTEMPTS,
            initial_wait=0.618 * self.interval / (1.618**self.RETRY_ATTEMPTS) / 2,
            until=lambda result: isinstance(result, Response),
        )(self._send_payload)

        self._reuse_connections = (
            config._trace_writer_connection_reuse if reuse_connections is None else reuse_connections
        )

    def _intake_endpoint(self, client=None):
        return f"{self._intake_url(client)}/{client.ENDPOINT if client else self._endpoint}"

    @property
    def _endpoint(self):
        return self._clients[0].ENDPOINT

    @property
    def _encoder(self):
        return self._clients[0].encoder

    def _intake_url(self, client=None):
        if client and hasattr(client, "_intake_url"):
            return client._intake_url
        return self.intake_url

    def _intake_base_path(self, client=None) -> str:
        intake_url = self._intake_url(client)
        if not isinstance(intake_url, str):
            return ""
        parsed = _urlparse(intake_url)
        if parsed.scheme not in ("http", "https"):
            # For unix:// URLs the path component is the socket location, not an HTTP path prefix.
            return ""
        return parsed.path.rstrip("/")

    def _metrics_dist(self, name: str, count: int = 1, tags: Optional[list] = None) -> None:
        if not self._report_metrics:
            return
        if config._health_metrics_enabled and self.dogstatsd:
            self.dogstatsd.distribution("datadog.%s.%s" % (self.STATSD_NAMESPACE, name), count, tags=tags)

    def _set_drop_rate(self) -> None:
        accepted = self._metrics["accepted_traces"]
        sent = self._metrics["sent_traces"]
        encoded = sum([len(client.encoder) for client in self._clients])
        # The number of dropped traces is the number of accepted traces minus the number of traces in the encoder
        # This calculation is a best effort. Due to race conditions it may result in a slight underestimate.
        dropped = max(accepted - sent - encoded, 0)  # dropped spans should never be negative
        self._drop_sma.set(dropped, accepted)
        self._metrics["sent_traces"] = 0
        self._metrics["accepted_traces"] = encoded

    def _set_keep_rate(self, trace):
        if trace:
            trace[0]._set_attribute(
                _KEEP_SPANS_RATE_KEY, 1.0 - self._drop_sma.get()
            )  # PERF: avoid setting via Span.set_metric

    def _record_trace_telemetry(
        self, name: str, count: int, tags: Optional[tuple[tuple[str, str], ...]] = None
    ) -> None:
        if self._records_trace_telemetry and count > 0:
            telemetry_writer.add_count_metric(TELEMETRY_NAMESPACE.TRACERS, name, count, tags=tags)

    def _reset_connection(self) -> None:
        with self._conn_lck:
            if self._conn:
                self._conn.close()
                self._conn = None

    def _put(self, data: bytes, headers: dict[str, str], client: WriterClientBase, no_trace: bool) -> Response:
        sw = StopWatch()
        sw.start()
        with self._conn_lck:
            if self._conn is None:
                _safelog(
                    log.debug,
                    "creating new intake connection to %s with timeout %d",
                    self.intake_url,
                    self._timeout,
                )
                self._conn = get_connection(self._intake_url(client), self._timeout)
                setattr(self._conn, _HTTPLIB_NO_TRACE_REQUEST, no_trace)
            try:
                # Merge client headers with request headers
                final_headers = {}
                if hasattr(client, "_headers") and client._headers:
                    final_headers.update(client._headers)
                final_headers.update(headers)

                _safelog(
                    log.debug,
                    "Sending request: Method=%s Endpoint=%s Headers=%s PayloadSize=%s",
                    self.HTTP_METHOD,
                    client.ENDPOINT,
                    final_headers,
                    _human_size(len(data)),
                )
                intake_base_path = self._intake_base_path(client)
                endpoint = intake_base_path + "/" + client.ENDPOINT.lstrip("/") if intake_base_path else client.ENDPOINT
                self._conn.request(self.HTTP_METHOD, endpoint, data, final_headers)
                resp = self._conn.getresponse()
                t = sw.elapsed()
                if t >= self.interval:
                    log_func = log.warning
                else:
                    log_func = log.debug
                _safelog(
                    log_func,
                    "Got response: %d %s sent %s in %.5fs to %s",
                    resp.status,
                    resp.reason,
                    _human_size(len(data)),
                    t,
                    self._intake_endpoint(client),
                )
                # Read response body inside try block to ensure connection
                # is reset if this from_http_response call throws an exception
                # (e.g. IncompleteRead)
                return Response.from_http_response(resp)
            except Exception:
                # Always reset the connection when an exception occurs
                self._reset_connection()
                raise
            finally:
                # Reset the connection if reusing connections is disabled.
                if not self._reuse_connections:
                    self._reset_connection()

    def _get_finalized_headers(self, count: int, client: WriterClientBase) -> dict[str, str]:
        headers = self._headers.copy()
        headers.update({"Content-Type": client.encoder.content_type})
        if hasattr(client, "_headers"):
            headers.update(client._headers)
        return headers

    def _send_payload(self, payload: bytes, count: int, client: WriterClientBase) -> Response:
        headers = self._get_finalized_headers(count, client)

        self._metrics_dist("http.requests")
        # trace_api.* telemetry is intentionally recorded per HTTP attempt (including retries),
        # unlike spans_dropped which is only recorded once a payload is definitively dropped.
        self._record_trace_telemetry("trace_api.requests", 1)

        try:
            response = self._put(payload, headers, client, no_trace=True)
        except Exception as e:
            error_type = "timeout" if isinstance(e, (socket.timeout, TimeoutError)) else "network"
            self._record_trace_telemetry("trace_api.errors", 1, (("type", error_type),))
            raise

        self._record_trace_telemetry("trace_api.responses", 1, (("status_code", str(response.status)),))

        if response.status >= 400:
            self._metrics_dist("http.errors", tags=["type:%s" % response.status])
            self._record_trace_telemetry("trace_api.errors", 1, (("type", "status_code"),))
        else:
            self._metrics_dist("http.sent.bytes", len(payload))
            self._metrics["sent_traces"] += count

        if response.status not in (404, 415) and response.status >= 400:
            msg = "failed to send traces to intake at %s: HTTP error status %s, reason %s"
            log_args: tuple[Any, Any, Any] = (
                self._intake_endpoint(client),
                response.status,
                response.reason,
            )
            # Append the payload if requested
            if config._trace_writer_log_err_payload:
                msg += ", payload %s"
                # If the payload is bytes then hex encode the value before logging
                if isinstance(payload, bytes):
                    log_args += (binascii.hexlify(payload).decode(),)  # type: ignore
                else:
                    log_args += (payload,)

            _safelog(log.error, msg, *log_args, extra={"send_to_telemetry": False})
            self._metrics_dist("http.dropped.bytes", len(payload))
            self._metrics_dist("http.dropped.traces", count)
        return response

    def write(self, spans=None):
        writer_lock = self._writer_lock
        if writer_lock is None:
            self._write_unlocked(spans)
            return
        with writer_lock:
            if not self._accepting_writes:
                return
            self._write_unlocked(spans)

    def _write_unlocked(self, spans=None):
        for client in self._clients:
            self._write_with_client(client, spans=spans)
        if self._sync_mode:
            self.flush_queue()

    def _write_with_client(self, client: WriterClientBase, spans: Optional[Sequence[SpanData]] = None) -> None:
        if spans is None:
            return

        self._metrics_dist("writer.accepted.traces")
        self._metrics["accepted_traces"] += 1
        self._set_keep_rate(spans)

        try:
            client.encoder.put(spans)
        except BufferItemTooLarge as e:
            payload_size = e.args[0]
            _safelog(
                log.warning,
                "trace (%db) larger than payload buffer item limit (%db), dropping",
                payload_size,
                client.encoder.max_item_size,
            )
            self._metrics_dist("buffer.dropped.traces", 1, tags=["reason:t_too_big"])
            self._metrics_dist("buffer.dropped.bytes", payload_size, tags=["reason:t_too_big"])
            self._record_trace_telemetry("spans_dropped", len(spans), (("reason", "serialization_error"),))
        except BufferFull as e:
            payload_size = e.args[0]
            _safelog(
                log.warning,
                "trace buffer (%s traces %db/%db) cannot fit trace of size %db, dropping (writer status: %s)",
                len(client.encoder),
                client.encoder.size,
                client.encoder.max_size,
                payload_size,
                self.status.value,
            )
            self._metrics_dist("buffer.dropped.traces", 1, tags=["reason:full"])
            self._metrics_dist("buffer.dropped.bytes", payload_size, tags=["reason:full"])
            self._record_trace_telemetry("spans_dropped", len(spans), (("reason", "overfull_buffer"),))
        except NoEncodableSpansError:
            self._metrics_dist("buffer.dropped.traces", 1, tags=["reason:incompatible"])
            self._record_trace_telemetry("spans_dropped", len(spans), (("reason", "serialization_error"),))
        else:
            self._metrics_dist("buffer.accepted.traces", 1)
            self._metrics_dist("buffer.accepted.spans", len(spans))
            self._record_trace_telemetry("spans_enqueued_for_serialization", len(spans))

    def flush_queue(self, raise_exc: bool = False):
        writer_lock = self._writer_lock
        if writer_lock is None:
            self._flush_queue_unlocked(raise_exc)
            return
        with writer_lock:
            if not self._accepting_writes:
                return
            self._flush_queue_unlocked(raise_exc)

    def _flush_queue_unlocked(self, raise_exc: bool = False):
        try:
            for client in self._clients:
                self._flush_queue_with_client(client, raise_exc=raise_exc)
        finally:
            self._set_drop_rate()

    def drop_buffered_traces(self) -> None:
        writer_lock = self._writer_lock
        if writer_lock is None:
            self._drop_buffered_traces_unlocked()
            return
        with writer_lock:
            self._accepting_writes = False
            # An encoder lock may be held by a thread that did not survive the MicroVM fork.
            # The disabled writer will be recreated without flushing or reusing this buffer.

    def _drop_buffered_traces_unlocked(self) -> None:
        for client in self._clients:
            for clear_method in ("get", "_init_buffer", "flush"):
                clear = getattr(client.encoder, clear_method, None)
                if clear is not None:
                    clear()
                    break

    def _flush_queue_with_client(self, client: WriterClientBase, raise_exc: bool = False) -> None:
        n_traces = len(client.encoder)
        # Snapshot the number of buffered spans before encoding so we can attribute spans_dropped
        # if encoding fails. Encoders that do not track spans (e.g. the msgpack encoders) report 0,
        # and a 0 count is a no-op in the telemetry layer.
        n_spans = getattr(client.encoder, "pending_spans", 0)
        try:
            if not (encoded_traces := client.encoder.encode()):
                return

        except Exception:
            # FIXME(munir): if client.encoder raises an Exception n_traces may not be accurate due to race conditions
            _safelog(log.error, "failed to encode trace with encoder %r", client.encoder, exc_info=True)
            self._metrics_dist("encoder.dropped.traces", n_traces)
            self._record_trace_telemetry("spans_dropped", n_spans, (("reason", "serialization_error"),))
            return

        # Per-payload span counts are only meaningful when the encoder produces a single payload
        # (as the agentless JSON encoder does). With multiple payloads we cannot attribute a span
        # count to an individual payload, so we report 0 (a no-op) for span-level drops.
        payload_n_spans = n_spans if len(encoded_traces) == 1 else 0
        for payload in encoded_traces:
            encoded_data, n_traces = payload
            self._flush_single_payload(
                encoded_data, n_traces, client=client, n_spans=payload_n_spans, raise_exc=raise_exc
            )

    def _flush_single_payload(
        self,
        encoded: Optional[bytes],
        n_traces: int,
        client: WriterClientBase,
        n_spans: int = 0,
        raise_exc: bool = False,
    ) -> None:
        if encoded is None:
            return

        # Should gzip the payload if intake accepts it
        if self._intake_accepts_gzip:
            try:
                original_size = len(encoded)
                # Replace the value to send with the gzipped the value
                encoded = gzip.compress(encoded, compresslevel=6)
                _safelog(log.debug, "Original size in bytes: %s, Compressed size: %s", original_size, len(encoded))

                # And add the header
                self._headers["Content-Encoding"] = "gzip"
            except Exception:
                _safelog(log.error, "failed to compress traces with encoder %r", client.encoder, exc_info=True)
                self._metrics_dist("encoder.dropped.traces", n_traces)
                self._record_trace_telemetry("spans_dropped", n_spans, (("reason", "serialization_error"),))
                return

        if self._writer_lock is not None and not self._accepting_writes:
            return

        try:
            response = self._send_payload_with_backoff(encoded, n_traces, client)
        except Exception:
            # All retries have been exhausted (network/timeout failures are retried until
            # RETRY_ATTEMPTS). The payload is now definitively dropped, so it is safe to record it.
            self._metrics_dist("http.errors", tags=["type:err"])
            self._metrics_dist("http.dropped.bytes", len(encoded))
            self._metrics_dist("http.dropped.traces", n_traces)
            self._record_trace_telemetry("spans_dropped", n_spans, (("reason", "api_error"),))
            if raise_exc:
                raise
            else:
                _safelog(
                    log.error,
                    "failed to send, dropping %d traces to intake at %s after %d retries",
                    n_traces,
                    self._intake_endpoint(client),
                    self.RETRY_ATTEMPTS,
                    exc_info=True,
                    extra={"send_to_telemetry": False},
                )
        else:
            # An HTTP error status (>=400) is not retried (the backoff stops as soon as a Response
            # is returned), so the payload is dropped after this single, definitive attempt.
            if isinstance(response, Response) and response.status >= 400:
                self._record_trace_telemetry("spans_dropped", n_spans, (("reason", "api_error"),))
        finally:
            self._metrics_dist("http.sent.bytes", len(encoded))
            self._metrics_dist("http.sent.traces", n_traces)

    def periodic(self):
        self.flush_queue(raise_exc=False)

    def _stop_service(
        self,
        timeout: Optional[float] = None,
    ) -> None:
        # FIXME: don't join() on stop(), let the caller handle this
        super()._stop_service()
        self.join(timeout=timeout)

    def on_shutdown(self):
        try:
            self.periodic()
        finally:
            self._reset_connection()


AGENTLESS_INTAKE_PATH = "/v1/input"
AGENTLESS_STATS_PATH = "/api/v0.2/stats"
# The intake hard-rejects anything over 20 MB. Cap what we buffer well below that so a
# payload still fits once the exporter re-encodes it as JSON and packs it.
AGENTLESS_MAX_BUFFER_SIZE = 10 << 20  # 10 MB
AGENTLESS_INTAKE_URLS: dict[str, str] = {
    "datadoghq.com": "https://public-trace-http-intake.logs.datadoghq.com",
    "datadoghq.eu": "https://public-trace-http-intake.logs.datadoghq.eu",
    "us3.datadoghq.com": "https://trace.browser-intake-us3-datadoghq.com",
    "us5.datadoghq.com": "https://trace.browser-intake-us5-datadoghq.com",
    "ap1.datadoghq.com": "https://browser-intake-ap1-datadoghq.com",
    "ap2.datadoghq.com": "https://browser-intake-ap2-datadoghq.com",
    "uk1.datadoghq.com": "https://browser-intake-uk1-datadoghq.com",
    "datad0g.com": "https://public-trace-http-intake.logs.datad0g.com",
}
_AGENTLESS_FALLBACK_INTAKE_URL_TEMPLATE = "https://browser-intake-{}.{}"


def compute_agentless_intake_url(site: str) -> str:
    """The full agentless trace intake URL for ``site``, path included."""
    url = AGENTLESS_INTAKE_URLS.get(site)
    if url is None:
        # Fallback: strip the TLD, replace remaining dots with dashes, reattach TLD.
        # e.g. "ddog-gov.com"     -> "browser-intake-ddog-gov.com"
        #      "us2.ddog-gov.com" -> "browser-intake-us2-ddog-gov.com"
        prefix, _, tld = site.rpartition(".")
        url = _AGENTLESS_FALLBACK_INTAKE_URL_TEMPLATE.format(prefix.replace(".", "-"), tld)
        log.warning(
            "Datadog site %r is not explicitly supported for agentless tracing. "
            "Attempting to use %r. To resolve this, upgrade to a newer version of "
            "ddtrace that supports this site, or disable agentless trace export.",
            site,
            url,
        )
    return url + AGENTLESS_INTAKE_PATH


def compute_agentless_stats_url(site: str) -> str:
    """The intake that accepts client-computed trace stats when no Agent is there to forward them."""
    return f"https://trace.agent.{site}{AGENTLESS_STATS_PATH}"


class AgentWriterInterface(metaclass=abc.ABCMeta):
    intake_url: str
    _api_version: str
    _sync_mode: bool
    _compute_stats_enabled: bool

    @abc.abstractmethod
    def set_test_session_token(self, token: Optional[str], compute_stats_enabled: Optional[bool] = None) -> None:
        pass

    @abc.abstractmethod
    def flush_queue(self, raise_exc: bool = False) -> None:
        pass


def _flush_timeout_ns() -> int:
    """Bound for a blocking flush, read fresh on every call since tests change the agent timeout
    at runtime.

    A non-positive configured timeout maps to 0 (trigger-only), rather than to a native zero
    timeout: libdatadog reports a zero-timeout wait as TimedOut whenever anything is queued, even
    though the flush it just triggered still goes out.
    """
    timeout = agent_config.trace_agent_timeout_seconds
    if timeout <= 0:
        return 0
    return int(max(timeout, 1.0) * 1e9)


def _resolve_api_version(api_version: Optional[str] = None) -> str:
    """Determine the effective trace API version given platform and product constraints.

    Resolution order:
    1. ``api_version`` argument (caller-supplied explicit override).
    2. ``DD_TRACE_API_VERSION`` / ``config._trace_api`` environment setting.
    3. Platform / product default (``v0.4`` on Windows, GCP Functions, Azure Functions,
       ASM, IAST, or AI Guard; ``v0.5`` otherwise).

    Note: ``DD_TRACE_NATIVE_SPAN_EVENTS`` and LLM Observability both force ``v0.4`` even
    over an explicit ``api_version``; the v0.5 msgpack encoder strips ``meta_struct`` and
    does not support native span events.
    """
    # Import lazily: ai_guard settings pull in the aiguard package, so a top-level import
    # would give the writer an import-time dependency on it.
    from ddtrace.internal.settings.aiguard import aiguard_config

    is_windows = sys.platform.startswith("win") or sys.platform.startswith("cygwin")
    default = "v0.5"
    if (
        is_windows
        or in_gcp_function()
        or in_azure_function()
        or asm_config._asm_enabled
        or asm_config._iast_enabled
        or aiguard_config._ai_guard_enabled
        or config._llmobs_enabled
    ):
        default = "v0.4"
    resolved = api_version or config._trace_api or default
    if agent_config.trace_native_span_events:
        if not agent_config.trace_otlp_export_enabled:
            log.warning("Setting api version to v0.4; DD_TRACE_NATIVE_SPAN_EVENTS is not compatible with v0.5")
        resolved = "v0.4"
    if config._llmobs_enabled and resolved != "v0.4":
        log.warning(
            "Setting api version to v0.4; LLM Observability requires v0.4 to transmit meta_struct payloads. "
            "Requested api version '%s' is unsupported when LLM Observability is enabled.",
            resolved,
        )
        resolved = "v0.4"
    return resolved


def _reject_v05_on_windows(api_version: str) -> None:
    # DEV: https://github.com/DataDog/dd-trace-py/issues/4829
    if sys.platform.startswith("win") or sys.platform.startswith("cygwin"):
        if api_version == "v0.5":
            raise RuntimeError(
                "There is a known compatibility issue with v0.5 API and Windows, "
                "please see https://github.com/DataDog/dd-trace-py/issues/4829 for more details."
            )


def _resolve_test_session_token(token: Optional[str]) -> Optional[str]:
    return token if token is not None else get_test_session_token()


def _parse_otlp_headers(raw: str) -> list:
    """Parse OTEL_EXPORTER_OTLP_*_HEADERS into key-value pairs.

    TODO: This parsing will move into libdatadog once header handling is supported natively.
    The current split-on-comma approach does not handle percent-encoded commas (%2C) in header
    values per the OTEL spec; that edge case will be handled correctly on the libdatadog side.
    """
    if not raw:
        return []
    headers = []
    for item in raw.split(","):
        key, sep, value = item.partition("=")
        key = key.strip().lower()
        if sep and key:
            # gRPC metadata keys must be lowercase; HTTP header names are case-insensitive.
            headers.append((key, value.strip()))
    return headers


def _new_identified_builder(test_session_token: Optional[str]) -> "native.TraceExporterBuilder":
    _, commit_sha, _ = get_git_tags()
    builder = (
        native.TraceExporterBuilder()
        .set_language("python")
        .set_language_version(compat.PYTHON_VERSION)
        .set_language_interpreter(compat.PYTHON_INTERPRETER)
        .set_tracer_version(__version__)
        .set_runtime_id(get_runtime_id())
        .set_git_commit_sha(commit_sha)
        .set_client_computed_top_level()
    )
    # Python recreates the exporter lazily in the child, so its inherited workers
    # must not also be restarted by the shared runtime.
    builder.set_restart_after_fork(False)
    # Only report the hostname when DD_TRACE_REPORT_HOSTNAME is enabled. Otherwise it must be omitted
    # from both the trace payload and the OTLP resource attributes (host.name).
    if config._report_hostname:
        builder.set_hostname(get_hostname())
    if config.service:
        builder.set_service(config.service)
    if config.env:
        builder.set_env(config.env)
    if config.version:
        builder.set_app_version(config.version)
    if test_session_token is not None:
        builder.set_test_session_token(test_session_token)
    if p_tags := process_tags.process_tags:
        builder.set_process_tags(p_tags)
    return builder


def _configure_transport(
    builder: "native.TraceExporterBuilder",
    intake_url: str,
    api_key: Optional[str],
    agentless_stats_endpoint: Optional[str],
) -> None:
    if api_key is not None:
        builder.set_agentless_endpoint(intake_url, api_key)
        builder.set_agentless_timeout(int(agent_config.trace_agent_timeout_seconds * 1000))
        if agentless_stats_endpoint is not None:
            # Reuses the agentless API key and timeout set just above.
            builder.set_agentless_stats_endpoint(agentless_stats_endpoint)
    else:
        builder.set_url(intake_url)


def _configure_stats(
    builder: "native.TraceExporterBuilder",
    compute_stats_enabled: bool,
    stats_opt_out: Optional[bool],
    client_side_stats_obfuscation: bool,
    otlp_metrics_enabled: bool,
) -> None:
    if config._trace_stats_additional_tags:
        builder.set_additional_metric_tag_keys(config._trace_stats_additional_tags)
    # Agentless stats and OTLP trace metrics require the native concentrator regardless of
    # DD_TRACE_STATS_COMPUTATION_ENABLED.
    if otlp_metrics_enabled or (compute_stats_enabled and not stats_opt_out):
        if otlp_metrics_enabled:
            # The OTLP trace-metrics flush cadence is fixed at 10s (not overridable by
            # OTEL_METRIC_EXPORT_INTERVAL). _DD_TRACE_METRICS_OTEL_FLUSH_INTERVAL (milliseconds) is
            # internal and exists only to speed up tests.
            stats_interval = float(env.get("_DD_TRACE_METRICS_OTEL_FLUSH_INTERVAL") or 10000.0) / 1000.0
        else:
            stats_interval = float(env.get("_DD_TRACE_STATS_WRITER_INTERVAL") or 10.0)
        bucket_size_ns: int = int(stats_interval * 1e9)
        builder.enable_stats(bucket_size_ns)
        builder.set_stats_cardinality_limit(**config._trace_stats_cardinality_limits)
    elif stats_opt_out:
        builder.set_client_computed_stats()
    if client_side_stats_obfuscation:
        builder.enable_client_side_stats_obfuscation()


def _configure_otlp(
    builder: "native.TraceExporterBuilder",
    otlp_endpoint: Optional[str],
    otlp_metrics_endpoint: Optional[str],
) -> None:
    if otlp_metrics_endpoint is not None:
        tracer_tags = [
            f"{key}:{value}"
            for key, value in sorted(config.tags.items())
            if key.lower() not in _OTLP_TRACER_TAG_RESERVED_KEYS and value
        ]
        if tracer_tags:
            builder.set_tracer_tags(tracer_tags)
    if otlp_endpoint is not None:
        builder.set_otlp_endpoint(otlp_endpoint)
        builder.set_otlp_protocol(otel_config.exporter.TRACES_PROTOCOL)
        otlp_headers = _parse_otlp_headers(otel_config.exporter.TRACES_HEADERS)
        if otlp_headers:
            builder.set_otlp_headers(otlp_headers)
        builder.set_connection_timeout(otel_config.exporter.TRACES_TIMEOUT)
    if otlp_metrics_endpoint is not None:
        builder.set_otlp_metrics_endpoint(otlp_metrics_endpoint)
        metrics_headers = _parse_otlp_headers(otel_config.exporter.METRICS_HEADERS)
        if metrics_headers:
            builder.set_otlp_metrics_headers(metrics_headers)
        builder.set_connection_timeout(otel_config.exporter.METRICS_TIMEOUT)
    # OTel-semantics mode: emit only OpenTelemetry attributes, omitting Datadog-specific dd.*
    # attributes on the exported metric.
    if config._otel_trace_semantics_enabled and (otlp_endpoint is not None or otlp_metrics_endpoint is not None):
        builder.enable_otel_trace_semantics()


def _configure_telemetry(builder: "native.TraceExporterBuilder", telemetry_shared_worker_active: bool) -> None:
    # TODO (APMSP-2204): Enable telemetry for all platforms, currently only enabled for Linux.
    # Skipped when the caller already has a shared telemetry worker to hand the exporter after
    # build; enabling here too would register the exporter with a second, unshared worker.
    if config._telemetry_enabled and not telemetry_shared_worker_active and sys.platform.startswith("linux"):
        heartbeat_ms = int(
            config._telemetry_heartbeat_interval * 1000
        )  # Convert DD_TELEMETRY_HEARTBEAT_INTERVAL to milliseconds
        builder.enable_telemetry(heartbeat_ms, config._debug_mode)
    if config._health_metrics_enabled:
        builder.enable_health_metrics()


def _string_attributes(attributes: Optional[dict[str, str]]) -> dict[str, str]:
    """Keep only the string pairs, which are all an OTLP resource can carry."""
    return {key: value for key, value in (attributes or {}).items() if isinstance(key, str) and isinstance(value, str)}


def _build_exporter_builder(
    *,
    intake_url: str,
    api_version: str,
    test_session_token: Optional[str],
    compute_stats_enabled: bool,
    stats_opt_out: Optional[bool],
    client_side_stats_obfuscation: bool,
    otlp_endpoint: Optional[str],
    otlp_metrics_endpoint: Optional[str],
    api_key: Optional[str] = None,
    telemetry_shared_worker_active: bool = False,
    agentless_stats_endpoint: Optional[str] = None,
    v1_spans: bool = False,
) -> "native.TraceExporterBuilder":
    """Configure a trace exporter from the tracer's settings, up to but not including the build.

    NativeWriter and NativeTraceBuffer share every exporter setting and differ only in what they do
    with the finished builder, so both come through here. A setting applied to one writer and not the
    other changes behaviour the moment `_DD_TRACE_NATIVE_BUFFER_ENABLED` goes on.

    `v1_spans` is only for a NativeTraceBuffer built with v1 spans: it asks libdatadog for the
    v1 trace endpoint.
    """
    builder = _new_identified_builder(test_session_token)
    _configure_transport(builder, intake_url, api_key, agentless_stats_endpoint)
    _configure_stats(
        builder,
        compute_stats_enabled,
        stats_opt_out,
        client_side_stats_obfuscation,
        otlp_metrics_enabled=otlp_metrics_endpoint is not None,
    )
    if v1_spans:
        # The v1 chunks bypass the exporter's byte-decode input, but the builder still validates
        # the pair, and libdatadog only negotiates the v1 endpoint when the output format is v1:
        # pin the input to v0.4, the only compatible one.
        builder.set_input_format("v0.4").set_output_format("v1")
    else:
        builder.set_input_format(api_version).set_output_format(api_version)
    _configure_otlp(builder, otlp_endpoint, otlp_metrics_endpoint)
    _configure_telemetry(builder, telemetry_shared_worker_active)
    return builder


class NativeWriter(periodic.PeriodicService, TraceWriter, AgentWriterInterface):
    """Writer using a native trace exporter to send traces to an agent."""

    STATSD_NAMESPACE = "tracer"

    def __init__(
        self,
        intake_url: str,
        processing_interval: Optional[float] = None,
        compute_stats_enabled: bool = False,
        client_side_stats_obfuscation: bool = False,
        # Match the payload size since there is no functionality
        # to flush dynamically.
        buffer_size: Optional[int] = None,
        max_payload_size: Optional[int] = None,
        dogstatsd: Optional["DogStatsd"] = None,
        sync_mode: bool = False,
        api_version: Optional[str] = None,
        report_metrics: bool = True,
        response_callback: Optional[Callable[[AgentResponse], None]] = None,
        test_session_token: Optional[str] = None,
        # Mark stats as computed, without computing them, skipping trace exporter stats computation.
        # This setting overrides the `compute_stats_enabled` parameter.
        stats_opt_out: Optional[bool] = False,
        otlp_endpoint: Optional[str] = None,
        otlp_metrics_endpoint: Optional[str] = None,
        api_key: Optional[str] = None,
        agentless_stats_endpoint: Optional[str] = None,
        resource_attributes: Optional[dict[str, str]] = None,
    ) -> None:
        if processing_interval is None:
            processing_interval = config._trace_writer_interval_seconds
        if buffer_size is not None and buffer_size <= 0:
            raise ValueError("Writer buffer size must be positive")
        if max_payload_size is not None and max_payload_size <= 0:
            raise ValueError("Max payload size must be positive")

        self._api_version = _resolve_api_version(api_version)
        _reject_v05_on_windows(self._api_version)

        buffer_size = buffer_size or config._trace_writer_buffer_size
        max_payload_size = max_payload_size or config._trace_writer_payload_size
        if api_key is not None:
            buffer_size = min(buffer_size, AGENTLESS_MAX_BUFFER_SIZE)
            max_payload_size = min(max_payload_size, AGENTLESS_MAX_BUFFER_SIZE)
        if self._api_version not in WRITER_CLIENTS:
            log.warning(
                "Unsupported api version: '%s'. The supported versions are: %r",
                self._api_version,
                ", ".join(sorted(WRITER_CLIENTS.keys())),
            )
            self._api_version = sorted(WRITER_CLIENTS.keys())[-1]
        client = WRITER_CLIENTS[self._api_version](buffer_size, max_payload_size)

        super().__init__(interval=processing_interval, autorestart=False)
        self.intake_url = intake_url
        self._otlp_endpoint = otlp_endpoint
        # Keep a copy so in-place tracer tag updates remain detectable.
        self._resource_attributes = _string_attributes(resource_attributes)
        self._otlp_metrics_endpoint = otlp_metrics_endpoint
        self._api_key = api_key
        self._agentless_stats_endpoint = agentless_stats_endpoint
        self._buffer_size = buffer_size
        self._max_payload_size = max_payload_size
        self._test_session_token = _resolve_test_session_token(test_session_token)

        self._clients = [client]
        self.dogstatsd = dogstatsd
        self._metrics: dict[str, int] = defaultdict(int)
        self._report_metrics = report_metrics
        self._drop_sma = SimpleMovingAverage(DEFAULT_SMA_WINDOW)
        self._sync_mode = sync_mode
        self._compute_stats_enabled = compute_stats_enabled
        self._client_side_stats_obfuscation = client_side_stats_obfuscation
        self._response_cb = response_callback
        self._stats_opt_out = stats_opt_out
        # Identity refresh disables this writer before clearing its buffer; the replacement writer accepts writes.
        self._writer_lock = forksafe.RLock() if supports_runtime_identity_refresh() else None
        self._accepting_writes = True
        self._exporter_dropped = False
        # A fork child leaves the exporter it inherits to the parent, see recreate().
        self._pid = os.getpid()
        self._owner_pid = os.getpid()

        # Native exporter methods require exclusive access because PyO3 rejects
        # overlapping mutable borrows.
        self._exporter_lock = forksafe.RLock()
        # Stop must close publication without waiting on an exporter send or build. Only writers
        # whose stop closes it (see _begin_shutdown) need a lock of their own.
        self._exporter_lifecycle_lock = (
            forksafe.RLock() if self._writer_lock is not None or self._sync_mode else self._exporter_lock
        )
        self._exporter_stopping = False
        # Native workers must not be rebuilt while the child fork hooks run: process managers like
        # Celery close inherited file descriptors after the hooks return. A writer built in a child
        # hook builds its exporter on its first flush instead, see _ensure_exporter.
        self._exporter: Optional[native.TraceExporter] = None if forksafe.in_child_hook() else self._create_exporter()

    def _ensure_exporter(self) -> bool:
        """Build the exporter of a writer built in a child fork hook. Return whether it can send."""
        if self._exporter is not None:
            return True
        if forksafe.in_child_hook():
            return False
        # Built outside the exporter lock, as in _downgrade(): _create_exporter() can take the
        # telemetry enable lock, whose holder notifies _on_telemetry_worker_changed(), which takes
        # the exporter lock.
        try:
            new_exporter = self._create_exporter()
        except BaseException as e:
            if not (isinstance(e, Exception) or is_panic_exception(e)):
                raise
            # Keep the payloads, and the writer thread: the next flush tries again.
            _safelog(log.warning, "failed to build the trace exporter, retrying on the next flush", exc_info=True)
            return False
        with self._exporter_lock, self._exporter_lifecycle_lock:
            # A build that finishes after stop() or a refresh must not install an exporter.
            installed = self._exporter is None and not self._discarded_by_refresh and not self._exporter_stopping
            if installed:
                self._exporter = new_exporter
        if not installed:
            if self._discarded_by_refresh:
                new_exporter.drop()
            else:
                self._shutdown_exporter(new_exporter)
        return self._exporter is not None

    def __del__(self) -> None:
        # WorkerHandle must be explicitly stopped; dropping the native exporter leaves its
        # background workers registered on the process-wide runtime.
        try:
            if getattr(self, "_owner_pid", None) != os.getpid():
                return
            exporter = getattr(self, "_exporter", None)
            if exporter is not None and not getattr(self, "_exporter_dropped", False):
                if self._discarded_by_refresh:
                    # The refresh's nonblocking drop can lose the lock to a non-send holder (e.g. the
                    # telemetry callback) that never retries. Shutting down would flush the old stats now;
                    # drop() still leaves the exporter's native workers running (see the MicroVM known gap).
                    self._drop_exporter()
                else:
                    self._shutdown_exporter(exporter)
        except Exception:  # nosec B110 - destructors must not raise
            pass

    @property
    def agentless(self) -> bool:
        return self._api_key is not None

    @property
    def otlp_endpoint(self) -> Optional[str]:
        """The endpoint traces are exported to over OTLP, or None when they use the Datadog protocol."""
        return self._otlp_endpoint

    @property
    def _discarded_by_refresh(self) -> bool:
        # Only MicroVM and SnapStart writers have a writer lock, so this is always False elsewhere.
        return self._writer_lock is not None and not self._accepting_writes

    def _create_exporter(self) -> native.TraceExporter:
        from ddtrace.internal.telemetry import telemetry_writer

        shared_worker = None
        if config._telemetry_enabled:
            # Have a single telemetry client / lifecycle - by sharing it with trace exporter.
            # The telemetry client is guaranteed to be ready by the time this is called.
            shared_worker = telemetry_writer._get_shared_worker()

        builder = _build_exporter_builder(
            intake_url=self.intake_url,
            api_version=self._api_version,
            test_session_token=self._test_session_token,
            compute_stats_enabled=self._compute_stats_enabled,
            stats_opt_out=self._stats_opt_out,
            client_side_stats_obfuscation=self._client_side_stats_obfuscation,
            otlp_endpoint=self._otlp_endpoint,
            otlp_metrics_endpoint=self._otlp_metrics_endpoint,
            api_key=self._api_key,
            telemetry_shared_worker_active=shared_worker is not None,
            agentless_stats_endpoint=self._agentless_stats_endpoint,
        )
        exporter = builder.build(get_native_runtime())
        if shared_worker is not None:
            exporter.set_telemetry_handle(shared_worker)
            telemetry_writer._subscribe_worker_changes(self._on_telemetry_worker_changed)
        return exporter

    def _set_resource_attributes(self, attributes: dict[str, str]) -> None:
        self._resource_attributes = _string_attributes(attributes)

    def _on_telemetry_worker_changed(self, worker: "Optional[native.TelemetryWorker]") -> None:
        """Follow the telemetry writer onto a rebuilt worker (or off a stopped one)."""
        try:
            with self._exporter_lock:
                if (exporter := self._exporter) is not None:
                    exporter.set_telemetry_handle(worker)
        except Exception:
            log.debug("Failed to re-point the trace exporter at the telemetry worker", exc_info=True)

    def _shutdown_exporter(self, exporter: native.TraceExporter, timeout: float = 3.0) -> None:
        """Shut down a native exporter, swallowing a Rust panic from its tokio I/O driver.

        The exporter can panic here after a fork; since the exporter is always
        being discarded right after this call, treat that specific panic as
        non-fatal too. Anything else still propagates.
        """
        with self._exporter_lock:
            try:
                exporter.shutdown(int(max(timeout, 0) * 1_000_000_000))
            except Exception:
                _safelog(log.warning, "failed to shutdown exporter", exc_info=True)
            except BaseException as e:
                if not is_panic_exception(e):
                    raise
                _safelog(log.warning, "failed to shutdown exporter", exc_info=True)

    def set_test_session_token(self, token: Optional[str], compute_stats_enabled: Optional[bool] = None) -> None:
        """Recreate the exporter with a test token, optionally changing stats computation."""
        self._test_session_token = token
        if compute_stats_enabled is not None:
            self._compute_stats_enabled = compute_stats_enabled
        new_exporter = self._create_exporter()
        with self._exporter_lock:
            old_exporter, self._exporter = self._exporter, new_exporter
        if old_exporter is not None:
            self._shutdown_exporter(old_exporter)

    def _begin_shutdown(self) -> None:
        # An async writer still builds a deferred exporter for its final flush. A sync writer has
        # sent everything on write, and must not build one after shutdown, e.g. on a later flush.
        if self._writer_lock is not None or self._sync_mode:
            with self._exporter_lifecycle_lock:
                self._exporter_stopping = True

    def stop(self, timeout: Optional[float] = None) -> None:
        # Close publication even when the periodic service never started, or its join times out.
        self._begin_shutdown()
        super().stop(timeout)

    def shutdown_exporter(self, timeout: float = 3.0) -> None:
        """Tear down the native exporter without going through ``stop()``."""
        self._begin_shutdown()
        if self._writer_lock is None:
            if (exporter := self._exporter) is not None:
                self._shutdown_exporter(exporter, timeout)
            return
        with self._exporter_lock:
            if self._discarded_by_refresh:
                self._drop_exporter()
            elif (exporter := self._exporter) is not None:
                # Refresh can close the gate after this check. Current libdatadog cannot
                # cancel native shutdown, so a racing shutdown may still flush old stats.
                self._shutdown_exporter(exporter, timeout)

    def _drop_exporter(self) -> None:
        with self._exporter_lock:
            # The refresh, the finishing sender, and on_shutdown() may all get here; only one drops.
            if not self._exporter_dropped:
                if (exporter := self._exporter) is not None:
                    exporter.drop()
                self._exporter_dropped = True

    def _try_drop_exporter(self) -> None:
        # Never waits: a send in flight holds the lock and retries this once it releases it.
        if self._exporter_lock.acquire(blocking=False):
            try:
                self._drop_exporter()
            finally:
                self._exporter_lock.release()

    def recreate(
        self,
        appsec_enabled: Optional[bool] = None,
        llmobs_enabled: Optional[bool] = None,
        compute_stats_enabled: Optional[bool] = None,
        stats_opt_out: Optional[bool] = None,
    ) -> "NativeWriter":
        # Ensure AppSec metadata / LLM Observability meta_struct payload is encoded by setting
        # the API version to v0.4.
        exporter_dropped = self._exporter_dropped
        try:
            # Stop the writer to ensure it is not running while we reconfigure it.
            self.stop()
        except ServiceStatusError:
            # A writer that was never started, e.g. in sync mode or one that was not
            # created by create_trace_writer, raises a ServiceStatusError when stopped.
            # A fork child skips the shutdown, which would send the stats of the parent
            # again, from its fork hook.
            if not exporter_dropped and not self._discarded_by_refresh and os.getpid() == self._pid:
                self.shutdown_exporter()

        return self._recreate(appsec_enabled, llmobs_enabled, compute_stats_enabled, stats_opt_out)

    def _recreate(
        self,
        appsec_enabled: Optional[bool] = None,
        llmobs_enabled: Optional[bool] = None,
        compute_stats_enabled: Optional[bool] = None,
        stats_opt_out: Optional[bool] = None,
    ) -> "NativeWriter":
        """Build a replacement without stopping this writer."""
        api_version = "v0.4" if (appsec_enabled or llmobs_enabled) else self._api_version
        agentless_stats_endpoint = self._agentless_stats_endpoint
        otlp_metrics_endpoint = self._otlp_metrics_endpoint
        if self.agentless and (compute_stats_enabled is not None or stats_opt_out is not None):
            # The agentless stats endpoint depends on the stats state, which these flags
            # change: re-resolve it instead of carrying a stale value. Resolving it can
            # also conflict with the preserved OTLP metrics endpoint, so apply the same
            # precedence as at construction before building the replacement.
            agentless_stats_endpoint = _resolve_agentless_stats_endpoint()
            otlp_metrics_endpoint = _drop_conflicting_otlp_metrics_endpoint(
                agentless_stats_endpoint, otlp_metrics_endpoint
            )
        replacement = self.__class__(
            intake_url=self.intake_url,
            processing_interval=self._interval,
            compute_stats_enabled=(
                self._compute_stats_enabled if compute_stats_enabled is None else compute_stats_enabled
            ),
            client_side_stats_obfuscation=self._client_side_stats_obfuscation,
            buffer_size=self._buffer_size,
            max_payload_size=self._max_payload_size,
            dogstatsd=self.dogstatsd,
            sync_mode=self._sync_mode,
            api_version=api_version,
            report_metrics=self._report_metrics,
            response_callback=self._response_cb,
            test_session_token=self._test_session_token,
            stats_opt_out=self._stats_opt_out if stats_opt_out is None else stats_opt_out,
            otlp_endpoint=self._otlp_endpoint,
            otlp_metrics_endpoint=otlp_metrics_endpoint,
            api_key=self._api_key,
            agentless_stats_endpoint=agentless_stats_endpoint,
            resource_attributes=self._resource_attributes,
        )
        start_writer(replacement)
        return replacement

    def _downgrade(self, status, client):
        if self._discarded_by_refresh:
            return  # Do not rebuild the exporter or flush the old one's stats by shutting it down.
        if client.ENDPOINT == "v0.5/traces":
            self._clients = [AgentWriterClientV4(self._buffer_size, self._max_payload_size)]
            self._api_version = "v0.4"
            if self._exporter_stopping:
                return  # No exporter is needed for a writer that is stopping.
            # Built outside the exporter lock: _create_exporter() can take the telemetry enable lock,
            # whose holder notifies _on_telemetry_worker_changed(), which takes the exporter lock.
            new_exporter = self._create_exporter()
            with self._exporter_lock, self._exporter_lifecycle_lock:
                # Stop closes publication under the lifecycle lock before joining the worker.
                # A build that finishes later must not install an exporter on the stopped writer.
                discarded = self._discarded_by_refresh
                stopping = self._exporter_stopping
                if not discarded and not stopping:
                    old_exporter, self._exporter = self._exporter, new_exporter
            if discarded:
                new_exporter.drop()
                return
            if stopping:
                # This unused exporter has no trace data to flush. Stop its native workers
                # instead of leaking them through drop() during ordinary shutdown.
                self._shutdown_exporter(new_exporter)
                return
            with self._exporter_lock:
                # MicroVM refresh closes the gate without this lock, so even a final recheck can
                # race shutdown. Always drop here; a flushing shutdown could outlive the refresh.
                # Without a refresh this leaves the old exporter's native workers running (see the
                # MicroVM known gap); a writer downgrades at most once, so at most one set leaks.
                if old_exporter is None:
                    pass
                elif self._writer_lock is not None:
                    old_exporter.drop()
                else:
                    self._shutdown_exporter(old_exporter)

            # Since we have to change the encoding in this case, the payload
            # would need to be converted to the downgraded encoding before
            # sending it, but we chuck it away instead.
            _safelog(
                log.warning,
                "Calling endpoint '%s' but received %s; downgrading API. "
                "Dropping trace payload due to the downgrade to an incompatible API version (from v0.5 to v0.4). To "
                "avoid this from happening in the future, either ensure that the Datadog agent has a v0.5/traces "
                "endpoint available, or explicitly set the trace API version to, e.g., v0.4.",
                client.ENDPOINT,
                status,
            )
        else:
            _safelog(
                log.error,
                "unsupported endpoint '%s': received response %s from intake (%s)",
                client.ENDPOINT,
                status,
                self.intake_url,
            )

    def _intake_endpoint(self, client=None):
        if self._otlp_endpoint is not None:
            return self._otlp_endpoint
        return f"{self.intake_url}/{client.ENDPOINT if client else self._endpoint}"

    @property
    def _endpoint(self):
        return self._clients[0].ENDPOINT

    @property
    def _encoder(self):
        return self._clients[0].encoder

    def _metrics_dist(self, name: str, count: int = 1, tags: Optional[list] = None) -> None:
        if not self._report_metrics:
            return
        if config._health_metrics_enabled and self.dogstatsd:
            self.dogstatsd.distribution("datadog.%s.%s" % (self.STATSD_NAMESPACE, name), count, tags=tags)

    def _set_drop_rate(self) -> None:
        accepted = self._metrics["accepted_traces"]
        sent = self._metrics["sent_traces"]
        encoded = sum([len(client.encoder) for client in self._clients])
        # The number of dropped traces is the number of accepted traces minus the number of traces in the encoder
        # This calculation is a best effort. Due to race conditions it may result in a slight underestimate.
        dropped = max(accepted - sent - encoded, 0)  # dropped spans should never be negative
        self._drop_sma.set(dropped, accepted)
        self._metrics["sent_traces"] = 0
        self._metrics["accepted_traces"] = encoded

    def _set_keep_rate(self, trace):
        if trace:
            # PERF: avoid setting via Span.set_metric
            trace[0]._set_attribute(_KEEP_SPANS_RATE_KEY, 1.0 - self._drop_sma.get())

    def _send_payload(self, payload: bytes, count: int, client: WriterClientBase):
        try:
            with self._exporter_lock:
                # drop_buffered_traces() closes the gate before taking this lock, so no send
                # starts after a refresh and none reaches a dropped exporter.
                if self._discarded_by_refresh or (exporter := self._exporter) is None:
                    return
                if self._otlp_endpoint is not None:
                    exporter.set_otlp_resource_attributes(self._resource_attributes)
                response_body = exporter.send(payload)
        except native.RequestError as e:
            try:
                # Request errors are formatted as "Error code: {code}, Response: {response}"
                code = int(str(e).split(",")[0].split(":", maxsplit=1)[1])
            except:  # noqa:E722 if the error message is invalid we want to log the full error
                raise e
            if code == 404 or code == 415:
                self._downgrade(code, client)
            else:
                raise e
        finally:
            self._metrics["sent_traces"] += count
            # Checked only after the exporter lock is released, so a refresh that failed to take it
            # has already closed the gate (see drop_buffered_traces()).
            if self._discarded_by_refresh and not self._exporter_dropped:
                self._try_drop_exporter()

        # Best effort: a refresh that lands after this check can still apply one pre-refresh response.
        # That only restores agent rates the sampler kept across the refresh; the next response replaces them.
        if self._discarded_by_refresh:
            return

        if self._response_cb:
            response = Response(body=response_body)
            raw_resp = response.get_json()

            if raw_resp and "rate_by_service" in raw_resp:
                self._response_cb(
                    AgentResponse(
                        rate_by_service=raw_resp["rate_by_service"],
                    )
                )

    def write(self, spans: Optional[Sequence[SpanData]] = None) -> None:
        if self._write_without_flush(spans) and self._sync_mode:
            self.flush_queue()

    def _write_without_flush(self, spans: Optional[Sequence[SpanData]] = None) -> bool:
        """Buffer spans; return False if an identity refresh already discarded this writer."""
        # Identity refresh can discard the buffer concurrently; only MicroVM and SnapStart writers need this lock.
        writer_lock = self._writer_lock
        if writer_lock is None:
            self._write_unlocked(spans)
            return True
        with writer_lock:
            if not self._accepting_writes:
                return False
            self._write_unlocked(spans)
            return True

    def _write_unlocked(self, spans: Optional[Sequence[SpanData]] = None) -> None:
        if spans is not None and self._otlp_endpoint is not None:
            self._set_otlp_trace_context(spans)
        for client in self._clients:
            self._write_with_client(client, spans=spans)

    @staticmethod
    def _set_otlp_trace_context(spans: Sequence[SpanData]) -> None:
        # AIDEV-NOTE: libdatadog maps these two DD span attributes to OTLP Span.trace_state
        # and Span.flags. TraceTagsProcessor removes propagation-only tags from spans, so
        # materialize the live native Context state immediately before OTLP-only encoding.
        # The narrow protocol keeps this foundation module independent of the tracing product.
        for span_data in spans:
            context = cast("_SpanWithContext", span_data).context
            sampling_priority = context.sampling_priority
            if sampling_priority is None:
                span_data._remove_attribute(_SAMPLING_PRIORITY_KEY)
            else:
                span_data._set_attribute(_SAMPLING_PRIORITY_KEY, sampling_priority)

            tracestate = ",".join("{}={}".format(*entry) for entry in context._tracestate_entries(span_data.span_id))
            if tracestate:
                span_data._set_attribute(W3C_TRACESTATE_KEY, tracestate)
            else:
                span_data._remove_attribute(W3C_TRACESTATE_KEY)

    def _write_with_client(self, client: WriterClientBase, spans: Optional[Sequence[SpanData]] = None) -> None:
        if spans is None:
            return

        self._metrics_dist("writer.accepted.traces")
        self._metrics["accepted_traces"] += 1
        self._set_keep_rate(spans)

        try:
            client.encoder.put(spans)
        except BufferItemTooLarge as e:
            payload_size = e.args[0]
            _safelog(
                log.warning,
                "trace (%db) larger than payload buffer item limit (%db), dropping",
                payload_size,
                client.encoder.max_item_size,
            )
            self._metrics_dist("buffer.dropped.traces", 1, tags=["reason:t_too_big"])
            self._metrics_dist("buffer.dropped.bytes", payload_size, tags=["reason:t_too_big"])
        except BufferFull as e:
            payload_size = e.args[0]
            _safelog(
                log.warning,
                "trace buffer (%s traces %db/%db) cannot fit trace of size %db, dropping (writer status: %s)",
                len(client.encoder),
                client.encoder.size,
                client.encoder.max_size,
                payload_size,
                self.status.value,
            )
            self._metrics_dist("buffer.dropped.traces", 1, tags=["reason:full"])
            self._metrics_dist("buffer.dropped.bytes", payload_size, tags=["reason:full"])
        except NoEncodableSpansError:
            self._metrics_dist("buffer.dropped.traces", 1, tags=["reason:incompatible"])
        else:
            self._metrics_dist("buffer.accepted.traces", 1)
            self._metrics_dist("buffer.accepted.spans", len(spans))

    def flush_queue(self, raise_exc: bool = False):
        # Not under the writer lock: span finishes take it under the span aggregator lock, so it
        # must not be held across send() retries. _send_payload() rechecks the gate atomically.
        if self._discarded_by_refresh:
            return
        if not self._ensure_exporter():
            # Keep the payloads until the exporter can be built, after the child fork hooks.
            return
        try:
            for client in self._clients:
                self._flush_queue_with_client(client, raise_exc=raise_exc)
        finally:
            self._set_drop_rate()

    def drop_buffered_traces(self) -> None:
        writer_lock = self._writer_lock
        if writer_lock is None:
            for client in self._clients:
                getattr(client.encoder, "flush")()
            return
        with writer_lock:
            self._accepting_writes = False
            # An encoder lock may be held by a thread that did not survive the MicroVM fork.
            # The disabled writer will be recreated without flushing or reusing this buffer.
        # A send in flight holds the exporter lock; it drops the exporter once it releases the lock.
        # The gate is closed before trying the lock, so that sender cannot miss the discard.
        if not self._exporter_dropped:
            self._try_drop_exporter()

    def _flush_queue_with_client(self, client: WriterClientBase, raise_exc: bool = False) -> None:
        n_traces = len(client.encoder)
        try:
            if not (encoded_traces := client.encoder.encode()):
                return
        except Exception:
            # FIXME(munir): if client.encoder raises an Exception n_traces may not be accurate due to race conditions
            _safelog(log.error, "failed to encode trace with encoder %r", client.encoder, exc_info=True)
            self._metrics_dist("encoder.dropped.traces", n_traces)
            return

        for payload in encoded_traces:
            encoded_data, n_traces = payload
            self._flush_single_payload(encoded_data, n_traces, client=client, raise_exc=raise_exc)

    def _flush_single_payload(
        self, encoded: Optional[bytes], n_traces: int, client: WriterClientBase, raise_exc: bool = False
    ) -> None:
        if encoded is None:
            return
        if self._discarded_by_refresh:
            return
        try:
            self._send_payload(encoded, n_traces, client)
        except Exception as e:
            if raise_exc:
                raise

            msg = "failed to send, dropping %d traces to intake at %s: %s"
            log_args = (
                n_traces,
                self._intake_endpoint(client),
                str(e),
            )
            # Append the payload if requested
            if config._trace_writer_log_err_payload:
                msg += ", payload %s"
                log_args += (binascii.hexlify(encoded).decode(),)  # type: ignore

            _safelog(log.error, msg, *log_args, extra={"send_to_telemetry": False})

    def periodic(self):
        self.flush_queue(raise_exc=False)

    def _stop_service(
        self,
        timeout: Optional[float] = None,
    ) -> None:
        # FIXME: don't join() on stop(), let the caller handle this
        super()._stop_service()
        if self._discarded_by_refresh:
            return  # Never wait on a send stuck in retries.
        self.join(timeout=timeout)

    def on_shutdown(self):
        if self._exporter_dropped:
            return
        if self._discarded_by_refresh:
            # Finish the refresh's discard without the final flush. drop() avoids shutdown()'s stats flush but
            # leaves the exporter's native workers running (see the MicroVM known gap).
            self._drop_exporter()
            self._exporter_dropped = True
            return
        try:
            self.periodic()
        finally:
            self.shutdown_exporter()


class NativeTraceBuffer(TraceWriter, AgentWriterInterface):
    """Trace writer backed by libdatadog's own bounded trace buffer.

    Opt in with _DD_TRACE_NATIVE_BUFFER_ENABLED. Where NativeWriter buffers spans and drives
    flushing from a Python periodic thread, this writer hands both to libdatadog: the native buffer
    owns the byte bounds, the flush cadence and the drop policy, and a libdatadog worker performs the
    send. There is no periodic thread and no Python-side flush scheduling.

    When `v1_spans` is on, the NativeTraceBuffer sends incoming spans in the v1 wire format.

    This class owns configuration and lifecycle only. Every span goes straight through to the native
    buffer. The one exception is `_dd.tracer_kr`: the backend needs it on the wire, and libdatadog
    does not stamp it. This writer counts accepted and dropped traces itself and computes the keep
    rate the same way as NativeWriter.

    The flag reaches this writer through the agent path of create_trace_writer only. An agentless
    or log-writer configuration returns before that branch, so the flag is inert there and the tracer
    keeps its usual writer.
    """

    def __init__(
        self,
        intake_url: str,
        compute_stats_enabled: bool = False,
        client_side_stats_obfuscation: bool = False,
        sync_mode: bool = False,
        api_version: Optional[str] = None,
        response_callback: Optional[Callable[[AgentResponse], None]] = None,
        test_session_token: Optional[str] = None,
        stats_opt_out: Optional[bool] = False,
        otlp_endpoint: Optional[str] = None,
        otlp_metrics_endpoint: Optional[str] = None,
        resource_attributes: Optional[dict[str, str]] = None,
        v1_spans: bool = False,
    ) -> None:
        self.intake_url = intake_url
        self._api_version = _resolve_api_version(api_version)
        if self._api_version not in WRITER_CLIENTS:
            # libdatadog's set_input_format raises on an unsupported version, which aborts tracer init.
            supported = sorted(WRITER_CLIENTS.keys())
            log.warning(
                "Unsupported api version: '%s'. The supported versions are: %r",
                self._api_version,
                ", ".join(supported),
            )
            # v0.5 does not work on Windows, so the fallback must not pick it there.
            on_windows = sys.platform.startswith("win") or sys.platform.startswith("cygwin")
            self._api_version = "v0.4" if on_windows else supported[-1]
        _reject_v05_on_windows(self._api_version)
        self._compute_stats_enabled = compute_stats_enabled
        self._client_side_stats_obfuscation = client_side_stats_obfuscation
        self._response_cb = response_callback
        self._test_session_token = _resolve_test_session_token(test_session_token)
        self._stats_opt_out = stats_opt_out
        self._otlp_endpoint = otlp_endpoint
        self._otlp_metrics_endpoint = otlp_metrics_endpoint
        # Keep a copy so in-place tracer tag updates remain detectable.
        self._resource_attributes = _string_attributes(resource_attributes)
        # In sync mode every write blocks until libdatadog has exported the batch. Serverless hosts
        # freeze or kill the process between requests, so a trace left buffered there is lost.
        self._sync_mode = sync_mode
        # Whether the buffer holds each trace as a v1 chunk rather than v0.4 wire spans.
        # Stored for the rebuilds, which construct a fresh buffer from this writer's settings.
        self._v1_spans = v1_spans
        # A forked child inherits a buffer whose worker libdatadog has already dropped. Comparing pids
        # is what tells the child apart from a reconfiguration of this process.
        self._pid = os.getpid()
        self._stopped = False
        self._drop_sma = SimpleMovingAverage(DEFAULT_SMA_WINDOW)
        self._accepted_traces = 0
        self._dropped_traces = 0
        # write() increments the trace counters while a keep rate update reads and resets them. An
        # unguarded increment that straddles the reset counts a whole bucket twice.
        self._trace_counts_lock = forksafe.Lock()
        self._drop_rate_updated_at = time.monotonic()
        # Application threads update the keep rate from write(). Overlapping updates corrupt the
        # moving average, and a blocking lock would stall span.finish().
        self._drop_rate_lock = forksafe.Lock()
        # Guards _buffer against the telemetry writer, which re-points the buffer from its own thread.
        # The lock must not cover _create_buffer: the telemetry writer calls back while it holds its
        # own enable lock, and _create_buffer takes that lock.
        self._buffer_lock = forksafe.Lock()
        # An identity refresh closes the writer it replaces. Only MicroVM and SnapStart writers need
        # the lock that makes the close wait for an in-flight write.
        self._writer_lock = forksafe.RLock() if supports_runtime_identity_refresh() else None
        self._accepting_writes = True
        self._successor: Optional[NativeTraceBuffer] = None
        self._telemetry_worker: Optional[native.TelemetryWorker] = None
        self._telemetry_worker_changed = False
        # Serializes building the buffer on first use, so that two threads cannot both build one.
        # Reentrant because stop() also takes it, and a signal handler that shuts the tracer down
        # can run stop() on the thread that is building the buffer.
        self._buffer_build_lock = forksafe.RLock()
        self._building_buffer = False
        self._buffer_value: Optional[NativeBuffer] = None
        # Native workers must not be rebuilt while the child fork hooks run: process managers like
        # Celery close inherited file descriptors after the hooks return. A writer built in a child
        # hook builds its buffer on first use instead, see _buffer.
        if not forksafe.in_child_hook():
            self._install_buffer()

    @property
    def _buffer(self) -> NativeBuffer:
        if (buffer := self._usable_buffer()) is None:
            raise RuntimeError("the native trace buffer is not available")
        return buffer

    @_buffer.setter
    def _buffer(self, buffer: NativeBuffer) -> None:
        self._buffer_value = buffer

    def _usable_buffer(self) -> Optional[NativeBuffer]:
        """Return the buffer, building it if this writer was built in a child fork hook.

        Return None while the child fork hooks run, once the writer is stopped without a buffer, and
        when the build fails, which the next call retries.
        """
        if (buffer := self._buffer_value) is not None:
            return buffer
        if forksafe.in_child_hook():
            return None
        with self._buffer_build_lock:
            # stop() sets the flag under this lock, so a buffer is never built after it.
            if self._buffer_value is None and not self._stopped:
                self._building_buffer = True
                try:
                    self._install_buffer()
                except BaseException as e:
                    if not (isinstance(e, Exception) or is_panic_exception(e)):
                        raise
                    # The callers are span finishes and flushes, which must not fail on this.
                    _safelog(
                        log.warning, "failed to build the native trace buffer, retrying on next use", exc_info=True
                    )
                finally:
                    self._building_buffer = False
                if self._stopped and (buffer := self._buffer_value) is not None:
                    # stop() ran on this thread, from a signal handler, during the build. It left
                    # the shutdown of the buffer to this call.
                    self._buffer_value = None
                    self._discard_buffer(buffer)
            return self._buffer_value

    def _create_buffer(self) -> NativeBuffer:
        shared_worker = telemetry_writer._get_shared_worker() if config._telemetry_enabled else None
        builder = _build_exporter_builder(
            intake_url=self.intake_url,
            api_version=self._api_version,
            test_session_token=self._test_session_token,
            compute_stats_enabled=self._compute_stats_enabled,
            stats_opt_out=self._stats_opt_out,
            client_side_stats_obfuscation=self._client_side_stats_obfuscation,
            otlp_endpoint=self._otlp_endpoint,
            otlp_metrics_endpoint=self._otlp_metrics_endpoint,
            telemetry_shared_worker_active=shared_worker is not None,
            v1_spans=self._v1_spans,
        )
        interval = config._trace_writer_interval_seconds
        timeout = agent_config.trace_agent_timeout_seconds
        buffer_cls = native.TraceBufferV1 if self._v1_spans else native.TraceBuffer
        buffer = buffer_cls(
            builder,
            get_native_runtime(),
            max_buffered_bytes=config._trace_writer_buffer_size,
            flush_threshold_bytes=config._trace_writer_payload_size,
            # A non-positive setting cannot convert to a native duration. None keeps libdatadog's
            # default interval.
            max_flush_interval_ns=int(interval * 1e9) if interval > 0 else None,
            synchronous_export=self._sync_mode,
            # Bound the blocking write by the agent timeout, so a stalled agent cannot hang a request
            # forever. Without a timeout libdatadog waits indefinitely.
            # A zero timeout reports every synchronous write as TimedOut.
            synchronous_export_timeout_ns=int((timeout if timeout > 0 else DEFAULT_TIMEOUT) * 1e9),
        )
        if self._otlp_endpoint is not None:
            buffer.set_otlp_resource_attributes(self._resource_attributes)
        if shared_worker is not None:
            buffer.set_telemetry_handle(shared_worker)
            telemetry_writer._subscribe_worker_changes(self._on_telemetry_worker_changed)
        return buffer

    def _set_resource_attributes(self, attributes: dict[str, str]) -> None:
        self._resource_attributes = _string_attributes(attributes)
        # A buffer built later gets the attributes in _create_buffer.
        if self._otlp_endpoint is not None and (buffer := self._buffer_value) is not None:
            buffer.set_otlp_resource_attributes(self._resource_attributes)

    def __del__(self) -> None:
        # Dropping the native buffer leaves its workers registered on the process-wide runtime.
        try:
            buffer = getattr(self, "_buffer_value", None)
            if buffer is not None:
                self._discard_buffer(buffer)
        except Exception:  # nosec B110 - destructors must not raise
            pass

    def _install_buffer(self) -> Optional[NativeBuffer]:
        """Build a buffer and make it the current one. Return the buffer it replaces."""
        buffer = self._create_buffer()
        with self._buffer_lock:
            old_buffer = self._buffer_value
            self._buffer_value = buffer
            # A worker change during _create_buffer reached the old buffer only.
            if self._telemetry_worker_changed:
                buffer.set_telemetry_handle(self._telemetry_worker)
        return old_buffer

    def _on_telemetry_worker_changed(self, worker: "Optional[native.TelemetryWorker]") -> None:
        """Follow the telemetry writer onto a rebuilt worker (or off a stopped one)."""
        with self._buffer_lock:
            self._telemetry_worker = worker
            self._telemetry_worker_changed = True
            # The first _create_buffer subscribes before __init__ sets the buffer.
            buffer = getattr(self, "_buffer_value", None)
            if buffer is None:
                return
            try:
                buffer.set_telemetry_handle(worker)
            except Exception:
                log.debug("Failed to re-point the native trace buffer at the telemetry worker", exc_info=True)

    def _deliver_agent_response(self) -> None:
        """Hand the last agent response to the sampler, if one arrived.

        The native response handler runs on a libdatadog worker thread and must not touch Python, so
        it parks the response body instead of calling back. Collect it here, on a Python thread.

        Only write() and flush_queue() call this method. If the export ends before the call returns,
        the sampler gets the new rates in that call. Otherwise, the sampler gets them on the next call.
        SpanAggregator samples a trace before it calls write(), so the first trace after an update
        still uses the old rates. A process that sends no traces keeps its old rates.
        """
        if self._response_cb is None or (buffer := self._buffer_value) is None:
            return
        body = buffer.take_agent_response()
        if not body:
            return
        try:
            raw_resp = Response(body=body).get_json()
            if raw_resp and "rate_by_service" in raw_resp:
                self._response_cb(AgentResponse(rate_by_service=raw_resp["rate_by_service"]))
        except Exception:
            # The body comes from the agent, and write() reaches this from span.finish(). A 2xx body of
            # an unexpected shape must not raise into application code: a scalar fails the membership
            # test, and a rate_by_service that is not a mapping fails inside the callback.
            _safelog(log.warning, "failed to hand the agent response to the sampler", exc_info=True)

    def drop_buffered_traces(self) -> None:
        # Only MicroVM and SnapStart writers are replaced by an identity refresh, so elsewhere there is
        # nothing to close.
        writer_lock = self._writer_lock
        if writer_lock is None:
            return
        # Taking the lock waits for an in-flight write, which the refresh would otherwise race
        # when it shuts the buffer down.
        with writer_lock:
            self._accepting_writes = False
            # The refresh discards this writer's traces without sending them. Closing the gate does
            # not reach the buffer, whose worker would still export its queue and whose shutdown
            # would flush it.
            if (buffer := self._buffer_value) is None:
                return
            try:
                buffer.discard(3_000_000_000)
            except Exception:
                _safelog(log.warning, "failed to discard the native trace buffer", exc_info=True)

    def write(self, spans: Optional[Sequence[SpanData]] = None) -> None:
        writer_lock = self._writer_lock
        if writer_lock is None:
            self._write_unlocked(spans)
            return
        # Hold the lock for the whole write: in sync mode it blocks on the export, and the refresh
        # shuts the buffer down right after it closes this writer.
        with writer_lock:
            if not self._accepting_writes:
                return
            self._write_unlocked(spans)

    def _write_unlocked(self, spans: Optional[Sequence[SpanData]] = None) -> None:
        if not spans:
            return
        if self._usable_buffer() is None:
            # A trace finished while the child fork hooks run, or after the writer stopped before
            # it built its buffer, cannot reach a buffer.
            _safelog(log.debug, "dropping a trace that finished without a native trace buffer")
            return
        # This writer has no periodic thread. Each write() adds the buckets that the periodic flush of
        # NativeWriter adds, so the keep rate of both writers moves at the same pace.
        if self._sync_mode or time.monotonic() - self._drop_rate_updated_at >= config._trace_writer_interval_seconds:
            self._set_drop_rate(only_if_due=True)
        # `_dd.tracer_kr` is wire data, not a health metric: the backend scales its dropped-trace
        # estimate by it.
        spans[0]._set_attribute(_KEEP_SPANS_RATE_KEY, 1.0 - self._drop_sma.get())
        if self._otlp_endpoint is not None:
            NativeWriter._set_otlp_trace_context(spans)

        # Origin lives on the Context, not on the individual spans, so read it here and let the native
        # side stamp `_dd.origin` on each span as it builds the wire form. `context` is a Span
        # property, not part of the SpanData base this method is typed against.
        ctx = getattr(spans[0], "context", None)
        # write() reports a reason instead of raising, because it runs inside span.finish().
        dd_origin = ctx.dd_origin if ctx is not None else None
        # The Rust encoder reads struct tags only from the native span, so store their encoding now.
        # Encoding here rather than upstream covers every caller of write(), the aggregator and the
        # paths that write spans themselves. A trace processor can leave an entry that is not a span;
        # skip it here so that the buffer drops only that entry and still sends the rest.
        for span in spans:
            if isinstance(span, SpanData):
                span._encode_struct_tags()
        buffer = self._buffer
        reason = buffer.write(spans, dd_origin)
        if reason is not None and reason.startswith("AlreadyClosed"):
            successor = self._successor
            if successor is not None:
                # recreate() closed this writer's buffer, and the caller has not installed the
                # replacement yet. The replacement takes the trace and does its own accounting.
                successor.write(spans)
                return
            if buffer is not self._buffer:
                # A rebuild closed the buffer that this write held. The new buffer takes the trace.
                reason = self._buffer.write(spans, dd_origin)
        # libdatadog also counts dropped spans, but NativeWriter counts traces. A keep rate in
        # spans would weight a large trace above a small one.
        # TODO: Move drop accounting and `_dd.tracer_kr` tagging into the TraceBuffer of
        # libdatadog. This writer sees every reason string, but it counts only BatchFull.
        # NativeWriter also counts unreadable spans and encode failures.
        dropped = reason is not None and reason.startswith("BatchFull")
        with self._trace_counts_lock:
            self._accepted_traces += 1
            if dropped:
                self._dropped_traces += 1
        if reason:
            self._log_write_reason(reason)
        self._deliver_agent_response()

    def _set_drop_rate(self, only_if_due: bool = False) -> None:
        # When another thread holds the lock, skip the update. The holder adds a bucket at the same
        # moment, so flush_queue() can skip too.
        if not self._drop_rate_lock.acquire(blocking=False):
            return
        try:
            now = time.monotonic()
            interval = config._trace_writer_interval_seconds
            # The caller checks the interval before it takes the lock. Another thread can complete an
            # update between that check and the acquire, and a second update would add the bucket twice.
            if only_if_due and not self._sync_mode and now - self._drop_rate_updated_at < interval:
                return
            with self._trace_counts_lock:
                dropped, accepted = self._dropped_traces, self._accepted_traces
                self._dropped_traces = 0
                self._accepted_traces = 0
            self._drop_sma.set(dropped, accepted)
            if not self._sync_mode and interval > 0:
                # The periodic thread of NativeWriter adds an empty bucket for each idle interval, which
                # ages old drops out of the average. Add the buckets that this writer missed while idle.
                idle_intervals = int((now - self._drop_rate_updated_at) // interval) - 1
                for _ in range(min(idle_intervals, DEFAULT_SMA_WINDOW)):
                    self._drop_sma.set(0, 0)
            self._drop_rate_updated_at = now
        finally:
            self._drop_rate_lock.release()

    def _log_write_reason(self, reason: str) -> None:
        """Log why the buffer did not take every span, at a level that matches the loss.

        The reason is libdatadog's own error, which the native layer renders as the Rust variant name.
        """
        if reason.startswith("TimedOut"):
            # A synchronous write reports this when the export takes longer than the agent timeout.
            # libdatadog queues the chunk before it waits, so the next flush still sends it and nothing
            # is lost. Calling it dropped spans would send the reader hunting for data loss.
            _safelog(log.warning, "native trace buffer timed out waiting for the export: %s", reason)
        elif self._stopped:
            # Spans keep finishing while the tracer tears down, and every write after the shutdown
            # reports AlreadyClosed. One warning per trace would bury the shutdown itself.
            _safelog(log.debug, "native trace buffer dropped spans after shutdown: %s", reason)
        else:
            _safelog(log.warning, "native trace buffer dropped spans: %s", reason)

    def flush_queue(self, raise_exc: bool = False) -> None:
        if (buffer := self._usable_buffer()) is None:
            return
        try:
            buffer.flush(_flush_timeout_ns())
        except Exception as exc:
            if raise_exc:
                raise
            self._log_flush_failure(exc)
        finally:
            self._set_drop_rate()
        self._deliver_agent_response()

    def _log_flush_failure(self, exc: Exception) -> None:
        """Log why a blocking flush did not confirm delivery, at a level that matches the reason.

        Unlike _log_write_reason, a flush failure is never "dropped spans": the data stays queued
        after a timeout, and a shutdown drain can still export it after AlreadyClosed.
        """
        reason = str(exc)
        if self._stopped:
            _safelog(log.debug, "native trace buffer flush failed after shutdown: %s", reason)
        elif reason.startswith("TimedOut"):
            _safelog(log.warning, "native trace buffer timed out waiting for the export: %s", reason)
        else:
            _safelog(log.error, "failed to flush the native trace buffer: %s", reason)

    def stop(self, timeout: Optional[float] = None) -> None:
        # The shutdown blocks on an export already in flight, so a caller that passes no timeout still
        # gets a bound. atexit and SpanAggregator.shutdown both reach here.
        timeout_ns = int(timeout * 1e9) if timeout is not None else 3_000_000_000
        # Under the build lock, so that a buffer is either built before, and shut down here, or never.
        with self._buffer_build_lock:
            self._stopped = True
            if self._building_buffer:
                # Reentered from a signal handler on the building thread: waiting for the build
                # would never return. The build shuts its buffer down when it resumes.
                return
            buffer = self._buffer_value
        # A forked child that never rebuilt its writer still holds the buffer of the parent. See
        # _discard_buffer for why that buffer must not shut down here.
        if os.getpid() != self._pid or buffer is None:
            return
        try:
            buffer.shutdown(timeout_ns)
        except Exception:
            # Raising here would skip the rest of the caller's teardown and leave libdatadog's
            # workers running.
            _safelog(log.warning, "failed to shut down the native trace buffer", exc_info=True)

    def _discard_buffer(self, buffer: NativeBuffer) -> None:
        """Shut down a buffer this writer no longer uses.

        libdatadog reclaims the buffer's worker on shutdown only, so a replaced buffer that is merely
        dropped keeps its worker registered on the runtime until the process ends.

        A forked child skips the shutdown. libdatadog already dropped the worker there, so the shutdown
        would report AlreadyStopped, and the flush it starts first would re-send spans that belong to
        the parent.
        """
        if os.getpid() != self._pid:
            return
        try:
            buffer.shutdown(3_000_000_000)
        except Exception:
            _safelog(log.warning, "failed to shut down the replaced native trace buffer", exc_info=True)

    def set_test_session_token(self, token: Optional[str], compute_stats_enabled: Optional[bool] = None) -> None:
        """Rebuild on the new token, because the token is fixed when the exporter is built.

        tests/utils.py calls this on the active writer for every snapshot test.
        """
        self._test_session_token = token
        if compute_stats_enabled is not None:
            self._compute_stats_enabled = compute_stats_enabled
        old_buffer = self._install_buffer()
        if old_buffer is not None:
            self._discard_buffer(old_buffer)

    def _recreate(
        self,
        appsec_enabled: Optional[bool] = None,
        llmobs_enabled: Optional[bool] = None,
        compute_stats_enabled: Optional[bool] = None,
        stats_opt_out: Optional[bool] = None,
    ) -> "NativeTraceBuffer":
        """Return a replacement writer and leave this one's buffer open.

        The caller finishes this writer later with flush_queue() and stop(), outside any lock that
        span start and finish take.
        """
        api_version = "v0.4" if (appsec_enabled or llmobs_enabled) else self._api_version
        replacement = self.__class__(
            intake_url=self.intake_url,
            compute_stats_enabled=(
                self._compute_stats_enabled if compute_stats_enabled is None else compute_stats_enabled
            ),
            client_side_stats_obfuscation=self._client_side_stats_obfuscation,
            sync_mode=self._sync_mode,
            api_version=api_version,
            response_callback=self._response_cb,
            test_session_token=self._test_session_token,
            stats_opt_out=self._stats_opt_out if stats_opt_out is None else stats_opt_out,
            otlp_endpoint=self._otlp_endpoint,
            otlp_metrics_endpoint=self._otlp_metrics_endpoint,
            resource_attributes=self._resource_attributes,
            v1_spans=self._v1_spans,
        )
        # Build the replacement first: a failure there leaves this writer usable.
        # The caller installs the replacement after this method returns. Spans that finish in
        # that gap, or after this writer's buffer closes, still reach this writer, so it hands them
        # to the replacement.
        self._successor = replacement
        return replacement

    def recreate(
        self,
        appsec_enabled: Optional[bool] = None,
        llmobs_enabled: Optional[bool] = None,
        compute_stats_enabled: Optional[bool] = None,
        stats_opt_out: Optional[bool] = None,
    ) -> "NativeTraceBuffer":
        """Return a replacement writer and shut this one's buffer down.

        `tracer.configure()` reaches this method on every ASM remote-config update, on an LLM
        Observability enable and from CI Visibility, so a buffer left running here leaks a worker per
        call. Shutting it down also sends what it still holds, which is what the caller asks for
        outside a fork.

        A forked child reaches this method too, and there _discard_buffer skips the shutdown: the
        inherited spans belong to the parent.
        """
        replacement = self._recreate(appsec_enabled, llmobs_enabled, compute_stats_enabled, stats_opt_out)
        if (buffer := self._buffer_value) is not None:
            self._discard_buffer(buffer)
        return replacement


def _use_log_writer() -> bool:
    """Returns whether the LogWriter should be used in the environment by
    default.

    The LogWriter is required by default in AWS Lambdas when the Datadog Agent extension
    is not available in the Lambda.
    """
    if env.get("DD_AGENT_HOST") or env.get("DATADOG_TRACE_AGENT_HOSTNAME") or env.get("DD_TRACE_AGENT_URL"):
        # If one of these variables are set, we definitely have an agent
        return False
    elif in_aws_lambda() and has_aws_lambda_agent_extension():
        # If the Agent Lambda extension is available then an AgentWriter is used.
        return False
    elif in_gcp_function() or in_azure_function():
        return False
    else:
        return in_aws_lambda()


def _use_sync_mode() -> bool:
    """Returns, if an `AgentWriter` is to be used, whether it should be run
     in synchronous mode by default.

    There are only three cases in which this is desirable:

    - AWS Lambdas can have the Datadog agent installed via an extension.
      When it's available traces must be sent synchronously to ensure all
      are received before the Lambda terminates.
    - Google Cloud Functions and Azure Functions have a mini-agent spun up by the tracer.
      Similarly to AWS Lambdas, sync mode should be used to avoid data loss.
    - Ray Job run different processes that can be killed at any time. Traces must be sent
      synchronously to ensure all are received before an actor/a worker is killed
    """
    return (
        (in_aws_lambda() and has_aws_lambda_agent_extension())
        or in_gcp_function()
        or in_azure_function()
        or in_ray_job()
    )


def _resolve_otlp_metrics_endpoint() -> Optional[str]:
    if config._otel_stats_computation_enabled is True:
        return otel_config.exporter.TRACE_METRICS_ENDPOINT
    return None


def _resolve_agentless_stats_endpoint() -> Optional[str]:
    if not config._trace_compute_stats or standalone_config.apm_opt_out:
        return None
    return compute_agentless_stats_url(config._dd_site.lower())


def _drop_conflicting_otlp_metrics_endpoint(
    agentless_stats_endpoint: Optional[str], otlp_metrics_endpoint: Optional[str]
) -> Optional[str]:
    """Drop the OTLP metrics endpoint when both stats endpoints are set: libdatadog rejects
    an exporter configured with both at build time, and Datadog trace stats take precedence.
    """
    if agentless_stats_endpoint is not None and otlp_metrics_endpoint is not None:
        log.warning(
            "Datadog trace stats and OTLP trace metrics cannot both be exported in agentless "
            "mode. Sending Datadog trace stats to %s; set DD_TRACE_STATS_COMPUTATION_ENABLED=0 "
            "to export OTLP trace metrics instead.",
            agentless_stats_endpoint,
        )
        return None
    return otlp_metrics_endpoint


def start_writer(writer: TraceWriter) -> None:
    """Start the background thread of a writer that is created for use.

    Writers start when they are created for use, never on their first write: writes come
    from application threads, which must not start ddtrace threads, as they might be holding
    locks of their own, e.g. logging's while the application configures logging.
    """
    if not isinstance(writer, periodic.PeriodicService) or getattr(writer, "_sync_mode", False):
        return
    if writer.status == service.ServiceStatus.RUNNING:
        return
    if uwsgi.will_fork_without_fork_hooks():
        # A worker forked while a thread of the master holds the GIL hangs. Each worker
        # rebuilds and starts the writer from the fork hooks that uwsgi runs after the fork.
        return
    try:
        writer.start()
    except service.ServiceStatusError:
        # Another thread started it after the status check.
        pass


def create_trace_writer(
    response_callback: Optional[Callable[[AgentResponse], None]] = None,
    agentless: bool = False,
    resource_attributes: Optional[dict[str, str]] = None,
) -> TraceWriter:
    """Create the trace writer for the current configuration, with its background thread running."""
    writer = _create_trace_writer(response_callback, agentless, resource_attributes)
    start_writer(writer)
    return writer


def _create_trace_writer(
    response_callback: Optional[Callable[[AgentResponse], None]],
    agentless: bool,
    resource_attributes: Optional[dict[str, str]],
) -> TraceWriter:
    if _use_log_writer():
        return LogWriter()

    otlp_metrics_endpoint = _resolve_otlp_metrics_endpoint()
    otlp_endpoint = (
        otel_config.exporter.TRACES_ENDPOINT if _is_otlp_traces_exporter_enabled(otel_config.exporter) else None
    )

    if agentless and otlp_endpoint is not None and not _targets_agentless_intake("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        # explicit otlp endpoints take precedence
        agentless = False

    if agentless:
        intake_url = compute_agentless_intake_url(config._dd_site.lower())
        verify_url(intake_url)
        agentless_stats_endpoint = _resolve_agentless_stats_endpoint()
        otlp_metrics_endpoint = _drop_conflicting_otlp_metrics_endpoint(agentless_stats_endpoint, otlp_metrics_endpoint)
        return NativeWriter(
            intake_url=intake_url,
            api_key=config._dd_api_key,
            dogstatsd=get_dogstatsd_client(agent_config.dogstatsd_url),
            sync_mode=_use_sync_mode(),
            compute_stats_enabled=config._trace_compute_stats,
            client_side_stats_obfuscation=config._client_side_stats_obfuscation,
            report_metrics=not standalone_config.apm_opt_out,
            response_callback=response_callback,
            stats_opt_out=standalone_config.apm_opt_out,
            # There is deliberately no otlp_endpoint: libdatadog rejects OTLP trace export
            # combined with agentless. OTLP trace metrics are permitted, and go to the intake.
            otlp_metrics_endpoint=otlp_metrics_endpoint,
            agentless_stats_endpoint=agentless_stats_endpoint,
            resource_attributes=resource_attributes,
        )

    verify_url(agent_config.trace_agent_url)

    if config._trace_native_buffer_enabled:
        return NativeTraceBuffer(
            intake_url=agent_config.trace_agent_url,
            sync_mode=_use_sync_mode(),
            compute_stats_enabled=config._trace_compute_stats,
            client_side_stats_obfuscation=config._client_side_stats_obfuscation,
            response_callback=response_callback,
            stats_opt_out=standalone_config.apm_opt_out,
            otlp_endpoint=otlp_endpoint,
            otlp_metrics_endpoint=otlp_metrics_endpoint,
            resource_attributes=resource_attributes,
            v1_spans=config._trace_native_buffer_v1_spans,
        )

    return NativeWriter(
        intake_url=agent_config.trace_agent_url,
        dogstatsd=get_dogstatsd_client(agent_config.dogstatsd_url),
        sync_mode=_use_sync_mode(),
        compute_stats_enabled=config._trace_compute_stats,
        client_side_stats_obfuscation=config._client_side_stats_obfuscation,
        report_metrics=not standalone_config.apm_opt_out,
        response_callback=response_callback,
        stats_opt_out=standalone_config.apm_opt_out,
        otlp_endpoint=otlp_endpoint,
        resource_attributes=resource_attributes,
        otlp_metrics_endpoint=otlp_metrics_endpoint,
    )
