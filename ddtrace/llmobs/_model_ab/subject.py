"""Subject identity for model A/B assignment.

The subject is what an assignment is keyed on, so that every LLM call made for the same subject
resolves to the same variant. The flag chooses the subject type: the experiment writes its Subject
Type attribute into every variation value, as in ``{"model": "gpt-4o", "subject": "@usr.id"}``.
It is read from the delivered flag definition before evaluating, because the subject is the targeting
key the evaluator hashes and the exposure reports, so it cannot come from the evaluation result.
"""

from typing import Any
from typing import NamedTuple
from typing import Optional

from ddtrace.ext import user
from ddtrace.llmobs._constants import SUBJECT_IDENTIFIER_TAG
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs._utils import get_llmobs_session_id
from ddtrace.llmobs._utils import get_llmobs_tags
from ddtrace.llmobs._utils import get_llmobs_trace_id


SUBJECT_KEY = "subject"

# Subject Types, verbatim, so exposures join to the experiment's Subject Type: span attributes, plus
# the subject_identifier tag.
USR_ID = "@usr.id"
SESSION_ID = "@session_id"
TRACE_ID = "@trace_id"
SUBJECT_IDENTIFIER = "subject_identifier"
SUBJECT_TYPES = frozenset({USR_ID, SESSION_ID, TRACE_ID, SUBJECT_IDENTIFIER})


class Subject(NamedTuple):
    value: str
    source: str  # one of SUBJECT_TYPES


def subject_type(flag: Any) -> Optional[str]:
    """Return the subject type a delivered flag definition names, or None if it names no usable one.

    Variations that name no subject are ignored, so a control variant written before subject types
    existed does not block the flag. Variations that disagree give None: keying one experiment on two
    attributes would break the join of its exposures to the experiment's Subject Type.
    """
    variations = flag.get("variations") if isinstance(flag, dict) else None
    if not isinstance(variations, dict):
        return None
    named = set()
    for variation in variations.values():
        value = variation.get("value") if isinstance(variation, dict) else None
        if isinstance(value, dict) and SUBJECT_KEY in value:
            named.add(value[SUBJECT_KEY] if isinstance(value[SUBJECT_KEY], str) else None)
    if len(named) != 1:
        return None
    (only,) = named
    return only if only in SUBJECT_TYPES else None


def resolve_subject(span: _LLMObsSpan, source: Optional[str]) -> Optional[Subject]:
    """Return this span's subject of the given type, or None if the span has none.

    There is no fallback to another type: it would split one experiment across two attributes.
    """
    if source == USR_ID:
        # set_user writes usr.id on the local root, which may be set after this span started.
        value = (span._local_root or span).get_tag(user.ID)
    elif source == SESSION_ID:
        value = get_llmobs_session_id(span)
    elif source == TRACE_ID:
        value = get_llmobs_trace_id(span)
    elif source == SUBJECT_IDENTIFIER:
        # Only the LLM span's own tag, e.g. from annotation_context, which tags the span when it starts.
        value = (get_llmobs_tags(span) or {}).get(SUBJECT_IDENTIFIER_TAG)
    else:
        return None
    return Subject(str(value), source) if value else None
