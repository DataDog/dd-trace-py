"""Subject identity for model A/B assignment.

The subject is what an assignment is keyed on, so that every LLM call made on behalf of the same
end user resolves to the same variant. Preference order is fixed by the feature spec:
APM's ``usr.id`` (set by ``ddtrace.contrib.internal.trace_utils_base.set_user``), then the LLMObs
session id, then the LLMObs trace id.
"""

from typing import NamedTuple
from typing import Optional

from ddtrace.trace import Span


USR_ID = "usr.id"
SESSION_ID = "session_id"
TRACE_ID = "trace_id"


class Subject(NamedTuple):
    value: str
    source: str  # one of USR_ID, SESSION_ID, TRACE_ID


def resolve_subject(span: Span) -> Optional[Subject]:
    """Return the subject this span's assignment is keyed on, or None if there is no stable one.

    A call with no stable subject is not eligible for model A/B: without one, two calls from the same user could
    land in different variants and the experiment's data would be meaningless.
    """
    raise NotImplementedError
