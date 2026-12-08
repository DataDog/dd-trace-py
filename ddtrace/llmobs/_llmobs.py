from collections.abc import Sequence
from contextlib import contextmanager
import contextvars
import csv
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
import functools
import inspect
import math
import re
import sys
import time
from typing import Any
from typing import Callable
from typing import Iterator
from typing import Literal
from typing import Optional
from typing import TypeVar
from typing import Union
from typing import cast
import urllib.parse

import ddtrace
from ddtrace import config
from ddtrace import patch
from ddtrace._trace.processor import _NoopTraceProcessor
from ddtrace._trace.span import Span
from ddtrace._trace.tracer import Tracer
from ddtrace.constants import ERROR_MSG
from ddtrace.constants import ERROR_STACK
from ddtrace.constants import ERROR_TYPE
from ddtrace.ext import SpanTypes
from ddtrace.ext import git
from ddtrace.ext import http
from ddtrace.ext import net
from ddtrace.internal import atexit
from ddtrace.internal import core
from ddtrace.internal import forksafe
from ddtrace.internal.constants import _PROPAGATION_BEHAVIOR_RESTART
from ddtrace.internal.constants import MAX_UINT_64BITS
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native import generate_128bit_trace_id
from ddtrace.internal.native import rand64bits
from ddtrace.internal.native._native import Context
from ddtrace.internal.otel_semantics import http as otel_http
from ddtrace.internal.remoteconfig.worker import remoteconfig_poller
from ddtrace.internal.service import Service
from ddtrace.internal.service import ServiceStatusError
from ddtrace.internal.settings import env as _env
from ddtrace.internal.settings.integration import _integration_env_var_id
from ddtrace.internal.settings.standalone import standalone_config
from ddtrace.internal.telemetry import get_config as _get_config
from ddtrace.internal.telemetry import telemetry_writer
from ddtrace.internal.telemetry.constants import TELEMETRY_APM_PRODUCT
from ddtrace.internal.threads import RLock
from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning
from ddtrace.internal.utils.deprecations import deprecate
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.formats import format_trace_id
from ddtrace.internal.utils.formats import parse_tags_str
from ddtrace.llmobs import _telemetry as telemetry
from ddtrace.llmobs._constants import AGENT_MANIFEST
from ddtrace.llmobs._constants import AGENT_VERSION
from ddtrace.llmobs._constants import AGENT_VERSION_TAG_KEY
from ddtrace.llmobs._constants import ANNOTATIONS_CONTEXT_ID
from ddtrace.llmobs._constants import BAGGAGE_AGENT_NAME_MAX_ENCODED_BYTES
from ddtrace.llmobs._constants import BAGGAGE_LLMOBS_TRACE_ID_KEY
from ddtrace.llmobs._constants import BAGGAGE_ML_APP_KEY
from ddtrace.llmobs._constants import BAGGAGE_PARENT_AGENT_ID_KEY
from ddtrace.llmobs._constants import BAGGAGE_PARENT_AGENT_NAME_KEY
from ddtrace.llmobs._constants import BAGGAGE_PARENT_ID_KEY
from ddtrace.llmobs._constants import BAGGAGE_SAMPLE_RATE_KEY
from ddtrace.llmobs._constants import BAGGAGE_SAMPLING_DECISION_KEY
from ddtrace.llmobs._constants import BAGGAGE_SESSION_ID_KEY
from ddtrace.llmobs._constants import BAGGAGE_VALUE_MAX_ENCODED_BYTES
from ddtrace.llmobs._constants import CACHED_LLMOBS_EVENT_CTX_KEY
from ddtrace.llmobs._constants import CACHED_LLMOBS_EXPORT_MODE_CTX_KEY
from ddtrace.llmobs._constants import CACHED_LLMOBS_ROUTING_CTX_KEY
from ddtrace.llmobs._constants import CACHED_LLMOBS_TRACE_ID_CTX_KEY
from ddtrace.llmobs._constants import CLAUDE_AGENT_SDK_APM_SPAN_NAME
from ddtrace.llmobs._constants import CREWAI_APM_SPAN_NAME
from ddtrace.llmobs._constants import DEFAULT_PROJECT_NAME
from ddtrace.llmobs._constants import DEFAULT_PROMPTS_CACHE_TTL
from ddtrace.llmobs._constants import DEFAULT_PROMPTS_TIMEOUT
from ddtrace.llmobs._constants import DISPATCH_ON_GUARDRAIL_SPAN_START
from ddtrace.llmobs._constants import DISPATCH_ON_LLM_SPAN_FINISH
from ddtrace.llmobs._constants import DISPATCH_ON_LLM_TOOL_CHOICE
from ddtrace.llmobs._constants import DISPATCH_ON_OPENAI_AGENT_SPAN_FINISH
from ddtrace.llmobs._constants import DISPATCH_ON_TOOL_CALL
from ddtrace.llmobs._constants import DISPATCH_ON_TOOL_CALL_OUTPUT_USED
from ddtrace.llmobs._constants import EXPERIMENT_CSV_FIELD_MAX_SIZE
from ddtrace.llmobs._constants import EXPERIMENT_DATASET_ID_KEY
from ddtrace.llmobs._constants import EXPERIMENT_DATASET_NAME_KEY
from ddtrace.llmobs._constants import EXPERIMENT_ID_KEY
from ddtrace.llmobs._constants import EXPERIMENT_NAME_KEY
from ddtrace.llmobs._constants import EXPERIMENT_PROJECT_ID_KEY
from ddtrace.llmobs._constants import EXPERIMENT_PROJECT_NAME_KEY
from ddtrace.llmobs._constants import EXPERIMENT_RUN_ID_KEY
from ddtrace.llmobs._constants import EXPERIMENT_RUN_ITERATION_KEY
from ddtrace.llmobs._constants import GATEWAY
from ddtrace.llmobs._constants import GEMINI_APM_SPAN_NAME
from ddtrace.llmobs._constants import INSTRUMENTATION_METHOD_ANNOTATED
from ddtrace.llmobs._constants import LANGCHAIN_APM_SPAN_NAME
from ddtrace.llmobs._constants import LITELLM_APM_SPAN_NAME
from ddtrace.llmobs._constants import LLMOBS_APM_SHADOW_ENABLED_METRIC_KEY
from ddtrace.llmobs._constants import LLMOBS_APM_SHADOW_MODEL_NAME_TAG_KEY
from ddtrace.llmobs._constants import LLMOBS_APM_SHADOW_MODEL_PROVIDER_TAG_KEY
from ddtrace.llmobs._constants import LLMOBS_APM_SHADOW_SPAN_KIND_TAG_KEY
from ddtrace.llmobs._constants import LLMOBS_SAMPLING
from ddtrace.llmobs._constants import LLMOBS_STRUCT
from ddtrace.llmobs._constants import LLMOBS_SUBMITTED_TAG_KEY
from ddtrace.llmobs._constants import LLMOBS_TRACE_ID_HEX_CTX_KEY
from ddtrace.llmobs._constants import ML_APP
from ddtrace.llmobs._constants import PARENT_AGENT_VERSION
from ddtrace.llmobs._constants import PROMPT_TRACKING_INSTRUMENTATION_METHOD
from ddtrace.llmobs._constants import PROPAGATED_KEY_TO_BAGGAGE_KEY
from ddtrace.llmobs._constants import PROPAGATED_LLMOBS_TRACE_ID_KEY
from ddtrace.llmobs._constants import PROPAGATED_ML_APP_KEY
from ddtrace.llmobs._constants import PROPAGATED_PARENT_AGENT_ID_KEY
from ddtrace.llmobs._constants import PROPAGATED_PARENT_AGENT_NAME_KEY
from ddtrace.llmobs._constants import PROPAGATED_PARENT_ID_KEY
from ddtrace.llmobs._constants import PROPAGATED_SAMPLE_RATE
from ddtrace.llmobs._constants import PROPAGATED_SAMPLING_DECISION
from ddtrace.llmobs._constants import PROPAGATED_SESSION_ID_KEY
from ddtrace.llmobs._constants import ROOT_PARENT_ID
from ddtrace.llmobs._constants import SESSION_ID
from ddtrace.llmobs._constants import SPAN_START_WHILE_DISABLED_WARNING
from ddtrace.llmobs._constants import SUPPORTED_LLMOBS_INTEGRATIONS
from ddtrace.llmobs._constants import UNKNOWN_MODEL_NAME
from ddtrace.llmobs._constants import UNKNOWN_MODEL_PROVIDER
from ddtrace.llmobs._constants import VERTEXAI_APM_SPAN_NAME
from ddtrace.llmobs._constants import LLMObsExportMode
from ddtrace.llmobs._context import LLMObsContextProvider
from ddtrace.llmobs._deferred import DeferredSpanRunner
from ddtrace.llmobs._eval_metric import _build_evaluation_metric_event
from ddtrace.llmobs._eval_metric import _build_feedback_metric_event
from ddtrace.llmobs._eval_metric import _SubmissionTelemetryContext
from ddtrace.llmobs._evaluators.runner import EvaluatorRunner
from ddtrace.llmobs._event_types import LLMObsSpanData
from ddtrace.llmobs._experiment import AsyncEvaluatorType
from ddtrace.llmobs._experiment import AsyncSummaryEvaluatorType
from ddtrace.llmobs._experiment import AsyncTaskType
from ddtrace.llmobs._experiment import BaseAsyncEvaluator
from ddtrace.llmobs._experiment import BaseAsyncSummaryEvaluator
from ddtrace.llmobs._experiment import BaseEvaluator
from ddtrace.llmobs._experiment import BaseSummaryEvaluator
from ddtrace.llmobs._experiment import ConfigType
from ddtrace.llmobs._experiment import Dataset
from ddtrace.llmobs._experiment import DatasetRecord
from ddtrace.llmobs._experiment import DatasetRecordNew
from ddtrace.llmobs._experiment import EvaluatorType
from ddtrace.llmobs._experiment import Experiment
from ddtrace.llmobs._experiment import ExperimentResult
from ddtrace.llmobs._experiment import ExperimentSummary
from ddtrace.llmobs._experiment import JSONType
from ddtrace.llmobs._experiment import Project
from ddtrace.llmobs._experiment import SummaryEvaluatorType
from ddtrace.llmobs._experiment import SyncExperiment
from ddtrace.llmobs._experiment import TaskType
from ddtrace.llmobs._experiment import _deep_eval_async_evaluator_wrapper
from ddtrace.llmobs._experiment import _deep_eval_evaluator_wrapper
from ddtrace.llmobs._experiment import _get_base_url
from ddtrace.llmobs._experiment import _is_deep_eval_evaluator
from ddtrace.llmobs._experiment import _is_pydantic_evaluator
from ddtrace.llmobs._experiment import _is_pydantic_report_evaluator
from ddtrace.llmobs._experiment import _parse_experiment_result
from ddtrace.llmobs._experiment import _pydantic_async_evaluator_wrapper
from ddtrace.llmobs._experiment import _pydantic_async_report_evaluator_wrapper
from ddtrace.llmobs._experiment import _pydantic_evaluator_wrapper
from ddtrace.llmobs._experiment import _pydantic_report_evaluator_wrapper
from ddtrace.llmobs._integration_api import register_llmobs_service
from ddtrace.llmobs._integrations.agent_manifest import build_manual_agent_manifest
from ddtrace.llmobs._integrations.aws_sdk_bedrock_runtime import on_bidirectional_stream
from ddtrace.llmobs._integrations.elevenlabs import create_conversation_state
from ddtrace.llmobs._processor import LLMObsProcessor
from ddtrace.llmobs._prompt_optimization import PromptOptimization
from ddtrace.llmobs._prompt_optimization import validate_dataset
from ddtrace.llmobs._prompt_optimization import validate_dataset_split
from ddtrace.llmobs._prompt_optimization import validate_evaluators
from ddtrace.llmobs._prompt_optimization import validate_optimization_task
from ddtrace.llmobs._prompt_optimization import validate_task
from ddtrace.llmobs._prompt_optimization import validate_test_dataset
from ddtrace.llmobs._prompts import ManagedPrompt
from ddtrace.llmobs._prompts.cache import WarmCache
from ddtrace.llmobs._prompts.manager import _UNSET
from ddtrace.llmobs._prompts.manager import PromptManager
from ddtrace.llmobs._registration import LLM_SUBSCRIBERS
from ddtrace.llmobs._routing import _ROUTING_CONTEXTVAR
from ddtrace.llmobs._routing import RoutingContextType
from ddtrace.llmobs._routing import RoutingTarget
from ddtrace.llmobs._routing import build_routing_context
from ddtrace.llmobs._routing import get_routing_context
from ddtrace.llmobs._routing import routing_targets
from ddtrace.llmobs._sampler import LLMObsSampler
from ddtrace.llmobs._sampler import LLMObsSamplingResolver
from ddtrace.llmobs._utils import AnnotationContext
from ddtrace.llmobs._utils import LinkTracker
from ddtrace.llmobs._utils import _annotate_llmobs_span_data
from ddtrace.llmobs._utils import _batched
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from ddtrace.llmobs._utils import _get_nearest_llmobs_ancestor
from ddtrace.llmobs._utils import _get_parent_prompt
from ddtrace.llmobs._utils import _normalize_wire_trace_id_to_hex
from ddtrace.llmobs._utils import _resolve_parent_agent
from ddtrace.llmobs._utils import _sanitize_span_event_data
from ddtrace.llmobs._utils import _snapshot_span_data
from ddtrace.llmobs._utils import _stamp_agent_attribution
from ddtrace.llmobs._utils import _trace_id_to_wire
from ddtrace.llmobs._utils import _validate_prompt
from ddtrace.llmobs._utils import add_span_link
from ddtrace.llmobs._utils import enforce_message_role
from ddtrace.llmobs._utils import get_asyncio
from ddtrace.llmobs._utils import get_llmobs_ml_app
from ddtrace.llmobs._utils import get_llmobs_parent_id
from ddtrace.llmobs._utils import get_llmobs_sample_rate
from ddtrace.llmobs._utils import get_llmobs_sampling_decision
from ddtrace.llmobs._utils import get_llmobs_session_id
from ddtrace.llmobs._utils import get_llmobs_span_kind
from ddtrace.llmobs._utils import get_llmobs_span_links
from ddtrace.llmobs._utils import get_llmobs_span_name
from ddtrace.llmobs._utils import get_llmobs_tags
from ddtrace.llmobs._utils import get_llmobs_trace_id
from ddtrace.llmobs._utils import get_tool_version_from_llm_span
from ddtrace.llmobs._utils import resolve_llmobs_git_metadata
from ddtrace.llmobs._utils import resolve_ml_app
from ddtrace.llmobs._utils import safe_json
from ddtrace.llmobs._utils import set_gen_ai_apm_tags
from ddtrace.llmobs._writer import LLMObsAPIClient
from ddtrace.llmobs._writer import LLMObsEvalMetricWriter
from ddtrace.llmobs._writer import LLMObsExperimentsClient
from ddtrace.llmobs._writer import LLMObsSpanEvent
from ddtrace.llmobs._writer import LLMObsSpanWriter
from ddtrace.llmobs._writer import should_use_agentless
from ddtrace.llmobs.types import Agent
from ddtrace.llmobs.types import ChatTemplateItem
from ddtrace.llmobs.types import DeletedPromptResponse
from ddtrace.llmobs.types import ExportedLLMObsSpan
from ddtrace.llmobs.types import FeedbackSubmitter
from ddtrace.llmobs.types import JSONType as PromptJSONType
from ddtrace.llmobs.types import Message
from ddtrace.llmobs.types import Prompt
from ddtrace.llmobs.types import PromptFallback
from ddtrace.llmobs.types import PromptResponse
from ddtrace.llmobs.types import PromptVersionResponse
from ddtrace.llmobs.types import _ErrorField
from ddtrace.llmobs.types import _Meta
from ddtrace.llmobs.types import _MetaIO
from ddtrace.llmobs.types import _SpanField
from ddtrace.llmobs.types import _ToolField
from ddtrace.llmobs.utils import Documents
from ddtrace.llmobs.utils import Messages
from ddtrace.llmobs.utils import extract_tool_definitions
from ddtrace.propagation.http import HTTPPropagator
from ddtrace.propagation.http import _BaggageHeader
from ddtrace.version import __version__


log = get_logger(__name__)

_F = TypeVar("_F", bound=Callable[..., None])

# Product start and the Remote Config handler can both call LLMObs.enable() at boot, on different threads.
# Without this lock both pass the enabled check, and the second instance registers a second set of span hooks.
_LIFECYCLE_LOCK = forksafe.RLock()


def _serialized(func: _F) -> _F:
    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> None:
        with _LIFECYCLE_LOCK:
            return func(*args, **kwargs)

    return cast(_F, wrapper)


_STANDARD_INTEGRATION_SPAN_NAMES = (
    CLAUDE_AGENT_SDK_APM_SPAN_NAME,
    CREWAI_APM_SPAN_NAME,
    GEMINI_APM_SPAN_NAME,
    LANGCHAIN_APM_SPAN_NAME,
    LITELLM_APM_SPAN_NAME,
    VERTEXAI_APM_SPAN_NAME,
)


# requests/concurrent frameworks for distributed injection/extraction
_INTEGRATIONS_W_PROPAGATION_SUPPORT: dict[str, str] = {
    "requests": "requests",
    "httpx": "httpx",
    "urllib3": "urllib3",
    "grpc": "grpc",
    "flask": "flask",
    "starlette": "starlette",
    "fastapi": "fastapi",
    "aiohttp": "aiohttp",
    "asyncio": "asyncio",
    "futures": "futures",
}

# Constants for validation
_TASK_REQUIRED_PARAMS = {"input_data", "config"}
_EVALUATOR_REQUIRED_PARAMS = ("input_data", "output_data", "expected_output")
_SUMMARY_EVALUATOR_REQUIRED_PARAMS = (
    "inputs",
    "outputs",
    "expected_outputs",
    "evaluators_results",
)


_ml_app_deprecation_warned = False


def _resolve_agent_service(agent_service: Optional[str], ml_app: Optional[str]) -> Optional[str]:
    global _ml_app_deprecation_warned
    if ml_app and not _ml_app_deprecation_warned:
        _ml_app_deprecation_warned = True
        deprecate(
            "The `ml_app` argument is deprecated",
            message="Use `agent_service` instead. `ml_app` will be removed in a future major version.",
            removal_version="5.0.0",
            category=DDTraceDeprecationWarning,
        )
    return agent_service or ml_app


def _validate_task_signature(task: Callable[..., Any], is_async: bool) -> None:
    if not callable(task):
        raise TypeError("task must be a callable function.")
    if is_async and not get_asyncio().iscoroutinefunction(task):
        raise TypeError("task must be an async function (coroutine function).")
    sig = inspect.signature(task)
    params = sig.parameters
    if not all(param in params for param in _TASK_REQUIRED_PARAMS):
        raise TypeError("Task function must have 'input_data' and 'config' parameters.")


def _validate_evaluator_signature(evaluator: Any, is_async: bool) -> None:
    valid_base_classes: tuple[type, ...] = (BaseEvaluator,)
    if is_async:
        # async experiment allows both sync and async evaluators
        valid_base_classes = (BaseEvaluator, BaseAsyncEvaluator)

    if isinstance(evaluator, valid_base_classes):
        return

    if _is_deep_eval_evaluator(evaluator):
        return

    if _is_pydantic_evaluator(evaluator):
        return

    if not callable(evaluator):
        if is_async:
            raise TypeError(
                f"Evaluator {evaluator} must be callable or an instance of BaseEvaluator/BaseAsyncEvaluator."
            )
        else:
            raise TypeError(f"Evaluator {evaluator} must be callable or an instance of BaseEvaluator.")

    sig = inspect.signature(evaluator)
    params = sig.parameters
    if not all(param in params for param in _EVALUATOR_REQUIRED_PARAMS):
        raise TypeError(f"Evaluator function must have parameters {tuple(_EVALUATOR_REQUIRED_PARAMS)}.")


def _validate_summary_evaluator_signature(evaluator: Any, is_async: bool) -> None:
    valid_base_classes: tuple[type, ...] = (BaseSummaryEvaluator,)
    if is_async:
        # async experiment allows both sync and async summary evaluators
        valid_base_classes = (BaseSummaryEvaluator, BaseAsyncSummaryEvaluator)

    if isinstance(evaluator, valid_base_classes):
        return

    if not callable(evaluator):
        if is_async:
            raise TypeError(
                f"Summary evaluator {evaluator} must be callable "
                "or an instance of BaseSummaryEvaluator/BaseAsyncSummaryEvaluator."
            )
        else:
            raise TypeError(f"Summary evaluator {evaluator} must be callable or an instance of BaseSummaryEvaluator.")

    sig = inspect.signature(evaluator)
    params = sig.parameters
    if not all(param in params for param in _SUMMARY_EVALUATOR_REQUIRED_PARAMS):
        raise TypeError(f"Summary evaluator function must have parameters {tuple(_SUMMARY_EVALUATOR_REQUIRED_PARAMS)}.")


class LLMObsExportSpanError(Exception):
    """Error raised when exporting a span."""

    pass


class LLMObsAnnotateSpanError(Exception):
    """Error raised when annotating a span."""

    pass


class LLMObsSubmitEvaluationError(Exception):
    """Error raised when submitting an evaluation."""

    pass


_CANONICAL_HEX_TRACE_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _is_canonical_trace_id(value: str) -> bool:
    """Whether value is in the form format_trace_id produces, which the baggage contract requires:
    32 lowercase hex characters, or a decimal number from 1 to 2**64 - 1 without leading zeros.

    The ASCII and length checks run before int(): str.isdigit() accepts Unicode digits that int()
    rejects, and int() raises on values over the interpreter's digit limit. 2**64 - 1 has 20 digits.
    """
    if _CANONICAL_HEX_TRACE_ID_RE.match(value):
        return True
    return (
        value.isascii() and value.isdigit() and value[0] != "0" and len(value) <= 20 and int(value) <= MAX_UINT_64BITS
    )


def _encoded_baggage_size(value: str) -> int:
    return len(urllib.parse.quote(value, safe=_BaggageHeader.SAFE_CHARACTERS_VALUE))


def _truncate_to_encoded_bytes(value: str, max_bytes: int) -> str:
    """Cut value at a code point boundary so that it percent-encodes to at most max_bytes."""
    size = 0
    for index, char in enumerate(value):
        size += _encoded_baggage_size(char)
        if size > max_bytes:
            return value[:index]
    return value


def _baggage_value(value: object) -> Optional[str]:
    """The string to send for one llmobs.* baggage item, or None to not send it.

    A blank value is not sent: the encoder strips it to nothing, and an empty member makes the
    receiving extractor reject the whole header. An oversized value is not sent either.
    """
    if value is None:
        return None
    text = str(value)
    if not text.strip() or _encoded_baggage_size(text.strip()) > BAGGAGE_VALUE_MAX_ENCODED_BYTES:
        return None
    return text


class LLMObsInjectDistributedHeadersError(Exception):
    """Error raised when injecting distributed headers."""

    pass


def _deprecate_prompt_label(method: str) -> None:
    deprecate(
        prefix=f"The 'label' parameter of LLMObs.{method}() is deprecated",
        message="Set DD_ENV instead; the prompt version is resolved for that environment.",
        category=DDTraceDeprecationWarning,
    )


@dataclass
class LLMObsSpan:
    """LLMObs span object.

    Passed to the `span_processor` function in the `enable` or `register_processor` methods.

    Example::
        def span_processor(span: LLMObsSpan) -> Optional[LLMObsSpan]:
            # Modify input/output
            if span.get_tag("omit_span") == "1":
                return None
            if span.get_tag("no_input") == "1":
                span.input = []
            # Redact or drop sensitive top-level metadata
            span.metadata.pop("tool_config", None)
            return span

    ``metadata`` exposes the span's top-level metadata for redaction. Internal Datadog
    fields (such as cost and agent manifest data) are never included and cannot be
    modified through this object.
    """

    input: list[Message] = field(default_factory=list)
    output: list[Message] = field(default_factory=list)
    _tags: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def get_tag(self, key: str) -> Optional[str]:
        """Get a tag from the span.

        :param str key: The key of the tag to get.
        :return: The value of the tag or None if the tag does not exist.
        :rtype: Optional[str]
        """
        return self._tags.get(key)


def _build_llmobs_span(
    span_kind: str,
    llmobs_input: object,
    llmobs_output: object,
) -> tuple[LLMObsSpan, Literal["value", "messages", "documents", ""], Literal["value", "messages", "documents", ""]]:
    """Build an LLMObsSpan populated for the user span processor.

    Routes input/output to messages or value depending on span kind.
    Returns (llmobs_span, input_type, output_type).
    """
    # experiment spans can store arbitrary (non-dict) values in output
    if not isinstance(llmobs_input, dict):
        llmobs_input = _MetaIO()
    if not isinstance(llmobs_output, dict):
        llmobs_output = _MetaIO()

    llmobs_span = LLMObsSpan()
    input_type: Literal["value", "messages", "documents", ""] = ""
    output_type: Literal["value", "messages", "documents", ""] = ""

    input_value = llmobs_input.get(LLMOBS_STRUCT.VALUE)
    if input_value is not None:
        input_type = "value"
        llmobs_span.input = [Message(content=safe_json(input_value, ensure_ascii=False) or "", role="")]

    input_messages = llmobs_input.get(LLMOBS_STRUCT.MESSAGES)
    if span_kind == "llm" and input_messages is not None:
        input_type = "messages"
        llmobs_span.input = enforce_message_role(input_messages)

    input_documents = llmobs_input.get(LLMOBS_STRUCT.DOCUMENTS)
    if input_documents is not None:
        input_type = "documents"
        llmobs_span.input = [Message(content=doc.get("text", ""), role="") for doc in input_documents]

    output_value = llmobs_output.get(LLMOBS_STRUCT.VALUE)
    if output_value is not None:
        output_type = "value"
        llmobs_span.output = [Message(content=safe_json(output_value, ensure_ascii=False) or "", role="")]

    output_messages = llmobs_output.get(LLMOBS_STRUCT.MESSAGES)
    if span_kind == "llm" and output_messages is not None:
        output_type = "messages"
        llmobs_span.output = enforce_message_role(output_messages)

    output_documents = llmobs_output.get(LLMOBS_STRUCT.DOCUMENTS)
    if output_documents is not None:
        output_type = "documents"
        llmobs_span.output = [Message(content=doc.get("text", ""), role="") for doc in output_documents]

    return llmobs_span, input_type, output_type


def _reconstruct_documents(meta_io: _MetaIO, messages: list[Message]) -> None:
    """Merge processor-modified message content back into documents, preserving metadata."""
    original_docs = meta_io.get(LLMOBS_STRUCT.DOCUMENTS) or []
    if messages:
        meta_io[LLMOBS_STRUCT.DOCUMENTS] = [
            {**original_docs[i], "text": msg.get("content", "")}
            for i, msg in enumerate(messages)
            if i < len(original_docs)
        ]
    else:
        meta_io.pop(LLMOBS_STRUCT.DOCUMENTS, None)


def _normalize_llmobs_meta(
    span: Span,
    llmobs_meta: _Meta,
    span_kind: str,
    export_to_llmobs: bool,
) -> bool:
    """Normalize the parts of the llmobs meta dict in place that the span decides.

    Inherits parent prompts for LLM spans, drops invalid prompts, populates the error field,
    normalizes model_provider, and removes empty optional fields. Everything here reads the span or
    its ancestors, so it runs when the span finishes; the user span processor's result is written
    by ``_write_processed_span`` afterwards.

    Returns whether the processor's I/O is written back: experiment spans keep their raw values.
    """
    llmobs_meta[LLMOBS_STRUCT.SPAN] = _SpanField(kind=span_kind)

    model_name = llmobs_meta.pop(LLMOBS_STRUCT.MODEL_NAME, None)
    model_provider = llmobs_meta.pop(LLMOBS_STRUCT.MODEL_PROVIDER, None)
    if span_kind in ("llm", "embedding"):
        llmobs_meta[LLMOBS_STRUCT.MODEL_NAME] = model_name or UNKNOWN_MODEL_NAME
        llmobs_meta[LLMOBS_STRUCT.MODEL_PROVIDER] = (model_provider or UNKNOWN_MODEL_PROVIDER).lower()
    if span_kind != "llm":
        llmobs_meta.pop(LLMOBS_STRUCT.TOOL_DEFINITIONS, None)
    if span_kind != "tool":
        llmobs_meta.pop(LLMOBS_STRUCT.TOOL, None)
    elif LLMOBS_STRUCT.TOOL not in llmobs_meta:
        tool_name = get_llmobs_span_name(span)
        if tool_name:
            ancestor = _get_nearest_llmobs_ancestor(span)
            if ancestor is not None and get_llmobs_span_kind(ancestor) == "llm":
                version = get_tool_version_from_llm_span(ancestor, tool_name)
                if version is not None:
                    llmobs_meta[LLMOBS_STRUCT.TOOL] = _ToolField(version=version)
    intent = llmobs_meta.pop(LLMOBS_STRUCT.INTENT, None)
    if intent:
        llmobs_meta[LLMOBS_STRUCT.INTENT] = str(intent)

    if span.error and export_to_llmobs:
        llmobs_meta[LLMOBS_STRUCT.ERROR] = _ErrorField(
            message=span.get_tag(ERROR_MSG) or "",
            stack=span.get_tag(ERROR_STACK) or "",
            type=span.get_tag(ERROR_TYPE) or "",
        )

    if span.context.get_baggage_item(EXPERIMENT_ID_KEY) and span_kind == "experiment":
        # experiment i/o is stored as raw values — already in place from annotation
        return False

    meta_input: _MetaIO = cast(_MetaIO, dict(llmobs_meta.get(LLMOBS_STRUCT.INPUT) or {}))
    input_prompt = meta_input.get(LLMOBS_STRUCT.PROMPT)
    if input_prompt is not None and span_kind != "llm":
        log.warning("Dropping prompt on non-LLM span kind, annotating prompts is only supported for LLM span kinds.")
        meta_input.pop(LLMOBS_STRUCT.PROMPT, None)
    elif input_prompt is None and span_kind == "llm":
        parent_prompt = _get_parent_prompt(span)
        if parent_prompt is not None:
            meta_input[LLMOBS_STRUCT.PROMPT] = parent_prompt
    if meta_input:
        llmobs_meta[LLMOBS_STRUCT.INPUT] = meta_input
    else:
        llmobs_meta.pop(LLMOBS_STRUCT.INPUT, None)
    return True


def _write_processed_span(
    llmobs_span: LLMObsSpan,
    llmobs_meta: _Meta,
    input_type: Literal["value", "messages", "documents", ""],
    output_type: Literal["value", "messages", "documents", ""],
    write_io: bool,
) -> None:
    """Write the user span processor's metadata and, unless ``write_io`` is False, its I/O into the
    llmobs meta dict in place, so `_llmobs_span_event()` can read it directly.
    """
    current_metadata = llmobs_meta.get(LLMOBS_STRUCT.METADATA)
    if not isinstance(current_metadata, dict):
        current_metadata = {}
    preserved_dd = current_metadata.get(LLMOBS_STRUCT.METADATA_DD)
    # The user span processor may assign a non-dict despite the declared field type.
    user_metadata: object = llmobs_span.metadata
    if not isinstance(user_metadata, dict):
        log.warning("LLMObs span processor set non-dict metadata (%r); ignoring.", type(user_metadata))
        user_metadata = current_metadata
    # Drop any user-supplied `_dd` so internal metadata cannot be spoofed, then restore the real one.
    new_metadata = {k: v for k, v in user_metadata.items() if k != LLMOBS_STRUCT.METADATA_DD}
    if preserved_dd is not None:
        new_metadata[LLMOBS_STRUCT.METADATA_DD] = preserved_dd
    llmobs_meta[LLMOBS_STRUCT.METADATA] = new_metadata

    if not write_io:
        return

    meta_input: _MetaIO = cast(_MetaIO, dict(llmobs_meta.get(LLMOBS_STRUCT.INPUT) or {}))
    meta_output: _MetaIO = cast(_MetaIO, dict(llmobs_meta.get(LLMOBS_STRUCT.OUTPUT) or {}))

    if input_type == "messages":
        meta_input[LLMOBS_STRUCT.MESSAGES] = llmobs_span.input
    elif input_type == "value" and llmobs_span.input:
        meta_input[LLMOBS_STRUCT.VALUE] = llmobs_span.input[0].get("content", "")
    elif input_type == "documents":
        _reconstruct_documents(meta_input, llmobs_span.input)
    if meta_input:
        llmobs_meta[LLMOBS_STRUCT.INPUT] = meta_input
    else:
        llmobs_meta.pop(LLMOBS_STRUCT.INPUT, None)

    if output_type == "messages":
        meta_output[LLMOBS_STRUCT.MESSAGES] = llmobs_span.output
    elif output_type == "value" and llmobs_span.output:
        meta_output[LLMOBS_STRUCT.VALUE] = llmobs_span.output[0].get("content", "")
    elif output_type == "documents":
        _reconstruct_documents(meta_output, llmobs_span.output)
    if meta_output:
        llmobs_meta[LLMOBS_STRUCT.OUTPUT] = meta_output
    else:
        llmobs_meta.pop(LLMOBS_STRUCT.OUTPUT, None)


@dataclass
class _CollectedSpanData:
    """What ``LLMObs._collect_llmobs_span_data`` read from a finished span: everything
    ``LLMObs._process_llmobs_span_data`` needs to run the user span processor without the span.
    """

    llmobs_data: LLMObsSpanData
    llmobs_meta: _Meta
    # The span's I/O before normalization, which the processor's LLMObsSpan is built from.
    llmobs_input: _MetaIO
    llmobs_output: _MetaIO
    span_kind: str
    export_mode: LLMObsExportMode
    write_io: bool
    processor_tags: Optional[dict[str, str]]
    # The user span processor registered when the span finished, which is the one that processes it.
    processor: Optional[Callable[[LLMObsSpan], Optional[LLMObsSpan]]]


@dataclass
class _DeferredSpan:
    """A span event waiting in ``DeferredSpanRunner`` for its user span processor."""

    collected: _CollectedSpanData
    span_event: LLMObsSpanEvent
    span: Span
    targets: Optional[list[RoutingTarget]]
    # The context the span finished in, which the processor runs in.
    context: contextvars.Context


class LLMObs(Service):
    _instance: "LLMObs"
    enabled = False
    _app_key: str = _env.get("DD_APP_KEY", "")
    _project_name: str = _env.get("DD_LLMOBS_PROJECT_NAME", DEFAULT_PROJECT_NAME)
    _git_repository_url: str = ""
    _git_commit_sha: str = ""

    def __init__(
        self,
        tracer: Optional[Tracer] = None,
        span_processor: Optional[Callable[[LLMObsSpan], Optional[LLMObsSpan]]] = None,
        defer_span_processing: bool = False,
    ) -> None:
        super().__init__()
        self.tracer = tracer or ddtrace.tracer
        self._llmobs_context_provider = LLMObsContextProvider()
        self._user_span_processor = span_processor
        self._defer_span_processing = defer_span_processing
        agentless_enabled = should_use_agentless(user_defined_agentless_enabled=config._llmobs_agentless_enabled)
        if _env.get("DD_LLMOBS_OVERRIDE_ORIGIN", "") or not standalone_config.apm_tracing_enabled:
            # An override origin means events must always go directly to the LLMObs writer's
            # intake, since the APM_AGENT(LESS) modes route the event alongside the APM trace,
            # which never respects the override. APMTracingEnabledFilter also drops every trace.
            self._export_mode = (
                LLMObsExportMode.LLMOBS_AGENTLESS if agentless_enabled else LLMObsExportMode.LLMOBS_AGENT_PROXY
            )
        elif agentless_enabled:
            self._export_mode = LLMObsExportMode.APM_AGENTLESS
        else:
            self._export_mode = LLMObsExportMode.APM_AGENT

        self._llmobs_span_writer = LLMObsSpanWriter(
            interval=float(_env.get("_DD_LLMOBS_WRITER_INTERVAL", 1.0)),
            timeout=float(_env.get("_DD_LLMOBS_WRITER_TIMEOUT", 5.0)),
            is_agentless=agentless_enabled,
        )
        self._llmobs_eval_metric_writer = LLMObsEvalMetricWriter(
            interval=float(_env.get("_DD_LLMOBS_WRITER_INTERVAL", 1.0)),
            timeout=float(_env.get("_DD_LLMOBS_WRITER_TIMEOUT", 5.0)),
            is_agentless=agentless_enabled,
        )
        self._evaluator_runner = EvaluatorRunner(
            interval=float(_env.get("_DD_LLMOBS_EVALUATOR_INTERVAL", 1.0)),
            llmobs_service=self,
        )
        self._deferred_span_runner = DeferredSpanRunner(
            interval=float(_env.get("_DD_LLMOBS_WRITER_INTERVAL", 1.0)),
            finish=self._finish_deferred_span,
        )
        # Without a local app key, fall back to the agent's EVP proxy, which supplies both
        # credentials. An override origin stands in for intake, not an agent, so it stays direct.
        dne_agentless = bool(self._app_key) or agentless_enabled or bool(_env.get("DD_LLMOBS_OVERRIDE_ORIGIN", ""))
        self._dne_client = LLMObsExperimentsClient(
            interval=float(_env.get("_DD_LLMOBS_WRITER_INTERVAL", 1.0)),
            timeout=float(_env.get("_DD_LLMOBS_WRITER_TIMEOUT", 5.0)),
            _app_key=self._app_key,
            _default_project=Project(name=self._project_name, _id=""),
            is_agentless=dne_agentless,
        )
        self._api_client = LLMObsAPIClient(app_key=self._app_key)

        forksafe.register(self._child_after_fork)

        self._link_tracker = LinkTracker()
        self._annotations: list[tuple[int, Any, dict[str, Any]]] = []
        self._annotation_context_lock = RLock()
        # True if enable() switched the APM writer to agentless; disable() reverts it.
        self._apm_writer_switched_to_agentless = False
        self._sampler = LLMObsSampler(sample_rate=config._llmobs_sample_rate, rules=config._llmobs_sampling_rules)
        self._sampling_resolver = LLMObsSamplingResolver(self._sampler, get_llmobs_tags)

    def _on_span_start(self, span: Span) -> None:
        if self.enabled and span.span_type == SpanTypes.LLM:
            self._activate_llmobs_span(span)
            routing = get_routing_context()
            if routing is not None:
                span._set_ctx_item(CACHED_LLMOBS_ROUTING_CTX_KEY, routing)
            # Read at start: a streamed span finishes after the core context of its request has exited.
            gateway = core.find_item(GATEWAY)
            if gateway is not None:
                span._set_ctx_item(GATEWAY, gateway)
            telemetry.record_span_started()
            self._do_annotations(span)

    @classmethod
    def _start_span_as_llm(cls, span: Span) -> None:
        """Make an unfinished APM span an LLM span, for an integration that decides it after the span started."""
        if not cls.enabled or span.finished:
            return
        span.span_type = SpanTypes.LLM
        cls._instance._on_span_start(span)

    def _on_span_finish(self, span: Span) -> None:
        if not self.enabled or span.span_type != SpanTypes.LLM:
            return
        span_kind = get_llmobs_span_kind(span)
        if span_kind == "llm":
            core.dispatch(DISPATCH_ON_LLM_SPAN_FINISH, (span,))

        self._enrich_with_http_client_ip(span)
        self._sampling_resolver.resolve_if_root(span)

        targets = routing_targets(span._get_ctx_item(CACHED_LLMOBS_ROUTING_CTX_KEY))
        if self._defer_span_processing:
            self._defer_llmobs_span(span, span_kind, targets)
            return
        # Routed spans go straight to the LLMObs intake whatever the process export mode is, so
        # they must be built for it: APM_AGENTLESS would drop the error fields and rewrite tag keys.
        export_mode = LLMObsExportMode.LLMOBS_AGENTLESS if targets else self._export_mode

        span_event = None
        try:
            if self._prepare_llmobs_span_data(span, span_kind, export_mode):
                span_event = self._llmobs_span_event(span, export_mode)
        except (KeyError, TypeError, ValueError):
            log.error(
                "Error generating LLMObs span event for span %s, likely due to malformed span",
                span,
                exc_info=True,
            )

        if not span_event:
            # clear meta_struct if no event to export (dropped by user processor / error during preparation/assembly)
            span._remove_struct_tag(LLMOBS_STRUCT.KEY)
            return

        if self._evaluator_runner and span_kind == "llm":
            self._evaluator_runner.enqueue(span_event, span)

        if targets:
            # Ship routed spans here rather than leaving them for LLMObsProcessor. A routed event
            # never rides the APM trace anyway, and deferring means the event is lost if LLMObs is
            # disabled before the enclosing trace is flushed -- while its payload would still be
            # on the trace, headed for the default org. The APM span itself is not routed.
            if self._sampling_resolver.resolves_late:
                # LLMObsProcessor never sees this span, so resolve here. Like a partial flush,
                # the span leaving the process freezes the decision for the whole trace.
                sample_rate, sampling_decision = self._resolve_sampling(span)
                event_dd = span_event.get(LLMOBS_STRUCT.DD)
                if event_dd is not None and sample_rate is not None and sampling_decision is not None:
                    event_dd[LLMOBS_STRUCT.SAMPLE_RATE] = sample_rate
                    event_dd[LLMOBS_STRUCT.SAMPLING_DECISION] = sampling_decision
            # Before removing the struct tag, which the telemetry tags are read from.
            telemetry.record_span_created(span, export_mode)
            # Keep the LLMObs trace ID for export_span(), so evaluations join to the routed span.
            span._set_ctx_item(CACHED_LLMOBS_TRACE_ID_CTX_KEY, span_event.get("trace_id"))
            span._remove_struct_tag(LLMOBS_STRUCT.KEY)
            span.set_tag(LLMOBS_SUBMITTED_TAG_KEY, "1")
            self._llmobs_span_writer.enqueue(span_event, targets)
            return

        span._set_ctx_item(CACHED_LLMOBS_EXPORT_MODE_CTX_KEY, self._export_mode)
        span._set_ctx_item(CACHED_LLMOBS_EVENT_CTX_KEY, span_event)

    def _defer_llmobs_span(self, span: Span, span_kind: Optional[str], targets: Optional[list[RoutingTarget]]) -> None:
        """Read what the span event needs from the span and leave the rest to ``DeferredSpanRunner``:
        the user span processor, writing its result into the event, and enqueueing the event.

        The event goes to the LLMObs intake as a routed one does, since it is not ready before the
        APM trace may be sent. The processor runs later, on the runner's thread, in a copy of the
        context the span finished in.
        """
        export_mode = LLMObsExportMode.LLMOBS_AGENTLESS
        collected = None
        span_event = None
        try:
            collected = self._collect_llmobs_span_data(span, span_kind, export_mode)
            if collected is not None:
                span_event = self._llmobs_span_event(span, export_mode)
        except (KeyError, TypeError, ValueError):
            log.error(
                "Error generating LLMObs span event for span %s, likely due to malformed span",
                span,
                exc_info=True,
            )
        if collected is None or span_event is None:
            span._remove_struct_tag(LLMOBS_STRUCT.KEY)
            return
        if self._sampling_resolver.resolves_late:
            # LLMObsProcessor never sees this span, so resolve here, as for a routed span.
            sample_rate, sampling_decision = self._resolve_sampling(span)
            event_dd = span_event.get(LLMOBS_STRUCT.DD)
            if event_dd is not None and sample_rate is not None and sampling_decision is not None:
                event_dd[LLMOBS_STRUCT.SAMPLE_RATE] = sample_rate
                event_dd[LLMOBS_STRUCT.SAMPLING_DECISION] = sampling_decision
        # Before removing the struct tag, which the telemetry tags are read from.
        telemetry.record_span_created(span, export_mode)
        # Keep the LLMObs trace ID for export_span(), so evaluations join to the span.
        span._set_ctx_item(CACHED_LLMOBS_TRACE_ID_CTX_KEY, span_event.get("trace_id"))
        span._remove_struct_tag(LLMOBS_STRUCT.KEY)
        span.set_tag(LLMOBS_SUBMITTED_TAG_KEY, "1")
        # The span's data still holds the caller's own values (metadata, message fields), which the
        # inline path copies now (`_sanitize_span_event_data`); copy them now too, so the processor and
        # the event see them as they were when the span finished.
        data, meta, llmobs_input, llmobs_output, processor_tags, span_event = _snapshot_span_data(
            collected.llmobs_data,
            collected.llmobs_meta,
            collected.llmobs_input,
            collected.llmobs_output,
            collected.processor_tags,
            span_event,
        )
        collected = replace(
            collected,
            llmobs_data=data,
            llmobs_meta=meta,
            llmobs_input=llmobs_input,
            llmobs_output=llmobs_output,
            processor_tags=processor_tags,
        )
        self._deferred_span_runner.enqueue(
            _DeferredSpan(collected, span_event, span, targets, contextvars.copy_context())
        )

    def _finish_deferred_span(self, deferred: _DeferredSpan) -> None:
        """Run the user span processor on a deferred span and enqueue its event (``_defer_llmobs_span``)."""
        if not deferred.context.run(self._process_llmobs_span_data, deferred.collected):
            return
        span_event = deferred.span_event
        # The event was assembled before the processor ran; its meta is the processed one now.
        span_event["meta"] = deferred.collected.llmobs_data[LLMOBS_STRUCT.META]
        if self._evaluator_runner and deferred.collected.span_kind == "llm":
            self._evaluator_runner.enqueue(span_event, deferred.span)
        self._llmobs_span_writer.enqueue(span_event, deferred.targets)

    def _enrich_with_http_client_ip(self, span: Span) -> None:
        # Only enrich the LLMObs root span; non-root spans join against the root at query time.
        if get_llmobs_parent_id(span) != ROOT_PARENT_ID:
            return
        local_root = span._local_root
        if not local_root:
            return
        # Read IP tags set by AppSec or DD_TRACE_CLIENT_IP_ENABLED on the APM root span.
        # Under OTel HTTP semantics the same values are stored as client.address and network.peer.address.
        client_ip = local_root.get_tag(http.CLIENT_IP) or local_root.get_tag(otel_http.CLIENT_ADDRESS)
        network_client_ip = local_root.get_tag(net.CLIENT_IP) or local_root.get_tag(otel_http.NETWORK_PEER_ADDRESS)
        if not client_ip and not network_client_ip:
            return
        ip_tags = {}
        if client_ip:
            ip_tags[http.CLIENT_IP] = client_ip
        if network_client_ip:
            ip_tags[net.CLIENT_IP] = network_client_ip
        _annotate_llmobs_span_data(span, tags=ip_tags)

    def _apply_user_span_processor(
        self, llmobs_span: LLMObsSpan, processor: Optional[Callable[[LLMObsSpan], Optional[LLMObsSpan]]]
    ) -> Optional[LLMObsSpan]:
        """Run the user span processor registered when the span finished.

        Returns the possibly mutated span, or None if the span should be dropped.
        On error, logs and returns the original span unchanged.
        """
        if processor is None:
            return llmobs_span
        error = False
        try:
            result = processor(llmobs_span)
            if result is None:
                return None
            if not isinstance(result, LLMObsSpan):
                raise TypeError("User span processor must return an LLMObsSpan or None, got %r" % type(result))
            return result
        except Exception as e:
            log.error("Error in LLMObs span processor (%r): %r", processor, e)
            error = True
            return llmobs_span
        finally:
            telemetry.record_llmobs_user_processor_called(error)

    def _prepare_llmobs_span_data(
        self, span: Span, span_kind: Optional[str], export_mode: Optional[LLMObsExportMode] = None
    ) -> bool:
        """Commit final I/O and meta values to meta_struct before event assembly.

        Runs the user span processor and folds its mutations — plus parent-prompt
        inheritance, error fields, and other meta-level rules — directly into
        the LLMObsSpanData stored on the span meta_struct.

        Returns True if the span is ready to be serialized into an event; False if
        the span has no LLMObs data, the user processor dropped it, or finalization
        failed.
        """
        collected = self._collect_llmobs_span_data(span, span_kind, export_mode)
        if collected is None or not self._process_llmobs_span_data(collected):
            return False
        span._set_struct_tag(LLMOBS_STRUCT.KEY, cast(dict[str, Any], collected.llmobs_data))
        return True

    def _collect_llmobs_span_data(
        self, span: Span, span_kind: Optional[str], export_mode: Optional[LLMObsExportMode] = None
    ) -> Optional[_CollectedSpanData]:
        """The part of ``_prepare_llmobs_span_data`` that reads the span: agent annotations, gen_ai
        APM tags, the span-decided meta rules (``_normalize_llmobs_meta``) and the tags the user
        span processor sees. Returns None if the span has no LLMObs data or span kind.
        """
        export_mode = export_mode or self._export_mode
        llmobs_data = _get_llmobs_data_metastruct(span)
        if not llmobs_data:
            log.error(
                "Error preparing LLMObs span event for span %s, missing LLMObs data in span context.",
                span,
            )
            return None
        if not span_kind:
            log.error(
                "Error preparing LLMObs span event for span %s, missing span kind in span context.",
                span,
            )
            return None

        # Agent annotations are applied here, where the span kind is known: annotation_context
        # reaches every span in its block, but only agent spans carry the manifest.
        if span_kind == "agent":
            agent_version = span._get_ctx_item(AGENT_VERSION) or span._get_ctx_item(PARENT_AGENT_VERSION)
            if agent_version:
                llmobs_data.setdefault(LLMOBS_STRUCT.TAGS, {})[AGENT_VERSION_TAG_KEY] = str(agent_version)
            declared_manifest = span._get_ctx_item(AGENT_MANIFEST)
            if declared_manifest:
                # Both levels are type-checked because caller metadata is not sanitized until
                # _write_processed_span runs after the span processor, so a forged `_dd` is still raw here. A
                # non-mapping would otherwise raise AttributeError, which the handler around
                # this path does not catch. Must precede the llmobs_meta read below.
                existing = (llmobs_data.get(LLMOBS_STRUCT.META) or {}).get(LLMOBS_STRUCT.METADATA)
                if not isinstance(existing, dict):
                    existing = {}
                existing_dd = existing.get(LLMOBS_STRUCT.METADATA_DD)
                if not isinstance(existing_dd, dict):
                    # `_dd` is reserved, so a caller value here is discarded rather than merged
                    # into. `existing` is the live metadata dict whenever the span has one, so
                    # this reset is what lets _annotate_llmobs_span_data assign into a mapping
                    # below instead of raising on the caller's value.
                    existing_dd = {}
                    existing[LLMOBS_STRUCT.METADATA_DD] = existing_dd
                existing_manifest = existing_dd.get(LLMOBS_STRUCT.AGENT_MANIFEST)
                # Updated, not replaced: an integration may have already reported this agent and
                # the caller is annotating a few fields on top.
                merged: dict[str, Any] = dict(existing_manifest) if isinstance(existing_manifest, dict) else {}
                declared_fields = dict(declared_manifest)
                if merged:
                    # The caller never supplies framework, so it keeps naming whoever built the
                    # rest rather than relabelling someone else's manifest.
                    declared_fields.pop("framework", None)
                merged.update(declared_fields)
                # The panel needs something to call the agent; the span name is what it is
                # called everywhere else. A declared name has already won by this point.
                if not merged.get("name"):
                    merged["name"] = get_llmobs_span_name(span) or span.name
                _annotate_llmobs_span_data(span, agent_manifest=merged)
        else:
            parent_agent_version = span._get_ctx_item(PARENT_AGENT_VERSION)
            if parent_agent_version:
                llmobs_data.setdefault(LLMOBS_STRUCT.TAGS, {})[AGENT_VERSION_TAG_KEY] = parent_agent_version

        # Write the gateway on the llm spans of a gateway request. This runs after the integration and annotate
        # writes, and _write_processed_span keeps _dd safe from the span processor.
        gateway = span._get_ctx_item(GATEWAY) if span_kind == "llm" else None
        if gateway:
            _annotate_llmobs_span_data(span, gateway=gateway)

        llmobs_meta = llmobs_data.setdefault(LLMOBS_STRUCT.META, _Meta())
        # Before the user processor and _normalize_llmobs_meta, either of which can strip values
        # these tags read.
        try:
            set_gen_ai_apm_tags(span, llmobs_data, span_kind)
        except Exception:
            log.debug("Error setting gen_ai APM tags for span %s", span, exc_info=True)
        llmobs_input = llmobs_meta.get(LLMOBS_STRUCT.INPUT) or _MetaIO()
        llmobs_output = llmobs_meta.get(LLMOBS_STRUCT.OUTPUT) or _MetaIO()
        processor = self._user_span_processor
        processor_tags = None
        if processor is not None:
            processor_tags = get_llmobs_tags(span) or {}
            processor_tags["span.kind"] = get_llmobs_span_kind(span) or ""

        write_io = _normalize_llmobs_meta(
            span, llmobs_meta, span_kind, export_to_llmobs=export_mode != LLMObsExportMode.APM_AGENTLESS
        )
        config = llmobs_data.get(LLMOBS_STRUCT.CONFIG)
        if config is not None:
            llmobs_data[LLMOBS_STRUCT.CONFIG] = _sanitize_span_event_data(config)
        return _CollectedSpanData(
            llmobs_data,
            llmobs_meta,
            llmobs_input,
            llmobs_output,
            span_kind,
            export_mode,
            write_io,
            processor_tags,
            processor,
        )

    def _process_llmobs_span_data(self, collected: _CollectedSpanData) -> bool:
        """The part of ``_prepare_llmobs_span_data`` that does not read the span: run the user span
        processor and write its result into the meta. Returns False if the processor dropped the span.
        """
        llmobs_span, input_type, output_type = _build_llmobs_span(
            collected.span_kind, collected.llmobs_input, collected.llmobs_output
        )
        original_metadata = collected.llmobs_meta.get(LLMOBS_STRUCT.METADATA)
        if not isinstance(original_metadata, dict):
            original_metadata = {}
        llmobs_span.metadata = {k: v for k, v in original_metadata.items() if k != LLMOBS_STRUCT.METADATA_DD}
        if collected.processor_tags is not None:
            llmobs_span._tags = collected.processor_tags
        user_processed_span = self._apply_user_span_processor(llmobs_span, collected.processor)
        if user_processed_span is None:
            log.debug("LLMObs span dropped by user processor")
            return False
        _write_processed_span(
            user_processed_span, collected.llmobs_meta, input_type, output_type, write_io=collected.write_io
        )
        collected.llmobs_data[LLMOBS_STRUCT.META] = _sanitize_span_event_data(collected.llmobs_meta)
        if collected.export_mode == LLMObsExportMode.APM_AGENTLESS:
            # APM agentless ingestion treats dots in tag keys as nested-path separators;
            # replace them with underscores before encoding.
            tags = {k.replace(".", "_"): v for k, v in collected.llmobs_data.get(LLMOBS_STRUCT.TAGS, {}).items()}
            collected.llmobs_data[LLMOBS_STRUCT.TAGS] = tags
        return True

    def _llmobs_span_event(
        self, span: Span, export_mode: Optional[LLMObsExportMode] = None
    ) -> Optional[LLMObsSpanEvent]:
        """Assemble the LLMObs span event from the finalized meta_struct contents.

        This function is a pure reader: all I/O mutations, user-processor hooks, and
        meta-level finalization must already have been committed to
        ``meta_struct`` by ``_prepare_llmobs_span_data``.
        """
        llmobs_data = _get_llmobs_data_metastruct(span)
        if not llmobs_data:
            return None

        parent_id = llmobs_data.get(LLMOBS_STRUCT.PARENT_ID) or ROOT_PARENT_ID
        llmobs_trace_id = llmobs_data.get(LLMOBS_STRUCT.TRACE_ID)
        if llmobs_trace_id is None:
            raise ValueError("Failed to extract LLMObs trace ID from span context.")

        meta = llmobs_data.get(LLMOBS_STRUCT.META) or _Meta()
        # Surface the agent attribution resolved at activation, but only on spans that
        # actually have a resolved agent parent. Spans without one are left untouched.
        agent_name = llmobs_data.get(LLMOBS_STRUCT.PARENT_AGENT_NAME)
        agent_span_id = llmobs_data.get(LLMOBS_STRUCT.PARENT_AGENT_SPAN_ID)
        if agent_name is not None or agent_span_id is not None:
            meta["agent_attribution"] = {
                "pagent_name": agent_name,
                "pagent_span_id": agent_span_id,
            }
        metrics = llmobs_data.get(LLMOBS_STRUCT.METRICS) or {}
        tags = self._llmobs_tags(span, export_mode or self._export_mode)
        _dd_attrs = {
            **(llmobs_data.get("_dd") or {}),
            "span_id": str(span.span_id),
            "trace_id": format_trace_id(span.trace_id),
            "apm_trace_id": format_trace_id(span.trace_id),
        }

        llmobs_span_event: LLMObsSpanEvent = {
            "trace_id": llmobs_trace_id,
            "span_id": str(span.span_id),
            "parent_id": parent_id,
            "name": get_llmobs_span_name(span) or span.name,
            "start_ns": span.start_ns,
            "duration": cast(int, span.duration_ns),
            "status": "error" if span.error else "ok",
            "meta": meta,
            "metrics": metrics,
            "tags": tags,
            "_dd": _dd_attrs,
        }

        experiment_config = llmobs_data.get(LLMOBS_STRUCT.CONFIG)
        if experiment_config:
            llmobs_span_event["config"] = experiment_config
        session_id = get_llmobs_session_id(span)
        if session_id:
            llmobs_span_event["session_id"] = session_id
        span_links = get_llmobs_span_links(span) or []
        if span_links:
            llmobs_span_event["span_links"] = span_links

        return llmobs_span_event

    def _llmobs_tags(self, span: Span, export_mode: LLMObsExportMode) -> list[str]:
        tags = dict(get_llmobs_tags(span) or {})

        if export_mode != LLMObsExportMode.APM_AGENTLESS:
            tags["error"] = str(span.error)
            err_type = span.get_tag(ERROR_TYPE)
            if err_type:
                tags["error_type"] = err_type

        return sorted(f"{k}:{v}" for k, v in tags.items())

    def _do_annotations(self, span: Span) -> None:
        # get the current span context
        # only do the annotations if it matches the context
        if span.span_type != SpanTypes.LLM:  # do this check to avoid the warning log in `annotate`
            return
        current_context = self._instance.tracer.current_trace_context()
        if current_context is None:
            return
        current_context_id = current_context.get_baggage_item(ANNOTATIONS_CONTEXT_ID)
        with self._annotation_context_lock:
            for _, context_id, annotation_kwargs in self._instance._annotations:
                if current_context_id == context_id:
                    self.annotate(span, **annotation_kwargs, _suppress_span_kind_error=True)

    def _child_after_fork(self) -> None:
        self._llmobs_span_writer = self._llmobs_span_writer.recreate()
        self._llmobs_eval_metric_writer = self._llmobs_eval_metric_writer.recreate()
        self._evaluator_runner = self._evaluator_runner.recreate()
        self._deferred_span_runner = self._deferred_span_runner.recreate()
        LLMObs._prompt_manager = None
        # The tracer's fork handler keeps whatever writer was active; we didn't swap it here,
        # so clear the flag to stop disable() reverting it in the child.
        self._apm_writer_switched_to_agentless = False
        if self.enabled:
            # Rebind: the processor holds the pre-fork writer whose worker thread is dead
            # after fork(), so leaving it would silently buffer rescued events in the child.
            self.tracer._span_aggregator.llmobs_processor = LLMObsProcessor(
                self._llmobs_span_writer, self.tracer, sampling_resolver=self._sampling_resolver
            )
            self._start_service()

    def _start_service(self) -> None:
        try:
            self._llmobs_span_writer.start()
            self._llmobs_eval_metric_writer.start()
        except ServiceStatusError:
            log.debug("Error starting LLMObs writers")

        try:
            self._evaluator_runner.start()
        except ServiceStatusError:
            log.debug("Error starting evaluator runner")

        if self._defer_span_processing:
            try:
                self._deferred_span_runner.start()
            except ServiceStatusError:
                log.debug("Error starting deferred span runner")

    def _stop_service(self) -> None:
        if self._defer_span_processing:
            try:
                # Before the evaluator runner and writers: it finishes events and enqueues them there.
                self._deferred_span_runner.stop()
            except ServiceStatusError:
                log.debug("Error stopping deferred span runner")

        try:
            self._evaluator_runner.stop()
            # flush remaining evaluation spans & evaluations
            self._instance._llmobs_span_writer.periodic()
            self._instance._llmobs_eval_metric_writer.periodic()
        except ServiceStatusError:
            log.debug("Error stopping evaluator runner")

        try:
            self._llmobs_span_writer.stop()
            self._llmobs_eval_metric_writer.stop()
        except ServiceStatusError:
            log.debug("Error stopping LLMObs writers")

        core.reset_listeners("aws_sdk_bedrock_runtime.bidirectional_stream", self._on_bidirectional_stream)

        # Remove listener hooks for span events
        core.reset_listeners("trace.span_start", self._on_span_start)
        core.reset_listeners("trace.span_finish", self._on_span_finish)
        core.reset_listeners("http.span_inject", self._inject_llmobs_context)
        core.reset_listeners(
            "http.activate_distributed_headers",
            self._activate_llmobs_distributed_context,
        )
        core.reset_listeners("elevenlabs.conversation.start", create_conversation_state)
        core.reset_listeners("threading.submit", self._on_threading_submit)
        core.reset_listeners("threading.execution", self._on_threading_execution)
        core.reset_listeners("asyncio.create_task", self._on_asyncio_create_task)
        core.reset_listeners("asyncio.execute_task", self._on_asyncio_execute_task)

        core.reset_listeners(DISPATCH_ON_LLM_TOOL_CHOICE, self._link_tracker.on_llm_tool_choice)
        core.reset_listeners(DISPATCH_ON_TOOL_CALL, self._link_tracker.on_tool_call)
        core.reset_listeners(
            DISPATCH_ON_TOOL_CALL_OUTPUT_USED,
            self._link_tracker.on_tool_call_output_used,
        )

        core.reset_listeners(DISPATCH_ON_GUARDRAIL_SPAN_START, self._link_tracker.on_guardrail_span_start)
        core.reset_listeners(DISPATCH_ON_LLM_SPAN_FINISH, self._link_tracker.on_llm_span_finish)
        core.reset_listeners(
            DISPATCH_ON_OPENAI_AGENT_SPAN_FINISH,
            self._link_tracker.on_openai_agent_span_finish,
        )

        forksafe.unregister(self._child_after_fork)

    @classmethod
    @_serialized
    def enable(
        cls,
        ml_app: Optional[str] = None,
        integrations_enabled: bool = True,
        agentless_enabled: Optional[bool] = None,
        instrumented_proxy_urls: Optional[set[str]] = None,
        site: Optional[str] = None,
        api_key: Optional[str] = None,
        app_key: Optional[str] = None,
        project_name: Optional[str] = None,
        env: Optional[str] = None,
        service: Optional[str] = None,
        span_processor: Optional[Callable[[LLMObsSpan], Optional[LLMObsSpan]]] = None,
        sample_rate: Optional[float] = None,
        agent_service: Optional[str] = None,
        defer_span_processing: bool = False,
        _tracer: Optional[Tracer] = None,
        _auto: bool = False,
    ) -> None:
        """
        Enable LLM Observability tracing.

        :param str ml_app: Deprecated. Use ``agent_service`` instead.
        :param str agent_service: The name of your agent service. Takes precedence over ``ml_app`` and
                                  ``service``, in that order.
        :param bool integrations_enabled: set to `true` to enable LLM integrations.
        :param bool agentless_enabled: set to `true` to disable sending data that requires a Datadog Agent.
        :param set[str] instrumented_proxy_urls: A set of instrumented proxy URLs to help detect when to emit LLM spans.
        :param str site: Your datadog site.
        :param str api_key: Your datadog api key.
        :param str app_key: Your datadog application key.
        :param str project_name: Your project name used for experiments.
        :param str env: Your environment name.
        :param str service: Your service name.
        :param Callable[[LLMObsSpan], Optional[LLMObsSpan]] span_processor: A function that takes an LLMObsSpan and
            returns an LLMObsSpan or None. If None is returned, the span will be omitted and not sent to LLMObs.
        :param float sample_rate: The proportion of LLMObs traces to sample, between 0.0 and 1.0 (inclusive).
            Takes precedence over the DD_LLMOBS_SAMPLE_RATE environment variable. Defaults to that env var, or 1.0
            (sample everything) if neither is set or within the valid range.
        :param bool defer_span_processing: set to `True` to run ``span_processor`` and finish each span event
            on a background thread instead of in the thread that finishes the span, for a processor too slow to
            run there (an event loop, for instance). The processor runs in a copy of the context the span
            finished in, on one span at a time, in the order the spans finished. Events are then sent to
            LLM Observability directly rather than with the APM trace.
        """
        if cls.enabled:
            log.debug("%s already enabled", cls.__name__)
            return

        cls._warn_if_litellm_was_imported()

        if _env.get("DD_LLMOBS_ENABLED") and not asbool(_env.get("DD_LLMOBS_ENABLED")):
            log.debug("LLMObs.enable() called when DD_LLMOBS_ENABLED is set to false or 0, not starting LLMObs service")
            return
        # grab required values for LLMObs
        config._dd_site = site or config._dd_site
        config._dd_api_key = api_key or config._dd_api_key
        cls._app_key = app_key or cls._app_key
        if api_key or app_key:
            # Invalidate any prompt manager cached by a read path (e.g. get_prompt)
            # before credentials were configured, so it rebuilds with the new keys.
            with cls._prompt_manager_lock:
                cls._prompt_manager = None
        cls._project_name = project_name or cls._project_name or DEFAULT_PROJECT_NAME
        cls._git_repository_url, cls._git_commit_sha = resolve_llmobs_git_metadata()
        config.env = env or config.env
        config.service = service or config.service
        config._llmobs_ml_app = _resolve_agent_service(agent_service, ml_app) or config._llmobs_ml_app
        config._llmobs_instrumented_proxy_urls = instrumented_proxy_urls or config._llmobs_instrumented_proxy_urls
        # Validate and fallback sample rates (inline arg --> env var --> 1.0)
        if sample_rate is not None and 0.0 <= sample_rate <= 1.0:
            config._llmobs_sample_rate = sample_rate
        else:
            if sample_rate is not None:
                log.warning(
                    "Invalid LLMObs sample rate argument (%r outside valid range [0.0, 1.0]); ignoring it.",
                    sample_rate,
                )
            if not 0.0 <= config._llmobs_sample_rate <= 1.0:
                log.warning(
                    "Invalid LLMObs sample rate (%r outside valid range [0.0, 1.0]). Falling back to 1.0.",
                    config._llmobs_sample_rate,
                )
                config._llmobs_sample_rate = 1.0

        error = None
        start_ns = time.time_ns()
        try:
            config._llmobs_agentless_enabled = should_use_agentless(
                user_defined_agentless_enabled=(
                    agentless_enabled if agentless_enabled is not None else config._llmobs_agentless_enabled
                )
            )

            if config._llmobs_agentless_enabled:
                # validate required values for agentless LLMObs
                if not config._dd_api_key:
                    error = "missing_api_key"
                    raise ValueError(
                        "DD_API_KEY is required for sending LLMObs data when agentless mode is enabled. "
                        "Ensure this configuration is set before running your application."
                    )
                if not config._dd_site:
                    error = "missing_site"
                    raise ValueError(
                        "DD_SITE is required for sending LLMObs data when agentless mode is enabled. "
                        "Ensure this configuration is set before running your application."
                    )

                # Since the API key can be set programmatically and TelemetryWriter is already initialized by now,
                # we need to force telemetry to use agentless configuration
                telemetry_writer.enable_agentless_client(True)
                # Remote configuration resolved its own agentless state from the environment at
                # import time, so it is still pointed at an agent that may not be there. Send it
                # to the intake as well, on the key validated just above.
                remoteconfig_poller.switch_to_agentless()

            if integrations_enabled:
                cls._patch_integrations()

            # override the default _instance with a new tracer
            cls._instance = cls(
                tracer=_tracer, span_processor=span_processor, defer_span_processing=defer_span_processing
            )

            cls.enabled = True
            # Align config._llmobs_enabled with effective state for user-initiated calls.
            # When _auto=True, the caller (RC handler, env-var auto-start) has already
            # written the appropriate source; stamping "code" would mask it on precedence.
            if not _auto:
                config._llmobs_enabled = True
            # must run after config._llmobs_enabled is set so the reconciliation
            # helper sees the correct state.
            if cls._instance._export_mode == LLMObsExportMode.APM_AGENTLESS:
                cls._instance._apm_writer_switched_to_agentless = (
                    cls._instance.tracer._span_aggregator.configure_agentless_writer(enable=True)
                )
            else:
                # Recreate the APM writer at v0.4; v0.5 strips meta_struct.
                cls._instance.tracer._span_aggregator.reset(llmobs_enabled=True, reset_buffer=False)
            cls._instance.tracer._span_aggregator.llmobs_processor = LLMObsProcessor(
                cls._instance._llmobs_span_writer,
                cls._instance.tracer,
                sampling_resolver=cls._instance._sampling_resolver,
            )
            cls._instance.start()
            LLM_SUBSCRIBERS.register()

            core.on("aws_sdk_bedrock_runtime.bidirectional_stream", cls._instance._on_bidirectional_stream)

            # Register hooks for span events
            core.on("trace.span_start", cls._instance._on_span_start)
            core.on("trace.span_finish", cls._instance._on_span_finish)
            core.on("http.span_inject", cls._inject_llmobs_context)
            core.on(
                "http.activate_distributed_headers",
                cls._activate_llmobs_distributed_context,
            )
            core.on("elevenlabs.conversation.start", create_conversation_state, "state")
            core.on("threading.submit", cls._instance._on_threading_submit, "llmobs_ctx")
            core.on("threading.execution", cls._instance._on_threading_execution)
            core.on("asyncio.create_task", cls._instance._on_asyncio_create_task)
            core.on("asyncio.execute_task", cls._instance._on_asyncio_execute_task)

            core.on(
                DISPATCH_ON_LLM_TOOL_CHOICE,
                cls._instance._link_tracker.on_llm_tool_choice,
            )
            core.on(DISPATCH_ON_TOOL_CALL, cls._instance._link_tracker.on_tool_call)
            core.on(
                DISPATCH_ON_TOOL_CALL_OUTPUT_USED,
                cls._instance._link_tracker.on_tool_call_output_used,
            )

            core.on(
                DISPATCH_ON_GUARDRAIL_SPAN_START,
                cls._instance._link_tracker.on_guardrail_span_start,
            )
            core.on(
                DISPATCH_ON_LLM_SPAN_FINISH,
                cls._instance._link_tracker.on_llm_span_finish,
            )
            core.on(
                DISPATCH_ON_OPENAI_AGENT_SPAN_FINISH,
                cls._instance._link_tracker.on_openai_agent_span_finish,
            )

            atexit.register(cls.disable)
            telemetry_writer.product_activated(TELEMETRY_APM_PRODUCT.LLMOBS, True)

            log.debug(
                "%s enabled; instrumented_proxy_urls: %s",
                cls.__name__,
                config._llmobs_instrumented_proxy_urls,
            )

            llmobs_info = {
                "llmobs_enabled": cls.enabled,
                "llmobs_ml_app": config._llmobs_ml_app,
                "integrations_enabled": integrations_enabled,
                "llmobs_agentless_enabled": config._llmobs_agentless_enabled,
            }
            log.debug("LLMObs configurations: %s", llmobs_info)

        finally:
            telemetry.record_llmobs_enabled(
                error,
                config._llmobs_agentless_enabled,
                config._dd_site,
                start_ns,
                _auto,
                config._llmobs_instrumented_proxy_urls,
                config._llmobs_ml_app,
                config._llmobs_sample_rate,
            )

    @staticmethod
    def _warn_if_litellm_was_imported() -> None:
        if "litellm" in sys.modules:
            import litellm

            if not getattr(litellm, "_datadog_patch", False):
                log.warning(
                    "LLMObs.enable() called after litellm was imported but before it was patched. "
                    "This may cause tracing issues if you are importing patched methods like 'litellm.completion' "
                    "directly. To ensure proper tracing, either run your application with ddtrace-run, "
                    "call ddtrace.patch_all() before importing litellm, or "
                    "enable LLMObs before importing other modules."
                )

    def _on_asyncio_create_task(self, task_data: dict[str, Any]) -> None:
        """Propagates llmobs active trace context across asyncio tasks."""
        task_data["llmobs_ctx"] = self._current_trace_context()

    def _on_asyncio_execute_task(self, task_data: dict[str, Any]) -> None:
        """Activates llmobs active trace context across asyncio task execution."""
        llmobs_ctx = task_data.get("llmobs_ctx")
        if llmobs_ctx is not None:
            self._llmobs_context_provider.activate(llmobs_ctx)

    @classmethod
    def publish_evaluator(
        cls,
        evaluator: BaseEvaluator,
        ml_app: Optional[str] = None,
        eval_name: Optional[str] = None,
        variable_mapping: Optional[dict[str, str]] = None,
        agent_service: Optional[str] = None,
    ) -> dict[str, str]:
        """
        Publish a custom evaluator configuration.

        :param BaseEvaluator evaluator: The evaluator to publish.
        :param str ml_app: Deprecated. Use ``agent_service`` instead. Required if ``agent_service`` is not provided.
        :param str eval_name: The name to use for the published evaluator. Defaults to the evaluator name.
        :param dict variable_mapping: A mapping from evaluator variables to span fields.
        :param str agent_service: The agent service for this evaluator. Required if ``ml_app`` is not provided.
        :returns: A dictionary containing the evaluator configuration UI URL.
        """
        if not cls._instance or not cls._instance.enabled:
            raise ValueError("LLMObs is not enabled. Ensure LLM Observability is enabled via `LLMObs.enable(...)`")

        resolved_agent_service = _resolve_agent_service(agent_service, ml_app)
        if not isinstance(resolved_agent_service, str) or not resolved_agent_service.strip():
            raise ValueError("`agent_service` must be provided as a non-empty string.")
        ml_app = resolved_agent_service.strip()
        evaluation_payload = evaluator._build_publish_payload(
            ml_app=ml_app, eval_name=eval_name, variable_mapping=variable_mapping
        )

        cls._instance._dne_client.publish_custom_evaluator(evaluation_payload)

        base_url = _get_base_url()
        query = urllib.parse.urlencode({"evalName": evaluation_payload["eval_name"], "applicationName": ml_app})
        return {"ui_url": f"{base_url}/llm/evaluations/custom?{query}"}

    @classmethod
    def pull_dataset(
        cls,
        dataset_name: str,
        project_name: Optional[str] = None,
        version: Optional[int] = None,
        tags: Optional[list[str]] = None,
    ) -> Dataset:
        if tags is not None and not isinstance(tags, list):
            raise ValueError(
                "tags must be a list of strings in the format of tag key value pairs. "
                'Example: tags=["key1:value1", "key2:value2"]'
            )
        ds = cls._instance._dne_client.dataset_get_with_records(
            dataset_name, (project_name or cls._project_name), version, tags
        )
        return ds

    @classmethod
    def pull_experiment(cls, experiment_id: str) -> SyncExperiment:
        """Fetch a previously-run experiment by ID and return a ``SyncExperiment`` whose ``.result`` is populated.

        The returned object has no task or dataset attached. Call ``rerun_evaluators()`` on it to
        re-score the stored results with new or updated evaluators without re-executing the original task.
        Calling ``run()`` on the returned object will raise because task and dataset are required for that.

        :param experiment_id: UUID of an experiment that has already been run.
        :raises ValueError: if LLMObs is not enabled or the backend call fails.
        """
        if cls._instance is None or not cls.enabled:
            raise ValueError("LLMObs is not enabled. Enable LLMObs before calling pull_experiment().")
        if not experiment_id:
            raise ValueError("experiment_id is required.")

        experiment_meta = cls._instance._dne_client.experiment_get(str(experiment_id))

        raw = cls._instance._dne_client.experiment_events_get(experiment_id=str(experiment_id))
        result = _parse_experiment_result(raw)

        project_name = experiment_meta._project_name or cls._project_name or "default"
        dataset_id = experiment_meta._dataset._id if experiment_meta._dataset is not None else None

        inner_exp = Experiment(
            name=experiment_meta.name,
            task=None,
            dataset=None,
            evaluators=[],
            project_name=project_name,
            _llmobs_instance=cls._instance,
        )
        inner_exp._id = str(experiment_id)
        inner_exp._project_id = experiment_meta._project_id
        inner_exp._dataset_id = dataset_id
        if experiment_meta._dataset is not None:
            inner_exp._tags["dataset_name"] = experiment_meta._dataset.name
            inner_exp._dataset_version = experiment_meta._dataset._version

        return SyncExperiment(name=experiment_meta.name, _experiment=inner_exp, _result=result)

    @classmethod
    def list_experiments(
        cls,
        experiment_name: Optional[str] = None,
        metadata_filter: Optional[dict[str, Any]] = None,
        parent_experiment_ids: Optional[list[str]] = None,
        project_name: Optional[str] = None,
        page_limit: int = 100,
        max_results: Optional[int] = None,
    ) -> list[ExperimentSummary]:
        """List experiments, optionally filtered by name, metadata, or parent experiment.

        Each returned summary carries ``aggregate_data`` (average eval scores, error rates, token
        costs) and ``status``, which together support CI/CD gating: pick the most recent
        ``completed`` run for the baseline commit and compare it against the current one.

        :param experiment_name: Filter by logical experiment name.
        :param metadata_filter: Filter by metadata containment, e.g. ``{"tags": ["git.commit.sha:abc123"]}``.
            Experiments created by this SDK store only ``tags`` under metadata; ``git.commit.sha`` and
            ``git.repository_url`` tags are captured automatically at experiment creation.
        :param parent_experiment_ids: Filter by parent experiment UUID(s).
        :param project_name: Project to query (defaults to the configured project).
        :param page_limit: Page size for backend requests (1–5000, default: 100).
        :param max_results: Stop after collecting this many experiments; must be at least 1.
            ``None`` (default) fetches every page; since results are ordered newest first, pass e.g.
            ``max_results=20`` to look at only recent runs instead of walking the project's whole
            experiment history.
        :return: List of :class:`ExperimentSummary` dicts ordered by creation time descending.
        :raises ValueError: If LLMObs is not enabled, ``max_results`` is less than 1, the project
            cannot be resolved, or the backend request fails.
        """
        if cls._instance is None or not cls.enabled:
            raise ValueError("LLMObs is not enabled. Enable LLMObs before calling list_experiments().")
        # Pass None for the default project so the client can serve it from its cached
        # _default_project instead of issuing a create-or-get request on every call.
        try:
            project = cls._instance._dne_client.project_create_or_get(project_name or None)
        except Exception as e:
            # Listing without a project_id would silently widen the query to every project in the
            # org, which a CI/CD comparison would then read as the baseline. Fail instead.
            raise ValueError(
                f"Failed to resolve project {project_name or cls._project_name!r} for list_experiments()"
            ) from e
        project_id = project.get("_id")
        if not project_id:
            raise ValueError(
                f"Got no project ID for project {project_name or cls._project_name!r} in list_experiments()"
            )
        return cls._instance._dne_client.experiment_list(
            experiment_name=experiment_name,
            metadata_filter=metadata_filter,
            parent_experiment_ids=parent_experiment_ids,
            project_id=project_id,
            page_limit=page_limit,
            max_results=max_results,
        )

    @classmethod
    def create_dataset(
        cls,
        dataset_name: str,
        project_name: Optional[str] = None,
        description: str = "",
        records: Optional[list[DatasetRecordNew]] = None,
        bulk_upload: bool = False,
        deduplicate: bool = True,
    ) -> Dataset:
        """Creates a Dataset to run Experiments on.

        :param dataset_name: The name of the dataset.
        :param project_name: The name of the project to save the dataset to.
        :param description: The description of the dataset.
        :param records: Optional records to initialize the dataset with.
        :param deduplicate:
            Whether to deduplicate the records or not. If bulk_upload is True, deduplication occurs
            within the uploaded data, not existing data already stored on the sever.
        :param bulk_upload:
            - True:
                Uploads all records in a single request. This method does not support deduplication
                against existing data and is best suited for initial uploads.
            - False:
                Splits the data into batches and uploads them individually. This method supports
                deduplication against existing records but does not provide transactional guarantees
                when the same dataset is modified concurrently by multiple clients.
        """
        if records is None:
            records = []
        ds = cls._instance._dne_client.dataset_create(dataset_name, project_name, description)

        if len(records) > 0:
            if bulk_upload:
                for record in records:
                    ds.append(record)
                ds.push(deduplicate=deduplicate, bulk_upload=True)
            else:
                num_batches = math.ceil(len(safe_json(records)) / ds.BATCH_UPDATE_THRESHOLD)
                batch_size = math.ceil(len(records) / num_batches)
                batch_size = min(batch_size, ds.BATCH_UPDATE_MAX_RECORDS)
                log.debug(
                    "batched upload num_batches :%d, batch_size: %d",
                    num_batches,
                    batch_size,
                )
                create_new_version = True  # whether the server should attempt to bump the data version or not
                for record_batch in _batched(records, batch_size):
                    for record in record_batch:
                        ds.append(record)
                    data_changed = ds._push(
                        deduplicate=deduplicate,
                        create_new_version=create_new_version,
                        bulk_upload=False,
                    )
                    if data_changed:
                        # Since we are batching a single upload, we should only bump the version at most once
                        create_new_version = False

        return ds

    @classmethod
    def create_dataset_from_csv(
        cls,
        csv_path: str,
        dataset_name: str,
        input_data_columns: list[str],
        expected_output_columns: Optional[list[str]] = None,
        metadata_columns: Optional[list[str]] = None,
        csv_delimiter: str = ",",
        description: str = "",
        project_name: Optional[str] = None,
        deduplicate: bool = True,
        id_column: Optional[str] = None,
    ) -> Dataset:
        if expected_output_columns is None:
            expected_output_columns = []
        if metadata_columns is None:
            metadata_columns = []

        # Store the original field size limit to restore it later
        original_field_size_limit = csv.field_size_limit()

        csv.field_size_limit(EXPERIMENT_CSV_FIELD_MAX_SIZE)  # 10mb

        records = []
        try:
            with open(csv_path) as csvfile:
                content = csvfile.readline().strip()
                if not content:
                    raise ValueError("CSV file appears to be empty or header is missing.")

                csvfile.seek(0)

                rows = csv.DictReader(csvfile, delimiter=csv_delimiter)

                if rows.fieldnames is None:
                    raise ValueError("CSV file appears to be empty or header is missing.")

                header_columns = rows.fieldnames
                missing_input_columns = [col for col in input_data_columns if col not in header_columns]
                missing_output_columns = [col for col in expected_output_columns if col not in header_columns]
                missing_metadata_columns = [col for col in metadata_columns if col not in metadata_columns]

                if any(col not in header_columns for col in input_data_columns):
                    raise ValueError(f"Input columns not found in CSV header: {missing_input_columns}")
                if any(col not in header_columns for col in expected_output_columns):
                    raise ValueError(f"Expected output columns not found in CSV header: {missing_output_columns}")
                if any(col not in header_columns for col in metadata_columns):
                    raise ValueError(f"Metadata columns not found in CSV header: {missing_metadata_columns}")
                if id_column and id_column not in header_columns:
                    raise ValueError(f"ID column '{id_column}' not found in CSV header")

                for row in rows:
                    record: DatasetRecordNew = {
                        "input_data": {col: row[col] for col in input_data_columns},
                        "expected_output": {col: row[col] for col in expected_output_columns},
                        "metadata": {col: row[col] for col in metadata_columns},
                        "tags": [],
                    }
                    if id_column:
                        record["id"] = row[id_column]
                    records.append(record)

        finally:
            # Always restore the original field size limit
            csv.field_size_limit(original_field_size_limit)

        ds = cls._instance._dne_client.dataset_create(dataset_name, project_name, description)
        for r in records:
            ds.append(r)
        if len(ds) > 0:
            cls._instance._dne_client.dataset_bulk_upload(ds._id, ds._records, deduplicate=deduplicate)
        return ds

    @classmethod
    def _delete_dataset(cls, dataset_id: str) -> None:
        return cls._instance._dne_client.dataset_delete(dataset_id)

    @classmethod
    def _prompt_optimization(
        cls,
        name: str,
        task: Callable[[JSONType, Optional[ConfigType]], JSONType],
        optimization_task: Callable[[str, str, ConfigType], str],
        dataset: Dataset,
        evaluators: Sequence[EvaluatorType],
        summary_evaluators: Sequence[SummaryEvaluatorType],
        labelization_function: Optional[Callable[[dict[str, Any]], str]],
        compute_score: Callable[[dict[str, dict[str, Any]]], float],
        config: ConfigType,
        project_name: Optional[str] = None,
        tags: Optional[dict[str, str]] = None,
        max_iterations: int = 5,
        stopping_condition: Optional[Callable[[dict[str, dict[str, Any]]], bool]] = None,
        dataset_split: Union[bool, tuple[float, ...]] = False,
        test_dataset: Optional[str] = None,
    ) -> PromptOptimization:
        """Initialize a PromptOptimization to iteratively improve prompts using experiments.

        PromptOptimization runs a baseline experiment with an initial prompt, then uses an
        optimization task to iteratively suggest improvements based on evaluation results.

        :param name: The name of the prompt optimization run.
        :param task: The task function to execute on the dataset. Must accept parameters ``input_data``
                     (dict with input data for the task) and ``config`` (configuration dictionary).
                     Should return the task output as a JSON-serializable value.
        :param optimization_task: Function that calls an LLM to generate improved prompts.
                                  Must accept parameters ``system_prompt`` (str), ``user_prompt`` (str),
                                  and ``config`` (dict). Should return the new prompt (str).
                                  The system_prompt contains optimization instructions
                                  loaded from template, and user_prompt contains the current prompt with
                                  evaluation examples.
        :param dataset: The dataset to run experiments on, created with ``LLMObs.create_dataset()``
                       or ``LLMObs.pull_dataset()``.
        :param evaluators: A list of evaluators to measure task performance. Can be either
                          class-based evaluators (inheriting from BaseEvaluator) or function-based
                          evaluators that accept (input_data, output_data, expected_output) parameters.
                          Should return a JSON-serializable value or an EvaluatorResult with the evaluation results.
        :param summary_evaluators: list of summary evaluators (REQUIRED). Can be either
                                   class-based evaluators (inheriting from BaseSummaryEvaluator) or function-based
                                   evaluators that accept (inputs: list, outputs: list, expected_outputs: list,
                                   evaluations: dict) and return aggregated metrics.
        :param labelization_function: Function to generate labels from individual experiment results (REQUIRED).
                                     Takes an individual result dict (containing "evaluations" key) and returns
                                     a string label. Used to categorize examples shown to the optimization LLM.
                                     Example: ``lambda r: "Very good" if r["evaluations"]["score"] >= 0.8 else "Bad"``
        :param compute_score: Function to compute the score for each iteration (REQUIRED).
                             Takes summary_evaluations dict from the experiment result and returns a float score.
                             Used to determine which iteration performed best.
        :param config: Configuration dictionary for the optimization. Must contain:
                      - ``prompt`` (mandatory): Initial prompt template
                      - ``model_name`` (optional): Model to use for task execution
                      - ``evaluation_output_format`` (optional): the output format wanted
                      - ``runs`` (optional): The number of times to run the experiment, or, run the task for every
                                             dataset record the defined number of times.
                      Additional config values are passed through to the task function.
        :param project_name: The name of the project to organize optimization runs. Defaults to the
                            project name set in ``LLMObs.enable()``.
        :param tags: A dictionary of string key-value tag pairs to associate with the optimization.
        :param max_iterations: Maximum number of optimization iterations to run. Default is 5.
        :param stopping_condition: Optional function to determine when to stop optimization early.
                                   Takes summary_evaluations dict from the experiment result and returns True if
                                   optimization should stop.
        :param dataset_split: Controls dataset splitting. Accepts:
            - ``False`` (default): No splitting, use full dataset for everything.
            - ``True``: Split with default ratios (60/20/20 without test_dataset, 80/20 with).
            - ``(train, valid, test)`` tuple: Custom 3-way split ratios. Must sum to 1.0.
              Cannot be combined with ``test_dataset``.
            - ``(train, valid)`` tuple: Custom 2-way split ratios. Must sum to 1.0.
              Requires ``test_dataset`` for the test set.
        :param test_dataset: Optional name of a separate test dataset. When provided, the dataset is
                            pulled automatically, the main dataset is split into train/valid (80/20),
                            and the test dataset is used for the final unbiased score.
                            Implicitly enables dataset splitting.
        :return: PromptOptimization object. Call ``.run()`` to execute the optimization.
        :raises TypeError: If task, optimization_task, evaluators, or dataset have incorrect types
                          or signatures.
        :raises ValueError: If config is missing required keys.

        Example::

            def my_task(input_data, config):
                prompt = config["prompt"]
                question = input_data["question"]
                # Use prompt and question to generate answer
                return {"answer": generate_answer(prompt, question)}

            def optimization_task(system_prompt, user_prompt, config):
                # Call LLM to analyze results and generate improved prompt
                import openai
                client = openai.OpenAI(api_key="your-api-key")
                response = client.chat.completions.create(
                    model="gpt-4",
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    response_format={"type": "json_object"},
                )
                new_prompt = json.loads(response.choices[0].message.content)["new_prompt"]
                return new_prompt

            def accuracy_evaluator(input_data, output_data, expected_output):
                is_correct = output_data["answer"] == expected_output["answer"]
                return "correct" if is_correct else "incorrect"

            def summary_evaluator(inputs, outputs, expected_outputs, evaluations):
                correct_count = sum(1 for e in evaluations if e == "correct")
                return {"accuracy": correct_count / len(evaluations)}

            def compute_score(summary_evaluations):
                return summary_evaluations["summary_evaluator"]["value"]["accuracy"]

            def labelization_function(individual_result):
                eval_value = individual_result["evaluations"]["accuracy_evaluator"]["value"]
                return "Correct answer" if eval_value == "correct" else "Incorrect answer"

            dataset = LLMObs.create_dataset(name="qa_pairs", ...)
            opt = LLMObs._prompt_optimization(
                name="optimize_qa",
                task=my_task,
                optimization_task=optimization_task,
                dataset=dataset,
                evaluators=[accuracy_evaluator],
                labelization_function=labelization_function,
                compute_score=compute_score,
                summary_evaluators=[summary_evaluator],
                config={
                    "prompt": "Answer the question: {question}",
                    "model_name": "gpt-3.5-turbo",
                    "runs": 10
                }
            )
            results = opt.run()
        """
        validate_task(task)
        validate_optimization_task(optimization_task)
        validate_dataset(dataset)
        validate_test_dataset(test_dataset)
        validate_dataset_split(dataset_split, test_dataset)
        validate_evaluators(evaluators)

        pulled_test_dataset = None
        if test_dataset is not None:
            pulled_test_dataset = cls.pull_dataset(dataset_name=test_dataset, project_name=project_name)

        return PromptOptimization(
            name=name,
            task=task,
            optimization_task=optimization_task,
            dataset=dataset,
            evaluators=evaluators,
            project_name=project_name or cls._project_name,
            config=config,
            summary_evaluators=summary_evaluators,
            compute_score=compute_score,
            labelization_function=labelization_function,
            _llmobs_instance=cls._instance,
            tags=tags,
            max_iterations=max_iterations,
            stopping_condition=stopping_condition,
            dataset_split=dataset_split,
            test_dataset=pulled_test_dataset,
        )

    @classmethod
    def experiment(
        cls,
        name: str,
        task: TaskType,
        dataset: Dataset,
        evaluators: Sequence[EvaluatorType],
        description: str = "",
        project_name: Optional[str] = None,
        tags: Optional[dict[str, str]] = None,
        config: Optional[ConfigType] = None,
        summary_evaluators: Optional[Sequence[SummaryEvaluatorType]] = None,
        runs: Optional[int] = 1,
    ) -> SyncExperiment:
        """Initializes an Experiment to run a task on a Dataset and evaluators.

        :param name: The name of the experiment.
        :param task: The task function to run. Must accept parameters ``input_data`` and ``config``.
        :param dataset: The dataset to run the experiment on, created with LLMObs.pull/create_dataset().
        :param evaluators: A list of evaluator functions or BaseEvaluator instances to evaluate the task output.
                           Function-based evaluators must accept parameters ``input_data``, ``output_data``,
                           and ``expected_output``.
                           Class-based evaluators must inherit from BaseEvaluator and implement the evaluate method.
        :param project_name: The name of the project to save the experiment to.
        :param description: A description of the experiment.
        :param tags: A dictionary of string key-value tag pairs to associate with the experiment.
        :param config: A configuration dictionary describing the experiment.
        :param summary_evaluators: A list of summary evaluator functions or BaseSummaryEvaluator instances to evaluate
                                   the task results and evaluations to produce a single value.
                                   Function-based summary evaluators must accept parameters ``inputs``, ``outputs``,
                                   ``expected_outputs``, ``evaluators_results``.
                                   Class-based summary evaluators must inherit from BaseSummaryEvaluator and implement
                                   the evaluate method which receives a SummaryEvaluatorContext.
        :param runs: The number of times to run the experiment, or, run the task for every dataset record the defined
                     number of times.
        """
        _validate_task_signature(task, is_async=False)
        if not isinstance(dataset, Dataset):
            raise TypeError("Dataset must be an LLMObs Dataset object.")
        if not evaluators:
            raise TypeError("Evaluators must be a list of callable functions or BaseEvaluator instances.")
        evaluators_list = list(evaluators)
        eval_names: dict[str, int] = {}
        for idx, evaluator in enumerate(evaluators_list):
            _validate_evaluator_signature(evaluator, is_async=False)
            if _is_deep_eval_evaluator(evaluator):
                evaluators_list[idx] = _deep_eval_evaluator_wrapper(evaluator)
                continue
            if _is_pydantic_evaluator(evaluator):
                duration = 0
                eval_name_count = 1
                current_span = cls._instance._current_span()
                if current_span is not None and current_span.duration_ns is not None:
                    duration = current_span.duration_ns
                eval_name = cast(Any, evaluator).get_default_evaluation_name()
                if eval_name in eval_names:
                    eval_name_count = eval_names[eval_name]
                evaluators_list[idx] = _pydantic_evaluator_wrapper(evaluator, duration, eval_name_count)
                eval_names[eval_name] = eval_name_count + 1

                continue
        if summary_evaluators and not all(
            callable(summary_evaluator)
            or isinstance(summary_evaluator, BaseSummaryEvaluator)
            or _is_pydantic_report_evaluator(summary_evaluator)
            for summary_evaluator in summary_evaluators
        ):
            raise TypeError(
                "Summary evaluators must be a list of callable functions or BaseSummaryEvaluator instances."
            )
        summary_evaluators_list: Optional[list[SummaryEvaluatorType]] = None
        if summary_evaluators is not None:
            summary_evaluators_list = list(summary_evaluators)
            for idx, summary_evaluator in enumerate(summary_evaluators_list):
                if _is_pydantic_report_evaluator(summary_evaluator):
                    summary_evaluators_list[idx] = _pydantic_report_evaluator_wrapper(summary_evaluator)
                    continue
                _validate_summary_evaluator_signature(summary_evaluator, is_async=False)
        return SyncExperiment(
            name,
            task,
            dataset,
            evaluators_list,
            project_name=project_name or cls._project_name,
            tags=tags,
            description=description,
            config=config,
            _llmobs_instance=cls._instance,
            summary_evaluators=summary_evaluators_list,
            runs=runs,
        )

    @classmethod
    def async_experiment(
        cls,
        name: str,
        task: AsyncTaskType,
        dataset: Dataset,
        evaluators: Sequence[Union[EvaluatorType, AsyncEvaluatorType]],
        description: str = "",
        project_name: Optional[str] = None,
        tags: Optional[dict[str, str]] = None,
        config: Optional[ConfigType] = None,
        summary_evaluators: Optional[Sequence[Union[SummaryEvaluatorType, AsyncSummaryEvaluatorType]]] = None,
        runs: Optional[int] = 1,
    ) -> Experiment:
        """Initializes an Experiment to run an async task on a Dataset with evaluators.

        This is the async version of experiment() that supports async tasks, evaluators, and summary evaluators.
        Sync evaluators are also supported and will be run via asyncio.to_thread().

        :param name: The name of the experiment.
        :param task: The async task function to run. Must be an async function accepting parameters
                     ``input_data`` and ``config``.
        :param dataset: The dataset to run the experiment on, created with LLMObs.pull/create_dataset().
        :param evaluators: A list of evaluator functions or BaseEvaluator/BaseAsyncEvaluator instances.
                           Supports both sync and async evaluators. Sync evaluators will be run in a thread pool.
                           Function-based evaluators must accept parameters ``input_data``, ``output_data``,
                           and ``expected_output``.
                           Class-based evaluators must inherit from BaseEvaluator or BaseAsyncEvaluator
                           and implement the evaluate method.
        :param project_name: The name of the project to save the experiment to.
        :param description: A description of the experiment.
        :param tags: A dictionary of string key-value tag pairs to associate with the experiment.
        :param config: A configuration dictionary describing the experiment.
        :param summary_evaluators: A list of summary evaluator functions or BaseSummaryEvaluator/
                                   BaseAsyncSummaryEvaluator instances. Supports both sync and async.
                                   Function-based summary evaluators must accept parameters ``inputs``, ``outputs``,
                                   ``expected_outputs``, ``evaluators_results``.
                                   Class-based summary evaluators must inherit from BaseSummaryEvaluator or
                                   BaseAsyncSummaryEvaluator and implement the evaluate method.
        :param runs: The number of times to run the experiment.
        """
        _validate_task_signature(task, is_async=True)
        if not isinstance(dataset, Dataset):
            raise TypeError("Dataset must be an LLMObs Dataset object.")
        if not evaluators:
            raise TypeError(
                "Evaluators must be a list of callable functions, BaseEvaluator, or BaseAsyncEvaluator instances."
            )
        evaluators_list = list(evaluators)
        eval_names: dict[str, int] = {}
        for idx, evaluator in enumerate(evaluators_list):
            _validate_evaluator_signature(evaluator, is_async=True)
            if _is_deep_eval_evaluator(evaluator):
                evaluators_list[idx] = _deep_eval_async_evaluator_wrapper(evaluator)
                continue
            if _is_pydantic_evaluator(evaluator):
                duration = 0
                eval_name_count = 1
                current_span = cls._instance._current_span()
                if current_span is not None and current_span.duration_ns is not None:
                    duration = current_span.duration_ns
                eval_name = cast(Any, evaluator).get_default_evaluation_name()
                if eval_name in eval_names:
                    eval_name_count = eval_names[eval_name]
                evaluators_list[idx] = _pydantic_async_evaluator_wrapper(evaluator, duration, eval_name_count)
                eval_names[eval_name] = eval_name_count + 1
                continue
        if summary_evaluators and not all(
            callable(summary_evaluator)
            or isinstance(summary_evaluator, (BaseSummaryEvaluator, BaseAsyncSummaryEvaluator))
            or _is_pydantic_report_evaluator(summary_evaluator)
            for summary_evaluator in summary_evaluators
        ):
            raise TypeError(
                "Summary evaluators must be a list of callable functions or BaseSummaryEvaluator instances."
            )
        summary_evaluators_list: Optional[list[Union[SummaryEvaluatorType, AsyncSummaryEvaluatorType]]] = None
        if summary_evaluators is not None:
            summary_evaluators_list = list(summary_evaluators)
            for idx, summary_evaluator in enumerate(summary_evaluators_list):
                if _is_pydantic_report_evaluator(summary_evaluator):
                    summary_evaluators_list[idx] = _pydantic_async_report_evaluator_wrapper(summary_evaluator)
                    continue
                _validate_summary_evaluator_signature(summary_evaluator, is_async=True)
        return Experiment(
            name,
            task,
            dataset,
            evaluators_list,
            project_name=project_name or cls._project_name,
            tags=tags,
            description=description,
            config=config,
            _llmobs_instance=cls._instance,
            summary_evaluators=summary_evaluators_list,
            runs=runs,
        )

    @classmethod
    def _distributed_experiment(
        cls,
        name: str,
        dataset: Dataset,
        description: str = "",
        project_name: Optional[str] = None,
        tags: Optional[dict[str, str]] = None,
        config: Optional[ConfigType] = None,
        runs: Optional[int] = 1,
    ) -> Experiment:
        experiment = Experiment(
            name,
            Experiment._NO_OP_TASK,
            dataset,
            [],
            project_name=project_name or cls._project_name,
            tags=tags,
            description=description,
            config=config,
            _llmobs_instance=cls._instance,
            runs=runs,
            is_distributed=True,
        )
        experiment._setup_experiment(
            "LLMObs is not enabled. Ensure LLM Observability is enabled via `LLMObs.enable(...)`",
            ensure_unique=False,
        )
        return experiment

    @classmethod
    def _run_for_experiment(
        cls,
        experiment_id: str,
        task: Callable[[JSONType, Optional[ConfigType]], JSONType],
        dataset_records: list[DatasetRecord],
        evaluators: Sequence[Union[EvaluatorType, AsyncEvaluatorType]],
        jobs: int = 1,
        raise_errors: bool = False,
        run_iteration: Optional[int] = 0,
        tags: Optional[dict[str, str]] = None,
    ) -> tuple[Experiment, ExperimentResult]:
        if not cls._instance or not cls._instance.enabled:
            raise ValueError("LLMObs is not enabled. Ensure LLM Observability is enabled via `LLMObs.enable(...)`")
        experiment = cls._instance._dne_client.experiment_get(experiment_id)
        experiment._llmobs_instance = cls._instance
        if experiment._dataset is None:
            raise ValueError("Cannot run experiment: dataset is not available.")
        experiment._dataset._records = dataset_records
        experiment._task = task
        experiment._evaluators = evaluators

        coro = experiment._run_task_single_iteration(jobs, raise_errors, run_iteration)
        asyncio = get_asyncio()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            results = asyncio.run(coro)
        else:
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                results = pool.submit(asyncio.run, coro).result()
        return experiment, results

    @classmethod
    def register_processor(cls, processor: Optional[Callable[[LLMObsSpan], Optional[LLMObsSpan]]] = None) -> None:
        """Register a processor to be called on each LLMObs span.

        This can be used to modify the span before it is sent to LLMObs. For example, you can modify the input/output.
        You can also return None to omit the span entirely from being sent to LLMObs.

        To deregister the processor, call `register_processor(None)`.

        :param processor: A function that takes an LLMObsSpan and returns an LLMObsSpan or None.
                         If None is returned, the span will be omitted and not sent to LLMObs.
        """
        cls._instance._user_span_processor = processor

    @classmethod
    def _integration_is_enabled(cls, integration: str) -> bool:
        module_name = SUPPORTED_LLMOBS_INTEGRATIONS.get(
            integration, _INTEGRATIONS_W_PROPAGATION_SUPPORT.get(integration)
        )
        if module_name is None:
            return False
        return module_name in ddtrace._monkey._get_patched_modules()

    @classmethod
    @_serialized
    def disable(cls, _auto: bool = False) -> None:
        if not cls.enabled:
            log.debug("%s not enabled", cls.__name__)
            return
        log.debug("Disabling %s", cls.__name__)
        atexit.unregister(cls.disable)

        cls._instance.stop()
        if cls._instance._apm_writer_switched_to_agentless:
            cls._instance.tracer._span_aggregator.configure_agentless_writer(enable=False)
        cls._instance.tracer._span_aggregator.llmobs_processor = _NoopTraceProcessor()
        cls.enabled = False
        # Align config._llmobs_enabled with effective state for user-initiated calls.
        # When _auto=True, the caller (RC handler) has already written _rc_value;
        # stamping "code" here would mask env/code state when _rc_value later clears.
        if not _auto:
            config._llmobs_enabled = False
        cls._prompt_manager = None
        telemetry_writer.product_activated(TELEMETRY_APM_PRODUCT.LLMOBS, False)

        log.debug("%s disabled", cls.__name__)

    @classmethod
    @_serialized
    def _reconcile_enabled(cls) -> None:
        """Enable or disable LLMObs to match config._llmobs_enabled.

        Product start and the Remote Config handler both go through here. The check and the change
        happen under the lock, so neither can act on a value the other has already changed.
        """
        if config._llmobs_enabled and not cls.enabled:
            log.debug("Enabling LLMObs to match configuration (ml_app=%r)", config._llmobs_ml_app)
            cls.enable(ml_app=config._llmobs_ml_app, _auto=True)
        elif not config._llmobs_enabled and cls.enabled:
            log.debug("Disabling LLMObs to match configuration")
            cls.disable(_auto=True)

    @classmethod
    @contextmanager
    def routing_context(
        cls,
        dd_api_key: Optional[str] = None,
        dd_site: Optional[str] = None,
        targets: Optional[list[dict[str, Any]]] = None,
    ) -> Iterator[None]:
        """Send LLMObs data created in this context to other Datadog organizations.

        Pass ``dd_api_key`` to route to a single organization: spans and evaluation metrics
        created while the context is active go to that organization *instead of* the one this
        process is otherwise configured for.

        Only LLM Observability data is routed. APM spans, including the APM side of LLM
        Observability spans, are still sent to the organization this process is configured for.

        Pass ``targets`` to send the same data to several organizations (dual shipping), each
        entry being a dict with ``dd_api_key`` and an optional ``dd_site``.

        Routed data is sent directly to the LLM Observability intake even when the rest of the
        process submits through the Datadog Agent, because the Agent stamps its own API key on
        everything it forwards. The process must therefore be able to reach the intake.

        The context follows ``asyncio`` tasks, and follows work submitted to a
        ``ThreadPoolExecutor`` as long as the ``futures`` integration is patched, which it is by
        default. It does **not** follow a bare ``threading.Thread``, an executor the integration
        does not patch, or anything submitted with ``DD_TRACE_FUTURES_ENABLED=false``: in those
        cases the resulting span belongs to an unrelated trace with no link back to this context,
        so there is nothing to inherit from and it is sent to the default organization. Open the
        routing context inside the worker when using one of those.

        :param dd_api_key: API key of a single destination organization.
        :param dd_site: Site of that organization, for example ``datadoghq.eu``. Defaults to
                        the site the tracer is configured with.
        :param targets: List of destinations for dual shipping. Mutually exclusive with
                        dd_api_key.
        :raises ValueError: If neither or both forms are supplied, if targets is empty, or if
                            any destination is missing an API key.
        """
        context = build_routing_context(dd_api_key=dd_api_key, dd_site=dd_site, targets=targets)
        if _ROUTING_CONTEXTVAR.get() is not None:
            log.warning(
                "Nested routing_context detected. The inner context takes precedence: data "
                "created within it is sent only to the inner context's destinations."
            )
        token = _ROUTING_CONTEXTVAR.set(context)
        try:
            yield
        finally:
            _ROUTING_CONTEXTVAR.reset(token)

    @classmethod
    def annotation_context(
        cls,
        tags: Optional[dict[str, Any]] = None,
        prompt: Optional[Union[dict[str, Any], Prompt]] = None,
        name: Optional[str] = None,
        cost_tags: Optional[list[str]] = None,
        agent: Optional[Union[dict[str, Any], Agent]] = None,
        _linked_spans: Optional[list[ExportedLLMObsSpan]] = None,
    ) -> AnnotationContext:
        """
        Sets specified attributes on all LLMObs spans created while the returned AnnotationContext is active.
        Annotations are applied in the order in which annotation contexts are entered.

        :param tags: Dictionary of JSON serializable key-value tag pairs to set or update on the LLMObs span
                     regarding the span's context.
        :param cost_tags: List of tag keys to propagate to LLMObs cost and token metrics (LLM/embedding spans only),
                          emitted based on this span. Each key must already exist on the span—via the `tags` argument
                          in this call, a prior annotation on the same span, or an integration.
        :param prompt: A dictionary that represents the prompt used for an LLM call in the following form:
                        `{
                            "id": "...",
                            "version": "...",
                            "chat_template": [{"content": "...", "role": "..."}, ...],
                            "variables": {"variable_1": "...", ...}}`.
                            "tags": {"key1": "value1", "key2": "value2"},
                        }`
                        Can also be set using the `ddtrace.llmobs.utils.Prompt` constructor class.
                        For managed prompts, use `prompt.to_annotation_dict(**variables)`.
                        - This argument is only applicable to LLM spans.
                        - The dictionary may contain optional keys relevant to Templates and RAG applications:
                            `rag_context_variables` - a list of variable key names that contain ground
                                                        truth context information
                            `rag_query_variables` - a list of variable key names that contains query
                                                        information for an LLM call
        :param name: set to override the span name for any spans annotated within the returned context.
        :param agent: A dictionary declaring the agent running in this context, accepting
                      ``version``, ``name``, ``instructions``, ``model``, ``model_settings`` and
                      ``tools``; see ``ddtrace.llmobs.Agent``. ``version`` is set as an
                      ``agent_version`` tag on every agent span in the block and its child spans,
                      and the rest as the agent's manifest on every agent span in the block. All
                      keys are optional; unreportable values are dropped, not raised.
        """
        # id to track an annotation for registering / de-registering
        annotation_id = rand64bits()
        # Track context we create so we can clean up _reactivate on exit.
        # Using a dict as a mutable container to share state between closures.
        state: dict[str, Optional[Context]] = {"created_context": None}

        def get_annotations_context_id() -> Any:
            current_ctx = cls._instance.tracer.current_trace_context()
            # default the context id to the annotation id
            ctx_id: Any = annotation_id
            if current_ctx is None:
                # No context exists - create one and enable reactivation so spans finishing
                # within this annotation_context don't clear the context for subsequent operations
                current_ctx = Context(is_remote=False)
                current_ctx.set_baggage_item(ANNOTATIONS_CONTEXT_ID, ctx_id)
                current_ctx._reactivate = True
                cls._instance.tracer.context_provider.activate(current_ctx)
                state["created_context"] = current_ctx
            elif not current_ctx.get_baggage_item(ANNOTATIONS_CONTEXT_ID):
                current_ctx.set_baggage_item(ANNOTATIONS_CONTEXT_ID, ctx_id)
            else:
                ctx_id = current_ctx.get_baggage_item(ANNOTATIONS_CONTEXT_ID)
            return ctx_id

        def register_annotation() -> None:
            with cls._instance._annotation_context_lock:
                ctx_id = get_annotations_context_id()
                cls._instance._annotations.append(
                    (
                        annotation_id,
                        ctx_id,
                        {
                            "tags": tags,
                            "cost_tags": cost_tags,
                            "prompt": prompt,
                            "agent": agent,
                            "_name": name,
                            "_linked_spans": _linked_spans,
                            "_telemetry_source": "annotation_context",
                        },
                    )
                )

        def deregister_annotation() -> None:
            with cls._instance._annotation_context_lock:
                for i, (key, _, _) in enumerate(cls._instance._annotations):
                    if key == annotation_id:
                        cls._instance._annotations.pop(i)
                        break
                else:
                    log.debug("Failed to pop annotation context")
            # Disable reactivation on context we created to prevent it from being
            # restored after exiting the annotation_context block
            created_context = state["created_context"]
            if created_context is not None:
                created_context._reactivate = False
                # DEV: Deactivate the context we created so subsequent annotation_contexts
                # don't see the stale context with the old ANNOTATIONS_CONTEXT_ID.
                # Only deactivate if this context is still the active one (not a Span).
                current_active = cls._instance.tracer.context_provider.active()
                if current_active is created_context:
                    cls._instance.tracer.context_provider.activate(None)

        return AnnotationContext(register_annotation, deregister_annotation)

    _prompt_manager: Optional[PromptManager] = None
    _prompt_manager_lock = RLock()

    @classmethod
    def _ensure_prompt_manager(cls) -> PromptManager:
        """Thread-safe get-or-initialize for the prompt manager."""
        with cls._prompt_manager_lock:
            manager = cls._prompt_manager
            if manager is None:
                manager = cls._initialize_prompt_manager()
                cls._prompt_manager = manager
            return manager

    @classmethod
    def get_prompt(
        cls,
        prompt_id: str,
        *,
        version: Optional[int] = None,
        label: Optional[str] = None,
        fallback: PromptFallback = None,
        targeting_key: Optional[str] = None,
        **attributes: Any,
    ) -> ManagedPrompt:
        """
        Retrieve a prompt template from the Datadog Prompt Registry.

        Agent-delivered or cached prompts need no keys in your application. Fetching other prompts requires credentials.

        :param prompt_id: The unique identifier of the prompt in the registry
        :param version: Exact numeric prompt version to retrieve. Overrides label and environment resolution.
        :param label: Deprecated; set ``DD_ENV`` instead. Must be ``production`` or ``development``.
        :param fallback: Fallback to use if prompt cannot be fetched (cold start + API failure).
                         Can be a template string, message list, Prompt dict, or a callable that
                         returns any of those.
        :param targeting_key: Sticky bucketing key for A/B tests when resolving a version by environment.
        :param attributes: Arbitrary targeting attributes used when resolving a version by environment.

        :returns: A ManagedPrompt object with template and rendering methods
        :raises ValueError: If the prompt cannot be fetched and no fallback is provided

        Example::

            # Simple usage. If DD_ENV is set, an environment-scoped variant is resolved
            # without DD_ENV, the latest resolved version is returned.
            prompt = LLMObs.get_prompt("greeting")
            messages = prompt.format(user="Alice")

            # Retrieve an exact version, independently of DD_ENV
            prompt = LLMObs.get_prompt("greeting", version=2)

            # With explicit label and fallback
            prompt = LLMObs.get_prompt(
                "greeting",
                label="production",
                fallback="Hello {{user}}, how can I help?"
            )

            # Environment resolution with targeting (requires DD_ENV and agent mode)
            prompt = LLMObs.get_prompt(
                "greeting",
                targeting_key="user-123",
                tier="premium",
            )

            # Use with annotation_context for observability
            # Pass the same variables to both format() and to_annotation_dict()
            prompt = LLMObs.get_prompt("greeting")
            variables = {"user": "Alice"}
            with LLMObs.annotation_context(prompt=prompt.to_annotation_dict(**variables)):
                openai.chat.completions.create(
                    messages=prompt.format(**variables)
                )
        """
        if label is not None:
            _deprecate_prompt_label("get_prompt")
        prompt_manager = cls._ensure_prompt_manager()
        return prompt_manager.get_prompt(
            prompt_id,
            version=version,
            label=label,
            fallback=fallback,
            targeting_key=targeting_key,
            **attributes,
        )

    @classmethod
    def clear_prompt_cache(cls, hot: bool = True, warm: bool = True) -> None:
        """Clear the prompt cache.

        Args:
            hot: If True, clear the hot (in-memory) cache. Defaults to True.
            warm: If True, clear the warm (file-based) cache. Defaults to True.
        """
        with cls._prompt_manager_lock:
            manager = cls._prompt_manager
        if manager is not None:
            manager.clear_cache(hot=hot, warm=warm)
        elif warm:
            # Clear file cache even if manager is not initialized
            cache_dir = _get_config("DD_LLMOBS_PROMPTS_CACHE_DIR")
            warm_cache = WarmCache(cache_dir=cache_dir)
            warm_cache.clear()

    @classmethod
    def refresh_prompt(
        cls,
        prompt_id: str,
        label: Optional[str] = None,
    ) -> Optional[ManagedPrompt]:
        """Force refresh a specific prompt from the registry.

        Fetches the prompt synchronously and updates both caches.

        Args:
            prompt_id: The prompt identifier.
            label: Deprecated; set DD_ENV instead. Must be ``production`` or ``development``.

        Returns:
            The refreshed prompt, or None if fetch failed.
        """
        if label is not None:
            _deprecate_prompt_label("refresh_prompt")
        prompt_manager = cls._ensure_prompt_manager()
        return prompt_manager.refresh_prompt(prompt_id, label)

    @classmethod
    def create_prompt(
        cls,
        prompt_id: str,
        template: Sequence[ChatTemplateItem],
        *,
        title: str = "",
        description: str = "",
        user_version: str = "",
        labels: Optional[list[str]] = None,
        env_ids: Optional[list[str]] = None,
        config: dict[str, PromptJSONType] = _UNSET,
    ) -> PromptResponse:
        """Create a new prompt in the registry.

        :param prompt_id: Unique identifier for the prompt.
        :param template: List of chat messages defining the prompt template.
        :param title: Optional human-readable title.
        :param description: Optional description of the prompt.
        :param user_version: Optional user-defined version string.
        :param labels: Optional list containing ``production`` and/or ``development``.
        :param env_ids: Optional feature-flag environment IDs to deploy the first version to.
        :param config: Optional application-consumed JSON configuration stored with this version.
        :returns: The created prompt.
        :raises PromptAuthError: Authentication failed (check DD_API_KEY and DD_APP_KEY).
        :raises PromptValidationError: Invalid request (bad template, missing fields).
        :raises PromptConflictError: A prompt with this prompt_id already exists.
        :raises PromptServerError: Server-side error.
        """
        prompt_manager = cls._ensure_prompt_manager()
        return prompt_manager.create_prompt(
            prompt_id,
            template,
            title=title,
            description=description,
            user_version=user_version,
            labels=labels,
            env_ids=env_ids,
            config=config,
        )

    @classmethod
    def create_prompt_version(
        cls,
        prompt_id: str,
        template: Sequence[ChatTemplateItem],
        *,
        description: str = "",
        user_version: str = "",
        labels: Optional[list[str]] = None,
        env_ids: Optional[list[str]] = None,
        config: dict[str, PromptJSONType] = _UNSET,
    ) -> PromptVersionResponse:
        """Create a new version of an existing prompt.

        :param prompt_id: The prompt identifier.
        :param template: List of chat messages defining the new version's template.
        :param description: Optional description of this version.
        :param user_version: Optional user-defined version string.
        :param labels: Optional list containing ``production`` and/or ``development``.
        :param env_ids: Optional feature-flag environment IDs to deploy this version to.
        :param config: Optional application-consumed JSON configuration stored with this version.
        :returns: The created prompt version.
        :raises PromptAuthError: Authentication failed (check DD_API_KEY and DD_APP_KEY).
        :raises PromptValidationError: Invalid request.
        :raises PromptNotFoundError: Prompt does not exist.
        :raises PromptServerError: Server-side error.
        """
        prompt_manager = cls._ensure_prompt_manager()
        return prompt_manager.create_prompt_version(
            prompt_id,
            template,
            description=description,
            user_version=user_version,
            labels=labels,
            env_ids=env_ids,
            config=config,
        )

    @classmethod
    def update_prompt(
        cls,
        prompt_id: str,
        *,
        title: Optional[str] = None,
        description: Optional[str] = None,
    ) -> PromptResponse:
        """Update prompt metadata (title and/or description).

        Args:
            prompt_id: The prompt identifier.
            title: New title for the prompt.
            description: New description for the prompt.

        Returns:
            The updated prompt.

        Raises:
            PromptAuthError: Authentication failed (check DD_API_KEY and DD_APP_KEY).
            PromptValidationError: No fields provided, or invalid values.
            PromptNotFoundError: Prompt does not exist.
            PromptServerError: Server-side error.
        """
        prompt_manager = cls._ensure_prompt_manager()
        return prompt_manager.update_prompt(prompt_id, title=title, description=description)

    @classmethod
    def update_prompt_version(
        cls,
        prompt_id: str,
        version: int,
        *,
        labels: Optional[list[str]] = None,
        description: Optional[str] = None,
        env_ids: Optional[list[str]] = None,
    ) -> PromptVersionResponse:
        """Update a specific prompt version's metadata.

        Args:
            prompt_id: The prompt identifier.
            version: The numeric version number (auto-incremented by the API, e.g. 1, 2, 3).
            labels: New labels for the version. Values must be ``production`` and/or ``development``.
            description: New description for the version.
            env_ids: Feature-flag environment IDs to deploy this version to.

        Returns:
            The updated prompt version.

        Raises:
            PromptAuthError: Authentication failed (check DD_API_KEY and DD_APP_KEY).
            PromptValidationError: No fields provided, or invalid values.
            PromptNotFoundError: Prompt or version does not exist.
            PromptServerError: Server-side error.
        """
        prompt_manager = cls._ensure_prompt_manager()
        return prompt_manager.update_prompt_version(
            prompt_id, version, labels=labels, description=description, env_ids=env_ids
        )

    @classmethod
    def delete_prompt(cls, prompt_id: str) -> DeletedPromptResponse:
        """Delete a prompt and all its versions from the registry.

        Also evicts the prompt from local caches.

        Args:
            prompt_id: The prompt identifier to delete.

        Returns:
            Confirmation with prompt_id and deleted_at timestamp.

        Raises:
            PromptAuthError: Authentication failed (check DD_API_KEY and DD_APP_KEY).
            PromptNotFoundError: Prompt does not exist.
            PromptServerError: Server-side error.
        """
        prompt_manager = cls._ensure_prompt_manager()
        return prompt_manager.delete_prompt(prompt_id)

    @classmethod
    def list_prompts(cls) -> list[PromptResponse]:
        """List all prompts.

        Returns:
            A list of prompts.

        Raises:
            PromptAuthError: Authentication failed (check DD_API_KEY).
            PromptServerError: Server-side error.
        """
        prompt_manager = cls._ensure_prompt_manager()
        return prompt_manager.list_prompts()

    @classmethod
    def list_prompt_versions(cls, prompt_id: str) -> list[PromptVersionResponse]:
        """List all versions of a prompt.

        Args:
            prompt_id: The prompt identifier.

        Returns:
            A list of prompt versions.

        Raises:
            PromptAuthError: Authentication failed (check DD_API_KEY).
            PromptNotFoundError: Prompt does not exist.
            PromptServerError: Server-side error.
        """
        prompt_manager = cls._ensure_prompt_manager()
        return prompt_manager.list_prompt_versions(prompt_id)

    @classmethod
    def _initialize_prompt_manager(cls) -> PromptManager:
        """Initialize the prompt manager with configuration."""
        api_key = config._dd_api_key

        cache_ttl = _get_config("DD_LLMOBS_PROMPTS_CACHE_TTL", DEFAULT_PROMPTS_CACHE_TTL, float)
        file_cache_enabled = _get_config("DD_LLMOBS_PROMPTS_FILE_CACHE_ENABLED", False, asbool)
        cache_dir = _get_config("DD_LLMOBS_PROMPTS_CACHE_DIR")
        timeout = _get_config("DD_LLMOBS_PROMPTS_TIMEOUT", DEFAULT_PROMPTS_TIMEOUT, float)
        base_url = _get_config("DD_LLMOBS_OVERRIDE_ORIGIN") or f"https://api.{config._dd_site}"

        return PromptManager(
            api_key=api_key,
            base_url=base_url,
            app_key=cls._app_key,
            cache_ttl=cache_ttl,
            file_cache_enabled=file_cache_enabled,
            cache_dir=cache_dir,
            timeout=timeout,
            agentless=should_use_agentless(user_defined_agentless_enabled=config._llmobs_agentless_enabled),
        )

    @classmethod
    def flush(cls) -> None:
        """
        Flushes any remaining spans and evaluation metrics to the LLMObs backend.
        """
        if cls.enabled is False:
            log.warning("flushing when LLMObs is disabled. No spans or evaluation metrics will be sent.")
            return

        error = None
        try:
            # Spans whose processing was deferred become events here, before evaluation and writing.
            cls._instance._deferred_span_runner.periodic()
        except Exception:
            error = "deferred_span_flush_error"
            log.warning("Failed to finish deferred LLMObs spans.", exc_info=True)

        try:
            cls._instance._evaluator_runner.periodic()
        except Exception:
            error = "evaluator_flush_error"
            log.warning("Failed to run evaluator runner.", exc_info=True)

        try:
            cls._instance._llmobs_span_writer.periodic()
            cls._instance._llmobs_eval_metric_writer.periodic()
        except Exception:
            error = "writer_flush_error"
            log.warning("Failed to flush LLMObs spans and evaluation metrics.", exc_info=True)

        telemetry.record_user_flush(error)

    @staticmethod
    def _patch_integrations() -> None:
        """
        Patch LLM integrations. Ensure that we do not ignore DD_TRACE_<MODULE>_ENABLED or DD_PATCH_MODULES settings.
        """
        llm_integrations: list[str] = list(SUPPORTED_LLMOBS_INTEGRATIONS.values()) + list(
            _INTEGRATIONS_W_PROPAGATION_SUPPORT.values()
        )
        integrations_to_patch: dict[str, Union[list[str], bool]] = {
            integration: ["bedrock-runtime", "bedrock-agent-runtime"] if integration == "botocore" else True
            for integration in llm_integrations
        }
        for module, _ in integrations_to_patch.items():
            env_var = "DD_TRACE_%s_ENABLED" % _integration_env_var_id(module)
            if env_var in _env:
                integrations_to_patch[module] = asbool(_env[env_var])
        dd_patch_modules = _env.get("DD_PATCH_MODULES")
        dd_patch_modules_to_str = parse_tags_str(dd_patch_modules)
        integrations_to_patch.update(
            {k: asbool(v) for k, v in dd_patch_modules_to_str.items() if k in llm_integrations}
        )
        patch(raise_errors=True, **integrations_to_patch)
        llm_patched_modules = [k for k, v in integrations_to_patch.items() if v]
        log.debug("Patched LLM integrations: %s", llm_patched_modules)

    @classmethod
    def export_span(cls, span: Optional[Span] = None) -> Optional[ExportedLLMObsSpan]:
        """Returns a simple representation of a span to export its span and trace IDs.
        If no span is provided, the current active LLMObs-type span will be used.
        """
        if not cls.enabled:
            log.warning("LLMObs.export_span() called when LLMObs is disabled. No span will be exported.")
            return None
        if span is None:
            span = cls._instance._current_span()
            if span is None:
                telemetry.record_span_exported(span, "no_active_span")
                raise LLMObsExportSpanError(
                    "No span provided and no active LLMObs-generated span found. "
                    "Ensure you pass the span explicitly using LLMObs.export_span(span=<your_span>) "
                    "when exporting from a different thread or async task than where the span was created."
                )
        error = None
        try:
            if span.span_type != SpanTypes.LLM:
                error = "invalid_span"
                raise LLMObsExportSpanError("Span must be an LLMObs-generated span.")
            return ExportedLLMObsSpan(
                span_id=str(span.span_id),
                trace_id=get_llmobs_trace_id(span) or format_trace_id(span.trace_id),
            )
        except (TypeError, AttributeError):
            error = "invalid_span"
            raise LLMObsExportSpanError("Failed to export span. Span must be a valid Span object.") from None
        finally:
            telemetry.record_span_exported(span, error)

    def _current_span(self) -> Optional[Span]:
        """Returns the currently active LLMObs-generated span.
        Note that there may be an active span represented by a context object
        (i.e. a distributed trace) which will not be returned by this method.
        """
        active = self._llmobs_context_provider.active()
        return active if isinstance(active, Span) else None

    def _on_bidirectional_stream(self, event: Any) -> None:
        on_bidirectional_stream(event, self._llmobs_context_provider, self._current_trace_context)

    def _current_trace_context(self) -> Optional[Context]:
        """Returns the context for the current LLMObs trace."""
        active = self._llmobs_context_provider.active()
        if isinstance(active, Context):
            return active
        elif isinstance(active, Span):
            # _meta is trace-scoped, but the values stamped below describe this span, and the
            # task/thread hooks activate this context long after storing it. Copy it with a
            # private _meta so a later span's values, or a later clear, cannot reach queued work.
            context = active.context.copy(active.trace_id, active.span_id)
            context._meta = dict(context._meta)
            # We store LLMObs trace ID on span context as decimal strings for distributed context propagation
            hex_trace_id = get_llmobs_trace_id(active)
            wire_trace_id = _trace_id_to_wire(hex_trace_id) or str(active.trace_id)
            context._meta[PROPAGATED_LLMOBS_TRACE_ID_KEY] = wire_trace_id
            if hex_trace_id:
                context._meta[LLMOBS_TRACE_ID_HEX_CTX_KEY] = hex_trace_id
            context._meta[PROPAGATED_PARENT_ID_KEY] = str(active.span_id)
            ml_app = get_llmobs_ml_app(active)
            if ml_app:
                context._meta[PROPAGATED_ML_APP_KEY] = ml_app
            # About to hand this trace to another execution context, so the decision has to exist
            # now. Resolving freezes it; if it was already resolved this just reads it back.
            sr, sd = self._resolve_sampling(active)
            if sr is not None:
                context._meta[PROPAGATED_SAMPLE_RATE] = sr
            if sd is not None:
                context._meta[PROPAGATED_SAMPLING_DECISION] = sd
            # Carry the nearest agent onto the context so spans created in in-process task
            # boundaries (asyncio tasks, thread-pool executors) still attribute to it.
            # Stamped last so the budget check sees the full tagset.
            parent_agent_name, parent_agent_span_id, parent_agent_version = _resolve_parent_agent(active)
            _stamp_agent_attribution(context._meta, parent_agent_name, parent_agent_span_id)
            if parent_agent_version:
                context._meta[PARENT_AGENT_VERSION] = parent_agent_version
            return context
        return None

    def _on_threading_submit(self) -> tuple[Optional[Context], Optional[RoutingContextType]]:
        """Capture what must cross into an executor worker: LLMObs context plus routing.

        The futures integration only ferries this value from submit to execution without
        inspecting it, so routing rides along here rather than needing a change to that shared
        integration. Contextvars do not cross a thread boundary on their own, and routing that
        failed to cross would send a tenant's spans to the default org.
        """
        context = self._current_trace_context()
        routing = get_routing_context()
        return context, routing

    def _on_threading_execution(self, payload: Any) -> None:
        """Re-establish the submitting thread's LLMObs context and routing in the worker."""
        if isinstance(payload, tuple) and len(payload) == 2:
            context, routing = payload
            _ROUTING_CONTEXTVAR.set(routing)
        else:
            # Another dispatcher of this event (or an older payload shape) sends the context
            # alone; there is simply no routing to restore in that case.
            context, routing = payload, None
        if context is not None:
            self._llmobs_context_provider.activate(context)

    def _resolve_sampling(self, span: Span) -> tuple[Optional[str], Optional[str]]:
        """Force this span's LLMObs trace to have a sampling decision, and return it.

        Called from the points where the decision is about to leave the process, so that what goes
        out is a real value rather than nothing. Idempotent: the first call freezes the answer.
        """
        sample_rate, sampling_decision = self._sampling_resolver.resolve(span)
        if sampling_decision is None:
            # No local root: the trace was continued from upstream, where the decision was frozen
            # and inherited onto this span. Forward that.
            return get_llmobs_sample_rate(span), get_llmobs_sampling_decision(span)
        return sample_rate, sampling_decision

    def _activate_llmobs_span(self, span: Span) -> None:
        """Propagate the llmobs parent spanID, traceID, ml_app, and session_id and activate the new span.
        ml_app precedence: parent span._store > distributed context > global config > service.
        session_id is optional and propagated from the parent span._store or the distributed context.
        """
        llmobs_parent = self._llmobs_context_provider.active()
        # Resolve the nearest agent ancestor once, at activation: O(1) one-level lookup
        # (the parent already resolved its own attribution when it activated).
        parent_agent_name, parent_agent_span_id, parent_agent_version = _resolve_parent_agent(llmobs_parent)
        if llmobs_parent:
            parent_id = str(llmobs_parent.span_id)
            if isinstance(llmobs_parent, Span):
                llmobs_trace_id = get_llmobs_trace_id(llmobs_parent)
                ml_app = llmobs_parent._get_ctx_item(ML_APP)
                session_id = llmobs_parent._get_ctx_item(SESSION_ID)
                sample_rate = get_llmobs_sample_rate(llmobs_parent)
                sampling_decision = get_llmobs_sampling_decision(llmobs_parent)
                sampling_state = llmobs_parent._get_ctx_item(LLMOBS_SAMPLING)
            else:
                parent_ctx = llmobs_parent
                # Prefer the private canonical hex; only the decimal wire value needs normalizing.
                llmobs_trace_id = parent_ctx._meta.get(LLMOBS_TRACE_ID_HEX_CTX_KEY) or _normalize_wire_trace_id_to_hex(
                    parent_ctx._meta.get(PROPAGATED_LLMOBS_TRACE_ID_KEY)
                )
                ml_app = parent_ctx._meta.get(PROPAGATED_ML_APP_KEY)
                session_id = parent_ctx._meta.get(PROPAGATED_SESSION_ID_KEY)
                sample_rate = parent_ctx._meta.get(PROPAGATED_SAMPLE_RATE)
                sampling_decision = parent_ctx._meta.get(PROPAGATED_SAMPLING_DECISION)
                # A Context carries strings, not objects, so the shared state cannot cross it --
                # only the values above. They are current, not a floor: whoever built the Context
                # resolved the decision first.
                sampling_state = None
        else:
            parent_id = ROOT_PARENT_ID
            llmobs_trace_id, ml_app, session_id = None, None, None
            # Attach the default sampling decision to each span. LLMObsProcessor overwrites it with a
            # rule-aware decision once the tags are in.
            sampling_state, sample_rate, sampling_decision = self._sampling_resolver.start_trace(span)
        llmobs_trace_id = llmobs_trace_id or format_trace_id(generate_128bit_trace_id())
        ml_app = resolve_ml_app(ml_app or span.context._meta.get(PROPAGATED_ML_APP_KEY))
        # Fall back to the trace-level default session when the parent chain carries none (e.g. a
        # span under a session-less parent). The default is the first session set anywhere in the
        # trace; an explicit session_id on this span still overrides it (applied after activation).
        session_id = session_id or span.context._meta.get(PROPAGATED_SESSION_ID_KEY)

        resolved_name = span.name
        if span.name in _STANDARD_INTEGRATION_SPAN_NAMES and span.resource != "":
            resolved_name = span.resource

        initial_tags = {
            **config.tags,
            "version": config.version or "",
            "env": config.env or "",
            "service": span.service or "",
            "source": "integration",
            "ml_app": ml_app,
            "agent_service": ml_app,
            "ddtrace.version": __version__,
            "language": "python",
        }
        if self._git_repository_url:
            initial_tags[git.REPOSITORY_URL] = self._git_repository_url
        if self._git_commit_sha:
            initial_tags[git.COMMIT_SHA] = self._git_commit_sha
        if session_id:
            initial_tags["session_id"] = session_id
        for baggage_key, tag_key in (
            (EXPERIMENT_ID_KEY, "experiment_id"),
            (EXPERIMENT_RUN_ID_KEY, "run_id"),
            (EXPERIMENT_RUN_ITERATION_KEY, "run_iteration"),
            (EXPERIMENT_DATASET_NAME_KEY, "dataset_name"),
            (EXPERIMENT_DATASET_ID_KEY, "dataset_id"),
            (EXPERIMENT_PROJECT_ID_KEY, "project_id"),
            (EXPERIMENT_PROJECT_NAME_KEY, "project_name"),
            (EXPERIMENT_NAME_KEY, "experiment_name"),
        ):
            val = span.context.get_baggage_item(baggage_key)
            if val:
                initial_tags[tag_key] = str(val)

        # child spans created under an `LLMObs._experiment` need to set experiment scope at activation time.
        dd_scope = "experiments" if span.context.get_baggage_item(EXPERIMENT_ID_KEY) else None

        _annotate_llmobs_span_data(
            span,
            name=resolved_name,
            parent_id=parent_id,
            parent_agent_name=parent_agent_name,
            parent_agent_span_id=parent_agent_span_id,
            trace_id=llmobs_trace_id,
            ml_app=ml_app,
            session_id=session_id,
            tags=initial_tags,
            dd_scope=dd_scope,
            dd_sample_rate=sample_rate,
            dd_sampling_decision=(
                sampling_decision.value
                if sampling_decision is not None and hasattr(sampling_decision, "value")
                else sampling_decision
            ),
        )
        if parent_agent_version:
            span._set_ctx_item(PARENT_AGENT_VERSION, parent_agent_version)
        # Shared by reference across the trace; absent on spans whose decision came from upstream.
        span._set_ctx_item(LLMOBS_SAMPLING, sampling_state)
        # Tag the local root so the backend OTel trace processor can connect OTel gen_ai spans
        # to this LLMObs trace
        if span._local_root.get_tag("llmobs_trace_id") is None:
            span._local_root.set_tag("llmobs_trace_id", llmobs_trace_id)
            span._local_root.set_tag("llmobs_parent_id", str(span.span_id))
        self._llmobs_context_provider.activate(span)

    def _start_span(
        self,
        operation_kind: str,
        name: Optional[str] = None,
        session_id: Optional[str] = None,
        model_name: Optional[str] = None,
        model_provider: Optional[str] = None,
        agent_service: Optional[str] = None,
        agent_version: Optional[str] = None,
        _decorator: bool = False,
    ) -> Span:
        if name is None:
            name = operation_kind
        span = self.tracer.trace(name, resource=operation_kind, span_type=SpanTypes.LLM)
        try:
            self._set_apm_shadow_tags(span, operation_kind, model_name, model_provider)
        except Exception:
            log.debug("Error setting APM shadow tags for span %s", span, exc_info=True)

        if not self.enabled:
            return span

        _annotate_llmobs_span_data(
            span,
            kind=operation_kind,
            model_name=model_name,
            model_provider=model_provider,
            session_id=session_id,
            ml_app=agent_service,
        )
        if agent_version:
            span._set_ctx_item(AGENT_VERSION, agent_version)
        if _decorator:
            _annotate_llmobs_span_data(span, tags={"decorator": "1"})
        # First session in the trace becomes the trace-level default (first-writer wins), so later
        # spans under a session-less parent fall back to it and it propagates across services.
        effective_session_id = get_llmobs_session_id(span)
        if effective_session_id and span.context._meta.get(PROPAGATED_SESSION_ID_KEY) is None:
            span.context._meta[PROPAGATED_SESSION_ID_KEY] = effective_session_id
        log.debug(
            "Starting LLMObs span: %s, span_kind: %s, agent_service: %s",
            name,
            operation_kind,
            agent_service,
        )
        return span

    def _set_apm_shadow_tags(
        self,
        span: Span,
        span_kind: str,
        model_name: Optional[str] = None,
        model_provider: Optional[str] = None,
    ) -> None:
        """Set LLMObs shadow tags on the APM span of a manually instrumented span.

        Runs whether or not LLMObs is enabled, so the enabled metric reports 0 for spans that have no
        LLMObs data.
        """
        span.set_tag(LLMOBS_APM_SHADOW_SPAN_KIND_TAG_KEY, span_kind)
        span._set_attribute(LLMOBS_APM_SHADOW_ENABLED_METRIC_KEY, 1 if self.enabled else 0)
        if model_name and model_name != UNKNOWN_MODEL_NAME:
            span.set_tag(LLMOBS_APM_SHADOW_MODEL_NAME_TAG_KEY, model_name)
        if model_provider and model_provider != UNKNOWN_MODEL_PROVIDER:
            span.set_tag(LLMOBS_APM_SHADOW_MODEL_PROVIDER_TAG_KEY, model_provider)

    @classmethod
    def llm(
        cls,
        model_name: Optional[str] = None,
        name: Optional[str] = None,
        model_provider: Optional[str] = None,
        session_id: Optional[str] = None,
        ml_app: Optional[str] = None,
        agent_service: Optional[str] = None,
        _decorator: bool = False,
    ) -> Span:
        """
        Trace an invocation call to an LLM where inputs and outputs are represented as text.

        :param str model_name: The name of the invoked LLM. If not provided, a default value of "unknown" will be set.
        :param str name: The name of the traced operation. If not provided, a default value of "llm" will be set.
        :param str model_provider: The name of the invoked LLM provider (ex: openai, bedrock).
                                   If not provided, a default value of "unknown" will be set.
        :param str session_id: The ID of the underlying user session. Required for tracking sessions.
        :param str ml_app: Deprecated. Use ``agent_service`` instead.
        :param str agent_service: The agent service that this span belongs to. If not provided, defaults to the
                           propagated value from a parent span/context, ``DD_LLMOBS_ML_APP``, or ``DD_SERVICE``.

        :returns: The Span object representing the traced operation.
        """
        if cls.enabled is False:
            log.warning(SPAN_START_WHILE_DISABLED_WARNING)
        if model_name is None:
            model_name = UNKNOWN_MODEL_NAME
        if model_provider is None:
            model_provider = UNKNOWN_MODEL_PROVIDER
        return cls._instance._start_span(
            "llm",
            name,
            model_name=model_name,
            model_provider=model_provider,
            session_id=session_id,
            agent_service=_resolve_agent_service(agent_service, ml_app),
            _decorator=_decorator,
        )

    @classmethod
    def tool(
        cls,
        name: Optional[str] = None,
        session_id: Optional[str] = None,
        ml_app: Optional[str] = None,
        agent_service: Optional[str] = None,
        _decorator: bool = False,
    ) -> Span:
        """
        Trace a call to an external interface or API.

        :param str name: The name of the traced operation. If not provided, a default value of "tool" will be set.
        :param str session_id: The ID of the underlying user session. Required for tracking sessions.
        :param str ml_app: Deprecated. Use ``agent_service`` instead.
        :param str agent_service: The agent service that this span belongs to. If not provided, defaults to the
                           propagated value from a parent span/context, ``DD_LLMOBS_ML_APP``, or ``DD_SERVICE``.

        :returns: The Span object representing the traced operation.
        """
        if cls.enabled is False:
            log.warning(SPAN_START_WHILE_DISABLED_WARNING)
        return cls._instance._start_span(
            "tool",
            name=name,
            session_id=session_id,
            agent_service=_resolve_agent_service(agent_service, ml_app),
            _decorator=_decorator,
        )

    @classmethod
    def task(
        cls,
        name: Optional[str] = None,
        session_id: Optional[str] = None,
        ml_app: Optional[str] = None,
        agent_service: Optional[str] = None,
        _decorator: bool = False,
    ) -> Span:
        """
        Trace a standalone non-LLM operation which does not involve an external request.

        :param str name: The name of the traced operation. If not provided, a default value of "task" will be set.
        :param str session_id: The ID of the underlying user session. Required for tracking sessions.
        :param str ml_app: Deprecated. Use ``agent_service`` instead.
        :param str agent_service: The agent service that this span belongs to. If not provided, defaults to the
                           propagated value from a parent span/context, ``DD_LLMOBS_ML_APP``, or ``DD_SERVICE``.

        :returns: The Span object representing the traced operation.
        """
        if cls.enabled is False:
            log.warning(SPAN_START_WHILE_DISABLED_WARNING)
        return cls._instance._start_span(
            "task",
            name=name,
            session_id=session_id,
            agent_service=_resolve_agent_service(agent_service, ml_app),
            _decorator=_decorator,
        )

    @classmethod
    def agent(
        cls,
        name: Optional[str] = None,
        session_id: Optional[str] = None,
        ml_app: Optional[str] = None,
        agent_service: Optional[str] = None,
        version: Optional[str] = None,
        _decorator: bool = False,
    ) -> Span:
        """
        Trace a dynamic workflow in which an embedded language model (agent) decides what sequence of actions to take.

        :param str name: The name of the traced operation. If not provided, a default value of "agent" will be set.
        :param str session_id: The ID of the underlying user session. Required for tracking sessions.
        :param str ml_app: Deprecated. Use ``agent_service`` instead.
        :param str agent_service: The agent service that this span belongs to. If not provided, defaults to the
                           propagated value from a parent span/context, ``DD_LLMOBS_ML_APP``, or ``DD_SERVICE``.
        :param str version: The version of this agent. Set as an ``agent_version`` tag on this span
                            and on its child spans within the same process.

        :returns: The Span object representing the traced operation.
        """
        if cls.enabled is False:
            log.warning(SPAN_START_WHILE_DISABLED_WARNING)
        return cls._instance._start_span(
            "agent",
            name=name,
            session_id=session_id,
            agent_service=_resolve_agent_service(agent_service, ml_app),
            agent_version=version,
            _decorator=_decorator,
        )

    @classmethod
    def workflow(
        cls,
        name: Optional[str] = None,
        session_id: Optional[str] = None,
        ml_app: Optional[str] = None,
        agent_service: Optional[str] = None,
        _decorator: bool = False,
    ) -> Span:
        """
        Trace a predefined or static sequence of operations.

        :param str name: The name of the traced operation. If not provided, a default value of "workflow" will be set.
        :param str session_id: The ID of the underlying user session. Required for tracking sessions.
        :param str ml_app: Deprecated. Use ``agent_service`` instead.
        :param str agent_service: The agent service that this span belongs to. If not provided, defaults to the
                           propagated value from a parent span/context, ``DD_LLMOBS_ML_APP``, or ``DD_SERVICE``.

        :returns: The Span object representing the traced operation.
        """
        if cls.enabled is False:
            log.warning(SPAN_START_WHILE_DISABLED_WARNING)
        return cls._instance._start_span(
            "workflow",
            name=name,
            session_id=session_id,
            agent_service=_resolve_agent_service(agent_service, ml_app),
            _decorator=_decorator,
        )

    @classmethod
    def embedding(
        cls,
        model_name: Optional[str] = None,
        name: Optional[str] = None,
        model_provider: Optional[str] = None,
        session_id: Optional[str] = None,
        ml_app: Optional[str] = None,
        agent_service: Optional[str] = None,
        _decorator: bool = False,
    ) -> Span:
        """
        Trace a call to an embedding model or function to create an embedding.

        :param str model_name: The name of the invoked embedding model.
                               If not provided, a default value of "unknown" will be set.
        :param str name: The name of the traced operation. If not provided, a default value of "embedding" will be set.
        :param str model_provider: The name of the invoked LLM provider (ex: openai, bedrock).
                                   If not provided, a default value of "unknown" will be set.
        :param str session_id: The ID of the underlying user session. Required for tracking sessions.
        :param str ml_app: Deprecated. Use ``agent_service`` instead.
        :param str agent_service: The agent service that this span belongs to. If not provided, defaults to the
                           propagated value from a parent span/context, ``DD_LLMOBS_ML_APP``, or ``DD_SERVICE``.

        :returns: The Span object representing the traced operation.
        """
        if cls.enabled is False:
            log.warning(SPAN_START_WHILE_DISABLED_WARNING)
        if model_name is None:
            model_name = UNKNOWN_MODEL_NAME
        if model_provider is None:
            model_provider = UNKNOWN_MODEL_PROVIDER
        return cls._instance._start_span(
            "embedding",
            name,
            model_name=model_name,
            model_provider=model_provider,
            session_id=session_id,
            agent_service=_resolve_agent_service(agent_service, ml_app),
            _decorator=_decorator,
        )

    @classmethod
    def retrieval(
        cls,
        name: Optional[str] = None,
        session_id: Optional[str] = None,
        ml_app: Optional[str] = None,
        agent_service: Optional[str] = None,
        _decorator: bool = False,
    ) -> Span:
        """
        Trace a vector search operation involving a list of documents being returned from an external knowledge base.

        :param str name: The name of the traced operation. If not provided, a default value of "workflow" will be set.
        :param str session_id: The ID of the underlying user session. Required for tracking sessions.
        :param str ml_app: Deprecated. Use ``agent_service`` instead.
        :param str agent_service: The agent service that this span belongs to. If not provided, defaults to the
                           propagated value from a parent span/context, ``DD_LLMOBS_ML_APP``, or ``DD_SERVICE``.

        :returns: The Span object representing the traced operation.
        """
        if cls.enabled is False:
            log.warning(SPAN_START_WHILE_DISABLED_WARNING)
        return cls._instance._start_span(
            "retrieval",
            name=name,
            session_id=session_id,
            agent_service=_resolve_agent_service(agent_service, ml_app),
            _decorator=_decorator,
        )

    @classmethod
    def _experiment(
        cls,
        name: Optional[str] = None,
        session_id: Optional[str] = None,
        ml_app: Optional[str] = None,
        agent_service: Optional[str] = None,
        experiment_id: Optional[str] = None,
        run_id: Optional[str] = None,
        run_iteration: Optional[int] = None,
        dataset_name: Optional[str] = None,
        dataset_id: Optional[str] = None,
        project_name: Optional[str] = None,
        project_id: Optional[str] = None,
        experiment_name: Optional[str] = None,
    ) -> Span:
        """
        Trace an LLM experiment, only used internally by the experiments SDK.
        :param str name: The name of the traced operation. If not provided, a default value of "agent" will be set.
        :param str session_id: The ID of the underlying user session. Required for tracking sessions.
        :param str ml_app: Deprecated. Use ``agent_service`` instead.
        :param str agent_service: The agent service that this span belongs to. If not provided, defaults to the
                           propagated value from a parent span/context, ``DD_LLMOBS_ML_APP``, or ``DD_SERVICE``.
        :param str experiment_id: The ID of the experiment to associate with this span and its children.
        :returns: The Span object representing the traced operation.
        """
        if cls.enabled is False:
            log.warning(SPAN_START_WHILE_DISABLED_WARNING)
        span = cls._instance._start_span(
            "experiment", name=name, session_id=session_id, agent_service=_resolve_agent_service(agent_service, ml_app)
        )

        # root experiment span needs each baggage value mirrored into llmobs tags explicitly.
        # child spans automatically pick these up from baggage on activation.
        if experiment_id:
            span.context.set_baggage_item(EXPERIMENT_ID_KEY, experiment_id)
            _annotate_llmobs_span_data(span, tags={"experiment_id": experiment_id}, dd_scope="experiments")
        if run_id:
            span.context.set_baggage_item(EXPERIMENT_RUN_ID_KEY, run_id)
            _annotate_llmobs_span_data(span, tags={"run_id": run_id})
        if run_iteration is not None:
            span.context.set_baggage_item(EXPERIMENT_RUN_ITERATION_KEY, run_iteration)
            _annotate_llmobs_span_data(span, tags={"run_iteration": str(run_iteration)})
        if dataset_name:
            span.context.set_baggage_item(EXPERIMENT_DATASET_NAME_KEY, dataset_name)
            _annotate_llmobs_span_data(span, tags={"dataset_name": dataset_name})
        if dataset_id:
            span.context.set_baggage_item(EXPERIMENT_DATASET_ID_KEY, dataset_id)
            _annotate_llmobs_span_data(span, tags={"dataset_id": dataset_id})
        if project_id:
            span.context.set_baggage_item(EXPERIMENT_PROJECT_ID_KEY, project_id)
            _annotate_llmobs_span_data(span, tags={"project_id": project_id})
        if project_name:
            span.context.set_baggage_item(EXPERIMENT_PROJECT_NAME_KEY, project_name)
            _annotate_llmobs_span_data(span, tags={"project_name": project_name})
        if experiment_name:
            span.context.set_baggage_item(EXPERIMENT_NAME_KEY, experiment_name)
            _annotate_llmobs_span_data(span, tags={"experiment_name": experiment_name})
        return span

    @classmethod
    def annotate(
        cls,
        span: Optional[Span] = None,
        prompt: Optional[Union[dict[str, Any], Prompt]] = None,
        input_data: Optional[Any] = None,
        output_data: Optional[Any] = None,
        metadata: Optional[dict[str, Any]] = None,
        metrics: Optional[dict[str, Any]] = None,
        tags: Optional[dict[str, Any]] = None,
        tool_definitions: Optional[list[dict[str, Any]]] = None,
        cost_tags: Optional[list[str]] = None,
        agent: Optional[Union[dict[str, Any], Agent]] = None,
        _name: Optional[str] = None,
        _linked_spans: Optional[list[ExportedLLMObsSpan]] = None,
        _suppress_span_kind_error: bool = False,
        _telemetry_source: str = "annotate",
    ) -> None:
        """
        Sets metadata, inputs, outputs, tags, and metrics as provided for a given LLMObs span.
        Note that with the exception of tags, this method will override any existing values for the provided fields.

        :param Span span: Span to annotate. If no span is provided, the current active span will be used.
                          Must be an LLMObs-type span, i.e. generated by the LLMObs SDK.
        :param prompt: A dictionary that represents the prompt used for an LLM call in the following form:
                        `{
                            "id": "...",
                            "template": "...",
                            "chat_template": [{"content": "...", "role": "..."}, ...])
                            "version": "...",
                            "variables": {"variable_1": "...", ...},
                            tags": {"tag_1": "...", ...},
                        }`.
                        Can also be set using the `ddtrace.llmobs.utils.Prompt` constructor class.
                        - This argument is only applicable to LLM spans.
                        - The dictionary may contain two optional keys relevant to RAG applications:
                            `rag_context_variables` - a list of variable key names that contain ground
                                                        truth context information
                            `rag_query_variables` - a list of variable key names that contains query
                                                        information for an LLM call
        :param input_data: A single input string, dictionary, or a list of dictionaries based on the span kind:
                           - llm spans: accepts a string, or a dictionary of form {"content": "...", "role": "...",
                                        "tool_calls": ..., "tool_results": ..., "audio_parts": ...}, where "tool_calls"
                                        are an optional list of tool call dictionaries with required keys: "name",
                                        "arguments", and optional keys: "tool_id", "type", and "tool_results" are an
                                        optional list of tool result dictionaries with required key: "result", and
                                        optional keys: "name", "tool_id", "type" for function calling scenarios.
                                        "audio_parts" is an optional list of audio dictionaries, each with a required
                                        "mime_type" and one of "content" (base64-encoded audio) or "attachment_key".
                                        "image_parts" is an optional list of image dictionaries, each with a required
                                        "mime_type" and one of "content" (base64-encoded image) or "attachment_key".
                           - embedding spans: accepts a string, list of strings, or a dictionary of form
                                              {"text": "...", ...} or a list of dictionaries with the same signature.
                           - other: any JSON serializable type.
        :param output_data: A single output string, dictionary, or a list of dictionaries based on the span kind:
                           - llm spans: accepts a string, or a dictionary of form {"content": "...", "role": "...",
                                        "tool_calls": ..., "audio_parts": ...}, where "tool_calls" are an optional list
                                        of tool call dictionaries with required keys: "name", "arguments", and optional
                                        keys: "tool_id", "type" for function calling scenarios. "audio_parts" is an
                                        optional list of audio dictionaries, each with a required "mime_type" and one of
                                        "content" (base64-encoded audio) or "attachment_key". "image_parts" is an
                                        optional list of image dictionaries, each with a required "mime_type" and one of
                                        "content" (base64-encoded image) or "attachment_key".
                           - retrieval spans: a dictionary containing any of the key value pairs
                                              {"name": str, "id": str, "text": str, "score": float},
                                              or a list of dictionaries with the same signature.
                           - other: any JSON serializable type.
        :param metadata: Dictionary of JSON serializable key-value metadata pairs relevant to the input/output operation
                         described by the LLMObs span.
        :param tags: Dictionary of JSON serializable key-value tag pairs to set or update on the LLMObs span
                     regarding the span's context.
        :param cost_tags: List of tag keys to propagate to LLMObs cost and token metrics (LLM/embedding spans only),
                          emitted based on this span. Each key must already exist on the span—via the `tags` argument
                          in this call, a prior annotation on the same span, or an integration.
        :param tool_definitions: list of tool definition dictionaries for tool calling scenarios.
                            - This argument is only applicable to LLM spans.
                            - Each tool definition is a dictionary containing a required "name" (string),
                                   and optional "description" (string), "schema" (JSON serializable dictionary),
                                   and "version" (string) keys.
        :param metrics: Dictionary of JSON serializable key-value metric pairs,
                        such as `{prompt,completion,total}_tokens`.
        :param agent: A dictionary declaring the agent this span represents, accepting ``version``,
                      ``name``, ``instructions``, ``model``, ``model_settings`` and ``tools``; see
                      ``ddtrace.llmobs.Agent``. ``version`` is set as an ``agent_version`` tag on
                      the agent span and its child spans within the same process. Each span copies
                      the version from its direct parent when it starts, so a version set after the
                      agent has started only reaches spans started directly under the agent after
                      this call, and their descendants. The rest is reported as the agent's
                      manifest, on agent spans only. All keys are optional; unreportable values are
                      dropped, not raised, and an unset value leaves what an earlier annotation
                      declared in place.
        """
        error = None
        try:
            if span is None:
                span = cls._instance._current_span()
                if span is None:
                    error = "invalid_span_no_active_spans"
                    raise LLMObsExportSpanError(
                        "No span provided and no active LLMObs-generated span found. "
                        "Ensure you pass the span explicitly using LLMObs.annotate(span=<your_span>, ...) "
                        "when annotating from a different thread or async task than where the span was created."
                    )
            if span.span_type != SpanTypes.LLM:
                error = "invalid_span_type"
                raise LLMObsExportSpanError("Span must be an LLMObs-generated span.")
            if span.finished:
                error = "invalid_finished_span"
                raise LLMObsAnnotateSpanError("Cannot annotate a finished span.")
            # Public API arguments are validated at runtime because callers may not be type-checked.
            metadata_arg: object = metadata
            tags_arg: object = tags
            if metadata is not None:
                if not isinstance(metadata_arg, dict):
                    error = "invalid_metadata"
                    raise LLMObsAnnotateSpanError("metadata must be a dictionary")
                else:
                    _annotate_llmobs_span_data(span, metadata=metadata)
            if metrics is not None:
                if not isinstance(metrics, dict) or not all(isinstance(v, (int, float)) for v in metrics.values()):
                    error = "invalid_metrics"
                    raise LLMObsAnnotateSpanError("metrics must be a dictionary of string key - numeric value pairs.")
                else:
                    _annotate_llmobs_span_data(span, metrics=metrics)
            if tags is not None:
                if not isinstance(tags_arg, dict):
                    error = "invalid_tags"
                    raise LLMObsAnnotateSpanError(
                        "span tags must be a dictionary of string key - primitive value pairs."
                    )
                else:
                    session_id = tags.get("session_id")
                    if session_id:
                        _annotate_llmobs_span_data(span, session_id=str(session_id))
                    _annotate_llmobs_span_data(span, tags=tags)
            if agent is not None:
                agent_version = agent.get("version") if isinstance(agent, dict) else None
                if agent_version:
                    # Stashed rather than tagged: the span kind is not resolved yet.
                    span._set_ctx_item(AGENT_VERSION, agent_version)
                if isinstance(agent, dict):
                    # Validated here, and unreportable or unset values dropped, so repeated
                    # annotate() calls and nested annotation_context blocks shallow-update field by
                    # field rather than overwrite. A version-only agent declares nothing.
                    declared = build_manual_agent_manifest(agent)
                    if declared:
                        stashed = span._get_ctx_item(AGENT_MANIFEST)
                        if not isinstance(stashed, dict):
                            stashed = {}
                            span._set_ctx_item(AGENT_MANIFEST, stashed)
                        stashed.update(declared)
            validated_cost_tags = cls._validate_cost_tags(span, cost_tags, source=_telemetry_source)
            if validated_cost_tags:
                _annotate_llmobs_span_data(span, cost_tags=validated_cost_tags)
            if tool_definitions is not None:
                validated_tool_definitions = extract_tool_definitions(tool_definitions)
                if validated_tool_definitions:
                    _annotate_llmobs_span_data(span, tool_definitions=validated_tool_definitions)
            span_kind = get_llmobs_span_kind(span)
            if _name is not None:
                span.name = _name
                _annotate_llmobs_span_data(span, name=str(_name))
            if prompt is not None:
                try:
                    validated_prompt = _validate_prompt(prompt, strict_validation=False)
                    # Don't clobber a caller-supplied instrumentation-method tag (e.g. the
                    # auto-tagging path in base.py) with the ANNOTATED default.
                    prompt_tags = (
                        {}
                        if tags and PROMPT_TRACKING_INSTRUMENTATION_METHOD in tags
                        else {PROMPT_TRACKING_INSTRUMENTATION_METHOD: INSTRUMENTATION_METHOD_ANNOTATED}
                    )
                    _annotate_llmobs_span_data(
                        span,
                        prompt=cast(Prompt, validated_prompt),
                        tags=prompt_tags,
                    )
                except (ValueError, TypeError) as e:
                    error = "invalid_prompt"
                    raise LLMObsAnnotateSpanError("Failed to validate prompt with error:", str(e))
            if (
                not span_kind and not _suppress_span_kind_error
            ):  # TODO(sabrenner): we should figure out how to remove this check for annotation contexts
                raise LLMObsAnnotateSpanError("Span kind not specified, skipping annotation for input/output data")

            annotation_error_message = None
            if input_data is not None or output_data is not None:
                if span_kind == "llm":
                    annotation_error_message, error = cls._tag_llm_io(
                        span, input_messages=input_data, output_messages=output_data
                    )
                elif span_kind == "embedding":
                    annotation_error_message, error = cls._tag_embedding_io(
                        span, input_documents=input_data, output_text=output_data
                    )
                elif span_kind == "retrieval":
                    annotation_error_message, error = cls._tag_retrieval_io(
                        span, input_text=input_data, output_documents=output_data
                    )
                elif span_kind == "experiment":
                    cls._tag_freeform_io(span, input_value=input_data, output_value=output_data)
                else:
                    cls._tag_text_io(span, input_value=input_data, output_value=output_data)
            if _linked_spans and isinstance(_linked_spans, list):
                for linked_span in _linked_spans:
                    # for now, assume all span links are output to input as we do not currently use this for anything
                    add_span_link(
                        span,
                        linked_span.get("span_id", ""),
                        linked_span.get("trace_id", ""),
                        "output",
                        "input",
                    )
            if annotation_error_message:
                raise LLMObsAnnotateSpanError(annotation_error_message)
        finally:
            telemetry.record_llmobs_annotate(span, error)

    @classmethod
    def _tag_llm_io(
        cls, span: Span, input_messages: Any = None, output_messages: Any = None
    ) -> tuple[Optional[str], Optional[str]]:
        """Tags input/output messages for LLM-kind spans.
        Will be mapped to span's `meta.{input,output}.messages` fields.
        """
        if input_messages is not None:
            try:
                if not isinstance(input_messages, Messages):
                    input_messages = Messages(input_messages)
                if input_messages.messages:
                    _annotate_llmobs_span_data(span, input_messages=input_messages.messages)
            except TypeError:
                return "Failed to parse input messages.", "invalid_io_messages"
        if output_messages is None:
            return None, None
        try:
            if not isinstance(output_messages, Messages):
                output_messages = Messages(output_messages)
            if not output_messages.messages:
                return None, None
            _annotate_llmobs_span_data(span, output_messages=output_messages.messages)
        except TypeError:
            return "Failed to parse output messages.", "invalid_io_messages"
        return None, None

    @classmethod
    def _validate_cost_tags(cls, span: Span, cost_tags: Any, source: str = "annotate") -> Optional[list[str]]:
        if cost_tags is None:
            return None

        telemetry.record_cost_tags_annotated(span, source=source)
        if not isinstance(cost_tags, list):
            log.warning("cost_tags must be a list of strings. Ignoring value.")
            telemetry.record_cost_tags_submitted(span, count=1, source=source, state="error", reason="non_list")
            return None

        validated_cost_tags: list[str] = []
        non_string_entries = 0
        missing_span_tags = 0
        try:
            span_tags = get_llmobs_tags(span) or {}
            for cost_tag in cost_tags:
                if not isinstance(cost_tag, str):
                    log.warning("cost_tags entries must be strings. Skipping entry %r.", cost_tag)
                    non_string_entries += 1
                    continue
                if cost_tag not in span_tags:
                    log.warning(
                        "cost_tags entry %r must reference a key present in span tags. Skipping entry.", cost_tag
                    )
                    missing_span_tags += 1
                    continue
                if cost_tag not in validated_cost_tags:
                    validated_cost_tags.append(cost_tag)
            return validated_cost_tags or None
        finally:
            if non_string_entries:
                telemetry.record_cost_tags_submitted(
                    span, count=non_string_entries, source=source, state="error", reason="non_string_entry"
                )
            if missing_span_tags:
                telemetry.record_cost_tags_submitted(
                    span, count=missing_span_tags, source=source, state="error", reason="missing_span_tag"
                )
            if validated_cost_tags:
                telemetry.record_cost_tags_submitted(
                    span, count=len(validated_cost_tags), source=source, state="success"
                )

    @classmethod
    def _tag_embedding_io(
        cls, span: Span, input_documents: Any = None, output_text: Any = None
    ) -> tuple[Optional[str], Optional[str]]:
        """Tags input documents and output text for embedding-kind spans.
        Will be mapped to span's `meta.{input,output}.text` fields.
        """
        if input_documents is not None:
            try:
                if not isinstance(input_documents, Documents):
                    input_documents = Documents(input_documents)
                if input_documents.documents:
                    _annotate_llmobs_span_data(span, input_documents=input_documents.documents)
            except TypeError:
                return "Failed to parse input documents.", "invalid_embedding_io"
        if output_text is None:
            return None, None
        _annotate_llmobs_span_data(span, output_value=str(output_text))
        return None, None

    @classmethod
    def _tag_retrieval_io(
        cls, span: Span, input_text: Any = None, output_documents: Any = None
    ) -> tuple[Optional[str], Optional[str]]:
        """Tags input text and output documents for retrieval-kind spans.
        Will be mapped to span's `meta.{input,output}.text` fields.
        """
        if input_text is not None:
            _annotate_llmobs_span_data(span, input_value=safe_json(input_text))
        if output_documents is None:
            return None, None
        try:
            if not isinstance(output_documents, Documents):
                output_documents = Documents(output_documents)
            if not output_documents.documents:
                return None, None
            _annotate_llmobs_span_data(span, output_documents=output_documents.documents)
        except TypeError:
            return "Failed to parse output documents.", "invalid_retrieval_io"
        return None, None

    @classmethod
    def _tag_text_io(cls, span: Span, input_value: Any = None, output_value: Any = None) -> None:
        """Tags input/output values for non-LLM kind spans.
        Will be mapped to span's `meta.{input,output}.values` fields.
        """
        if input_value is not None:
            _annotate_llmobs_span_data(span, input_value=safe_json(input_value))
        if output_value is not None:
            _annotate_llmobs_span_data(span, output_value=safe_json(output_value))

    @classmethod
    def _tag_freeform_io(cls, span: Span, input_value: Any = None, output_value: Any = None) -> None:
        """Tags input/output values for experient spans.
        Will be mapped to span's `meta.{input,output}` fields.
        this is meant to be non restrictive on user's data, experiments allow
        arbitrary structured or non structured IO values in its spans
        """
        if input_value is not None:
            _annotate_llmobs_span_data(span, experiment_input=input_value)
        if output_value is not None:
            _annotate_llmobs_span_data(span, experiment_output=output_value)

    @classmethod
    def submit_evaluation(
        cls,
        label: str,
        metric_type: str,
        value: Union[str, int, float, bool],
        span: Optional[dict[str, Any]] = None,
        span_with_tag_value: Optional[dict[str, str]] = None,
        tags: Optional[dict[str, str]] = None,
        ml_app: Optional[str] = None,
        timestamp_ms: Optional[int] = None,
        metadata: Optional[dict[str, object]] = None,
        assessment: Optional[str] = None,
        reasoning: Optional[str] = None,
        eval_scope: str = "span",
        agent_service: Optional[str] = None,
    ) -> None:
        """
        Submits a custom evaluation metric for a given span or trace.

        :param str label: The name of the evaluation metric.
        :param str metric_type: The type of the evaluation metric. One of "categorical", "score", "boolean".
        :param value: The value of the evaluation metric.
                      Must be a string (categorical), integer (score), float (score), or boolean (boolean).
        :param dict span: A dictionary of shape {'span_id': str, 'trace_id': str} uniquely identifying
                            the span associated with this evaluation.
        :param dict span_with_tag_value: A dictionary with the format {'tag_key': str, 'tag_value': str}
                            uniquely identifying the span associated with this evaluation.
        :param tags: A dictionary of string key-value pairs to tag the evaluation metric with.
        :param str ml_app: Deprecated. Use ``agent_service`` instead.
        :param str agent_service: The agent service for this evaluation metric.
        :param int timestamp_ms: The unix timestamp in milliseconds when the evaluation metric result was generated.
                                    If not set, the current time will be used.
        :param dict metadata: A JSON serializable dictionary of key-value metadata pairs relevant to the
                                evaluation metric.
        :param str assessment: An assessment of this evaluation. Must be either "pass" or "fail".
        :param str reasoning: An explanation of the evaluation result.
        :param str eval_scope: The scope of the evaluation. One of "span" (default) or "trace".
                                Use "trace" to associate the evaluation with an entire trace (the span provided
                                via `span` should be the root span).
        """
        if cls.enabled is False:
            log.debug(
                "LLMObs.submit_evaluation() called when LLMObs is not enabled. ",
                "Evaluation metric data will not be sent.",
            )
            return

        telemetry_context = _SubmissionTelemetryContext(metric_type=metric_type)
        try:
            evaluation_metric = _build_evaluation_metric_event(
                label=label,
                metric_type=metric_type,
                value=value,
                span=span,
                span_with_tag_value=span_with_tag_value,
                tags=tags,
                ml_app=ml_app,
                timestamp_ms=timestamp_ms,
                metadata=metadata,
                assessment=assessment,
                reasoning=reasoning,
                eval_scope=eval_scope,
                agent_service=agent_service,
                otel_trace_enabled=config._otel_trace_enabled,
                resolve_agent_service=_resolve_agent_service,
                submission_error_cls=LLMObsSubmitEvaluationError,
                telemetry_context=telemetry_context,
            )
            cls._instance._llmobs_eval_metric_writer.enqueue(evaluation_metric)
        finally:
            telemetry.record_llmobs_submit_evaluation(
                telemetry_context.join_on,
                telemetry_context.metric_type,
                telemetry_context.error,
            )

    @classmethod
    def submit_feedback(
        cls,
        label: str,
        metric_type: str,
        value: Union[str, int, float, bool, dict[str, JSONType]],
        submitter: FeedbackSubmitter,
        span: Optional[ExportedLLMObsSpan] = None,
        span_id: Optional[str] = None,
        trace_id: Optional[str] = None,
        session_id: Optional[str] = None,
        feedback_join_key: Optional[str] = None,
        tags: Optional[dict[str, str]] = None,
        ml_app: Optional[str] = None,
        timestamp_ms: Optional[int] = None,
        assessment: Optional[str] = None,
        reasoning: Optional[str] = None,
        agent_service: Optional[str] = None,
    ) -> None:
        """Submits end-user feedback for a span, trace, session, or external entity.

        Exactly one feedback target must be provided. Pass ``span=LLMObs.export_span()``
        or ``span_id`` to target a span, ``trace_id`` to target a trace, ``session_id``
        to target a session, or ``feedback_join_key`` to target a customer-defined
        external entity.

        :param str label: The name of the feedback metric.
        :param str metric_type: The feedback value type. One of "categorical", "score",
                                "boolean", "json", or "text".
        :param value: The feedback value. Its type must match ``metric_type``.
        :param FeedbackSubmitter submitter: The submitter, containing a non-empty string
                                             ``id`` and an optional string ``type``.
        :param ExportedLLMObsSpan span: Span identifier generated by ``LLMObs.export_span()``.
        :param str span_id: The ID of the span associated with the feedback.
        :param str trace_id: The ID of the trace associated with the feedback.
        :param str session_id: The ID of the session associated with the feedback.
        :param str feedback_join_key: A customer-defined key associated with the feedback.
        :param tags: A dictionary of string key-value pairs to tag the feedback with.
        :param str ml_app: Deprecated. Use ``agent_service`` instead.
        :param int timestamp_ms: The Unix timestamp in milliseconds when the feedback was generated.
                                  If not set, the current time is used.
        :param str assessment: An assessment of this feedback. Must be either "pass" or "fail".
        :param str reasoning: An explanation of the feedback.
        :param str agent_service: The agent service for this feedback.
        """
        if cls.enabled is False:
            log.debug(
                "LLMObs.submit_feedback() called when LLMObs is not enabled. ",
                "Feedback data will not be sent.",
            )
            return

        telemetry_context = _SubmissionTelemetryContext(metric_type=metric_type)
        try:
            feedback_metric = _build_feedback_metric_event(
                label=label,
                metric_type=metric_type,
                value=value,
                submitter=submitter,
                span=span,
                span_id=span_id,
                trace_id=trace_id,
                session_id=session_id,
                feedback_join_key=feedback_join_key,
                tags=tags,
                ml_app=ml_app,
                timestamp_ms=timestamp_ms,
                assessment=assessment,
                reasoning=reasoning,
                agent_service=agent_service,
                resolve_agent_service=_resolve_agent_service,
                submission_error_cls=LLMObsSubmitEvaluationError,
                telemetry_context=telemetry_context,
            )
            cls._instance._llmobs_eval_metric_writer.enqueue(feedback_metric)
        finally:
            telemetry.record_llmobs_submit_feedback(
                telemetry_context.target_type,
                telemetry_context.metric_type,
                telemetry_context.error,
            )

    @classmethod
    def get_spans(
        cls,
        trace_id: Optional[str] = None,
        span_id: Optional[str] = None,
        query: Optional[str] = None,
        span_kind: Optional[str] = None,
        span_name: Optional[str] = None,
        ml_app: Optional[str] = None,
        tags: Optional[dict[str, str]] = None,
        from_date: str = "now-7d",
        to_date: str = "now",
        sort: str = "timestamp",
        include_attachments: bool = True,
        limit: int = 10,
        agent_service: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """
        Retrieves LLM span events from the Datadog platform API.

        :param str trace_id: Filter spans by trace ID.
        :param str span_id: Filter to a specific span by ID.
        :param str query: Filter spans using EVP query syntax.
        :param str span_kind: Filter by span kind. One of: ``agent``, ``workflow``, ``llm``,
                               ``tool``, ``task``, ``embedding``, ``retrieval``.
        :param str span_name: Filter by span name.
        :param str ml_app: Deprecated. Use ``agent_service`` instead.
        :param str agent_service: Filter by agent service name. Defaults to ``DD_LLMOBS_ML_APP``,
                                    service name, or the default ML app name.
        :param dict tags: Filter by tag key-value pairs, e.g. ``{"utterance_id": "123"}``.
        :param str from_date: Start of the time range. Accepts ISO 8601, date math
                               (e.g. ``"now-7d"``), or millisecond timestamps. Default: ``"now-7d"``.
        :param str to_date: End of the time range. Same formats as ``from_date``. Default: ``"now"``.
        :param str sort: Sort order. ``"timestamp"`` for earliest-first (default),
                          ``"-timestamp"`` for latest-first.
        :param bool include_attachments: If ``True`` (default), span input/output content larger
                                          than 25KB is fetched from blob storage and inlined into
                                          the response. If ``False``, truncated values are returned.
        :param int limit: Maximum number of spans to fetch per page (1–5000). Default: 10.
        :returns: A flat list of span attribute dicts. Each dict contains fields such as
                  ``span_id``, ``trace_id``, ``name``, ``span_kind``, ``start_ns``, ``duration``,
                  ``input``, ``output``, ``metrics``, and ``tags``.
        :rtype: list[dict]
        """
        ml_app = resolve_ml_app(_resolve_agent_service(agent_service, ml_app))

        optional_filters = (
            ("trace_id", trace_id),
            ("span_id", span_id),
            ("query", query),
            ("span_kind", span_kind),
            ("span_name", span_name),
            ("ml_app", ml_app),
        )

        base_params: dict[str, Any] = {
            "filter[from]": from_date,
            "filter[to]": to_date,
            "sort": sort,
            "include_attachments": str(include_attachments).lower(),
            "page[limit]": limit,
        }
        for key, val in optional_filters:
            if val is not None:
                base_params[f"filter[{key}]"] = val

        for k, v in (tags or {}).items():
            base_params[f"filter[tag][{k}]"] = v

        return cls._instance._api_client.get_spans(base_params)

    @classmethod
    def _inject_llmobs_context(
        cls,
        span_context: Context,
        request_headers: dict[str, str],
        extra_baggage: Optional[dict[str, Optional[str]]] = None,
    ) -> None:
        """Stamp the active LLMObs context onto an outbound request.

        Written to both carriers: `_dd.p.llmobs_*` tags on span_context._meta (legacy, rides
        x-datadog-tags) and `llmobs.*` baggage items, which survive if APM trace headers are dropped.
        The baggage items go into `extra_baggage`, which the propagator merges into this request's
        header only: span_context's baggage is shared by the whole trace and by concurrent
        injections, so a request-scoped parent ID must never be stored there.
        """
        if cls.enabled is False:
            return

        active_span = cls._instance._llmobs_context_provider.active()
        active_context = active_span.context if isinstance(active_span, Span) else active_span

        parent_id = str(active_context.span_id) if active_context is not None else ROOT_PARENT_ID

        ml_app = None
        if isinstance(active_span, Span):
            # meta_struct holds canonical hex so have to convert to decimal wire format
            ml_app = get_llmobs_ml_app(active_span)
            hex_trace_id = get_llmobs_trace_id(active_span)
            wire_trace_id = _trace_id_to_wire(hex_trace_id)
            # The headers must carry a real sampling decision, so force one now and freeze it. Tags set on
            # the root after this point can no longer change it.
            sample_rate, sampling_decision = cls._instance._resolve_sampling(active_span)
        elif active_context is not None:
            # Context._meta always holds decimal wire format so we can read directly
            ml_app = resolve_ml_app(active_context._meta.get(PROPAGATED_ML_APP_KEY))
            wire_trace_id = active_context._meta.get(PROPAGATED_LLMOBS_TRACE_ID_KEY) or str(generate_128bit_trace_id())
            hex_trace_id = active_context._meta.get(LLMOBS_TRACE_ID_HEX_CTX_KEY) or _normalize_wire_trace_id_to_hex(
                wire_trace_id
            )
            sample_rate = active_context._meta.get(PROPAGATED_SAMPLE_RATE)
            sampling_decision = active_context._meta.get(PROPAGATED_SAMPLING_DECISION)
            # After a baggage-only hop the session exists only on the LLMObs context: the APM context
            # was extracted without x-datadog-tags, so it has no _dd.p.llmobs_sid to forward.
            # First writer wins, as in _start_span, so a trace-level session is never replaced.
            session_id = active_context._meta.get(PROPAGATED_SESSION_ID_KEY)
            if session_id and span_context._meta.get(PROPAGATED_SESSION_ID_KEY) is None:
                span_context._meta[PROPAGATED_SESSION_ID_KEY] = session_id
        else:
            new_trace_id = generate_128bit_trace_id()
            ml_app = resolve_ml_app()
            wire_trace_id = str(new_trace_id)
            hex_trace_id = format_trace_id(new_trace_id)
            sample_rate = None
            sampling_decision = None

        span_context._meta[PROPAGATED_PARENT_ID_KEY] = parent_id
        if wire_trace_id:
            span_context._meta[PROPAGATED_LLMOBS_TRACE_ID_KEY] = wire_trace_id

        if ml_app is not None:
            span_context._meta[PROPAGATED_ML_APP_KEY] = ml_app
        if sample_rate is not None:
            span_context._meta[PROPAGATED_SAMPLE_RATE] = sample_rate
        # Kept local for the baggage below: span_context._meta is shared by the whole APM trace, so
        # reading it back can return another LLMObs trace's decision.
        decision: Optional[str] = getattr(sampling_decision, "value", sampling_decision)
        if decision is not None:
            span_context._meta[PROPAGATED_SAMPLING_DECISION] = decision

        # Propagate the nearest agent so spans in the downstream process attribute correctly.
        # Stamped last so the budget check sees the full tagset; degrades to id-only (or drops)
        # rather than overflowing x-datadog-tags.
        parent_agent_name, parent_agent_span_id, _ = _resolve_parent_agent(active_span)
        _stamp_agent_attribution(span_context._meta, parent_agent_name, parent_agent_span_id)

        if extra_baggage is None:
            return
        # Same values as the tags above, but baggage is not subject to the x-datadog-tags budget.
        baggage_values: dict[str, Optional[str]] = {
            BAGGAGE_PARENT_ID_KEY: parent_id,
            # Baggage wire contract is to use hex trace IDs (Decimal wire format is legacy)
            BAGGAGE_LLMOBS_TRACE_ID_KEY: hex_trace_id,
            BAGGAGE_ML_APP_KEY: ml_app,
            BAGGAGE_SESSION_ID_KEY: span_context._meta.get(PROPAGATED_SESSION_ID_KEY),
            BAGGAGE_SAMPLE_RATE_KEY: sample_rate,
            BAGGAGE_SAMPLING_DECISION_KEY: decision,
            BAGGAGE_PARENT_AGENT_ID_KEY: parent_agent_span_id,
            BAGGAGE_PARENT_AGENT_NAME_KEY: (
                _truncate_to_encoded_bytes(parent_agent_name, BAGGAGE_AGENT_NAME_MAX_ENCODED_BYTES)
                if parent_agent_name is not None
                else None
            ),
        }
        # None drops the key from this request, so inbound `llmobs.*` items are never forwarded
        # alongside (or instead of) ours. Without an LLMObs context there is nothing to send.
        for baggage_key, value in baggage_values.items():
            extra_baggage[baggage_key] = _baggage_value(value) if active_context is not None else None

    @classmethod
    def inject_distributed_headers(cls, request_headers: dict[str, str], span: Optional[Span] = None) -> dict[str, str]:
        """Injects the span's distributed context into the given request headers."""
        if cls.enabled is False:
            log.warning(
                "LLMObs.inject_distributed_headers() called when LLMObs is not enabled. "
                "Distributed context will not be injected."
            )
            return request_headers
        error = None
        # Validated at runtime because callers may not be type-checked.
        request_headers_arg: object = request_headers
        try:
            if not isinstance(request_headers_arg, dict):
                error = "invalid_request_headers"
                raise LLMObsInjectDistributedHeadersError(
                    "request_headers must be a dictionary of string key-value pairs."
                )
            if span is None:
                span = cls._instance.tracer.current_span()
            if span is None:
                error = "no_active_span"
                raise LLMObsInjectDistributedHeadersError("No span provided and no currently active span found.")
            if not isinstance(span, Span):
                raise LLMObsInjectDistributedHeadersError(
                    "span must be a valid Span object. Distributed context will not be injected."
                )
            HTTPPropagator.inject(span.context, request_headers)
            return request_headers
        finally:
            telemetry.record_inject_distributed_headers(error)

    @staticmethod
    def _select_propagated_carrier(context: Context) -> tuple[Optional[str], str]:
        """Pick the carrier to read all inbound LLMObs fields from: "baggage", "tags", or None.

        Baggage is the primary carrier. A tag parent that differs from the baggage parent means a
        tag-only hop (older dd-trace-py, or an SDK without the baggage carrier) sat in between and
        forwarded stale baggage, so the tags win. Reading every field from one carrier keeps two
        hops' contexts from being spliced together.

        Also returns the decision for telemetry: "baggage", "tags" (no baggage parent),
        "stale_baggage" (the tags won over a different baggage parent), or "none".
        """
        tag_parent = context._meta.get(PROPAGATED_PARENT_ID_KEY)
        # `restart` severs the inbound trace but keeps baggage; honor the boundary for LLMObs too.
        if config._propagation_behavior_extract == _PROPAGATION_BEHAVIOR_RESTART:
            baggage_parent = None
        else:
            baggage_parent = context.get_baggage_item(BAGGAGE_PARENT_ID_KEY)
        if baggage_parent is None:
            return ("tags", "tags") if tag_parent is not None else (None, "none")
        if tag_parent not in (None, ROOT_PARENT_ID) and baggage_parent != tag_parent:
            return "tags", "stale_baggage"
        return "baggage", "baggage"

    @classmethod
    def _activate_llmobs_distributed_context(cls, request_headers: dict[str, str], context: Context) -> None:
        error = None
        carrier_decision = None
        try:
            if cls.enabled is False:
                return
            carrier, carrier_decision = cls._select_propagated_carrier(context)
            # Both carriers name the same parent, so one hop wrote them and a field missing from
            # baggage can come from the tags.
            tags_match = carrier == "baggage" and context._meta.get(
                PROPAGATED_PARENT_ID_KEY
            ) == context.get_baggage_item(BAGGAGE_PARENT_ID_KEY)
            if carrier == "baggage":

                def read(propagated_key: str) -> Optional[str]:
                    value = context.get_baggage_item(PROPAGATED_KEY_TO_BAGGAGE_KEY[propagated_key])
                    if value is None and tags_match:
                        return context._meta.get(propagated_key)
                    return str(value) if value is not None else None

            else:

                def read(propagated_key: str) -> Optional[str]:
                    return context._meta.get(propagated_key)

            _parent_id = read(PROPAGATED_PARENT_ID_KEY) if carrier is not None else None
            if _parent_id is None or _parent_id == ROOT_PARENT_ID:
                error = "missing_parent_id"
                log.debug("Failed to extract LLMObs parent ID from request headers.")
                # A request without LLMObs context starts a new trace: clear the context an earlier
                # request on this thread or task activated, so it is not taken as the parent.
                cls._instance._llmobs_context_provider.activate(None)
                return
            try:
                parent_id = int(_parent_id)
            except ValueError:
                error = "invalid_parent_id"
                log.warning("Failed to parse LLMObs parent ID from request headers.")
                cls._instance._llmobs_context_provider.activate(None)
                return
            # Read explicitly, not through read(): baggage carries the canonical form, the tag carries decimal.
            hex_llmobs_trace_id = None
            if carrier == "baggage":
                hex_llmobs_trace_id = context.get_baggage_item(BAGGAGE_LLMOBS_TRACE_ID_KEY)
                if hex_llmobs_trace_id is not None and not _is_canonical_trace_id(hex_llmobs_trace_id):
                    log.debug("Ignoring a non-canonical LLMObs trace ID in baggage: %r", hex_llmobs_trace_id)
                    hex_llmobs_trace_id = None
            if hex_llmobs_trace_id is not None:
                parent_llmobs_trace_id = _trace_id_to_wire(hex_llmobs_trace_id)
            else:
                parent_llmobs_trace_id = (
                    context._meta.get(PROPAGATED_LLMOBS_TRACE_ID_KEY) if carrier == "tags" or tags_match else None
                )
            if parent_llmobs_trace_id is None:
                error = "missing_parent_llmobs_trace_id"
                if context.trace_id:
                    log.debug(
                        "Failed to extract LLMObs trace ID from request headers. Expected string, got None. "
                        "Defaulting to the corresponding APM trace ID."
                    )
                    parent_llmobs_trace_id = str(context.trace_id)
                else:
                    log.debug(
                        "Failed to extract LLMObs trace ID from request headers and no APM trace ID is "
                        "available. A new LLMObs trace ID will be generated."
                    )
            llmobs_context = Context(trace_id=context.trace_id, span_id=parent_id)
            if parent_llmobs_trace_id is not None:
                llmobs_context._meta[PROPAGATED_LLMOBS_TRACE_ID_KEY] = parent_llmobs_trace_id
            if hex_llmobs_trace_id is not None:
                llmobs_context._meta[LLMOBS_TRACE_ID_HEX_CTX_KEY] = hex_llmobs_trace_id
            for propagated_key in (
                PROPAGATED_ML_APP_KEY,
                PROPAGATED_SAMPLE_RATE,
                PROPAGATED_SAMPLING_DECISION,
                PROPAGATED_SESSION_ID_KEY,
                PROPAGATED_PARENT_AGENT_ID_KEY,
                PROPAGATED_PARENT_AGENT_NAME_KEY,
            ):
                value = read(propagated_key)
                if value is not None:
                    llmobs_context._meta[propagated_key] = value
            cls._instance._llmobs_context_provider.activate(llmobs_context)
        finally:
            telemetry.record_activate_distributed_headers(error, carrier=carrier_decision)

    @classmethod
    def activate_distributed_headers(cls, request_headers: dict[str, str]) -> None:
        """
        Activates distributed tracing headers for the current request.

        :param request_headers: A dictionary containing the headers for the current request.
        """
        if cls.enabled is False:
            log.warning(
                "LLMObs.activate_distributed_headers() called when LLMObs is not enabled. "
                "Distributed context will not be activated."
            )
            return
        # HTTPPropagator.extract is untyped; ddtrace.propagation.http is still exempt in mypy.ini.
        context = HTTPPropagator.extract(request_headers)  # type: ignore[no-untyped-call]
        cls._instance.tracer.context_provider.activate(context)
        cls._instance._activate_llmobs_distributed_context(request_headers, context)


# Initialize the default LLMObs instance before exposing the service to integrations.
LLMObs._instance = LLMObs()

# BaseLLMIntegration depends on this lightweight API instead of importing this
# module during integration auto-patching. Register only after LLMObs is fully
# initialized so integrations can be imported during an experiment import.
register_llmobs_service(LLMObs)
