"""Subject identity for model A/B assignment.

The subject is what an assignment is keyed on, so that every LLM call made for the same subject
resolves to the same variant. The ML app's subject flag names the experiment's Subject Type (see
``resolve``); it is evaluated before the model flag, because the subject is the targeting key the
model flag is evaluated with and its exposure reports.
"""

from typing import NamedTuple
from typing import Optional

from ddtrace.ext import user
from ddtrace.llmobs._constants import SUBJECT_IDENTIFIER_TAG
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs._utils import get_llmobs_session_id
from ddtrace.llmobs._utils import get_llmobs_tags
from ddtrace.llmobs._utils import get_llmobs_trace_id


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
