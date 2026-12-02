"""Apply a model A/B assignment to an outgoing request and record it on the span."""

from typing import Any
from typing import Optional

from ddtrace import config
from ddtrace.ext import SpanTypes
from ddtrace.internal.logger import get_logger
from ddtrace.llmobs._model_ab import eligibility
from ddtrace.llmobs._model_ab import resolve
from ddtrace.llmobs._model_ab.resolve import Assignment
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs._utils import _annotate_llmobs_span_data
from ddtrace.llmobs._utils import _get_nearest_llmobs_ancestor
from ddtrace.llmobs._utils import get_llmobs_ml_app


log = get_logger(__name__)

# Which experiment arm produced this call. Written only when an assignment was resolved.
TAG_FLAG = "_dd.ab_flag"
TAG_VARIANT = "_dd.ab_variant"
TAG_ALLOCATION = "_dd.ab_allocation"
TAG_MODEL = "_dd.ab_model"
TAG_ERROR = "_dd.ab_error"

# Every attribution tag this module writes. Tests assert against this tuple rather than string
# literals, so a rename cannot leave a negative assertion silently matching nothing.
MODEL_AB_TAGS = (
    TAG_FLAG,
    TAG_VARIANT,
    TAG_ALLOCATION,
    TAG_MODEL,
    TAG_ERROR,
)

# The model the application itself asked for, written on every span whose call is eligible for model
# A/B, whether or not an experiment is running. Its presence is the signal the UI queries to decide
# whether the one-click experience can be offered for an ML app at all, so the name is a cross-team
# contract: the FE reads `@_dd.ab_base_model` (agreed with Yakov, 2026-11-30).
TAG_BASE_MODEL = "_dd.ab_base_model"

# Why a call was not eligible. Our own diagnostic, so an exclusion can be explained rather than
# merely observed as a missing base-model tag.
TAG_INELIGIBLE_REASON = "_dd.ab_ineligible_reason"

# Per-trace assignment cache, held on the LLMObs root span so it lives exactly as long as the trace.
_ASSIGNMENTS_CTX_KEY = "_ml_obs.model_ab.assignments"


def tag_eligibility(
    span: _LLMObsSpan, eligible: bool, model: Optional[str] = None, reason: Optional[str] = None
) -> None:
    """Record whether this call is eligible for model A/B, so the UI can offer (or explain) it.

    Eligible calls are tagged with ``model`` - the model the application asked for - under
    :data:`TAG_BASE_MODEL`. Ineligible ones are tagged with the criterion that rejected them.
    """
    key, value = (TAG_BASE_MODEL, model) if eligible else (TAG_INELIGIBLE_REASON, reason)
    if value:
        _annotate_llmobs_span_data(span, tags={key: value})


def tag_unsupported_codepath(span: _LLMObsSpan, model: Optional[str], model_provider: str) -> None:
    """Mark an LLM call on a path that bypasses tracing as ineligible, so the exclusion is visible.

    The integration normally stamps the span kind at finish, which these paths never reach; without
    it LLMObs drops the span event and the exclusion would vanish with it.
    """
    _annotate_llmobs_span_data(span, kind="llm", model_name=model, model_provider=model_provider)
    tag_eligibility(span, False, reason=eligibility.UNSUPPORTED_CODEPATH)


def apply_assignment(span: _LLMObsSpan, kwargs: dict[str, Any]) -> Optional[Assignment]:
    """Swap ``kwargs["model"]`` for the assigned variant and tag the span.

    Only the LLM span is tagged, as model_name and model_provider are: an ancestor holds one value
    per tag, so two assignments in one trace would overwrite each other's attribution there.

    Mutates ``kwargs`` in place; the caller passes that same dict to the provider. Returns the
    assignment that was applied, or None if the request was left untouched.

    Never raises: a failure here must not break the application's LLM call.
    """
    try:
        if not config._llmobs_model_ab_enabled or span.span_type != SpanTypes.LLM:
            return None
        model = kwargs.get("model")
        result = eligibility.check_eligibility(span, kwargs)
        tag_eligibility(span, result.eligible, model, result.reason)
        if not result.eligible:
            return None
        assignment = _assignment_for_trace(span, kwargs["model"])
        if assignment is None:
            return None
        tags = {TAG_FLAG: assignment.flag_key, TAG_VARIANT: assignment.variant, TAG_MODEL: assignment.model}
        if assignment.allocation:
            tags[TAG_ALLOCATION] = assignment.allocation
        _annotate_llmobs_span_data(span, tags=tags)
        kwargs["model"] = assignment.model
        return assignment
    except Exception:
        log.debug("model A/B: failed to apply an assignment", exc_info=True)
        return None


def _assignment_for_trace(span: _LLMObsSpan, model: str) -> Optional[Assignment]:
    """Resolve once per LLMObs trace and (ml_app, model), so a flag change never reassigns a running trace.

    Held on the topmost LLMObs span, not the APM local root: one web request can run many LLMObs
    traces for different subjects, and they must not share an assignment.
    """
    root = span
    while (parent := _get_nearest_llmobs_ancestor(root)) is not None:
        root = parent
    cache: Optional[dict[tuple[Optional[str], str], Optional[Assignment]]] = root._get_ctx_item(_ASSIGNMENTS_CTX_KEY)
    if cache is None:
        cache = {}
        root._set_ctx_item(_ASSIGNMENTS_CTX_KEY, cache)
    key = (get_llmobs_ml_app(span), model)
    if key not in cache:
        try:
            cache[key] = resolve.resolve_assignment(span, model)
        except Exception:
            log.debug("model A/B: flag evaluation raised", exc_info=True)
            cache[key] = None
    return cache[key]


def tag_assignment_error(span: _LLMObsSpan, reason: str, model: str) -> None:
    """Record that the assigned model could not be used, and which model answered instead."""
    _annotate_llmobs_span_data(span, tags={TAG_ERROR: reason, TAG_MODEL: model})
