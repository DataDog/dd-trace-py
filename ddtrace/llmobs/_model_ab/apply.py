"""Apply a model A/B assignment to an outgoing request and record it on the span."""

from typing import Any
from typing import Optional

from ddtrace.llmobs._model_ab.resolve import Assignment
from ddtrace.trace import Span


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


def tag_eligibility(span: Span, eligible: bool, model: Optional[str] = None, reason: Optional[str] = None) -> None:
    """Record whether this call is eligible for model A/B, so the UI can offer (or explain) it.

    Eligible calls are tagged with ``model`` - the model the application asked for - under
    :data:`TAG_BASE_MODEL`. Ineligible ones are tagged with the criterion that rejected them.
    """
    raise NotImplementedError


def apply_assignment(span: Span, kwargs: dict[str, Any]) -> Optional[Assignment]:
    """Swap ``kwargs["model"]`` for the assigned variant and tag the span and its LLMObs ancestors.

    Mutates ``kwargs`` in place; the caller passes that same dict to the provider. Returns the
    assignment that was applied, or None if the request was left untouched.

    Never raises: a failure here must not break the application's LLM call.
    """
    raise NotImplementedError


def tag_assignment_error(span: Span, reason: str, exc: Optional[BaseException] = None) -> None:
    """Record that the assigned model could not be used, so the experiment can exclude this call."""
    raise NotImplementedError
