from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import socket
import ssl
from tempfile import TemporaryDirectory
from typing import Any
from typing import cast
from urllib.parse import urlparse
from urllib.request import getproxies
from urllib.request import proxy_bypass

from google.protobuf.descriptor_pool import Default
from google.protobuf.message_factory import GetMessageClass  # type: ignore[attr-defined]
from grpclib.client import Channel as _Channel
from grpclib.client import UnaryUnaryMethod
from grpclib.const import Status as StatusCode  # noqa: F401
from grpclib.exceptions import GRPCError
from grpclib.exceptions import StreamTerminatedError

from ddtrace.internal import forksafe
from ddtrace.internal._unpatched import _threading
from ddtrace.internal.threads import Lock
from ddtrace.internal.threads import Thread


class Compression(Enum):
    NoCompression = 0
    Deflate = 1
    Gzip = 2


@dataclass
class ChannelCredentials:
    root_certificates: bytes | None = None
    private_key: bytes | None = None
    certificate_chain: bytes | None = None


def ssl_channel_credentials(
    root_certificates: bytes | None = None,
    private_key: bytes | None = None,
    certificate_chain: bytes | None = None,
) -> ChannelCredentials:
    return ChannelCredentials(root_certificates, private_key, certificate_chain)


class RpcError(Exception):
    def __init__(self, status: StatusCode, message: str = "", details: Any = None) -> None:
        super().__init__(message)
        self._status = status
        self._details = details or []

    def code(self) -> StatusCode:
        return self._status

    def trailing_metadata(self) -> list[tuple[str, bytes]]:
        return [
            ("google.rpc.retryinfo-bin", detail.SerializeToString())
            for detail in self._details
            if getattr(detail, "DESCRIPTOR", None) and detail.DESCRIPTOR.full_name == "google.rpc.RetryInfo"
        ]


def _ssl_context(credentials: ChannelCredentials) -> ssl.SSLContext:
    certificate: bytes | str | None = credentials.root_certificates
    if certificate and isinstance(certificate, bytes) and certificate.startswith(b"-----BEGIN"):
        certificate = certificate.decode("ascii")
    context = ssl.create_default_context(cadata=certificate)
    context.set_alpn_protocols(["h2"])
    if credentials.private_key or credentials.certificate_chain:
        if not credentials.private_key or not credentials.certificate_chain:
            raise ValueError("A client certificate and private key must be supplied together")
        with TemporaryDirectory(prefix="ddtrace-otlp-tls-") as directory:
            certificate_path = Path(directory) / "certificate.pem"
            key_path = Path(directory) / "key.pem"
            certificate_path.write_bytes(credentials.certificate_chain)
            key_path.touch(mode=0o600)
            key_path.write_bytes(credentials.private_key)
            context.load_cert_chain(certificate_path, key_path)
    return context


class Channel:
    """Adapt the unary-unary grpcio channel surface used by OTLP exporters."""

    def __init__(
        self,
        target: str,
        credentials: ChannelCredentials | None = None,
        compression: Compression | None = Compression.NoCompression,
        options: Any = None,
    ) -> None:
        if compression not in (None, Compression.NoCompression):
            raise NotImplementedError("grpclib does not implement gRPC compression")
        for key, value in options or ():
            if key != "grpc.primary_user_agent":
                raise NotImplementedError(f"Unsupported gRPC channel option: {key}")
        parsed = urlparse(target if "://" in target else "//" + target)
        if not parsed.hostname or parsed.path not in ("", "/"):
            raise ValueError(f"Unsupported gRPC target: {target}")
        if not proxy_bypass(parsed.netloc) and any(key in getproxies() for key in ("grpc", "http", "https", "all")):
            raise NotImplementedError("grpclib does not implement gRPC proxies")
        self._host = parsed.hostname
        self._port = parsed.port or (443 if credentials else 4317)
        self._ssl = _ssl_context(credentials) if credentials else None
        self._closed = False
        self._reset()
        forksafe.register(self._reset)

    def _reset(self) -> None:
        self._lock = Lock()
        self._loop = asyncio.new_event_loop()
        self._loop.getaddrinfo = _getaddrinfo  # type: ignore[method-assign,assignment]
        self._channel = _run_sync(self._loop, self._create_channel())

    async def _create_channel(self) -> _Channel:
        return _Channel(self._host, self._port, ssl=self._ssl, loop=self._loop)

    def unary_unary(
        self,
        route: str,
        request_serializer: Any = None,
        response_deserializer: Any = None,
    ) -> Callable[..., Any]:
        descriptor = Default().FindMethodByName(route[1:].replace("/", "."))  # type: ignore[no-untyped-call]
        request_type = GetMessageClass(descriptor.input_type)
        response_type = GetMessageClass(descriptor.output_type)

        def call(request: Any, timeout: float | None = None, metadata: Any = None) -> Any:
            with self._lock:
                if self._is_closed():
                    raise RpcError(StatusCode.CANCELLED, "Channel is closed")
                method = UnaryUnaryMethod(self._channel, route, request_type, response_type)
                coroutine = method(request, timeout=timeout, metadata=metadata)
                try:
                    return _run_sync(self._loop, coroutine)
                except GRPCError as error:
                    raise RpcError(error.status, error.message, error.details) from error
                except asyncio.TimeoutError as error:
                    raise RpcError(StatusCode.DEADLINE_EXCEEDED, str(error)) from error
                except (OSError, StreamTerminatedError) as error:
                    raise RpcError(StatusCode.UNAVAILABLE, str(error)) from error
                finally:
                    if self._is_closed():
                        self._close_transport()

        return call

    def _is_closed(self) -> bool:
        return self._closed

    def close(self, timeout: float = 30.0) -> None:
        if self._is_closed():
            return
        self._closed = True
        forksafe.unregister(self._reset)
        if self._lock.acquire(timeout=max(0, timeout)):
            try:
                self._close_transport()
            finally:
                self._lock.release()

    def _close_transport(self) -> None:
        if not self._loop.is_closed():
            self._channel.close()
            _run_sync(self._loop, asyncio.sleep(0))
            self._loop.close()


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


def _run_sync(loop: asyncio.AbstractEventLoop, coroutine: Any) -> Any:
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

    thread = Thread(target=run, name="ddtrace-otlp-grpclib")
    thread.start()
    thread.join()
    if errors:
        raise errors[0]
    return result[0]


def insecure_channel(
    target: str,
    compression: Compression | None = Compression.NoCompression,
    options: Any = None,
) -> Channel:
    return Channel(target, compression=compression, options=options)


def secure_channel(
    target: str,
    credentials: ChannelCredentials,
    compression: Compression | None = Compression.NoCompression,
    options: Any = None,
) -> Channel:
    return Channel(target, credentials, compression, options)


class _ServiceStub:
    service = ""

    def __init__(self, channel: Channel) -> None:
        self.Export = channel.unary_unary(f"/{self.service}/Export")


class MetricsServiceStub(_ServiceStub):
    service = "opentelemetry.proto.collector.metrics.v1.MetricsService"


class LogsServiceStub(_ServiceStub):
    service = "opentelemetry.proto.collector.logs.v1.LogsService"


class TraceServiceStub(_ServiceStub):
    service = "opentelemetry.proto.collector.trace.v1.TraceService"
