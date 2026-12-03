"""Whether an LLM call may have its model swapped.

A call is eligible for model A/B only if every criterion below holds. Eligibility is evaluated (and
tagged) even when no experiment exists, so the UI can tell which ML apps the one-click experience
can be offered for at all.
"""

from typing import Any
from typing import NamedTuple
from typing import Optional
from urllib.parse import urlparse

from ddtrace import config
from ddtrace.contrib.internal.openai._constants import BASE_URL as OPENAI_BASE_URL
from ddtrace.llmobs._constants import EXPERIMENT_ID_KEY
from ddtrace.llmobs._constants import REQUEST_BASE_URL
from ddtrace.llmobs._model_ab import resolve
from ddtrace.llmobs._model_ab import subject
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs._utils import _get_nearest_llmobs_ancestor


# Reasons a call is not eligible for model A/B. Tagged on the span so the UI can explain the exclusion.
UNSUPPORTED_CODEPATH = "unsupported_codepath"
NO_MODEL = "no_model"
UNKNOWN_PROVIDER = "unknown_provider"
OFFLINE_EXPERIMENT = "offline_experiment"
NO_ENV = "no_env"
FLAGS_UNAVAILABLE = "flags_unavailable"
NO_SUBJECT = "no_subject"

# Hosts we can reason about. An OpenAI-compatible endpoint is not enough: we cannot know which
# models a proxy actually serves, so swapping one in could break the call. Azure is excluded for v1:
# its "model" is a deployment name, and a swapped-in deployment may not exist. Anthropic's
# OpenAI-compatible endpoint is excluded too: the fallback only recognizes OpenAI's error codes.
KNOWN_PROVIDER_HOSTS: frozenset[str] = frozenset({"api.openai.com"})


class Eligibility(NamedTuple):
    eligible: bool
    reason: Optional[str] = None


def check_eligibility(span: _LLMObsSpan, kwargs: dict[str, Any]) -> Eligibility:
    """Return whether this call may be overridden, and if not, which criterion rejected it.

    The provider is judged by the client's base URL, which the integration already recorded on the
    span when it started it - so nothing needs to thread it down here.
    """
    model = kwargs.get("model")
    if not isinstance(model, str) or not model.strip():
        return Eligibility(False, NO_MODEL)
    # The openai integration records the base URL of the requests it traces under its own key; spans
    # LLMObs starts itself carry REQUEST_BASE_URL.
    base_url = span._get_ctx_item(OPENAI_BASE_URL) or span._get_ctx_item(REQUEST_BASE_URL)
    if not base_url or urlparse(str(base_url)).hostname not in KNOWN_PROVIDER_HOSTS:
        return Eligibility(False, UNKNOWN_PROVIDER)
    if _in_offline_experiment(span):
        return Eligibility(False, OFFLINE_EXPERIMENT)
    if not config.env:
        return Eligibility(False, NO_ENV)
    # Agentless LLMObs never resolves managed flags (prompts skips them too), so no override can apply.
    if config._llmobs_agentless_enabled or not resolve.flags_available():
        return Eligibility(False, FLAGS_UNAVAILABLE)
    if subject.resolve_subject(span) is None:
        return Eligibility(False, NO_SUBJECT)
    return Eligibility(True)


def _in_offline_experiment(span: _LLMObsSpan) -> bool:
    # Offline experiments propagate their id as baggage; it can also sit on the span or an ancestor.
    if span.context.get_baggage_item(EXPERIMENT_ID_KEY):
        return True
    current: Optional[_LLMObsSpan] = span
    while current is not None:
        if current._get_ctx_item(EXPERIMENT_ID_KEY):
            return True
        current = _get_nearest_llmobs_ancestor(current)
    return False
