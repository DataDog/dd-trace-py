"""Subject identity for model A/B assignment.

The subject is what an assignment is keyed on, so that every LLM call made on behalf of the same
end user resolves to the same variant. Preference order is fixed by the feature spec:
APM's ``usr.id`` (set by ``ddtrace.contrib.internal.trace_utils_base.set_user``), then the LLMObs
session id, then the LLMObs trace id.
"""

from typing import NamedTuple
from typing import Optional

from ddtrace.ext import user
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs._utils import get_llmobs_session_id
from ddtrace.llmobs._utils import get_llmobs_trace_id


USR_ID = "usr.id"
SESSION_ID = "session_id"
TRACE_ID = "trace_id"


class Subject(NamedTuple):
    value: str
    source: str  # one of USR_ID, SESSION_ID, TRACE_ID


def resolve_subject(span: _LLMObsSpan) -> Optional[Subject]:
    """Return the subject this span's assignment is keyed on, or None if there is no stable one.

    A call with no stable subject is not eligible for model A/B: without one, two calls from the same user could
    land in different variants and the experiment's data would be meaningless.
    """
    # set_user writes usr.id on the local root, which may be set after this span started.
    user_id = (span._local_root or span).get_tag(user.ID)
    if user_id:
        return Subject(str(user_id), USR_ID)
    session_id = get_llmobs_session_id(span)
    if session_id:
        return Subject(str(session_id), SESSION_ID)
    trace_id = get_llmobs_trace_id(span)
    if trace_id:
        return Subject(str(trace_id), TRACE_ID)
    return None
