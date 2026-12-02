"""Online model A/B testing for LLM Observability, driven by Datadog Feature Flags.

Lets a user compare models by running an Online Experiment against their live application without
changing its code: an experiment on the ML app's model flag swaps the model on eligible LLM calls,
and tags each span with the variant it was assigned so results can be grouped.
"""

from ddtrace.llmobs._model_ab.apply import MODEL_AB_TAGS
from ddtrace.llmobs._model_ab.apply import TAG_BASE_MODEL
from ddtrace.llmobs._model_ab.apply import TAG_INELIGIBLE_REASON
from ddtrace.llmobs._model_ab.apply import apply_assignment
from ddtrace.llmobs._model_ab.apply import tag_assignment_error
from ddtrace.llmobs._model_ab.apply import tag_eligibility
from ddtrace.llmobs._model_ab.apply import tag_unsupported_codepath
from ddtrace.llmobs._model_ab.call import acall_with_assignment
from ddtrace.llmobs._model_ab.call import call_with_assignment
from ddtrace.llmobs._model_ab.call import is_model_attributable_error
from ddtrace.llmobs._model_ab.eligibility import Eligibility
from ddtrace.llmobs._model_ab.eligibility import check_eligibility
from ddtrace.llmobs._model_ab.resolve import FFE_DOMAIN
from ddtrace.llmobs._model_ab.resolve import FLAG_KEY_PREFIX
from ddtrace.llmobs._model_ab.resolve import Assignment
from ddtrace.llmobs._model_ab.resolve import flag_key_for_ml_app
from ddtrace.llmobs._model_ab.resolve import resolve_assignment
from ddtrace.llmobs._model_ab.subject import Subject
from ddtrace.llmobs._model_ab.subject import resolve_subject


__all__ = [
    "Assignment",
    "Eligibility",
    "FFE_DOMAIN",
    "FLAG_KEY_PREFIX",
    "MODEL_AB_TAGS",
    "Subject",
    "TAG_BASE_MODEL",
    "TAG_INELIGIBLE_REASON",
    "acall_with_assignment",
    "apply_assignment",
    "call_with_assignment",
    "check_eligibility",
    "flag_key_for_ml_app",
    "is_model_attributable_error",
    "resolve_assignment",
    "resolve_subject",
    "tag_assignment_error",
    "tag_eligibility",
    "tag_unsupported_codepath",
]
