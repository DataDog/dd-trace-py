"""Whether an LLM call may have its model swapped.

A call is eligible for model A/B only if every criterion below holds. Eligibility is evaluated (and
tagged) even
when no experiment exists, so the UI can tell which ML apps the one-click experience can be offered
for at all.
"""

from typing import Any
from typing import NamedTuple
from typing import Optional

from ddtrace.trace import Span


# Reasons a call is not eligible for model A/B. Tagged on the span so the UI can explain the exclusion.
UNSUPPORTED_CODEPATH = "unsupported_codepath"
UNKNOWN_PROVIDER = "unknown_provider"
UNTRACKED_PARAMS = "untracked_params"
OFFLINE_EXPERIMENT = "offline_experiment"
NO_SUBJECT = "no_subject"
NO_ENV = "no_env"
FLAGS_UNAVAILABLE = "flags_unavailable"
PROMPT_EXPERIMENT = "prompt_experiment"

# Hosts we can reason about. An OpenAI-compatible endpoint is not enough: we cannot know which
# models a proxy actually serves, so swapping one in could break the call.
KNOWN_PROVIDER_HOSTS: frozenset[str] = frozenset()


class Eligibility(NamedTuple):
    eligible: bool
    reason: Optional[str] = None


def check_eligibility(span: Span, kwargs: dict[str, Any]) -> Eligibility:
    """Return whether this call may be overridden, and if not, which criterion rejected it.

    The provider is judged by the client's base URL, which the integration already recorded on the
    span under ``REQUEST_BASE_URL`` when it started it - so nothing needs to thread it down here.
    """
    raise NotImplementedError
