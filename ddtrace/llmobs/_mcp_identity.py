"""User identity for MCP server tool calls, from the MCP SDK's verified auth and an optional identify callback."""

import functools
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
MCP_USER_TAG_PREFIX = "mcp_user_"
# The OAuth client the token was issued to: a client app, or with some verifiers the user. Never used as the user ID.
# Unless config.mcp["hash_user_id"] is False, both IDs are recorded as hashes.
MCP_CLIENT_ID_TAG = "mcp_auth_client_id"
# Like AppSec's anonymized users, emails and names are not recorded.
PLAIN_FIELDS = ("role", "scope")
USER_FIELDS = ("id",) + PLAIN_FIELDS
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
        # mcp<1.27.2 tokens have no subject, FastMCP tokens always carry the JWT claims, and some servers' own token
        # classes name it sub
        "id": _get_attr(token, "subject", None) or _get_attr(token, "sub", None) or claims.get("sub"),
        "scope": " ".join(s for s in scopes if isinstance(s, str)) if isinstance(scopes, (list, tuple)) else None,
    }


def _clean(value: Any) -> Optional[str]:
    # Subjects are opaque strings, so values are kept as they are, and whitespace only marks a value as blank
    return value if isinstance(value, str) and value.strip() else None


@functools.cache
def _sdk_authenticated_user_class() -> Any:
    try:
        # mcp is an optional dependency, imported when a request needs it
        from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
    except ImportError:
        return None
    return AuthenticatedUser


def _sdk_access_token(user: Any) -> Any:
    """The token of a user that the MCP SDK's bearer auth (also used by FastMCP) authenticated, or None."""
    sdk_user = _sdk_authenticated_user_class()
    return getattr(user, "access_token", None) if sdk_user is not None and isinstance(user, sdk_user) else None


def _middleware_user_id(user: Any) -> Optional[str]:
    """The ID of a user that the server's own Starlette authentication backend authenticated."""
    try:
        if not getattr(user, "is_authenticated", False):
            return None
    except Exception:
        return None
    for attr in ("identity", "username", "display_name"):
        value = _user_attribute(user, attr)
        if value:
            return value
    return None


def _user_attribute(user: Any, attr: str) -> Optional[str]:
    try:
        return _clean(getattr(user, attr, None))
    except Exception:
        # Starlette's BaseUser.identity raises NotImplementedError
        return None


def _identifier(value: str, hash_ids: bool) -> str:
    return hash_user_value(value) if hash_ids else value[:MAX_PLAIN_VALUE_LENGTH]


def user_tags(http_request: Any, hash_ids: bool = True) -> tuple[Optional[str], dict[str, str]]:
    """A tool call's user ID and LLMObs tags: the SDK-verified token's user, updated by the identify callback.

    The user and client IDs are hashed unless hash_ids is False.
    """
    tags: dict[str, str] = {}
    scope = _get_attr(http_request, "scope", None)
    user = scope.get("user") if isinstance(scope, dict) else None
    # Read from the request, since the SDK's context variable can keep a token from before a refresh
    token = _sdk_access_token(user)
    middleware_user_id = _middleware_user_id(user) if token is None else None
    headers = _get_attr(http_request, "headers", None)
    if http_request is not None:
        has_header = headers is not None and bool(headers.get("authorization"))
        tags[MCP_AUTH_TAG] = (
            "sdk"
            if token is not None
            else "middleware"
            if middleware_user_id
            else "header_only"
            if has_header
            else "none"
        )

    if token is not None:
        fields = _token_user(token)
        client_id = _clean(_get_attr(token, "client_id", None))
        if client_id:
            tags[MCP_CLIENT_ID_TAG] = _identifier(client_id, hash_ids)
    else:
        fields = {"id": middleware_user_id} if middleware_user_id else {}
    source = ("sdk_auth" if token is not None else "auth_middleware") if _clean(fields.get("id")) else None
    if _identify is not None:
        try:
            result = _identify(MCPIdentifyRequest(token, headers))
        except Exception as e:
            log.warning("MCP identify callback raised %s, so the call keeps the SDK auth user", type(e).__name__)
            result = None
        if isinstance(result, dict):
            returned = cast(dict[str, Any], result)
            given = {f: returned[f] for f in USER_FIELDS if _clean(returned.get(f))}
            fields.update(given)
            if "id" in given:
                source = "callback"

    user_id = _clean(fields.get("id"))
    for field in PLAIN_FIELDS:
        value = _clean(fields.get(field))
        if value:
            tags[MCP_USER_TAG_PREFIX + field] = value[:MAX_PLAIN_VALUE_LENGTH]
    if source:
        tags[MCP_USER_SOURCE_TAG] = source
    return (_identifier(user_id, hash_ids) if user_id else None), tags
