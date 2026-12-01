"""Apply a model A/B assignment to an outgoing request and record it on the span."""

from typing import Any
from typing import Optional

from ddtrace.llmobs._model_ab.resolve import Assignment
from ddtrace.trace import Span


TAG_FLAG = "model_ab_flag"
TAG_VARIANT = "model_ab_variant"
TAG_ALLOCATION = "model_ab_allocation"
TAG_ORIGINAL_MODEL = "model_ab_original_model"
TAG_MODEL = "model_ab_model"
TAG_ERROR = "model_ab_error"

# Every tag this module writes. Tests assert against this tuple rather than string literals, so a
# rename cannot leave a negative assertion silently matching nothing.
MODEL_AB_TAGS = (
    TAG_FLAG,
    TAG_VARIANT,
    TAG_ALLOCATION,
    TAG_ORIGINAL_MODEL,
    TAG_MODEL,
    TAG_ERROR,
)

# Set on every LLM span whose call could be overridden, whether or not an experiment is running.
TAG_ELIGIBLE = "model_ab_eligible"
TAG_INELIGIBLE_REASON = "model_ab_ineligible_reason"


def tag_eligibility(span: Span, eligible: bool, reason: Optional[str] = None) -> None:
    """Record whether this call was patchable, so the UI can offer (or explain) the feature."""
    raise NotImplementedError


def apply_assignment(span: Span, kwargs: dict[str, Any], base_url: Optional[str]) -> Optional[Assignment]:
    """Swap ``kwargs["model"]`` for the assigned variant and tag the span and its LLMObs ancestors.

    Mutates ``kwargs`` in place; the caller passes that same dict to the provider. Returns the
    assignment that was applied, or None if the request was left untouched.

    Never raises: a failure here must not break the application's LLM call.
    """
    raise NotImplementedError


def tag_assignment_error(span: Span, reason: str, exc: Optional[BaseException] = None) -> None:
    """Record that the assigned model could not be used, so the experiment can exclude this call."""
    raise NotImplementedError
