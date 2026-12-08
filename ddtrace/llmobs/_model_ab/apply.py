"""Apply a model A/B assignment to an outgoing request and record it on the span."""

from typing import Any
from typing import Optional

from ddtrace import config
from ddtrace.ext import SpanTypes
from ddtrace.internal import forksafe
from ddtrace.internal.logger import get_logger
from ddtrace.llmobs._model_ab import eligibility
from ddtrace.llmobs._model_ab import resolve
from ddtrace.llmobs._model_ab import subject
from ddtrace.llmobs._model_ab.resolve import Assignment
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs._utils import _annotate_llmobs_span_data
from ddtrace.llmobs._utils import _get_nearest_llmobs_ancestor
from ddtrace.llmobs._utils import get_llmobs_ml_app


log = get_logger(__name__)

# The model the application itself asked for, written on every span whose call is eligible for model
# A/B, whether or not an experiment is running. The UI reads it to tell which ML apps can run one.
TAG_BASE_MODEL = "_dd.ab_base_model"

# Why the assigned model could not be used and the call fell back to the original one.
TAG_ERROR = "_dd.ab_error"

# Every tag this module writes. Tests assert against this tuple rather than string literals, so a
# rename cannot leave a negative assertion silently matching nothing.
MODEL_AB_TAGS = (TAG_BASE_MODEL, TAG_ERROR)

# Per-trace assignment cache, held on the LLMObs root span so it lives exactly as long as the trace.
_ASSIGNMENTS_CTX_KEY = "_ml_obs.model_ab.assignments"


def apply_assignment(span: _LLMObsSpan, kwargs: dict[str, Any], provider: str) -> Optional[Assignment]:
    """Swap ``kwargs["model"]`` for the assigned variant.

    Tags an eligible LLM span with the model the application asked for, so the UI can offer the
    one-click experience. Only the LLM span is tagged, as model_name and model_provider are.

    Mutates ``kwargs`` in place; the caller passes that same dict to the provider. Returns the
    assignment that was applied, or None if the request was left untouched.

    Never raises: a failure here must not break the application's LLM call.
    """
    try:
        if not config._llmobs_model_ab_enabled or span.span_type != SpanTypes.LLM:
            return None
        result = eligibility.check_eligibility(span, kwargs, provider)
        if not result.eligible:
            log.debug("model A/B: call is not eligible: %s", result.reason)
            return None
        _annotate_llmobs_span_data(span, tags={TAG_BASE_MODEL: kwargs["model"]})
        assignment = _assignment_for_trace(span, kwargs["model"])
        if assignment is None:
            return None
        kwargs["model"] = assignment.model
        return assignment
    except Exception:
        log.debug("model A/B: failed to apply an assignment", exc_info=True)
        return None


# Sibling threads can share a trace: the check, evaluation and store must be one step, or two of them could
# evaluate different flag versions for the same subject. Evaluation is in-process, so holding it is cheap.
_lock = forksafe.Lock()


class _TraceEntry:
    """What one LLMObs trace resolved for an (ml_app, model): the flag's subject type, then per subject."""

    __slots__ = ("subject_type", "by_subject")

    def __init__(self, subject_type: Optional[str]) -> None:
        self.subject_type = subject_type
        self.by_subject: dict[str, Optional[Assignment]] = {}


def _assignment_for_trace(span: _LLMObsSpan, model: str) -> Optional[Assignment]:
    """Resolve once per LLMObs trace, (ml_app, model) and subject, so a flag change never reassigns a running trace.

    The subject is checked on every call: a call without one gets no override even when another call in
    the trace has one, and calls for different subjects are assigned, and exposed, separately.

    Held on the topmost LLMObs span, not the APM local root: one web request can run many LLMObs
    traces for different subjects, and they must not share an assignment.
    """
    with _lock:
        root = span
        while (parent := _get_nearest_llmobs_ancestor(root)) is not None:
            root = parent
        cache: Optional[dict[tuple[Optional[str], str], _TraceEntry]] = root._get_ctx_item(_ASSIGNMENTS_CTX_KEY)
        if cache is None:
            cache = {}
            root._set_ctx_item(_ASSIGNMENTS_CTX_KEY, cache)
        key = (get_llmobs_ml_app(span), model)
        entry = cache.get(key)
        if entry is None:
            # Fixed for the trace: a flag delivered or changed mid-trace applies to the next trace.
            entry = cache[key] = _TraceEntry(resolve.flag_subject_type(span, model))
        if entry.subject_type is None:
            return None
        subject_ = subject.resolve_subject(span, entry.subject_type)
        if subject_ is None:
            return None
        if subject_.value not in entry.by_subject:
            if resolve.flag_subject_type(span, model) != entry.subject_type:
                # The flag now keys on another subject type: evaluating would bucket and expose the wrong subject.
                entry.by_subject[subject_.value] = None
                return None
            try:
                entry.by_subject[subject_.value] = resolve.resolve_assignment(span, model, subject_)
            except Exception:
                log.debug("model A/B: flag evaluation raised", exc_info=True)
                entry.by_subject[subject_.value] = None
        return entry.by_subject[subject_.value]


def tag_assignment_error(span: _LLMObsSpan, reason: str) -> None:
    """Record that the assigned model could not be used, so the call fell back to the original one."""
    _annotate_llmobs_span_data(span, tags={TAG_ERROR: reason})
