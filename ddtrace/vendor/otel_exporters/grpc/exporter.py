# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""OTLP Exporter

This module provides a mixin class for OTLP exporters that send telemetry data
to an OTLP-compatible receiver via gRPC. It includes a configurable reconnection
logic to handle transient collector outages.

"""

from __future__ import annotations

from abc import ABC
from abc import abstractmethod
import asyncio
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Sequence  # noqa: F401
from collections.abc import Sequence as TypingSequence
from dataclasses import dataclass
from enum import Enum
from functools import partial
from logging import getLogger
import math
import os
from os import environ
from os import getpid
from pathlib import Path
import random
import selectors
import socket
import ssl
from tempfile import TemporaryDirectory
from time import monotonic
from time import time
from typing import Any  # noqa: F401
from typing import Generic  # noqa: F401
from typing import Literal  # noqa: F401
from typing import NewType  # noqa: F401
from typing import Optional  # noqa: F401
from typing import TypeVar  # noqa: F401
from typing import cast
from urllib.parse import urlparse
from weakref import WeakSet

from google.rpc.error_details_pb2 import RetryInfo
from grpclib.client import Channel as _Channel
from grpclib.client import UnaryUnaryMethod
from grpclib.const import Status as StatusCode  # noqa: F401
from grpclib.exceptions import GRPCError
from grpclib.exceptions import StreamTerminatedError
from opentelemetry.exporter.otlp.proto.common._internal import _get_resource_data
from opentelemetry.metrics import MeterProvider
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceResponse
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceResponse
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse
from opentelemetry.proto.common.v1.common_pb2 import AnyValue  # noqa: F401
from opentelemetry.proto.common.v1.common_pb2 import ArrayValue  # noqa: F401
from opentelemetry.proto.common.v1.common_pb2 import KeyValue  # noqa: F401
from opentelemetry.proto.resource.v1.resource_pb2 import Resource  # noqa: F401
from opentelemetry.sdk._shared_internal import DuplicateFilter
from opentelemetry.sdk.environment_variables import _OTEL_PYTHON_EXPORTER_OTLP_GRPC_CREDENTIAL_PROVIDER
from opentelemetry.sdk.environment_variables import _OTEL_PYTHON_EXPORTER_OTLP_GRPC_RETRYABLE_ERROR_CODES
from opentelemetry.sdk.environment_variables import OTEL_EXPORTER_OTLP_CERTIFICATE
from opentelemetry.sdk.environment_variables import OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE
from opentelemetry.sdk.environment_variables import OTEL_EXPORTER_OTLP_CLIENT_KEY
from opentelemetry.sdk.environment_variables import OTEL_EXPORTER_OTLP_COMPRESSION
from opentelemetry.sdk.environment_variables import OTEL_EXPORTER_OTLP_ENDPOINT
from opentelemetry.sdk.environment_variables import OTEL_EXPORTER_OTLP_HEADERS
from opentelemetry.sdk.environment_variables import OTEL_EXPORTER_OTLP_INSECURE
from opentelemetry.sdk.environment_variables import OTEL_EXPORTER_OTLP_TIMEOUT
from opentelemetry.sdk.environment_variables import OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED
from opentelemetry.sdk.logs import ReadableLogRecord
from opentelemetry.sdk.logs.export import LogRecordExportResult
from opentelemetry.sdk.metrics.export import MetricExportResult
from opentelemetry.sdk.metrics.export import MetricsData
from opentelemetry.sdk.resources import Resource as SDKResource
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.semconv._incubating.attributes.otel_attributes import OtelComponentTypeValues
from opentelemetry.semconv._incubating.attributes.rpc_attributes import RPC_RESPONSE_STATUS_CODE
from opentelemetry.util._importlib_metadata import entry_points
from opentelemetry.util.re import parse_env_headers
from typing_extensions import deprecated

from ddtrace.internal import forksafe
from ddtrace.internal._unpatched import _threading as threading
from ddtrace.internal.threads import Thread
from ddtrace.internal.threads import original_Event
from ddtrace.vendor.otel_exporters.common._exporter_metrics import create_exporter_metrics
from ddtrace.vendor.otel_exporters.grpc import _OTLP_GRPC_CHANNEL_OPTIONS
from ddtrace.vendor.otel_exporters.grpc import _timeout_from_env
from ddtrace.vendor.otel_exporters.grpc import grpc_proxy_required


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


def _ssl_context(credentials: ChannelCredentials) -> ssl.SSLContext:
    certificate: bytes | str | None = credentials.root_certificates
    if certificate and isinstance(certificate, bytes) and b"-----BEGIN CERTIFICATE-----" in certificate:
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


class _GRPCClient:
    """Synchronous grpclib client shared by the vendored exporters."""

    _instances: WeakSet[_GRPCClient] = WeakSet()

    def __init__(
        self,
        target: str,
        response_type: type[Any],
        credentials: ChannelCredentials | None = None,
        compression: Compression | None = Compression.NoCompression,
        options: Any = None,
        is_shutdown: Callable[[], bool] | None = None,
    ) -> None:
        if compression not in (None, Compression.NoCompression):
            raise NotImplementedError("grpclib does not implement gRPC compression")
        for key, value in options or ():
            if key != "grpc.primary_user_agent":
                raise NotImplementedError(f"Unsupported gRPC channel option: {key}")
        parsed = urlparse(target if "://" in target else "//" + target)
        if not parsed.hostname or parsed.path not in ("", "/"):
            raise ValueError(f"Unsupported gRPC target: {target}")
        if grpc_proxy_required(target):
            raise NotImplementedError("grpclib does not implement gRPC proxies")
        self._host = parsed.hostname
        self._port = parsed.port or (443 if credentials else 4317)
        self._ssl = _ssl_context(credentials) if credentials else None
        self._response_type = response_type
        service = next(iter(response_type.DESCRIPTOR.file.services_by_name.values()))
        self._route = f"/{service.full_name}/Export"
        self._closed = False
        self._is_shutdown = is_shutdown
        self._lock = forksafe.Lock()
        self._loop: asyncio.SelectorEventLoop | None = None
        self._channel: _Channel | None = None
        self._transport: asyncio.Transport | None = None
        self._sockets: set[socket.socket] = set()
        self._pid = getpid()
        self._instances.add(self)

    @classmethod
    def _after_fork(cls) -> None:
        # Dispose before process managers close and reuse inherited descriptor numbers.
        for client in tuple(cls._instances):
            if client._loop is not None and not client._loop.is_closed():
                client._discard_inherited_transport()
            client._loop = None
            client._channel = None
            client._transport = None
            client._pid = getpid()

    def _reset(self) -> None:
        if self._loop is not None and self._pid != getpid():
            self._discard_inherited_transport()
        selector = None
        if selectors.DefaultSelector is getattr(selectors, "KqueueSelector", None):
            # Older Python versions retain a stale kqueue descriptor after fork.
            selector = getattr(selectors, "PollSelector", selectors.SelectSelector)()
        self._loop = asyncio.SelectorEventLoop(selector)
        # Private transport tasks must bypass application asyncio instrumentation.
        self._loop.create_task = partial(asyncio.Task, loop=self._loop)  # type: ignore[method-assign,assignment]
        self._loop.getaddrinfo = _getaddrinfo  # type: ignore[method-assign,assignment]
        self._socket_connect = self._loop.sock_connect
        self._loop.sock_connect = self._track_socket  # type: ignore[method-assign]
        self._connect = self._loop.create_connection
        self._loop.create_connection = self._create_connection  # type: ignore[method-assign]
        self._channel: _Channel | None = None
        self._transport: asyncio.Transport | None = None
        self._pid = getpid()

    def _discard_inherited_transport(self) -> None:
        loop = self._loop
        assert loop is not None
        # Never unregister the parent's selector watches or replay inherited callbacks.
        # Close only the child's descriptors, without writing to the shared connection.
        loop._selector.close()
        loop._selector = selectors.SelectSelector()
        loop._thread_id = None
        if self._transport is not None:
            inherited_socket = self._transport.get_extra_info("socket")
            self._transport.abort()
            if inherited_socket is not None:
                getattr(inherited_socket, "_sock", inherited_socket).close()
        if self._channel is not None:
            self._channel.close()
        for connection in self._sockets:
            connection.close()
        self._sockets.clear()
        loop.close()

    async def _track_socket(self, sock: socket.socket, address: Any) -> None:
        # TLS can hold this socket before create_connection returns its transport.
        self._sockets = {connection for connection in self._sockets if connection.fileno() != -1}
        self._sockets.add(sock)
        await self._socket_connect(sock, address)

    async def _create_channel(self) -> _Channel:
        return _Channel(self._host, self._port, ssl=self._ssl, loop=self._loop)

    async def _create_connection(self, *args: Any, **kwargs: Any) -> Any:
        transport, protocol = await self._connect(*args, **kwargs)
        if self._transport is not None:
            self._transport.abort()
        self._transport = transport
        return transport, protocol

    async def _export_request(self, request: Any, timeout: float | None, metadata: Any) -> Any:
        if self._channel is None:
            self._channel = await self._create_channel()
        method = UnaryUnaryMethod(self._channel, self._route, type(request), self._response_type)
        return await method(request, timeout=timeout, metadata=metadata)

    def export(self, request: Any, timeout: float | None = None, metadata: Any = None) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            message = (
                "Synchronous gRPC export cannot run inside an active asyncio loop; "
                "use SDK background exporting or asyncio.to_thread() for explicit force_flush()/collect()."
            )
            logger.warning(message)
            raise GRPCError(StatusCode.FAILED_PRECONDITION, message)
        with self._lock:
            if self._is_closed():
                raise GRPCError(StatusCode.CANCELLED, "Channel is closed")
            try:
                if self._loop is None or self._pid != getpid():
                    self._reset()
                return self._loop.run_until_complete(self._export_request(request, timeout, metadata))
            except asyncio.TimeoutError as error:
                raise GRPCError(StatusCode.DEADLINE_EXCEEDED, str(error)) from error
            except (OSError, StreamTerminatedError) as error:
                raise GRPCError(StatusCode.UNAVAILABLE, str(error)) from error
            finally:
                if self._is_closed():
                    self._close_transport()

    def _is_closed(self) -> bool:
        return self._closed or (self._is_shutdown is not None and self._is_shutdown())

    def close(self, timeout: float = 30.0) -> None:
        if self._closed:
            return
        deadline = monotonic() + max(0, timeout)
        self._closed = True
        if self._lock.acquire(timeout=max(0, timeout)):
            try:
                if self._pid != getpid():
                    self._reset()
                if self._loop is None:
                    return
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    self._close_transport()
                else:
                    done = original_Event()

                    def close() -> None:
                        try:
                            self._close_transport()
                        finally:
                            done.set()

                    Thread(target=close, name="ddtrace-otlp-grpc-close").start()
                    done.wait(timeout=max(0, deadline - monotonic()))
            finally:
                self._lock.release()

    def _close_transport(self) -> None:
        if self._loop is not None and not self._loop.is_closed():
            if self._channel is not None:
                self._channel.close()
            if self._transport is not None:
                self._transport.abort()
            self._loop.run_until_complete(asyncio.sleep(0))
            for connection in self._sockets:
                connection.close()
            self._sockets.clear()
            self._loop.close()


forksafe.register(_GRPCClient._after_fork)


# OS DNS calls cannot be cancelled or joined safely before fork. Bound the workers;
# forksafe locks reset their capacity in the child without waiting for parent DNS.
_DNS_SLOTS = tuple(forksafe.Lock() for _ in range(4))


async def _getaddrinfo(
    host: str,
    port: int,
    **kwargs: int,
) -> list[tuple[Any, ...]]:
    slot = next((slot for slot in _DNS_SLOTS if slot.acquire(False)), None)
    if slot is None:
        raise GRPCError(StatusCode.UNAVAILABLE, "OTLP DNS resolver capacity exhausted")
    loop = asyncio.get_running_loop()
    future: asyncio.Future[list[tuple[Any, ...]]] = loop.create_future()

    def resolve() -> None:
        result: list[tuple[Any, ...]] | None = None
        error: Exception | None = None
        try:
            result = cast(list[tuple[Any, ...]], socket.getaddrinfo(host, port, **kwargs))
        except Exception as exception:
            error = exception
        finally:
            slot.release()
        try:
            loop.call_soon_threadsafe(_complete_resolution, future, result, error)
        except RuntimeError:
            pass

    try:
        threading.Thread(target=resolve, name="ddtrace-otel-dns", daemon=True).start()
    except BaseException:
        slot.release()
        raise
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


_RETRYABLE_ERROR_CODES = frozenset(
    [
        StatusCode.CANCELLED,
        StatusCode.DEADLINE_EXCEEDED,
        StatusCode.RESOURCE_EXHAUSTED,
        StatusCode.ABORTED,
        StatusCode.OUT_OF_RANGE,
        StatusCode.UNAVAILABLE,
        StatusCode.DATA_LOSS,
    ]
)
_MAX_RETRYS = 6
logger = getLogger(__name__)
# This prevents logs generated when a log fails to be written to generate another log which fails to be written etc. etc.
logger.addFilter(DuplicateFilter())
SDKDataT = TypeVar(
    "SDKDataT",
    TypingSequence[ReadableLogRecord],
    MetricsData,
    TypingSequence[ReadableSpan],
)
ResourceDataT = TypeVar("ResourceDataT")
TypingResourceT = TypeVar("TypingResourceT")
ExportServiceRequestT = TypeVar(
    "ExportServiceRequestT",
    ExportTraceServiceRequest,
    ExportMetricsServiceRequest,
    ExportLogsServiceRequest,
)
ExportResultT = TypeVar(
    "ExportResultT",
    LogRecordExportResult,
    MetricExportResult,
    SpanExportResult,
)
ExportStubT = TypeVar(
    "ExportStubT", ExportTraceServiceResponse, ExportMetricsServiceResponse, ExportLogsServiceResponse
)

_ENVIRON_TO_COMPRESSION = {
    None: None,
    "gzip": Compression.Gzip,
}


class InvalidCompressionValueException(Exception):
    def __init__(self, environ_key: str, environ_value: str):
        super().__init__(f'Invalid value "{environ_value}" for compression envvar {environ_key}')


def environ_to_compression(environ_key: str) -> Compression | None:
    environ_value = environ[environ_key].lower().strip() if environ_key in environ else None
    if environ_value not in _ENVIRON_TO_COMPRESSION and environ_value is not None:
        raise InvalidCompressionValueException(environ_key, environ_value)
    return _ENVIRON_TO_COMPRESSION[environ_value]


@deprecated(
    "Use one of the encoders from opentelemetry-exporter-otlp-proto-common instead. Deprecated since version 1.18.0.",
)
def get_resource_data(
    sdk_resource_scope_data: dict[SDKResource, ResourceDataT],
    resource_class: Callable[..., TypingResourceT],
    name: str,
) -> list[TypingResourceT]:
    return _get_resource_data(sdk_resource_scope_data, resource_class, name)


def _read_file(file_path: str) -> bytes | None:
    try:
        with open(file_path, "rb") as file:
            return file.read()
    except FileNotFoundError as e:
        logger.exception(
            "Failed to read file: %s. Please check if the file exists and is accessible.",
            e.filename,
        )
        return None


def _load_credentials(
    certificate_file: str | None,
    client_key_file: str | None,
    client_certificate_file: str | None,
) -> ChannelCredentials:
    root_certificates = _read_file(certificate_file) if certificate_file else None
    private_key = _read_file(client_key_file) if client_key_file else None
    certificate_chain = _read_file(client_certificate_file) if client_certificate_file else None

    return ssl_channel_credentials(
        root_certificates=root_certificates,
        private_key=private_key,
        certificate_chain=certificate_chain,
    )


def _get_credentials(
    creds: ChannelCredentials | None,
    credential_entry_point_env_key: str,
    certificate_file_env_key: str,
    client_key_file_env_key: str,
    client_certificate_file_env_key: str,
) -> ChannelCredentials:
    if creds is not None:
        return creds
    _credential_env = environ.get(credential_entry_point_env_key)
    if _credential_env:
        try:
            maybe_channel_creds = next(
                iter(
                    entry_points(
                        group="opentelemetry_otlp_credential_provider",
                        name=_credential_env,
                    )
                )
            ).load()()
        except StopIteration:
            raise RuntimeError(
                f"Requested component '{_credential_env}' not found in "
                f"entry point 'opentelemetry_otlp_credential_provider'"
            )
        if isinstance(maybe_channel_creds, ChannelCredentials):
            return maybe_channel_creds
        else:
            raise RuntimeError(
                f"Requested component '{_credential_env}' is of type {type(maybe_channel_creds)}"
                f" must be of type `grpc.ChannelCredentials`."
            )

    certificate_file = environ.get(certificate_file_env_key)
    if certificate_file:
        client_key_file = environ.get(client_key_file_env_key)
        client_certificate_file = environ.get(client_certificate_file_env_key)
        credentials = _load_credentials(certificate_file, client_key_file, client_certificate_file)
        if credentials is not None:
            return credentials
    return ssl_channel_credentials()


# pylint: disable=no-member
class OTLPExporterMixin(ABC, Generic[SDKDataT, ExportServiceRequestT, ExportResultT, ExportStubT]):
    """OTLP gRPC exporter mixin.

    This class provides the base functionality for OTLP exporters that send
    telemetry data (spans or metrics) to an OTLP-compatible receiver via gRPC.
    It includes a configurable reconnection mechanism to handle transient
    receiver outages.

    Args:
        endpoint: OTLP-compatible receiver endpoint
        insecure: Connection type
        credentials: ChannelCredentials object for server authentication
        headers: Headers to send when exporting
        timeout: Backend request timeout in seconds; ``math.inf`` disables the deadline
        compression: gRPC compression method to use
        channel_options: gRPC channel options
    """

    def __init__(
        self,
        response_type: ExportStubT,
        result: ExportResultT,
        endpoint: str | None = None,
        insecure: bool | None = None,
        credentials: ChannelCredentials | None = None,
        headers: TypingSequence[tuple[str, str]] | dict[str, str] | str | None = None,
        timeout: float | None = None,
        compression: Compression | None = None,
        channel_options: tuple[tuple[str, str]] | None = None,
        retryable_error_codes: Iterable[StatusCode] | None = None,
        *,
        component_type: OtelComponentTypeValues | None = None,
        signal: Literal["traces", "metrics", "logs"] = "traces",
        meter_provider: MeterProvider | None = None,
    ):
        super().__init__()
        self._result = result
        self._response_type = response_type
        self._endpoint = endpoint or environ.get(OTEL_EXPORTER_OTLP_ENDPOINT, "http://localhost:4317")

        parsed_url = urlparse(self._endpoint)

        if parsed_url.scheme == "https":
            insecure = False
        insecure_exporter = environ.get(OTEL_EXPORTER_OTLP_INSECURE)
        if insecure is None:
            if insecure_exporter is not None:
                insecure = insecure_exporter.lower() == "true"
            else:
                insecure = parsed_url.scheme == "http"

        if parsed_url.netloc:
            self._endpoint = parsed_url.netloc
            if parsed_url.path and parsed_url.path.strip("/"):
                logger.warning(
                    "Endpoint path '%s' will be ignored. gRPC exporter uses '%s' without path. "
                    "If you intended to use HTTP, import from ddtrace.vendor.otel_exporters.http instead.",
                    parsed_url.path,
                    self._endpoint,
                )

        self._insecure = insecure
        self._credentials = credentials
        self._headers = headers or environ.get(OTEL_EXPORTER_OTLP_HEADERS)
        if isinstance(self._headers, str):
            temp_headers = parse_env_headers(self._headers, liberal=True)
            self._headers = tuple(temp_headers.items())
        elif isinstance(self._headers, dict):
            self._headers = tuple(self._headers.items())
        if self._headers is None:
            self._headers = tuple()

        if channel_options:
            # merge the default channel options with the one passed as parameter
            overridden_options = {opt_name for (opt_name, _) in channel_options}
            default_options = tuple(
                (opt_name, opt_value)
                for opt_name, opt_value in _OTLP_GRPC_CHANNEL_OPTIONS
                if opt_name not in overridden_options
            )
            self._channel_options = default_options + channel_options
        else:
            self._channel_options = tuple(_OTLP_GRPC_CHANNEL_OPTIONS)

        self._timeout = timeout or _timeout_from_env(OTEL_EXPORTER_OTLP_TIMEOUT, default=10)
        self._collector_kwargs = None

        self._compression = (
            environ_to_compression(OTEL_EXPORTER_OTLP_COMPRESSION) if compression is None else compression
        ) or Compression.NoCompression

        self._retryable_error_codes = retryable_error_codes or os.environ.get(
            _OTEL_PYTHON_EXPORTER_OTLP_GRPC_RETRYABLE_ERROR_CODES
        )
        if isinstance(self._retryable_error_codes, str):
            self._retryable_error_codes = frozenset(
                StatusCode[code.strip().upper()] for code in self._retryable_error_codes.split(",") if code.strip()
            )
        elif self._retryable_error_codes is not None:
            self._retryable_error_codes = frozenset(self._retryable_error_codes)
        else:
            self._retryable_error_codes = _RETRYABLE_ERROR_CODES

        self._channel = None
        self._client = None

        self._shutdown_in_progress = threading.Event()
        self._shutdown = False

        if not self._insecure:
            self._credentials = _get_credentials(
                self._credentials,
                _OTEL_PYTHON_EXPORTER_OTLP_GRPC_CREDENTIAL_PROVIDER,
                OTEL_EXPORTER_OTLP_CERTIFICATE,
                OTEL_EXPORTER_OTLP_CLIENT_KEY,
                OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE,
            )

        self._component_type = component_type
        self._signal: Literal["traces", "metrics", "logs"] = signal
        self._metrics = create_exporter_metrics(
            self._component_type,
            signal,
            self._endpoint,
            meter_provider,
            os.environ.get(OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED, "").strip().lower() == "true",
        )

        self._initialize_client()

    def _initialize_client(self):
        if not self._insecure:
            assert self._credentials is not None
        self._channel = _GRPCClient(
            self._endpoint,
            self._response_type,
            credentials=None if self._insecure else self._credentials,
            compression=self._compression,
            options=self._channel_options,
            is_shutdown=lambda: self._shutdown,
        )
        self._client = self._channel

    @abstractmethod
    def _translate_data(
        self,
        data: SDKDataT,
    ) -> ExportServiceRequestT:
        pass

    @abstractmethod
    def _count_data(
        self,
        data: SDKDataT,
    ) -> int:
        pass

    def _export(
        self,
        data: SDKDataT,
    ) -> ExportResultT:
        if self._shutdown:
            logger.warning("Exporter already shutdown, ignoring batch")
            return self._result.FAILURE  # type: ignore [reportReturnType]

        with self._metrics.export_operation(self._count_data(data)) as result:
            # FIXME remove this check if the export type for traces
            # gets updated to a class that represents the proto
            # TracesData and use the code below instead.
            deadline_sec = time() + self._timeout
            for retry_num in range(_MAX_RETRYS):
                try:
                    if self._client is None:
                        return self._result.FAILURE
                    self._client.export(
                        request=self._translate_data(data),
                        metadata=self._headers,
                        # An infinite deadline means no limit, which gRPC expresses as None.
                        timeout=None if math.isinf(deadline_sec) else deadline_sec - time(),
                    )
                    return self._result.SUCCESS  # type: ignore [reportReturnType]
                except GRPCError as error:
                    retry_info = next(
                        (detail for detail in error.details or () if isinstance(detail, RetryInfo)),
                        None,
                    )
                    backoff_seconds = 2**retry_num * random.uniform(0.8, 1.2)
                    if retry_info is not None:
                        backoff_seconds = retry_info.retry_delay.seconds + retry_info.retry_delay.nanos / 1.0e9

                    # For UNAVAILABLE errors, reinitialize the channel to force reconnection
                    if error.status == StatusCode.UNAVAILABLE and retry_num == 0:  # type: ignore
                        logger.debug(
                            "Reinitializing gRPC channel for %s exporter due to UNAVAILABLE error",
                            self._exporting,
                        )
                        try:
                            if self._channel:
                                self._channel.close()
                        except Exception as e:
                            logger.debug(
                                "Error closing channel for %s exporter to %s: %s",
                                self._exporting,
                                self._endpoint,
                                str(e),
                            )
                        # Enable channel reconnection for subsequent calls
                        self._initialize_client()

                    if (
                        error.status not in self._retryable_error_codes  # type: ignore [reportAttributeAccessIssue]
                        or retry_num + 1 == _MAX_RETRYS
                        or backoff_seconds > (deadline_sec - time())
                        or self._shutdown
                    ):
                        logger.error(
                            "Failed to export %s to %s, error code: %s, error details: %s",
                            self._exporting,
                            self._endpoint,
                            error.status,  # type: ignore [reportAttributeAccessIssue]
                            str(error),
                            exc_info=error.status == StatusCode.UNKNOWN,  # type: ignore [reportAttributeAccessIssue]
                        )
                        result.error = error
                        result.error_attrs = {RPC_RESPONSE_STATUS_CODE: error.status.name}
                        return self._result.FAILURE  # type: ignore [reportReturnType]
                    logger.warning(
                        "Transient error %s encountered while exporting %s to %s, retrying in %.2fs. Error details: %s",
                        error.status,  # type: ignore [reportAttributeAccessIssue]
                        self._exporting,
                        self._endpoint,
                        backoff_seconds,
                        str(error),
                    )
                shutdown = self._shutdown_in_progress.wait(backoff_seconds)
                if shutdown:
                    logger.warning("Shutdown in progress, aborting retry.")
                    break
            # Not possible to reach here but the linter is complaining.
            return self._result.FAILURE  # type: ignore [reportReturnType]

    def shutdown(self, timeout_millis: float = 30_000, **kwargs) -> None:
        """
        Shut down the exporter.

        Args:
            timeout_millis: Timeout in milliseconds for shutting down the exporter.
        """
        if self._shutdown:
            logger.warning("Exporter already shutdown, ignoring call")
            return
        self._shutdown = True
        self._shutdown_in_progress.set()
        if self._channel:
            self._channel.close(timeout=max(0, timeout_millis / 1000))

    @property
    @abstractmethod
    def _exporting(self) -> str:
        """
        Returns a string that describes the overall exporter, to be used in
        warning messages.
        """

    def _set_meter_provider(self, meter_provider: MeterProvider) -> None:
        self._metrics = create_exporter_metrics(
            self._component_type,
            self._signal,
            self._endpoint,
            meter_provider,
            os.environ.get(OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED, "").strip().lower() == "true",
        )
