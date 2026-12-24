import atexit
import csv
import json
import os
import tempfile
from typing import Any
from typing import Optional
from typing import TypeVar
from typing import Union
from typing import cast
import urllib.parse
from urllib.parse import quote
from urllib.parse import urlparse

from ddtrace import config
from ddtrace.internal import agent
from ddtrace.internal import forksafe
from ddtrace.internal._unpatched import _threading as ddtrace_threading
from ddtrace.internal.evp_proxy.constants import EVP_NEEDS_APP_KEY_HEADER_NAME
from ddtrace.internal.evp_proxy.constants import EVP_NEEDS_APP_KEY_HEADER_VALUE
from ddtrace.internal.evp_proxy.constants import EVP_PROXY_AGENT_BASE_PATH
from ddtrace.internal.evp_proxy.constants import EVP_SUBDOMAIN_HEADER_NAME
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native._threads import periodic_threads
from ddtrace.internal.periodic import PeriodicService
from ddtrace.internal.settings import env
from ddtrace.internal.settings._agent import config as agent_config
from ddtrace.internal.threads import RLock
from ddtrace.internal.utils.formats import parse_tags_str
from ddtrace.internal.utils.http import Response
from ddtrace.internal.utils.retry import RetryError
from ddtrace.internal.utils.retry import fibonacci_backoff_with_jitter
from ddtrace.llmobs import _telemetry as telemetry
from ddtrace.llmobs._constants import AGENTLESS_EVAL_BASE_URL
from ddtrace.llmobs._constants import AGENTLESS_EXP_BASE_URL
from ddtrace.llmobs._constants import AGENTLESS_SPAN_BASE_URL
from ddtrace.llmobs._constants import DROPPED_IO_COLLECTION_ERROR
from ddtrace.llmobs._constants import DROPPED_VALUE_TEXT
from ddtrace.llmobs._constants import EVAL_ENDPOINT
from ddtrace.llmobs._constants import EVAL_SUBDOMAIN_NAME
from ddtrace.llmobs._constants import EXP_SUBDOMAIN_NAME
from ddtrace.llmobs._constants import SPAN_ENDPOINT
from ddtrace.llmobs._constants import SPAN_SUBDOMAIN_NAME
from ddtrace.llmobs._eval_metric import LLMObsEvaluationMetricEvent as LLMObsEvaluationMetricEvent
from ddtrace.llmobs._event_types import EvaluatorInferResponse as EvaluatorInferResponse
from ddtrace.llmobs._event_types import LLMObsExperimentEvalMetricEvent as LLMObsExperimentEvalMetricEvent
from ddtrace.llmobs._event_types import LLMObsSpanData as LLMObsSpanData
from ddtrace.llmobs._event_types import LLMObsSpanEvent as LLMObsSpanEvent
from ddtrace.llmobs._event_types import _LLMObsSpanEventOptional as _LLMObsSpanEventOptional
from ddtrace.llmobs._experiment import Dataset
from ddtrace.llmobs._experiment import DatasetRecord
from ddtrace.llmobs._experiment import DatasetRecordUpdateWithId
from ddtrace.llmobs._experiment import Experiment
from ddtrace.llmobs._experiment import ExperimentSummary
from ddtrace.llmobs._experiment import JSONType
from ddtrace.llmobs._experiment import Project
from ddtrace.llmobs._experiment import RemoteEvaluatorError
from ddtrace.llmobs._experiment import _TagOperations
from ddtrace.llmobs._http import HTTPConnection
from ddtrace.llmobs._routing import RoutingTarget
from ddtrace.llmobs._routing import get_routing_context
from ddtrace.llmobs._routing import routing_targets
from ddtrace.llmobs._utils import safe_json
from ddtrace.llmobs.types import ExperimentConfigType as ExperimentConfigType
from ddtrace.version import __version__


logger = get_logger(__name__)


_SHOULD_USE_AGENTLESS: Optional[bool] = None

_WriterT = TypeVar("_WriterT", bound="BaseLLMObsWriter")

# Events taken from a buffer, and the org they go to (None: the default one).
_Batch = tuple[Optional[RoutingTarget], list[Union[LLMObsSpanEvent, LLMObsEvaluationMetricEvent]]]


def should_use_agentless(user_defined_agentless_enabled: Optional[bool] = None) -> bool:
    """Determine whether to use agentless mode based on agent availability and capabilities."""
    if user_defined_agentless_enabled is not None:
        return user_defined_agentless_enabled

    global _SHOULD_USE_AGENTLESS

    if _SHOULD_USE_AGENTLESS is False:
        # perf: Agent with EVP proxy confirmed present; skip the network call on repeat invocations.
        return _SHOULD_USE_AGENTLESS

    agent_info: Optional[dict[str, Any]]

    try:
        agent_info = agent.info()
    except Exception:
        agent_info = None

    if agent_info is None:
        return True

    endpoints = agent_info.get("endpoints", [])
    _SHOULD_USE_AGENTLESS = not any(EVP_PROXY_AGENT_BASE_PATH in endpoint for endpoint in endpoints)
    return _SHOULD_USE_AGENTLESS


class _TenantBuffer:
    """Events bound for a non-default org, keyed by that org's API key."""

    __slots__ = ("events", "size", "target")

    def __init__(self, target: RoutingTarget) -> None:
        self.events: list[Union[LLMObsSpanEvent, LLMObsEvaluationMetricEvent]] = []
        self.size: int = 0
        self.target: RoutingTarget = target

    def clear(self) -> None:
        self.events = []
        self.size = 0


class BaseLLMObsWriter(PeriodicService):
    """Base writer class for submitting data to Datadog LLMObs endpoints."""

    RETRY_ATTEMPTS = 3
    BUFFER_LIMIT = 1000
    EVENT_TYPE = ""
    EVP_SUBDOMAIN_HEADER_VALUE = ""
    AGENTLESS_BASE_URL = ""
    ENDPOINT = ""

    def __init__(
        self,
        interval: float,
        timeout: float,
        is_agentless: bool,
        _site: str = "",
        _api_key: str = "",
        _app_key: str = "",
        _override_url: str = "",
        _default_project: Project = Project(name="", _id=""),
    ) -> None:
        super().__init__(interval=interval)
        self._lock = RLock()
        # Held by periodic() from taking the buffered events until they are sent, so that a flush can wait for a
        # send in progress on another thread. Enqueueing never takes it. Reset in a forked child, where the
        # thread that held it does not exist.
        self._run_lock = forksafe.RLock()
        # Set, under the buffer lock, by a final run that cannot take the run lock. No run follows the final one,
        # so the holder runs once more before releasing the run lock.
        self._rerun: bool = False
        self._buffer: list[Union[LLMObsSpanEvent, LLMObsEvaluationMetricEvent]] = []
        self._buffer_size: int = 0
        # One buffer per routed org, created on demand and reaped once idle.
        self._tenant_buffers: dict[RoutingTarget, _TenantBuffer] = {}
        self._warned_routing_bypasses_agent: bool = False
        self._timeout: float = timeout
        self._api_key: str = _api_key or config._dd_api_key
        self._site: str = _site or config._dd_site
        self._app_key: str = _app_key
        self._override_url: str = _override_url or env.get("DD_LLMOBS_OVERRIDE_ORIGIN", "")
        self._default_project: Project = _default_project

        self._agentless: bool = is_agentless
        self._intake: str = self._override_url or (
            f"{self.AGENTLESS_BASE_URL}.{self._site}" if is_agentless else agent_config.trace_agent_url
        )
        self._endpoint: str = self.ENDPOINT if is_agentless else f"{EVP_PROXY_AGENT_BASE_PATH}{self.ENDPOINT}"
        override_url_parsed = urlparse(self._override_url)
        if self._override_url and override_url_parsed.scheme != "unix" and override_url_parsed.path not in ("/", ""):
            # handles cases where the override url includes a base path, ie
            # http://localhost:8080/foo/bar and endpoint /buz/baz
            # we need to strip the base path from the endpoint so the eventual urljoin works properly
            # to form http://localhost:8080/foo/bar/buz/baz
            self._endpoint = self.ENDPOINT.lstrip("/")
            self._direct_endpoint: str = self.ENDPOINT.lstrip("/")
        else:
            # Routed batches never traverse the Agent EVP proxy, so they need the intake path
            # without its prefix.
            self._direct_endpoint = self.ENDPOINT

        self._headers: dict[str, str] = {"Content-Type": "application/json"}
        if is_agentless:
            self._headers["DD-API-KEY"] = self._api_key
            if self._app_key:
                self._headers["DD-APPLICATION-KEY"] = self._app_key
        else:
            self._headers[EVP_SUBDOMAIN_HEADER_NAME] = self.EVP_SUBDOMAIN_HEADER_VALUE
        additional_header_str = env.get("_DD_TRACE_WRITER_ADDITIONAL_HEADERS", "")
        if additional_header_str:
            # Explicit comma separator: header values (e.g. "Bearer <token>") may contain a space
            # with no comma anywhere in the string, which would otherwise fall back to a whitespace
            # split and corrupt the value.
            self._headers.update(parse_tags_str(additional_header_str, sep=","))

        self._send_payload_with_retry = fibonacci_backoff_with_jitter(
            attempts=self.RETRY_ATTEMPTS,
            initial_wait=0.618 * self._timeout / (1.618**self.RETRY_ATTEMPTS) / 2,
            # Retry on timeouts, rate limits, 5xx server errors, and connection failures.
            until=lambda result: (
                isinstance(result, Response) and result.status not in (408, 429) and result.status < 500
            ),
        )(self._send_payload)

    def start(self, *args: Any, **kwargs: Any) -> None:
        super().start()
        logger.debug("started %r to %r", self.__class__.__name__, self._url)
        atexit.register(self.on_shutdown)

    def stop(self, timeout: Optional[float] = None) -> None:
        super().stop(timeout=timeout)
        logger.debug("stopped %r to %r", self.__class__.__name__, self._url)
        atexit.unregister(self.on_shutdown)

    def on_shutdown(self) -> None:  # type: ignore[override]  # base declares it as a staticmethod
        self._run(final=True)

    def _get_tenant_buffer(self, target: RoutingTarget) -> _TenantBuffer:
        # Keyed on the whole target: two destinations can share an API key while differing in
        # site, and keying on the key alone would collapse them into whichever arrived first.
        buffer = self._tenant_buffers.get(target)
        if buffer is None:
            buffer = _TenantBuffer(target)
            self._tenant_buffers[target] = buffer
        return buffer

    def _enqueue_routed(
        self,
        event: Union[LLMObsSpanEvent, LLMObsEvaluationMetricEvent],
        event_size: int,
        targets: list[RoutingTarget],
    ) -> None:
        """Copy the event into one buffer per destination.

        With a single target this diverts the event away from the default org; with several it
        dual ships. Each destination gets its own buffer so a slow or failing org cannot hold
        up the others.
        """
        if not self._agentless and not self._warned_routing_bypasses_agent:
            self._warned_routing_bypasses_agent = True
            logger.warning(
                "LLM Observability routing context is in use while submitting through the Datadog Agent. "
                "Routed events are sent directly to the intake instead, because the Agent EVP proxy would "
                "stamp its own API key. Ensure this process can reach the LLM Observability intake directly."
            )
        for target in targets:
            buffer = self._get_tenant_buffer(target)
            if len(buffer.events) >= self.BUFFER_LIMIT:
                logger.warning(
                    "%r routed event buffer full (limit is %d), dropping event",
                    self.__class__.__name__,
                    self.BUFFER_LIMIT,
                )
                telemetry.record_dropped_payload(1, event_type=self.EVENT_TYPE, error="buffer_full")
                continue
            if buffer.size + event_size > config._llmobs_payload_size_limit:
                logger.debug(
                    "manually flushing routed buffer because queueing next event will exceed EVP payload limit"
                )
                self._send_buffered()
                # _send_buffered() reaps drained buffers, so re-fetch rather than append into a detached one.
                buffer = self._get_tenant_buffer(target)
            buffer.events.append(event)
            buffer.size += event_size

    def _enqueue(
        self,
        event: Union[LLMObsSpanEvent, LLMObsEvaluationMetricEvent],
        event_size: int,
        targets: Optional[list[RoutingTarget]] = None,
    ) -> None:
        """Internal shared logic of enqueuing events to be submitted to LLM Observability."""
        with self._lock:
            if targets:
                self._enqueue_routed(event, event_size, targets)
                return
            if len(self._buffer) >= self.BUFFER_LIMIT:
                logger.warning(
                    "%r event buffer full (limit is %d), dropping event", self.__class__.__name__, self.BUFFER_LIMIT
                )
                telemetry.record_dropped_payload(1, event_type=self.EVENT_TYPE, error="buffer_full")
                return
            if self._buffer_size + event_size > config._llmobs_payload_size_limit:
                logger.debug("manually flushing buffer because queueing next event will exceed EVP payload limit")
                self._send_buffered()
            self._buffer.append(event)
            self._buffer_size += event_size

    def _encode(self, payload: Any, num_events: int) -> Optional[str]:
        try:
            enc_llm_events: str = safe_json(payload)
            logger.debug("encoded %d LLMObs %s events to be sent", num_events, self.EVENT_TYPE)
            return enc_llm_events
        except TypeError:
            logger.error("failed to encode %d LLMObs %s events", num_events, self.EVENT_TYPE, exc_info=True)
            telemetry.record_dropped_payload(num_events, event_type=self.EVENT_TYPE, error="encoding_error")
            return None

    def periodic(self) -> None:
        self._run(final=False)

    def _run(self, final: bool) -> None:
        # Returns once a batch another thread was sending is sent too, so that LLMObs.flush() and the exit
        # handler return once everything enqueued before them is sent.
        waits = ddtrace_threading.get_ident() not in periodic_threads
        running = False
        try:
            while True:
                with self._lock:
                    # The run lock is taken only here, under the buffer lock and without waiting, so its holder
                    # never waits for the buffer lock: a flush on a thread that holds the buffer lock (a signal
                    # handler that interrupts an enqueue) cannot deadlock with it.
                    running = self._run_lock.acquire(blocking=False)
                    if running:
                        batches = self._take_buffered()
                        break
                    if not waits:
                        # A ddtrace thread does not wait (FS-6, FS-7): what this run does not take, the next one
                        # sends. After the final run, the holder sends it.
                        if final:
                            self._rerun = True
                        return
                with self._run_lock:  # until the batch in flight is sent
                    pass
            while True:
                self._send_batches(batches)
                with self._lock:
                    # Released under the buffer lock, where a final run that skips sets _rerun, so that the
                    # holder either sees it or has released the run lock for that run to take.
                    if not self._rerun:
                        running = False
                        self._run_lock.release()
                        return
                    self._rerun = False
                    batches = self._take_buffered()
        finally:
            if running:
                self._run_lock.release()

    def _send_buffered(self) -> None:
        # Enqueueing sends from here when the next event would not fit, under the buffer lock and without the run
        # lock: a periodic() waits for this send to take the buffer.
        self._send_batches(self._take_buffered())

    def _take_buffered(self) -> list[_Batch]:
        # Under the buffer lock.
        batches: list[_Batch] = [(None, self._buffer)] if self._buffer else []
        self._buffer = []
        self._buffer_size = 0
        for key, buffer in list(self._tenant_buffers.items()):
            if not buffer.events:
                # Reap idle tenants so a long-lived multi-tenant process does not grow buffers forever.
                del self._tenant_buffers[key]
                continue
            batches.append((buffer.target, buffer.events))
            buffer.clear()
        return batches

    def _send_batches(self, batches: list[_Batch]) -> None:
        for target, events in batches:
            self._flush_batch(events, target)

    def _flush_batch(
        self,
        events: list[Union[LLMObsSpanEvent, LLMObsEvaluationMetricEvent]],
        target: Optional[RoutingTarget] = None,
    ) -> None:
        if target is None and self._agentless and not self._headers.get("DD-API-KEY"):
            logger.warning(
                "A Datadog API key is required for sending data to LLM Observability in agentless mode. "
                "LLM Observability data will not be sent. Ensure an API key is set either via DD_API_KEY or via "
                "`LLMObs.enable(api_key=...)` before running your application."
            )
            return
        data = self._data(events)
        enc_llm_events = self._encode(data, len(events))
        if not enc_llm_events:
            return
        intake, endpoint, headers = self._destination(target)
        try:
            response = self._send_payload_with_retry(enc_llm_events, len(events), intake, endpoint, headers)
            if response.status >= 300:
                telemetry.record_dropped_payload(len(events), event_type=self.EVENT_TYPE, error="http_error")
        except Exception as error:
            error_type = (
                "http_error"
                if isinstance(error, RetryError) and error.args and isinstance(error.args[0], Response)
                else "connection_error"
            )
            telemetry.record_dropped_payload(len(events), event_type=self.EVENT_TYPE, error=error_type)
            logger.error(
                "failed to send %d LLMObs %s events to %s",
                len(events),
                self.EVENT_TYPE,
                intake,
                exc_info=True,
                extra={"send_to_telemetry": False},
            )

    def _destination(self, target: Optional[RoutingTarget]) -> tuple[str, str, dict[str, str]]:
        """Resolve the (intake, endpoint, headers) triple a batch is sent to.

        Routed batches bypass the Agent EVP proxy and go straight to the intake: the proxy
        stamps the Agent's own API key, which is the org routing exists to steer away from.
        Extra headers from _DD_TRACE_WRITER_ADDITIONAL_HEADERS are kept only when an override
        origin is configured, because that origin is operator-supplied and is the case those
        headers exist for (a local proxy that will not accept the request without them). A
        tenant-supplied site is not trusted to the same degree, and those headers may carry
        credentials, so a routed request to llmobs-intake.<site> carries only the tenant's own
        API key.
        """
        if target is None:
            return self._intake, self._endpoint, self._headers
        if self._override_url:
            headers = {k: v for k, v in self._headers.items() if k != EVP_SUBDOMAIN_HEADER_NAME}
            headers["DD-API-KEY"] = target.api_key
            return self._intake, self._direct_endpoint, headers
        headers = {"Content-Type": "application/json", "DD-API-KEY": target.api_key}
        return f"{self.AGENTLESS_BASE_URL}.{target.site or self._site}", self._direct_endpoint, headers

    def _send_payload(
        self,
        payload: Union[str, bytes],
        num_events: int,
        intake: Optional[str] = None,
        endpoint: Optional[str] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> Response:
        intake = intake if intake is not None else self._intake
        endpoint = endpoint if endpoint is not None else self._endpoint
        headers = headers if headers is not None else self._headers
        url = f"{intake}{endpoint}"
        conn = HTTPConnection(intake, timeout=self._timeout)
        try:
            conn.request("POST", endpoint, payload, headers)
            resp = conn.getresponse()
            if resp.status >= 300:
                logger.error(
                    "failed to send %d LLMObs %s events to %s, got response code %d, status: %s",
                    num_events,
                    self.EVENT_TYPE,
                    url,
                    resp.status,
                    resp.read(),
                    extra={"send_to_telemetry": False},
                )
            else:
                logger.debug("sent %d LLMObs %s events to %s", num_events, self.EVENT_TYPE, url)
            return Response.from_http_response(resp)
        except Exception:
            logger.error(
                "failed to send %d LLMObs %s events to %s",
                num_events,
                self.EVENT_TYPE,
                intake,
                exc_info=True,
                extra={"send_to_telemetry": False},
            )
            raise
        finally:
            conn.close()

    @property
    def _url(self) -> str:
        return f"{self._intake}{self._endpoint}"

    def _data(self, events: list[Any]) -> Union[dict[str, Any], list[dict[str, Any]]]:
        """Return payload containing events to be encoded and submitted to LLM Observability."""
        raise NotImplementedError

    def recreate(self: _WriterT) -> _WriterT:
        return self.__class__(
            interval=self._interval,
            timeout=self._timeout,
            is_agentless=self._agentless,
            _site=self._site,
            _api_key=self._api_key,
            _override_url=self._override_url,
        )


class LLMObsEvalMetricWriter(BaseLLMObsWriter):
    """Writes custom evaluation metric events to the LLMObs Evals Endpoint."""

    EVENT_TYPE = "evaluation_metric"
    EVP_SUBDOMAIN_HEADER_VALUE = EVAL_SUBDOMAIN_NAME
    AGENTLESS_BASE_URL = AGENTLESS_EVAL_BASE_URL
    ENDPOINT = EVAL_ENDPOINT

    def enqueue(self, event: LLMObsEvaluationMetricEvent, targets: Optional[list[RoutingTarget]] = None) -> None:
        event_size = len(safe_json(event))
        # Evaluations are submitted synchronously by the caller, so unlike spans the ambient
        # routing context is still the right one at enqueue time.
        self._enqueue(event, event_size, targets if targets is not None else routing_targets(get_routing_context()))

    def _data(self, events: list[LLMObsEvaluationMetricEvent]) -> dict[str, Any]:
        return {"data": {"type": "evaluation_metric", "attributes": {"metrics": events}}}


class LLMObsExperimentsClient(BaseLLMObsWriter):
    EVENT_TYPE = "experiment"
    EVP_SUBDOMAIN_HEADER_VALUE = EXP_SUBDOMAIN_NAME
    AGENTLESS_BASE_URL = AGENTLESS_EXP_BASE_URL
    ENDPOINT = ""
    TIMEOUT = 10.0
    BULK_UPLOAD_TIMEOUT = 60.0
    LIST_RECORDS_TIMEOUT = 20
    SUPPORTED_UPLOAD_EXTS = {"csv"}

    def _auth_headers(self) -> dict[str, str]:
        """Our credentials for a direct call, or the headers that make the agent supply them.

        The proxy only attaches an app key when asked, so omitting that header proxies an
        unauthenticated request and looks like the route is unsupported.
        """
        if self._agentless:
            return {"DD-API-KEY": self._api_key, "DD-APPLICATION-KEY": self._app_key}
        return {
            EVP_SUBDOMAIN_HEADER_NAME: self.EVP_SUBDOMAIN_HEADER_VALUE,
            EVP_NEEDS_APP_KEY_HEADER_NAME: EVP_NEEDS_APP_KEY_HEADER_VALUE,
        }

    def request(self, method: str, path: str, body: JSONType = None, timeout: float = TIMEOUT) -> Response:
        try:
            response: Response = self._request_with_retry(method, path, body, timeout)
            return response
        except RetryError as e:
            # Return the last response if all retries were exhausted on a retryable HTTP error.
            if isinstance(e.args[0], Response):
                return e.args[0]
            raise

    @fibonacci_backoff_with_jitter(
        attempts=BaseLLMObsWriter.RETRY_ATTEMPTS,
        # Retry on timeouts, rate limits, 5xx server errors, and connection failures.
        initial_wait=0.618 * TIMEOUT / (1.618**BaseLLMObsWriter.RETRY_ATTEMPTS) / 2,
        until=lambda result: isinstance(result, Response) and result.status not in (408, 429) and result.status < 500,
    )
    def _request_with_retry(self, method: str, path: str, body: JSONType = None, timeout: float = TIMEOUT) -> Response:
        headers = {"Content-Type": "application/json", **self._auth_headers()}

        encoded_body = json.dumps(body).encode("utf-8") if body else b""
        conn = HTTPConnection(self._intake, timeout=timeout)
        try:
            url = self._intake + self._endpoint + path
            logger.debug("requesting %s", url)
            conn.request(method, self._endpoint + path, encoded_body, headers)
            resp = conn.getresponse()
            return Response.from_http_response(resp)
        finally:
            conn.close()

    def publish_custom_evaluator(self, evaluation: dict[str, Any]) -> None:
        path = "/api/unstable/llm-obs/v1/config/evaluators/custom"
        resp = self.request(
            "PUT", path, body={"data": {"type": "evaluator_config", "attributes": {"evaluation": evaluation}}}
        )
        if resp.status != 200:
            raise ValueError(f"Failed to publish evaluator {evaluation['eval_name']}: {resp.status}")

    def multipart_request(self, method: str, path: str, content_type: str, body: bytes = b"") -> Response:
        headers = {"Content-Type": content_type, **self._auth_headers()}

        conn = HTTPConnection(self._intake, timeout=self.BULK_UPLOAD_TIMEOUT)
        try:
            url = self._intake + self._endpoint + path
            logger.debug("requesting %s, %s", url, content_type)
            conn.request(method, self._endpoint + path, body, headers)
            resp = conn.getresponse()
            return Response.from_http_response(resp)
        finally:
            conn.close()

    def dataset_delete(self, dataset_id: str) -> None:
        path = "/api/unstable/llm-obs/v1/datasets/delete"
        resp = self.request(
            "POST",
            path,
            body={
                "data": {
                    "type": "datasets",
                    "attributes": {
                        "type": "soft",
                        "dataset_ids": [dataset_id],
                    },
                },
            },
        )
        if resp.status != 200:
            raise ValueError(f"Failed to delete dataset {id}: {resp.get_json()}")
        return None

    def dataset_create(
        self,
        dataset_name: str,
        project_name: Optional[str],
        description: str,
    ) -> Dataset:
        project = self.project_create_or_get(project_name)
        project_id = project.get("_id")
        logger.debug("getting records with project ID %s for %s", project_id, project_name)

        path = f"/api/unstable/llm-obs/v1/{project_id}/datasets"
        body: JSONType = {
            "data": {
                "type": "datasets",
                "attributes": {"name": dataset_name, "description": description},
            }
        }
        resp = self.request("POST", path, body)
        if resp.status != 200:
            raise ValueError(f"Failed to create dataset {dataset_name}: {resp.status} {resp.get_json()}")
        response_data = resp.get_json()
        dataset_id = response_data["data"]["id"]
        if dataset_id is None or dataset_id == "":
            raise ValueError(f"unexpected dataset state, invalid ID (is None: {dataset_id is None})")
        curr_version = response_data["data"]["attributes"]["current_version"]
        return Dataset(
            name=dataset_name,
            project=project,
            dataset_id=dataset_id,
            records=[],
            description=description,
            latest_version=curr_version,
            version=curr_version,
            _dne_client=self,
            filter_tags=None,
        )

    @staticmethod
    def _get_record_json(record: Union[DatasetRecordUpdateWithId, DatasetRecord], is_update: bool) -> JSONType:
        # for now, if a user wants to "erase" the value of expected_output or metadata, they are expected to
        # set it to None, and we serialize an empty string (for expected_output) and empty dict (for metadata)
        # to indicate this erasure to BE
        expected_output: JSONType = None
        if "expected_output" in record:
            expected_output = "" if record["expected_output"] is None else record["expected_output"]

        metadata: JSONType = None
        if "metadata" in record:
            metadata = {} if record["metadata"] is None else record["metadata"]

        rj: dict[str, JSONType] = {
            "input": cast(dict[str, JSONType], record.get("input_data")),
            "expected_output": expected_output,
            "metadata": metadata,
        }

        rj["id"] = record["record_id"]

        if is_update:
            update_record = cast(DatasetRecordUpdateWithId, record)
            tag_ops: _TagOperations = update_record.get("tag_operations", {})
            if tag_ops:
                serialized: dict[str, JSONType] = {}
                if "add" in tag_ops:
                    serialized["add"] = tag_ops["add"]
                if "remove" in tag_ops:
                    serialized["remove"] = tag_ops["remove"]
                if "replace" in tag_ops:
                    serialized["set"] = tag_ops["replace"]  # map replace → set for backend
                rj["tag_operations"] = serialized
        else:
            insert_record = cast(DatasetRecord, record)
            tags = insert_record.get("tags")
            if tags:
                rj["tags"] = tags

        return rj

    def dataset_batch_update(
        self,
        dataset_id: str,
        project_id: str,
        insert_records: list[DatasetRecord],
        update_records: list[DatasetRecordUpdateWithId],
        delete_record_ids: list[str],
        deduplicate: bool = True,
        create_new_version: bool = True,
    ) -> tuple[int, list[str], list[Optional[str]]]:
        irs: JSONType = [self._get_record_json(r, False) for r in insert_records]
        urs: JSONType = [self._get_record_json(r, True) for r in update_records]
        path = f"/api/v2/llm-obs/v1/{project_id}/datasets/{dataset_id}/batch_update"
        body: JSONType = {
            "data": {
                "type": "datasets",
                "id": dataset_id,
                "attributes": {
                    "insert_records": irs,
                    "update_records": urs,
                    "delete_records": delete_record_ids,
                    "deduplicate": deduplicate,
                    "create_new_version": create_new_version,
                },
            }
        }
        resp = self.request("POST", path, body)
        if resp.status != 200:
            raise ValueError(
                f"Failed to update dataset {dataset_id}: {resp.status}, {resp.reason}, {resp.body}"  # nosec B608
            )
        response_data = resp.get_json()
        data = response_data["data"]

        new_version = data[0]["attributes"]["version"] if data else -1
        new_record_ids: list[str] = [r["id"] for r in data] if data else []
        new_canonical_ids: list[Optional[str]] = [r["attributes"].get("canonical_id") for r in data] if data else []
        return new_version, new_record_ids, new_canonical_ids

    def dataset_get_with_records(
        self,
        dataset_name: str,
        project_name: Optional[str] = None,
        version: Optional[int] = None,
        tags: Optional[list[str]] = None,
    ) -> Dataset:
        project = self.project_create_or_get(project_name)
        project_id = project.get("_id")
        logger.debug(
            "getting records with project ID %s for %s, version: %s", project_id, project_name, str(version) or "latest"
        )

        path = f"/api/v2/llm-obs/v1/{project_id}/datasets?filter[name]={quote(dataset_name)}"
        resp = self.request("GET", path)
        if resp.status != 200:
            raise ValueError(
                f"Failed to pull dataset {dataset_name} from project {project_name} (id={project_id}): {resp.status}"
            )

        response_data = resp.get_json()
        data = response_data["data"]
        if not data:
            raise ValueError(f"Dataset '{dataset_name}' not found in project {project_name}")

        curr_version = data[0]["attributes"]["current_version"]
        dataset_description = data[0]["attributes"].get("description", "")
        dataset_id = data[0]["id"]

        list_base_path = f"/api/v2/llm-obs/v1/{project_id}/datasets/{dataset_id}/records"

        has_next_page = True
        class_records: list[DatasetRecord] = []
        page_num = 0
        url_options = {}
        while has_next_page:
            if version:
                url_options["filter[version]"] = version

            list_path = f"{list_base_path}?{urllib.parse.urlencode(url_options, safe='[]')}"
            if tags:
                for tag in tags:
                    list_path += f"&filter[tags]={tag}"
            logger.debug("list records page %d, request path=%s", page_num, list_path)
            resp = self.request("GET", list_path, timeout=self.LIST_RECORDS_TIMEOUT)
            if resp.status != 200:
                raise ValueError(
                    f"Failed to pull dataset records for {dataset_name}, page={page_num}: "
                    f"{resp.status} {resp.get_json()}"
                )
            records_data = resp.get_json()

            for record in records_data.get("data", []):
                attrs = record.get("attributes", {})
                dataset_record: DatasetRecord = {
                    "record_id": record["id"],
                    "canonical_id": attrs.get("canonical_id"),
                    "input_data": attrs["input"],
                    "expected_output": attrs.get("expected_output"),
                    "metadata": attrs.get("metadata") or {},
                    "tags": attrs.get("tags", []),
                }
                class_records.append(dataset_record)
            next_cursor = records_data.get("meta", {}).get("after")

            url_options = {}
            has_next_page = False
            if next_cursor:
                has_next_page = True
                url_options["page[cursor]"] = next_cursor
                page_num += 1
        return Dataset(
            name=dataset_name,
            project=project,
            dataset_id=dataset_id,
            records=class_records,
            description=dataset_description,
            latest_version=curr_version,
            version=version or curr_version,
            _dne_client=self,
            filter_tags=tags,
        )

    def dataset_bulk_upload(self, dataset_id: str, records: list[DatasetRecord], deduplicate: bool = True) -> None:
        with tempfile.NamedTemporaryFile(suffix=".csv") as tmp:
            file_name = os.path.basename(tmp.name)
            file_name_parts = file_name.rsplit(".", 1)
            if len(file_name_parts) != 2:
                raise ValueError(f"invalid file {file_name} from {tmp.name}")

            file_ext = file_name_parts[1]

            if file_ext not in self.SUPPORTED_UPLOAD_EXTS:
                raise ValueError(f"{file_ext} files not supported")

            with open(tmp.name, "w", newline="") as csv_file:
                writer = csv.writer(csv_file)
                writer.writerow(["input", "expected_output", "metadata", "id"])
                for r in records:
                    writer.writerow(
                        [
                            json.dumps(r.get("input_data", "")),
                            json.dumps(r.get("expected_output", "")),
                            json.dumps(r.get("metadata", "")),
                            r["record_id"],
                        ]
                    )

            with open(tmp.name, mode="rb") as f:
                file_content = f.read()

        path = f"/api/unstable/llm-obs/v1/datasets/{dataset_id}/records/upload?deduplicate={deduplicate}"
        BOUNDARY = b"----------boundary------"
        CRLF = b"\r\n"

        body = CRLF.join(
            [
                b"--" + BOUNDARY,
                b'Content-Disposition: form-data; name="file"; filename="%s"' % file_name.encode("utf-8"),
                b"Content-Type: text/%s" % file_ext.encode("utf-8"),
                b"",
                file_content,
                b"--" + BOUNDARY + b"--",
                b"",
            ]
        )

        resp = self.multipart_request(
            "POST", path, content_type="multipart/form-data; boundary=%s" % BOUNDARY.decode("utf-8"), body=body
        )
        if resp.status != 200:
            raise ValueError(f"Failed to upload dataset from file: {resp.status} {resp.get_json()}")
        logger.debug("successfully uploaded with code %d", resp.status)

    def project_create_or_get(self, name: Optional[str] = None) -> Project:
        default_project_name = self._default_project["name"]
        project_name = default_project_name

        if not name:
            if self._default_project.get("_id"):
                # default project already initialized, use it
                return self._default_project
        else:
            project_name = name

        path = "/api/unstable/llm-obs/v1/projects"
        resp = self.request(
            "POST",
            path,
            body={"data": {"type": "projects", "attributes": {"name": project_name, "description": ""}}},
        )
        if resp.status != 200:
            raise ValueError(f"Failed to create project {project_name}: {resp.status} {resp.get_json()}")
        response_data = resp.get_json()
        project_id = response_data["data"]["id"]

        if not project_id:
            logger.error(
                "got empty project ID for project %s in response, code=%d, resp=%s",
                project_name,
                resp.status,
                resp.get_json(),
            )

        project = Project(name=project_name, _id=project_id)
        # after the initial GET of the project ID, store it
        if project_name == default_project_name:
            self._default_project = project

        return project

    def experiment_get(self, id: str, tag_overrides: Optional[dict[str, str]] = None) -> "Experiment":  # noqa: A002
        path = f"/api/v2/llm-obs/v1/experiments?filter[id]={id}"
        resp = self.request("GET", path)
        if resp.status != 200:
            raise ValueError(f"Failed to get experiment with ID {id}: {resp.status} {resp.get_json()}")
        response_data = resp.get_json()
        experiments = response_data.get("data", [])
        if len(experiments) < 1:
            raise ValueError(f"No experiments found for ID {id}")
        experiment = experiments[0]["attributes"]
        project_id = experiment["project_id"]
        dataset_id = experiment["dataset_id"]

        tags: list[str] = experiment["metadata"].get("tags", [])
        tags_dict: dict[str, str] = {}
        for tag in tags:
            kv = tag.split(":", 1)
            if len(kv) == 2:
                tags_dict[kv[0]] = kv[1]

        if tag_overrides:
            tags_dict.update(tag_overrides)

        # TODO[gh] attempt to find the project & dataset name through tags if possible,
        # temporary hack to avoid extra API calls
        project_name = tags_dict.get("project_name", project_id)
        dataset_name = tags_dict.get("dataset_name", dataset_id)

        project = Project(name=project_name, _id=project_id)

        dataset = Dataset(
            name=dataset_name,
            project=project,
            dataset_id=dataset_id,
            records=[],
            # TODO[gh] need to fully pull dataset for this to be accurate, not critical for now
            description="",
            # TODO[gh] this may be incorrect
            latest_version=experiment["dataset_version"],
            version=experiment["dataset_version"],
            _dne_client=self,
        )

        experiment_obj = Experiment(
            name=experiment["experiment"],
            task=Experiment._NO_OP_TASK,
            dataset=dataset,
            evaluators=[],
            project_name=project_name,
            tags=tags_dict,
            description=experiment["description"],
            config=experiment.get("config", {}),
            _llmobs_instance=None,
            runs=experiment["run_count"],
            is_distributed=True,
        )
        experiment_obj._run_name = experiment["name"]
        experiment_obj._id = id
        experiment_obj._project_id = project_id
        return experiment_obj

    def experiment_list(
        self,
        experiment_name: Optional[str] = None,
        metadata_filter: Optional[dict[str, Any]] = None,
        parent_experiment_ids: Optional[list[str]] = None,
        project_id: Optional[str] = None,
        dataset_id: Optional[str] = None,
        is_deleted: bool = False,
        page_limit: int = 100,
        max_results: Optional[int] = None,
    ) -> "list[ExperimentSummary]":
        """List experiments with optional filtering for CI/CD comparison flows.

        :param experiment_name: Filter by logical experiment name (shared across all CI runs).
        :param metadata_filter: Filter by metadata containment. Experiments created by this SDK
            only store the ``tags`` key under metadata, so CI/CD lookups filter on tags, e.g.
            ``{"tags": ["git.commit.sha:abc123"]}``.
        :param parent_experiment_ids: Filter by one or more parent/baseline experiment UUIDs.
        :param project_id: Filter by project UUID.
        :param dataset_id: Filter by dataset UUID.
        :param is_deleted: Include soft-deleted experiments (default: False).
        :param page_limit: Maximum number of experiments per page request (1–5000, default: 100).
            This controls the batch size per HTTP request, not the total returned.
        :param max_results: Stop paginating once this many experiments have been collected; must
            be at least 1. ``None`` (default) walks every page, which for a broad or unfiltered
            query can mean many requests against an org with a large experiment history.
        :return: List of :class:`ExperimentSummary` dicts ordered by creation time descending.
        :raises ValueError: If ``max_results`` is less than 1, or the backend request fails.
        """
        if max_results is not None and max_results < 1:
            raise ValueError(f"max_results must be at least 1, got {max_results}")
        limit = max(1, min(page_limit, 5000))
        base_params: list[tuple[str, str]] = [("page[limit]", str(limit))]
        if experiment_name:
            base_params.append(("filter[experiment]", experiment_name))
        if metadata_filter:
            base_params.append(("filter[metadata]", json.dumps(metadata_filter, separators=(",", ":"))))
        if parent_experiment_ids:
            for pid in parent_experiment_ids:
                base_params.append(("filter[parent_experiment_id]", pid))
        if project_id:
            base_params.append(("filter[project_id]", project_id))
        if dataset_id:
            base_params.append(("filter[dataset_id]", dataset_id))
        if is_deleted:
            base_params.append(("filter[is_deleted]", "true"))

        results: list[ExperimentSummary] = []
        cursor: Optional[str] = None

        while True:
            params = list(base_params)
            if cursor:
                params.append(("page[cursor]", cursor))
            path = "/api/v2/llm-obs/v1/experiments?" + urllib.parse.urlencode(params, safe="[]")
            resp = self.request("GET", path)
            if resp.status != 200:
                raise ValueError(f"Failed to list experiments: {resp.status} {resp.get_json()}")
            body = resp.get_json() or {}
            for item in body.get("data") or []:
                attrs = item.get("attributes") or {}
                meta = attrs.get("metadata") or {}
                summary = ExperimentSummary(
                    id=item.get("id") or "",
                    name=attrs.get("name") or "",
                    experiment=attrs.get("experiment") or "",
                    project_id=attrs.get("project_id") or "",
                    dataset_id=attrs.get("dataset_id") or "",
                    dataset_version=attrs.get("dataset_version") or 0,
                    description=attrs.get("description") or "",
                    config=attrs.get("config") or {},
                    run_count=attrs.get("run_count") or 0,
                    tags=meta.get("tags") or [],
                    parent_experiment_id=attrs.get("parent_experiment_id"),
                    aggregate_data=attrs.get("aggregate_data"),
                    status=attrs.get("status"),
                    error=attrs.get("error"),
                    created_at=attrs.get("created_at"),
                    updated_at=attrs.get("updated_at"),
                )
                results.append(summary)
                if max_results is not None and len(results) >= max_results:
                    return results
            cursor = (body.get("meta") or {}).get("after")
            if not cursor:
                break
        return results

    def experiment_create(
        self,
        name: str,
        dataset_id: str,
        project_id: str,
        dataset_version: int = 0,
        exp_config: Optional[dict[str, JSONType]] = None,
        tags: Optional[list[str]] = None,
        description: Optional[str] = None,
        runs: Optional[int] = 1,
        ensure_unique: bool = True,
        parent_experiment_id: Optional[str] = None,
    ) -> tuple[str, str]:
        path = "/api/unstable/llm-obs/v1/experiments"
        attributes: dict[str, JSONType] = {
            "name": name,
            "description": description or "",
            "dataset_id": dataset_id,
            "project_id": project_id,
            "dataset_version": dataset_version,
            "config": exp_config or {},
            "metadata": {"tags": tags or []},
            "ensure_unique": ensure_unique,
            "run_count": runs,
        }
        if parent_experiment_id is not None:
            attributes["parent_experiment_id"] = parent_experiment_id
        resp = self.request(
            "POST",
            path,
            body={
                "data": {
                    "type": "experiments",
                    "attributes": attributes,
                }
            },
        )
        if resp.status != 200:
            raise ValueError(f"Failed to create experiment {name}: {resp.status} {resp.get_json()}")
        response_data = resp.get_json()
        experiment_id = response_data["data"]["id"]
        experiment_run_name = response_data["data"]["attributes"]["name"]  # API calls run-name as name
        return experiment_id, experiment_run_name

    def experiment_update(
        self,
        experiment_id: str,
        status: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        path = f"/api/unstable/llm-obs/v1/experiments/{experiment_id}"
        attributes: dict[str, JSONType] = {}
        if status is not None:
            attributes["status"] = status
        if error is not None:
            attributes["error"] = error
        if not attributes:
            return
        resp = self.request(
            "PATCH",
            path,
            body={
                "data": {
                    "type": "experiments",
                    "attributes": attributes,
                }
            },
        )
        if resp.status != 200:
            logger.warning("Failed to update experiment %s status: %s", experiment_id, resp.status)

    def experiment_eval_post(
        self,
        experiment_id: str,
        events: list[LLMObsExperimentEvalMetricEvent],
        tags: list[str],
        spans: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        path = f"/api/unstable/llm-obs/v1/experiments/{experiment_id}/events"
        attributes: dict[str, JSONType] = {
            "scope": "experiments",
            "metrics": cast(list[JSONType], events),
            "tags": cast(list[JSONType], tags),
        }
        if spans:
            attributes["spans"] = cast(list[JSONType], spans)
        body: dict[str, JSONType] = {"data": {"type": "experiments", "attributes": attributes}}
        logger.debug("experiment_eval_post payload: %s", body)
        resp = self.request("POST", path, body=body)
        if resp.status not in (200, 202):
            raise ValueError(
                f"Failed to post experiment evaluation metrics for {experiment_id}: {resp.status} {resp.get_json()}"
            )
        logger.debug("Sent %d experiment evaluation metrics for %s", len(events), experiment_id)
        return None

    def experiment_events_get(
        self,
        experiment_id: Optional[str] = None,
        project_name: Optional[str] = None,
        experiment_name: Optional[str] = None,
        include_eval_metrics: bool = True,
    ) -> dict[str, Any]:
        """Fetch span events for a prior experiment run.

        Pass ``experiment_id`` for direct UUID lookup, or ``project_name`` +
        ``experiment_name`` for name-based resolution (returns latest run).

        Response shape (JSON:API):
        ``{"data": {"id": "<uuid>", "type": "experiment_events",``
        ``"attributes": {"spans": [...], "summary_metrics": []}}}``

        Each span has ``span_id``, ``trace_id``, ``name``, ``start_ns`` (nanoseconds),
        ``duration`` (nanoseconds), ``tags``, ``meta`` (with ``input``, ``output``,
        ``expected_output``, ``metadata``, ``error`` sub-keys), and ``eval_metrics``
        (populated when ``include_eval_metrics=True``).
        """
        if experiment_id:
            path = f"/api/unstable/llm-obs/v1/experiments/{experiment_id}/events"
            if include_eval_metrics:
                path += "?include[eval_metrics]=true"
        elif project_name and experiment_name:
            encoded_project = urllib.parse.quote(project_name, safe="")
            encoded_name = urllib.parse.quote(experiment_name, safe="")
            path = (
                f"/api/unstable/llm-obs/v1/experiments/events"
                f"?filter[project_name]={encoded_project}"
                f"&filter[experiment_name]={encoded_name}"
            )
            if include_eval_metrics:
                path += "&include[eval_metrics]=true"
        else:
            raise ValueError("Either experiment_id or (project_name and experiment_name) must be provided.")
        resp = self.request("GET", path)
        if resp.status != 200:
            raise ValueError(f"Failed to get experiment events: {resp.status} {resp.get_json()}")
        events: dict[str, Any] = resp.get_json()
        return events

    def evaluator_infer(
        self,
        eval_name: str,
        context: dict[str, Any],
    ) -> EvaluatorInferResponse:
        """Call backend to run inference on a LLM-as-Judge evaluator.

        :param eval_name: The name of the LLM-as-Judge evaluator configured in Datadog
        :param context: The evaluation context
        :return: EvaluatorInferResponse with status, value, assessment, and reasoning
        :raises RemoteEvaluatorError: If backend returns an evaluation error (structured error with
            type/message/recommended_resolution)
        :raises RuntimeError: If HTTP request fails and no structured error info is available
        """
        path = f"/api/unstable/llm-obs/v1/evaluators/{eval_name}/infer"
        body: JSONType = {"data": {"type": "evaluator_inference", "attributes": {"context": context}}}

        resp = self.request("POST", path, body)
        response_data = resp.get_json() or {}

        attributes = response_data.get("data", {}).get("attributes", {})

        if resp.status != 200:
            error_details = attributes.get("error", {})
            if error_details:
                raise RemoteEvaluatorError(
                    f"Remote evaluator '{eval_name}' failed: {error_details.get('message', f'HTTP {resp.status}')}",
                    status=attributes.get("status", "ERROR"),
                    backend_error=error_details,
                )
            error_msg = f"HTTP {resp.status}"
            if "errors" in response_data and response_data["errors"]:
                error = response_data["errors"][0]
                if isinstance(error, dict):
                    error_msg = error.get("detail") or error.get("title") or error_msg
            raise RuntimeError(f"Failed to call evaluator '{eval_name}': {error_msg}")

        return {
            "value": attributes.get("value"),
            "assessment": attributes.get("assessment"),
            "reasoning": attributes.get("reasoning"),
            "status": attributes.get("status"),
        }


class LLMObsAPIClient:
    """Synchronous HTTP client for read operations against the LLMObs platform API."""

    TIMEOUT = 30.0

    def __init__(self, api_key: str = "", app_key: str = "", site: str = "", override_url: str = "") -> None:
        self._api_key: str = api_key or config._dd_api_key
        self._app_key: str = app_key
        _site: str = site or config._dd_site
        _override_url: str = override_url or env.get("DD_LLMOBS_OVERRIDE_ORIGIN", "")
        self._base_url: str = _override_url or f"https://api.{_site}"

    def get_spans(self, base_params: dict[str, Any]) -> list[dict[str, Any]]:
        if not self._api_key:
            raise ValueError("API key not set")
        if not self._app_key:
            raise ValueError("App key not set")
        headers = {
            "DD-API-KEY": self._api_key,
            "DD-APPLICATION-KEY": self._app_key,
            "Accept": "application/vnd.api+json",
        }
        spans: list[dict[str, Any]] = []
        cursor = None
        while True:
            params = dict(base_params)
            if cursor:
                params["page[cursor]"] = cursor
            path = f"/api/v2/llm-obs/v1/spans/events?{urllib.parse.urlencode(params)}"
            logger.debug("LLMObs.get_spans() fetching %s%s", self._base_url, path)
            conn = HTTPConnection(self._base_url, timeout=self.TIMEOUT)
            try:
                conn.request("GET", path, b"", headers)
                resp = conn.getresponse()
                response = Response.from_http_response(resp)
            finally:
                conn.close()
            if response.status != 200:
                raise ValueError(f"LLMObs.get_spans() request failed with status {response.status}: {response.body}")
            body = response.get_json() or {}
            spans.extend(item.get("attributes", {}) for item in body.get("data", []))
            cursor = ((body.get("meta") or {}).get("page") or {}).get("after")
            if not cursor:
                break
        return spans


class LLMObsSpanWriter(BaseLLMObsWriter):
    """Writes span events to the LLMObs Span Endpoint."""

    EVENT_TYPE = "span"
    EVP_SUBDOMAIN_HEADER_VALUE = SPAN_SUBDOMAIN_NAME
    AGENTLESS_BASE_URL = AGENTLESS_SPAN_BASE_URL
    ENDPOINT = SPAN_ENDPOINT

    def enqueue(self, event: LLMObsSpanEvent, targets: Optional[list[RoutingTarget]] = None) -> None:
        raw_event_size = len(safe_json(event))
        truncated_event_size = None
        should_truncate = raw_event_size >= config._llmobs_event_size_limit
        if should_truncate:
            logger.warning(
                "dropping event input/output because its size (%d) exceeds the event size limit (%d bytes)",
                raw_event_size,
                config._llmobs_event_size_limit,
            )
            event = _truncate_span_event(event)
            truncated_event_size = len(safe_json(event))
        telemetry.record_span_event_raw_size(event, raw_event_size)
        telemetry.record_span_event_size(event, truncated_event_size or raw_event_size)
        self._enqueue(event, truncated_event_size or raw_event_size, targets)

    def _data(self, events: list[LLMObsSpanEvent]) -> list[dict[str, Any]]:
        payload = []
        for event in events:
            event_data = {
                "_dd.stage": "raw",
                "_dd.tracer_version": __version__,
                "event_type": "span",
                "spans": [event],
            }
            if event.get("_dd", {}).get("scope") == "experiments":
                event_data["_dd.scope"] = "experiments"
            payload.append(event_data)
        return payload


def _truncate_span_event(event: LLMObsSpanEvent) -> LLMObsSpanEvent:
    event["meta"]["input"] = {"value": DROPPED_VALUE_TEXT}
    event["meta"]["output"] = {"value": DROPPED_VALUE_TEXT}

    event["collection_errors"] = [DROPPED_IO_COLLECTION_ERROR]
    return event
