"""Anthropic's API, reached through the anthropic SDK (directly or through LangChain)."""

from typing import Any
from typing import Optional
from urllib.parse import urlparse


# Anthropic's API host. The same SDK also reaches Bedrock, Vertex AI and proxies, which serve other models.
ANTHROPIC_API_HOST = "api.anthropic.com"

# Error types about the API key or the account's billing, the same for every model.
_ACCOUNT_ERROR_TYPES = frozenset({"authentication_error", "billing_error"})

# error.details.error_code values for account-wide spend, billing and standing limits, which no other model
# avoids (rate limits, by contrast, are per model).
_ACCOUNT_ERROR_CODES = frozenset(
    {
        "enforced_spend_limit_reached",
        "contract_spend_limit_reached",
        "ramp_limit_exceeded",
        "linked_organization_spend_limit_reached",
        "linked_organization_billing_unavailable",
        "organization_on_hold",
        "user_profile_billing_not_authorized",
        "user_profile_not_billable",
    }
)


def is_official_base_url(base_url: str) -> bool:
    return urlparse(base_url).hostname == ANTHROPIC_API_HOST


def is_model_attributable_error(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int) or status < 400:
        # No error response: a connection failure or timeout (the request may have run, and been billed),
        # or an exception raised before sending. Nothing points at the model.
        return False
    if status in (401, 402):  # the API key, or the account's billing
        return False
    if _error_type(exc) in _ACCOUNT_ERROR_TYPES or _error_code(exc) in _ACCOUNT_ERROR_CODES:
        return False
    return True


def error_reason(exc: BaseException) -> str:
    return _error_type(exc) or type(exc).__name__


def _error_type(exc: BaseException) -> Optional[str]:
    # anthropic>=2 parses error.type onto the exception; older releases only keep the body.
    value = getattr(exc, "type", None) or _error(exc).get("type")
    return value if isinstance(value, str) else None


def _error_code(exc: BaseException) -> Optional[str]:
    value = getattr(exc, "error_code", None)
    if value is None:
        details = _error(exc).get("details")
        value = details.get("error_code") if isinstance(details, dict) else None
    return value if isinstance(value, str) else None


def _error(exc: BaseException) -> dict[str, Any]:
    """The ``error`` object of the response body, or an empty dict."""
    body = getattr(exc, "body", None)
    error = body.get("error") if isinstance(body, dict) else None
    return error if isinstance(error, dict) else {}
