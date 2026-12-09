"""User identity for MCP server tool calls, from the MCP SDK's verified auth and an optional identify callback."""

import hashlib
from typing import Any
from typing import Optional
from typing import cast

from ddtrace.internal.logger import get_logger
from ddtrace.internal.utils.formats import _get_attr
from ddtrace.llmobs.types import MCPIdentifyCallback
from ddtrace.llmobs.types import MCPIdentifyRequest


log = get_logger(__name__)

MCP_AUTH_TAG = "mcp_auth"
MCP_USER_SOURCE_TAG = "mcp_user_source"
# Recorded only as a hash. Like AppSec's anonymized users, emails and names are not recorded.
HASHED_FIELDS = ("id",)
PLAIN_FIELDS = ("role", "scope")
USER_FIELDS = HASHED_FIELDS + PLAIN_FIELDS
MAX_PLAIN_VALUE_LENGTH = 256

_identify: Optional[MCPIdentifyCallback] = None


def set_identify_callback(callback: Optional[MCPIdentifyCallback]) -> None:
    global _identify
    _identify = callback


def hash_user_value(value: str) -> str:
    # The format AppSec uses for anonymized user IDs
    return "anon_" + hashlib.sha256(value.encode()).hexdigest()[:32]


def _token_user(token: Any) -> dict[str, Any]:
    """Reads only named fields: the token object also holds the raw bearer token, which must never be recorded."""
    claims = _get_attr(token, "claims", None)
    claims = claims if isinstance(claims, dict) else {}
    scopes = _get_attr(token, "scopes", None)
    return {
        # mcp<1.28 tokens have no subject, and FastMCP tokens always carry the JWT claims
        "id": _get_attr(token, "subject", None) or claims.get("sub"),
        "scope": " ".join(s for s in scopes if isinstance(s, str)) if isinstance(scopes, (list, tuple)) else None,
    }


def _clean(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def user_tags(http_request: Any, tool_name: Optional[str]) -> dict[str, str]:
    """Tags for a tool call's user: the SDK-verified token's user, updated by the identify callback's fields.

    The usr.* keys are APM user tags, and LLMObs sends usr.id as the span's user. The mcp_* keys are LLMObs tags.
    """
    tags: dict[str, str] = {}
    scope = _get_attr(http_request, "scope", None)
    user = scope.get("user") if isinstance(scope, dict) else None
    # Read from the request, since the SDK's context variable can keep a token from before a refresh
    token = _get_attr(user, "access_token", None)
    headers = _get_attr(http_request, "headers", None)
    if http_request is not None:
        has_header = headers is not None and bool(headers.get("authorization"))
        tags[MCP_AUTH_TAG] = "sdk" if token is not None else "header_only" if has_header else "none"

    fields = _token_user(token) if token is not None else {}
    source = "sdk_auth" if _clean(fields.get("id")) else None
    if _identify is not None:
        try:
            result = _identify(MCPIdentifyRequest(token, headers, tool_name))
        except Exception as e:
            log.warning("MCP identify callback raised %s, so the call keeps the SDK auth user", type(e).__name__)
            result = None
        if isinstance(result, dict):
            returned = cast(dict[str, Any], result)
            given = {f: returned[f] for f in USER_FIELDS if _clean(returned.get(f))}
            fields.update(given)
            if "id" in given:
                source = "callback"

    for field in HASHED_FIELDS:
        value = _clean(fields.get(field))
        if value:
            tags["usr." + field] = hash_user_value(value)
    for field in PLAIN_FIELDS:
        value = _clean(fields.get(field))
        if value:
            tags["usr." + field] = value[:MAX_PLAIN_VALUE_LENGTH]
    if source:
        tags[MCP_USER_SOURCE_TAG] = source
    return tags
