# Copyright The OpenTelemetry Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

from os import environ
from typing import Literal, Optional

from collections.abc import Iterator
from collections.abc import MutableMapping
from dataclasses import dataclass
from http import HTTPStatus
from http.client import HTTPException
import ssl
from typing import Any
from urllib.error import HTTPError
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPHandler
from urllib.request import HTTPRedirectHandler
from urllib.request import HTTPSHandler
from urllib.request import Request
from urllib.request import build_opener

from ddtrace.internal import forksafe
from ddtrace.internal.constants import _HTTPLIB_NO_TRACE_REQUEST
from ddtrace.internal.http_client import HTTPClient
from ddtrace.internal.native import HttpClientError
from ddtrace.internal.native import TimedOutError
from ddtrace.internal.threads import Lock

from opentelemetry.sdk.environment_variables import (
    _OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER,
)
from opentelemetry.util._importlib_metadata import entry_points


class RequestException(OSError):
    pass


class TransportError(RequestException):
    pass


class RequestTimeout(RequestException):
    pass


class Headers(MutableMapping[str, str]):
    def __init__(self, values: Any = ()) -> None:
        self._values: dict[str, tuple[str, str]] = {}
        self.update(values)

    def __getitem__(self, key: str) -> str:
        return self._values[key.lower()][1]

    def __setitem__(self, key: str, value: str) -> None:
        self._values[key.lower()] = (key, value)

    def __delitem__(self, key: str) -> None:
        del self._values[key.lower()]

    def __iter__(self) -> Iterator[str]:
        return (key for key, _ in self._values.values())

    def __len__(self) -> int:
        return len(self._values)


@dataclass
class Response:
    status_code: int
    reason: str
    content: bytes
    headers: Headers

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")


class _RedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        return None


class _TransportHandler(HTTPSHandler, HTTPHandler):
    def do_open(self, connection_type: Any, request: Any, **kwargs: Any) -> Any:
        def connection(*args: Any, **options: Any) -> Any:
            client = connection_type(*args, **options)
            setattr(client, _HTTPLIB_NO_TRACE_REQUEST, True)
            return client

        return super().do_open(connection, request, **kwargs)


class HTTPTransport:
    """HTTP transport shared by the vendored metrics and logs exporters."""

    def __init__(self) -> None:
        self.headers = Headers()
        self._closed = False
        self._reset()
        forksafe.register(self._reset)

    def _reset(self) -> None:
        self._lock = Lock()
        self._clients: dict[str, HTTPClient] = {}
        self._openers: dict[tuple[Any, ...], Any] = {}

    def post(
        self,
        url: str,
        data: bytes,
        verify: bool | str = True,
        timeout: float | None = None,
        cert: str | tuple[str, str] | None = None,
    ) -> Response:
        with self._lock:
            if self._closed:
                raise TransportError("Session is closed")
            if verify is True and cert is None:
                parsed = urlsplit(url)
                origin = f"{parsed.scheme}://{parsed.netloc}"
                if origin not in self._clients:
                    self._clients[origin] = HTTPClient(origin, max_retries=0, treat_http_errors_as_errors=False)
                client = self._clients[origin]
                opener = None
            else:
                client = None
                configuration = (verify, cert)
                if configuration not in self._openers:
                    context = ssl.create_default_context(cafile=verify if isinstance(verify, str) else None)
                    if verify is False:
                        context.check_hostname = False
                        context.verify_mode = ssl.CERT_NONE
                    if cert:
                        certificate, key = cert if isinstance(cert, tuple) else (cert, None)
                        context.load_cert_chain(certificate, key)
                    self._openers[configuration] = build_opener(_TransportHandler(context=context), _RedirectHandler())
                opener = self._openers[configuration]
        try:
            if client is not None:
                path = parsed.path or "/"
                if parsed.query:
                    path += "?" + parsed.query
                response = client.post(
                    path,
                    body=data,
                    headers=list(self.headers.items()),
                    timeout_ms=max(1, int(timeout * 1000)) if timeout is not None else None,
                )
                status = response.status_code
                reason = HTTPStatus(status).phrase if status in HTTPStatus._value2member_map_ else ""
                return Response(status, reason, response.body(), Headers(response.headers))
            if opener is None:
                raise TransportError("HTTP session has no transport")
            request = Request(url, data=data, headers=dict(self.headers), method="POST")
            try:
                http_response = opener.open(request, timeout=timeout)
            except HTTPError as error:
                http_response = error
            with http_response:
                return Response(
                    http_response.code,
                    str(http_response.reason),
                    http_response.read(),
                    Headers(http_response.headers.items()),
                )
        except (TimeoutError, TimedOutError) as error:
            raise RequestTimeout(str(error)) from error
        except (URLError, OSError, HttpClientError, HTTPException) as error:
            raise TransportError(str(error)) from error

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._clients.clear()
            self._openers.clear()
        forksafe.unregister(self._reset)


def _is_retryable(resp: Response) -> bool:
    if resp.status_code == 408:
        return True
    if resp.status_code >= 500 and resp.status_code <= 599:
        return True
    return False


def _load_session_from_envvar(
    cred_envvar: Literal[
        "OTEL_PYTHON_EXPORTER_OTLP_HTTP_LOGS_CREDENTIAL_PROVIDER",
        "OTEL_PYTHON_EXPORTER_OTLP_HTTP_TRACES_CREDENTIAL_PROVIDER",
        "OTEL_PYTHON_EXPORTER_OTLP_HTTP_METRICS_CREDENTIAL_PROVIDER",
    ],
) -> Optional[HTTPTransport]:
    _credential_env = environ.get(
        _OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER
    ) or environ.get(cred_envvar)
    if _credential_env:
        try:
            maybe_session = next(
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
        if isinstance(maybe_session, HTTPTransport):
            return maybe_session
        else:
            raise RuntimeError(
                f"Requested component '{_credential_env}' is of type {type(maybe_session)}"
                f" must be of type `HTTPTransport`."
            )
    return None
