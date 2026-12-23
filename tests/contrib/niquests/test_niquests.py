import asyncio
import inspect
from typing import Any
from typing import Optional

import niquests
from niquests.structures import CaseInsensitiveDict
import pytest

from ddtrace import config
from ddtrace.contrib.internal.niquests.patch import get_version
from ddtrace.contrib.internal.niquests.patch import patch
from ddtrace.contrib.internal.niquests.patch import unpatch
from ddtrace.internal.compat import is_wrapted
from ddtrace.internal.settings.http import HttpConfig
from ddtrace.internal.utils.version import parse_version
from tests.contrib.config import HTTPBIN_CONFIG
from tests.utils import override_config
from tests.utils import override_global_config
from tests.utils import override_http_config


HOST = HTTPBIN_CONFIG["host"]
PORT = HTTPBIN_CONFIG["port"]
HOST_AND_PORT = f"{HOST}:{PORT}"

SPAN_NAME = "niquests.request"
NIQUESTS_VERSION = parse_version(niquests.__version__)


def get_url(path: str) -> str:
    return f"http://{HOST_AND_PORT}{path}"


def _received_header(response: Any, name: str) -> Optional[list[str]]:
    # go-httpbin (CI) echoes each header as a list of values; kennethreitz/httpbin (local compose)
    # echoes a string with repeated values comma-joined. Normalize both to a list so that a header
    # injected twice is visible as more than one value.
    value = response.json()["headers"].get(name)
    if value is None or isinstance(value, list):
        return value
    return [part.strip() for part in value.split(",")]


def _niquests_drives_top_level_urllib3() -> bool:
    # niquests uses the top-level urllib3 package when it is the urllib3-future fork (patch
    # version >= 900) and falls back to the separate urllib3_future package otherwise.
    try:
        import urllib3
    except ImportError:
        return False
    try:
        return int(urllib3.__version__.split(".")[-1]) >= 900
    except (AttributeError, ValueError):
        return False


@pytest.fixture(autouse=True)
def patch_niquests():
    patch()
    try:
        yield
    finally:
        unpatch()


def _niquests_spans(test_spans: Any) -> list[Any]:
    return sorted(test_spans.filter_spans(name=SPAN_NAME), key=lambda s: s.start)


def _assert_client_span(span: Any, method: str, path: str, status_code: int) -> None:
    assert span.name == SPAN_NAME
    assert span.span_type == "http"
    assert span.resource == f"{method} {path}"
    assert span.get_tag("component") == "niquests"
    assert span.get_tag("span.kind") == "client"
    assert span.get_tag("http.method") == method
    assert span.get_tag("http.url") == get_url(path)
    assert span.get_tag("out.host") == HOST
    assert span.get_tag("http.status_code") == str(status_code)


# Patching, version reporting and compatibility


def test_patching_wraps_session_send_methods():
    assert is_wrapted(niquests.Session.send)
    assert is_wrapted(niquests.AsyncSession.send)
    assert is_wrapted(niquests.adapters.HTTPAdapter.send)

    unpatch()
    assert not is_wrapted(niquests.Session.send)
    assert not is_wrapted(niquests.AsyncSession.send)
    assert not is_wrapted(niquests.adapters.HTTPAdapter.send)


def test_version_reporting_and_supported_range():
    from ddtrace.contrib.internal.niquests.patch import _supported_versions

    assert get_version() == niquests.__version__
    assert _supported_versions() == {"niquests": ">=3.5.0"}
    assert NIQUESTS_VERSION >= (3, 5, 0)


def test_async_session_overrides_send():
    # Before 3.5.0, AsyncSession.send delegated to Session.send in a thread, so wrapping
    # both would duplicate spans. The supported range relies on an independent override.
    unpatch()
    assert "send" in vars(niquests.AsyncSession)
    assert inspect.iscoroutinefunction(niquests.AsyncSession.send)


def test_double_patch_creates_one_span(test_spans):
    patch()
    patch()

    response = niquests.get(get_url("/status/200"))

    assert response.status_code == 200
    assert len(_niquests_spans(test_spans)) == 1


def test_unpatch_stops_tracing(test_spans):
    unpatch()

    response = niquests.get(get_url("/status/200"))

    assert response.status_code == 200
    assert _niquests_spans(test_spans) == []


@pytest.mark.subprocess(ddtrace_run=True)
def test_ddtrace_run_autopatches():
    import niquests

    from ddtrace.internal.compat import is_wrapted

    assert is_wrapted(niquests.Session.send)
    assert is_wrapted(niquests.AsyncSession.send)


@pytest.mark.subprocess(ddtrace_run=True, env=dict(DD_TRACE_NIQUESTS_ENABLED="false"))
def test_ddtrace_run_respects_integration_disabled():
    import niquests

    from ddtrace.internal.compat import is_wrapted

    assert not is_wrapted(niquests.Session.send)
    assert not is_wrapted(niquests.AsyncSession.send)


# Successful sync and async requests


def test_sync_get_200(test_spans):
    response = niquests.get(get_url("/status/200"))

    assert response.status_code == 200
    (span,) = _niquests_spans(test_spans)
    _assert_client_span(span, "GET", "/status/200", 200)
    assert span.error == 0


def test_sync_session_post(test_spans):
    with niquests.Session() as session:
        response = session.post(get_url("/post"), json={"key": "value"})

    assert response.status_code == 200
    (span,) = _niquests_spans(test_spans)
    _assert_client_span(span, "POST", "/post", 200)


async def test_async_session_get_200(test_spans):
    async with niquests.AsyncSession() as session:
        response = await session.get(get_url("/status/200"))

    assert response.status_code == 200
    (span,) = _niquests_spans(test_spans)
    _assert_client_span(span, "GET", "/status/200", 200)
    assert span.error == 0


@pytest.mark.skipif(not hasattr(niquests, "aget"), reason="niquests.aget is not available in this version")
async def test_async_top_level_get(test_spans):
    response = await niquests.aget(get_url("/status/200"))

    assert response.status_code == 200
    (span,) = _niquests_spans(test_spans)
    _assert_client_span(span, "GET", "/status/200", 200)


def test_span_is_child_of_active_span(test_spans, tracer):
    with tracer.trace("parent") as parent:
        niquests.get(get_url("/status/200"))

    (span,) = _niquests_spans(test_spans)
    assert span.parent_id == parent.span_id
    assert span.trace_id == parent.trace_id
    # The integration has no default service: spans inherit the service of their parent.
    assert span.service == parent.service


def test_otel_semantics_use_shared_http_client_subscriber(test_spans):
    with override_global_config(dict(_otel_trace_semantics_enabled=True)):
        response = niquests.get(get_url("/status/200"))

    assert response.status_code == 200
    span = test_spans.find_span(name=SPAN_NAME)
    assert span.resource == "GET"
    assert span.get_tag("http.request.method") == "GET"
    assert span.get_tag("url.full") == get_url("/status/200")
    assert span.get_tag("http.method") is None
    assert span.get_tag("http.url") is None


# Errors: status codes and exceptions are reported without changing application behavior


def test_sync_get_500_is_error(test_spans):
    response = niquests.get(get_url("/status/500"))

    assert response.status_code == 500
    (span,) = _niquests_spans(test_spans)
    _assert_client_span(span, "GET", "/status/500", 500)
    assert span.error == 1


async def test_async_get_500_is_error(test_spans):
    async with niquests.AsyncSession() as session:
        response = await session.get(get_url("/status/500"))

    assert response.status_code == 500
    (span,) = _niquests_spans(test_spans)
    assert span.error == 1


def test_get_404_is_not_error(test_spans):
    response = niquests.get(get_url("/status/404"))

    assert response.status_code == 404
    (span,) = _niquests_spans(test_spans)
    _assert_client_span(span, "GET", "/status/404", 404)
    assert span.error == 0


def test_raise_for_status_is_unchanged(test_spans):
    response = niquests.get(get_url("/status/500"))

    with pytest.raises(niquests.HTTPError):
        response.raise_for_status()
    assert len(_niquests_spans(test_spans)) == 1


def test_sync_connection_error(test_spans):
    with pytest.raises(niquests.ConnectionError):
        niquests.get("http://127.0.0.1:1/", timeout=2)

    (span,) = _niquests_spans(test_spans)
    assert span.error == 1
    assert span.get_tag("error.type").endswith("ConnectionError")
    assert span.get_tag("error.message")
    assert span.get_tag("error.stack")
    assert span.get_tag("http.status_code") is None


async def test_async_connection_error(test_spans):
    async with niquests.AsyncSession() as session:
        with pytest.raises(niquests.ConnectionError):
            await session.get("http://127.0.0.1:1/", timeout=2)

    (span,) = _niquests_spans(test_spans)
    assert span.error == 1
    assert span.get_tag("error.type").endswith("ConnectionError")


def test_sync_read_timeout(test_spans):
    with pytest.raises(niquests.ReadTimeout):
        niquests.get(get_url("/delay/2"), timeout=0.5)

    (span,) = _niquests_spans(test_spans)
    assert span.error == 1
    assert span.get_tag("error.type").endswith("ReadTimeout")


def _invalid_prepared_request(url: Optional[str]) -> Any:
    request = niquests.PreparedRequest()
    request.method = "GET"
    request.url = url
    request.headers = CaseInsensitiveDict()
    return request


def _send_error_type(url: Optional[str]) -> type[BaseException]:
    with niquests.Session() as session:
        with pytest.raises(Exception) as exc_info:
            session.send(_invalid_prepared_request(url))
    return exc_info.type


@pytest.mark.parametrize("url", [None, "http://[::1/status/200"], ids=["no-url", "malformed-ipv6"])
def test_invalid_request_error_is_unchanged(test_spans, url):
    patched_error = _send_error_type(url)
    unpatch()
    unpatched_error = _send_error_type(url)

    assert patched_error is unpatched_error
    assert _niquests_spans(test_spans) == []


def _missing_request_error_type() -> type[BaseException]:
    with niquests.Session() as session:
        with pytest.raises(Exception) as exc_info:
            session.send()
    return exc_info.type


def test_missing_request_error_is_unchanged(test_spans):
    patched_error = _missing_request_error_type()
    unpatch()
    unpatched_error = _missing_request_error_type()

    assert patched_error is unpatched_error is TypeError
    assert _niquests_spans(test_spans) == []


async def test_async_cancellation_finishes_span(test_spans):
    async with niquests.AsyncSession() as session:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(session.get(get_url("/delay/3")), timeout=0.5)

    (span,) = _niquests_spans(test_spans)
    assert span.duration is not None
    assert span.get_tag("http.status_code") is None


# Redirects: one span per Session.send call, nested per hop


def test_sync_redirect_creates_nested_hop_spans(test_spans):
    response = niquests.get(get_url("/redirect-to?url=/status/200&status_code=302"))

    assert response.status_code == 200
    assert [r.status_code for r in response.history] == [302]
    outer, hop = _niquests_spans(test_spans)
    assert hop.parent_id == outer.span_id
    assert outer.get_tag("http.status_code") == "200"
    assert hop.get_tag("http.url") == get_url("/status/200")
    assert hop.get_tag("http.status_code") == "200"


async def test_async_redirect_creates_nested_hop_spans(test_spans):
    async with niquests.AsyncSession() as session:
        response = await session.get(get_url("/redirect-to?url=/status/200&status_code=302"))

    assert response.status_code == 200
    outer, hop = _niquests_spans(test_spans)
    assert hop.parent_id == outer.span_id
    assert hop.get_tag("http.url") == get_url("/status/200")


def test_redirect_not_followed(test_spans):
    response = niquests.get(get_url("/redirect-to?url=/status/200&status_code=302"), allow_redirects=False)

    assert response.status_code == 302
    (span,) = _niquests_spans(test_spans)
    assert span.get_tag("http.status_code") == "302"
    assert span.error == 0


# Streaming: the span covers the request until headers are received


def test_sync_stream_finishes_before_body_is_read(test_spans):
    with niquests.Session() as session:
        response = session.get(get_url("/bytes/1024"), stream=True)

        (span,) = _niquests_spans(test_spans)
        assert span.get_tag("http.status_code") == "200"
        assert len(response.content) == 1024


async def test_async_stream_finishes_before_body_is_read(test_spans):
    async with niquests.AsyncSession() as session:
        response = await session.get(get_url("/bytes/1024"), stream=True)

        (span,) = _niquests_spans(test_spans)
        assert span.get_tag("http.status_code") == "200"
        body = await response.content
        assert len(body) == 1024


# Multiplexed (lazy) responses: the integration must not resolve or read them


class _StubPromise:
    def __init__(self) -> None:
        self.parameters: dict[str, Any] = {}

    def set_parameter(self, key: str, value: Any) -> None:
        self.parameters[key] = value

    def update_parameters(self, parameters: dict[str, Any]) -> None:
        self.parameters.update(parameters)

    def get_parameter(self, key: str) -> Any:
        return self.parameters.get(key)


class _SyncGatherSpy:
    def __init__(self) -> None:
        self.calls = 0

    def gather(self, *responses: Any, max_fetch: Optional[int] = None) -> None:
        self.calls += 1


class _AsyncGatherSpy:
    def __init__(self) -> None:
        self.calls = 0

    async def gather(self, *responses: Any, max_fetch: Optional[int] = None) -> None:
        self.calls += 1


def _lazy_response(request: Any, connection: Any) -> Any:
    response = niquests.Response()
    response.request = request
    response._promise = _StubPromise()
    response.connection = connection
    return response


class _LazySyncAdapter(niquests.adapters.BaseAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.connection = _SyncGatherSpy()

    def send(self, request: Any, **kwargs: Any) -> Any:
        return _lazy_response(request, self.connection)

    def close(self) -> None:
        pass

    def gather(self, *responses: Any, max_fetch: Optional[int] = None) -> None:
        pass


class _LazyAsyncAdapter(niquests.adapters.AsyncBaseAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.connection = _AsyncGatherSpy()

    async def send(self, request: Any, **kwargs: Any) -> Any:
        return _lazy_response(request, self.connection)

    async def close(self) -> None:
        pass

    async def gather(self, *responses: Any, max_fetch: Optional[int] = None) -> None:
        pass


def test_sync_lazy_response_is_not_resolved(test_spans):
    adapter = _LazySyncAdapter()
    with niquests.Session() as session:
        session.mount("http://lazy.test", adapter)
        response = session.get("http://lazy.test/status/200")

        assert response.lazy is True
        # Reading status_code or headers would block until the multiplexed response arrives.
        assert adapter.connection.calls == 0

    (span,) = _niquests_spans(test_spans)
    assert span.get_tag("http.method") == "GET"
    assert span.get_tag("http.status_code") is None
    assert span.error == 0


async def test_async_lazy_response_does_not_raise(test_spans):
    adapter = _LazyAsyncAdapter()
    async with niquests.AsyncSession() as session:
        session.mount("http://lazy.test", adapter)
        # Reading status_code or headers on a lazy async response raises MultiplexingError.
        response = await session.get("http://lazy.test/status/200")

        assert response.lazy is True
        assert adapter.connection.calls == 0

    (span,) = _niquests_spans(test_spans)
    assert span.get_tag("http.method") == "GET"
    assert span.get_tag("http.status_code") is None
    assert span.error == 0


# Distributed tracing


def test_sync_distributed_tracing_headers(test_spans):
    response = niquests.get(get_url("/headers"))

    (span,) = _niquests_spans(test_spans)
    assert _received_header(response, "X-Datadog-Parent-Id") == [str(span.span_id)]
    assert _received_header(response, "X-Datadog-Trace-Id") == [str(span.trace_id & (2**64 - 1))]
    assert _received_header(response, "X-Datadog-Sampling-Priority") is not None


async def test_async_distributed_tracing_headers(test_spans):
    async with niquests.AsyncSession() as session:
        response = await session.get(get_url("/headers"))

    (span,) = _niquests_spans(test_spans)
    assert _received_header(response, "X-Datadog-Parent-Id") == [str(span.span_id)]


def test_redirect_hop_carries_its_own_span_id(test_spans):
    response = niquests.get(get_url("/redirect-to?url=/headers&status_code=302"))

    outer, hop = _niquests_spans(test_spans)
    assert _received_header(response, "X-Datadog-Parent-Id") == [str(hop.span_id)]


def test_user_headers_are_preserved(test_spans):
    response = niquests.get(get_url("/headers"), headers={"X-Custom": "value"})

    assert _received_header(response, "X-Custom") == ["value"]
    assert _received_header(response, "X-Datadog-Parent-Id") is not None


async def test_distributed_tracing_disabled(test_spans):
    with override_config("niquests", {"distributed_tracing": False}):
        response = niquests.get(get_url("/headers"))
        assert _received_header(response, "X-Datadog-Trace-Id") is None
        assert _received_header(response, "X-Datadog-Parent-Id") is None

        async with niquests.AsyncSession() as session:
            response = await session.get(get_url("/headers"))
            assert _received_header(response, "X-Datadog-Trace-Id") is None

    assert len(_niquests_spans(test_spans)) == 2


@pytest.mark.subprocess(env=dict(DD_NIQUESTS_DISTRIBUTED_TRACING="false"))
def test_distributed_tracing_disabled_env():
    import niquests

    from ddtrace.contrib.internal.niquests.patch import patch
    from tests.contrib.niquests.test_niquests import get_url

    patch()
    response = niquests.get(get_url("/headers"))
    assert "X-Datadog-Trace-Id" not in response.json()["headers"]
    assert "X-Datadog-Parent-Id" not in response.json()["headers"]


async def test_w3c_tracecontext_headers(test_spans):
    response = niquests.get(get_url("/headers"))
    async with niquests.AsyncSession() as session:
        async_response = await session.get(get_url("/headers"))

    sync_span, async_span = _niquests_spans(test_spans)
    for received, span in ((response, sync_span), (async_response, async_span)):
        (traceparent,) = _received_header(received, "Traceparent")
        version, trace_id, parent_id, _flags = traceparent.split("-")
        assert version == "00"
        assert int(trace_id, 16) == span.trace_id
        assert int(parent_id, 16) == span.span_id


@pytest.mark.skipif(
    not _niquests_drives_top_level_urllib3(),
    reason="niquests uses a separate urllib3_future module that the urllib3 integration does not patch",
)
def test_propagation_with_urllib3_also_patched(test_spans, tracer):
    from ddtrace.contrib.internal.urllib3.patch import patch as urllib3_patch
    from ddtrace.contrib.internal.urllib3.patch import unpatch as urllib3_unpatch

    urllib3_patch()
    try:
        with tracer.trace("root") as root:
            response = niquests.get(get_url("/headers"))
    finally:
        urllib3_unpatch()

    (span,) = _niquests_spans(test_spans)
    urllib3_span = test_spans.find_span(name="urllib3.request")
    assert span.parent_id == root.span_id
    assert urllib3_span.parent_id == span.span_id
    # More than one value means the header was injected twice.
    assert _received_header(response, "X-Datadog-Parent-Id") == [str(span.span_id)]


# Configuration


def test_service_override(test_spans):
    with override_config("niquests", {"service": "override-service"}):
        niquests.get(get_url("/status/200"))

    (span,) = _niquests_spans(test_spans)
    assert span.service == "override-service"


async def test_split_by_domain(test_spans):
    with override_config("niquests", {"split_by_domain": True}):
        niquests.get(get_url("/status/200"))
        async with niquests.AsyncSession() as session:
            await session.get(get_url("/status/200"))

    spans = _niquests_spans(test_spans)
    assert len(spans) == 2
    assert all(span.service == HOST_AND_PORT for span in spans)


def test_trace_query_string(test_spans):
    with override_http_config("niquests", {"trace_query_string": True}):
        niquests.get(get_url("/status/200?some=query&string=args"))

    (span,) = _niquests_spans(test_spans)
    assert span.get_tag("http.query.string") == "some=query&string=args"


def test_request_and_response_header_tags(test_spans):
    url = get_url("/response-headers?Some-Response-Header=Response-Value")
    try:
        config.niquests.http.trace_headers(["Some-Request-Header", "Some-Response-Header"])
        niquests.get(url, headers={"Some-Request-Header": "Request-Value"})
    finally:
        config.niquests.http = HttpConfig()

    (span,) = _niquests_spans(test_spans)
    assert span.get_tag("http.request.headers.some-request-header") == "Request-Value"
    assert span.get_tag("http.response.headers.some-response-header") == "Response-Value"


def test_tracer_disabled_creates_no_spans(test_spans, tracer):
    tracer.enabled = False
    try:
        response = niquests.get(get_url("/headers"))
    finally:
        tracer.enabled = True

    assert response.status_code == 200
    assert _niquests_spans(test_spans) == []
    assert _received_header(response, "X-Datadog-Trace-Id") is None


@pytest.mark.subprocess(env=dict(DD_NIQUESTS_SERVICE="env-service", DD_SERVICE="global-service"))
def test_service_env():
    import niquests

    from ddtrace.contrib.internal.niquests.patch import patch
    from tests.contrib.niquests.test_niquests import get_url
    from tests.utils import TracerSpanContainer
    from tests.utils import scoped_tracer

    patch()
    with scoped_tracer() as tracer:
        test_spans = TracerSpanContainer(tracer)
        niquests.get(get_url("/status/200"))
        span = test_spans.find_span(name="niquests.request")
        assert span.service == "env-service", span.service


@pytest.mark.subprocess(
    env=dict(DD_SERVICE="mysvc"),
    parametrize={"DD_TRACE_SPAN_ATTRIBUTE_SCHEMA": ["v0", "v1"]},
)
def test_schematized_operation_and_service_names():
    import os

    import niquests

    from ddtrace.contrib.internal.niquests.patch import patch
    from tests.contrib.niquests.test_niquests import get_url
    from tests.utils import TracerSpanContainer
    from tests.utils import scoped_tracer

    expected_name = (
        "http.client.request" if os.environ["DD_TRACE_SPAN_ATTRIBUTE_SCHEMA"] == "v1" else "niquests.request"
    )

    patch()
    with scoped_tracer() as tracer:
        test_spans = TracerSpanContainer(tracer)
        niquests.get(get_url("/status/200"))
        (span,) = test_spans.pop()
        assert span.name == expected_name, span.name
        # No integration default service: the span inherits DD_SERVICE under both schemas.
        assert span.service == "mysvc", span.service


@pytest.mark.subprocess(env=dict(DD_SERVICE="mysvc"))
def test_default_schema_operation_and_service_names():
    import niquests

    from ddtrace.contrib.internal.niquests.patch import patch
    from tests.contrib.niquests.test_niquests import get_url
    from tests.utils import TracerSpanContainer
    from tests.utils import scoped_tracer

    patch()
    with scoped_tracer() as tracer:
        test_spans = TracerSpanContainer(tracer)
        niquests.get(get_url("/status/200"))
        (span,) = test_spans.pop()
        assert span.name == "niquests.request", span.name
        assert span.service == "mysvc", span.service


# Peer service and service source conventions


def test_peer_service_not_set_by_default(test_spans):
    niquests.get(get_url("/status/200"))

    (span,) = _niquests_spans(test_spans)
    assert span.get_tag("peer.service") is None


@pytest.mark.subprocess(env=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
def test_peer_service_from_out_host_v1():
    import niquests

    from ddtrace.contrib.internal.niquests.patch import patch
    from tests.contrib.niquests.test_niquests import HOST
    from tests.contrib.niquests.test_niquests import get_url
    from tests.utils import TracerSpanContainer
    from tests.utils import scoped_tracer

    patch()
    with scoped_tracer() as tracer:
        test_spans = TracerSpanContainer(tracer)
        niquests.get(get_url("/status/200"))
        (span,) = test_spans.pop()
        assert span.get_tag("peer.service") == HOST, span.get_tag("peer.service")
        assert span.get_tag("_dd.peer.service.source") == "out.host"


@pytest.mark.subprocess(
    env=dict(DD_TRACE_PEER_SERVICE_DEFAULTS_ENABLED="true", DD_TRACE_PEER_SERVICE_MAPPING="localhost:httpbin")
)
def test_peer_service_mapping():
    import niquests

    from ddtrace.contrib.internal.niquests.patch import patch
    from tests.contrib.niquests.test_niquests import get_url
    from tests.utils import TracerSpanContainer
    from tests.utils import scoped_tracer

    patch()
    with scoped_tracer() as tracer:
        test_spans = TracerSpanContainer(tracer)
        niquests.get(get_url("/status/200"))
        (span,) = test_spans.pop()
        assert span.get_tag("peer.service") == "httpbin", span.get_tag("peer.service")
        assert span.get_tag("_dd.peer.service.remapped_from") == "localhost"
        assert span.get_tag("_dd.peer.service.source") == "out.host"


def test_service_source_inherited(test_spans):
    niquests.get(get_url("/status/200"))

    (span,) = _niquests_spans(test_spans)
    assert span.get_tag("_dd.svc_src") == "niquests"


def test_service_source_split_by_domain(test_spans):
    with override_config("niquests", {"split_by_domain": True}):
        niquests.get(get_url("/status/200"))

    (span,) = _niquests_spans(test_spans)
    assert span.service == HOST_AND_PORT
    assert span.get_tag("_dd.svc_src") == "opt.split_by_domain"


@pytest.mark.subprocess(env=dict(DD_NIQUESTS_SERVICE="override-service", DD_SERVICE_MAPPING="override-service:mapped"))
def test_service_mapping():
    import niquests

    from ddtrace.contrib.internal.niquests.patch import patch
    from tests.contrib.niquests.test_niquests import get_url
    from tests.utils import TracerSpanContainer
    from tests.utils import scoped_tracer

    patch()
    with scoped_tracer() as tracer:
        test_spans = TracerSpanContainer(tracer)
        niquests.get(get_url("/status/200"))
        (span,) = test_spans.pop()
        assert span.service == "mapped", span.service
        assert span.get_tag("_dd.svc_src") == "opt.service_mapping"


def test_otel_semantics_client_error_status(test_spans):
    with override_global_config(dict(_otel_trace_semantics_enabled=True)):
        response = niquests.get(get_url("/status/404"))

    assert response.status_code == 404
    span = test_spans.find_span(name=SPAN_NAME)
    assert span.error == 1
    assert span.get_tag("error.type") == "404"
