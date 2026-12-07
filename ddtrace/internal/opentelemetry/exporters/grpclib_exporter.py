from __future__ import annotations

import asyncio
from collections.abc import Mapping
from collections.abc import Sequence
import logging
import os
import socket
import ssl
from time import monotonic
from time import sleep
from typing import Any
from typing import cast
from urllib.parse import ParseResult
from urllib.parse import urlparse
import warnings

from grpclib.client import Channel
from grpclib.client import UnaryUnaryMethod
from grpclib.const import Status
from grpclib.exceptions import GRPCError
from opentelemetry.util.re import parse_env_headers

from ddtrace.internal import forksafe
from ddtrace.internal._unpatched import _threading
from ddtrace.internal.settings import env
from ddtrace.internal.threads import Lock
from ddtrace.internal.threads import Thread


log = logging.getLogger(__name__)

_DEFAULT_ENDPOINT = "http://localhost:4317"
_MAX_RETRY_DELAY = 64.0
_RETRYABLE_STATUSES = {
    Status.CANCELLED,
    Status.DEADLINE_EXCEEDED,
    Status.RESOURCE_EXHAUSTED,
    Status.ABORTED,
    Status.OUT_OF_RANGE,
    Status.UNAVAILABLE,
    Status.DATA_LOSS,
}


class GrpclibExporter:
    def __init__(
        self,
        signal: str,
        method: str,
        request_type: type[Any],
        response_type: type[Any],
        endpoint: str | None = None,
        insecure: bool | None = None,
        headers: Sequence[tuple[str, str]] | Mapping[str, str] | str | None = None,
        timeout: float | None = None,
        compression: Any = None,
        certificate_file: str | None = None,
        client_key_file: str | None = None,
        client_certificate_file: str | None = None,
    ) -> None:
        self._signal = signal
        prefix = f"OTEL_EXPORTER_OTLP_{signal.upper()}"
        self._endpoint = endpoint or _environment(
            f"{prefix}_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT", _DEFAULT_ENDPOINT
        )
        self._insecure = _resolve_insecure(self._endpoint, insecure, f"{prefix}_INSECURE")
        self._headers = _resolve_headers(headers, f"{prefix}_HEADERS")
        self._timeout = timeout if timeout is not None else _environment_float(f"{prefix}_TIMEOUT", 10.0)
        configured_compression = compression or _environment(
            f"{prefix}_COMPRESSION", "OTEL_EXPORTER_OTLP_COMPRESSION", "none"
        )
        compression_name = str(getattr(configured_compression, "value", configured_compression)).lower()
        if compression_name not in ("", "none"):
            raise ValueError(f"The grpclib OTLP {signal} exporter does not support compression")

        self._ssl_context = (
            None
            if self._insecure
            else _build_ssl_context(
                prefix,
                certificate_file,
                client_key_file,
                client_certificate_file,
            )
        )
        self._method_name = method
        self._request_type = request_type
        self._response_type = response_type
        self._lock = Lock()
        self._pid = os.getpid()
        self._shutdown = False
        self._initialize_transport()
        forksafe.register(self._after_fork)

    def _initialize_transport(self) -> None:
        parsed = _parse_endpoint(self._endpoint)
        self._transport_closed = False
        self._loop = asyncio.new_event_loop()
        setattr(self._loop, "getaddrinfo", _getaddrinfo)
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="The loop argument is deprecated", category=DeprecationWarning)
            self._channel = Channel(
                parsed.hostname,
                parsed.port or (443 if not self._insecure else 4317),
                loop=self._loop,
                ssl=self._ssl_context,
            )
        self._method: UnaryUnaryMethod[Any, Any] = UnaryUnaryMethod(
            self._channel,
            self._method_name,
            self._request_type,
            self._response_type,
        )

    def _after_fork(self) -> None:
        self._pid = os.getpid()
        self._lock = Lock()
        self._initialize_transport()

    def _export(self, request: Any, success: Any, failure: Any, timeout_millis: float | None) -> Any:
        if self._shutdown:
            return failure

        timeout = self._timeout if timeout_millis is None else min(self._timeout, timeout_millis / 1000)
        deadline = monotonic() + timeout
        delay = 1.0
        try:
            while True:
                try:
                    with self._lock:
                        if self._pid != os.getpid():
                            self._after_fork()
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            return failure
                        _run_until_complete(
                            self._loop,
                            self._method(request, timeout=remaining, metadata=self._headers),
                        )
                    return success
                except (GRPCError, OSError) as error:
                    remaining = deadline - monotonic()
                    if (isinstance(error, GRPCError) and error.status not in _RETRYABLE_STATUSES) or remaining <= delay:
                        log.error("Failed to export OpenTelemetry %s over gRPC: %s", self._signal, error)
                        return failure
                    log.warning("Transient gRPC error exporting OpenTelemetry %s; retrying in %ss", self._signal, delay)
                    sleep(delay)
                    delay = min(delay * 2, _MAX_RETRY_DELAY)
                except RuntimeError as error:
                    if "after interpreter shutdown" in str(error):
                        log.debug("Skipped final OpenTelemetry %s export during interpreter shutdown", self._signal)
                        return failure
                    log.exception("Failed to export OpenTelemetry %s over gRPC", self._signal)
                    return failure
                except Exception:
                    log.exception("Failed to export OpenTelemetry %s over gRPC", self._signal)
                    return failure
        finally:
            self._close_transport_after_shutdown()

    def shutdown(self, timeout_millis: float = 30_000, **kwargs: Any) -> None:
        if self._shutdown:
            return
        self._shutdown = True
        forksafe.unregister(self._after_fork)
        timeout = max(0.0, timeout_millis / 1000)
        if not self._lock.acquire(timeout=timeout):
            return
        try:
            self._close_transport()
        finally:
            self._lock.release()

    def _close_transport_after_shutdown(self) -> None:
        if self._shutdown:
            with self._lock:
                self._close_transport()

    def _close_transport(self) -> None:
        if self._transport_closed:
            return
        self._transport_closed = True
        self._channel.close()
        if not self._loop.is_closed():
            self._loop.close()

    def force_flush(self, timeout_millis: float = 10_000) -> bool:
        return True


def _parse_endpoint(endpoint: str) -> ParseResult:
    parsed = urlparse(endpoint if "://" in endpoint else f"//{endpoint}")
    if not parsed.hostname or parsed.scheme not in ("", "http", "https"):
        raise ValueError(f"Invalid OTLP gRPC endpoint: {endpoint!r}")
    if parsed.path not in ("", "/"):
        raise ValueError("OTLP gRPC endpoints cannot include a path")
    return parsed


def _environment(signal_name: str, global_name: str, default: str) -> str:
    return env.get(signal_name) or env.get(global_name) or default


def _resolve_insecure(endpoint: str, insecure: bool | None, signal_name: str) -> bool:
    scheme = _parse_endpoint(endpoint).scheme
    if scheme:
        return scheme == "http"
    if insecure is not None:
        return insecure
    configured = env.get(signal_name)
    if configured is None:
        configured = env.get("OTEL_EXPORTER_OTLP_INSECURE")
    if configured is not None:
        return configured.strip().lower() == "true"
    return False


def _resolve_headers(
    headers: Sequence[tuple[str, str]] | Mapping[str, str] | str | None,
    signal_name: str,
) -> tuple[tuple[str, str], ...]:
    configured = headers if headers is not None else _environment(signal_name, "OTEL_EXPORTER_OTLP_HEADERS", "")
    if isinstance(configured, str):
        return tuple(parse_env_headers(configured).items())
    if isinstance(configured, Mapping):
        return tuple(configured.items())
    return tuple(configured)


def _environment_float(signal_name: str, default: float) -> float:
    configured = env.get(signal_name) or env.get("OTEL_EXPORTER_OTLP_TIMEOUT")
    return float(configured) if configured is not None else default


def _build_ssl_context(
    prefix: str,
    certificate_file: str | None,
    client_key_file: str | None,
    client_certificate_file: str | None,
) -> ssl.SSLContext:
    certificate = certificate_file or env.get(f"{prefix}_CERTIFICATE") or env.get("OTEL_EXPORTER_OTLP_CERTIFICATE")
    context = ssl.create_default_context(cafile=certificate)
    context.set_alpn_protocols(["h2"])
    client_certificate = client_certificate_file or env.get(f"{prefix}_CLIENT_CERTIFICATE")
    client_key = client_key_file or env.get(f"{prefix}_CLIENT_KEY")
    if client_certificate:
        context.load_cert_chain(client_certificate, client_key)
    return context


async def _getaddrinfo(
    host: str,
    port: int,
    **kwargs: int,
) -> list[tuple[Any, ...]]:
    loop = asyncio.get_running_loop()
    future: asyncio.Future[list[tuple[Any, ...]]] = loop.create_future()

    def resolve() -> None:
        result: list[tuple[Any, ...]] | None = None
        error: Exception | None = None
        try:
            result = cast(list[tuple[Any, ...]], socket.getaddrinfo(host, port, **kwargs))
        except Exception as exception:
            error = exception
        try:
            loop.call_soon_threadsafe(_complete_resolution, future, result, error)
        except RuntimeError:
            pass

    _threading.Thread(target=resolve, name="ddtrace-otel-dns", daemon=True).start()
    return await future


def _complete_resolution(
    future: asyncio.Future[list[tuple[Any, ...]]],
    result: list[tuple[Any, ...]] | None,
    error: Exception | None,
) -> None:
    if future.done():
        return
    if error is not None:
        future.set_exception(error)
    else:
        future.set_result(cast(list[tuple[Any, ...]], result))


def _run_until_complete(loop: asyncio.AbstractEventLoop, coroutine: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return loop.run_until_complete(coroutine)

    result: list[Any] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            result.append(loop.run_until_complete(coroutine))
        except BaseException as error:
            errors.append(error)

    thread = Thread(target=run, name="ddtrace-otel-grpc-export")
    thread.start()
    thread.join()
    if errors:
        raise errors[0]
    return result[0]
