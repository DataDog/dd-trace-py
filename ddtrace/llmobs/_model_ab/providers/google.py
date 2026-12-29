"""Google's Gemini API and Vertex AI, reached through the google-genai SDK (directly or through LangChain)."""

import re
from typing import Any
from typing import Optional
from urllib.parse import urlparse


# The Gemini Developer API, and Vertex AI's global, regional (us-central1-...) and multi-region (aiplatform.us.rep...)
# hosts. A custom base URL is not enough: we cannot know which models a proxy actually serves.
GEMINI_API_HOST = "generativelanguage.googleapis.com"
VERTEX_AI_HOST = "aiplatform.googleapis.com"
_VERTEX_AI_HOST_RE = re.compile(
    r"^(?:[a-z0-9-]+-aiplatform\.googleapis\.com|aiplatform\.[a-z0-9-]+\.rep\.googleapis\.com)$"
)

# A bad API key is a 400 on the Gemini Developer API, told apart from other 400s only by this reason.
_API_KEY_INVALID = "API_KEY_INVALID"


def is_official_base_url(base_url: str) -> bool:
    host = urlparse(base_url).hostname
    return host is not None and (host in (GEMINI_API_HOST, VERTEX_AI_HOST) or bool(_VERTEX_AI_HOST_RE.match(host)))


def _api_error(exc: BaseException) -> Optional[BaseException]:
    """The google.genai APIError behind ``exc``: itself, or the one a framework (LangChain) re-raised it from."""
    for error in (exc, exc.__cause__):
        if error is not None and any(
            cls.__name__ == "APIError" and cls.__module__ == "google.genai.errors" for cls in type(error).__mro__
        ):
            return error
    return None


def _reasons(details: Any) -> set[str]:
    error = details.get("error", details) if isinstance(details, dict) else None
    entries = error.get("details") if isinstance(error, dict) else None
    if not isinstance(entries, list):
        return set()
    return {entry["reason"] for entry in entries if isinstance(entry, dict) and isinstance(entry.get("reason"), str)}


def is_model_attributable_error(exc: BaseException) -> bool:
    error = _api_error(exc)
    code = getattr(error, "code", None)
    if not isinstance(code, int) or code < 400:
        # No error response: a connection failure or timeout (the request may have run, and been billed),
        # or an exception raised before sending. Nothing points at the model.
        return False
    status = getattr(error, "status", None)
    if code == 401 or status == "UNAUTHENTICATED":  # the credentials, the same for every model
        return False
    if code == 400 and (
        status == "FAILED_PRECONDITION" or _API_KEY_INVALID in _reasons(getattr(error, "details", None))
    ):
        # Billing or region not enabled for the project, or a bad API key: no other model avoids it.
        return False
    return True


def error_reason(exc: BaseException) -> str:
    return getattr(_api_error(exc), "status", None) or type(exc).__name__
