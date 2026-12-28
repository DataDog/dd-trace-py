"""Shared message types for AI Guard evaluation and redaction.

Split out from ``_api_client`` so that ``_redaction`` can depend on ``Message`` without
creating an import cycle back into ``_api_client``.
"""

from dataclasses import asdict
from dataclasses import dataclass
from typing import Any
from typing import ClassVar
from typing import Literal
from typing import Optional
from typing import TypedDict
from typing import Union

from ddtrace.aiguard._constants import AI_GUARD


Action = Literal["ALLOW", "DENY", "ABORT"]


class Function(TypedDict):
    name: str
    arguments: str


class MCP(TypedDict):
    """MCP reference of a tool call: server_id matches an mcp_servers entry of the same request."""

    server_id: str


MCPManagedBy = Literal["client", "provider"]
MCPTransport = Literal["streamable_http", "sse", "stdio", "in_process", "unknown"]


class _MCPServerRequired(TypedDict):
    id: str
    managed_by: MCPManagedBy
    transport: MCPTransport
    tools: dict[str, str]


class MCPServer(_MCPServerRequired, total=False):
    """MCP server referenced by tool calls; tools maps function.name to the original MCP tool name.

    Unknown name, url, command and args are omitted; url never has userinfo, a query or a fragment.
    """

    name: str
    url: str
    command: str
    args: list[str]


class _ToolCallRequired(TypedDict):
    id: str
    function: Function


class ToolCall(_ToolCallRequired, total=False):
    mcp: MCP


class ImageURL(TypedDict, total=False):
    url: str


class ContentPart(TypedDict, total=False):
    type: str
    text: Optional[str]
    image_url: Optional[ImageURL]


class Message(TypedDict, total=False):
    role: str
    content: Union[str, list[ContentPart]]
    tool_call_id: str
    tool_calls: list[ToolCall]


class Evaluation(TypedDict):
    action: Action
    reason: str
    tags: list[str]
    sds: list[Any]
    tag_probs: dict[str, float]
    # The evaluated conversation, redacted when the AI Guard service asked for it and otherwise
    # the very same list passed to evaluate. It can carry sensitive data: never log it.
    messages: list[Message]


MCPOperation = Literal["connect"]


@dataclass(frozen=True)
class PolicyTarget:
    """What a policy evaluation checks. Each subclass has the details of one type of resource."""

    # Also the name of the request field that holds the details.
    type: ClassVar[str]

    def _to_request(self) -> dict[str, Any]:
        """The target as the request sends it: a new dict, without the fields that are None."""
        details = {name: value for name, value in asdict(self).items() if value is not None}
        return {"type": self.type, self.type: details}


@dataclass(frozen=True)
class MCPPolicyTarget(PolicyTarget):
    """MCP server of a connection check: the identity fields of its MCPServer, without the id and tools.

    The values are sent as they are: keep credentials out of url (userinfo, query, fragment) and args.
    """

    type: ClassVar[str] = AI_GUARD.TARGET_MCP_SERVER

    transport: MCPTransport
    name: Optional[str] = None
    url: Optional[str] = None
    command: Optional[str] = None
    args: Optional[list[str]] = None
    managed_by: MCPManagedBy = "client"
    operation: MCPOperation = AI_GUARD.MCP_OPERATION_CONNECT


def _policy_field(value: Any) -> Optional[str]:
    """A policy id or version as a string. The service can send it as a string or as an integer."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    # An empty string identifies nothing, so it is left out, as an empty reason is.
    return str(value) if value != "" else None


class Policy:
    """A policy that the AI Guard service applied, built from one entry of the response results."""

    __slots__ = ("id", "version", "reason")

    def __init__(self, result: dict[str, Any]) -> None:
        policy = result.get("policy")
        if not isinstance(policy, dict):
            policy = {}
        self.id: Optional[str] = _policy_field(policy.get("id"))
        self.version: Optional[str] = _policy_field(policy.get("version"))
        reason = result.get("reason")
        self.reason: str = reason if isinstance(reason, str) else ""

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Policy):
            return NotImplemented
        return (self.id, self.version, self.reason) == (other.id, other.version, other.reason)

    def __repr__(self) -> str:
        return f"Policy(id={self.id!r}, version={self.version!r}, reason={self.reason!r})"


class PolicyEvaluation:
    """Decision of a policy evaluation: the global action, and the policies the service reported."""

    __slots__ = ("action", "policies")

    def __init__(self, action: Action, policies: list[Policy]) -> None:
        self.action = action
        self.policies = policies

    def _get_policies_reason_str(self) -> str:
        """The reasons of the policies, joined with commas. A policy without a reason adds nothing."""
        return ", ".join(policy.reason for policy in self.policies if policy.reason)

    def __repr__(self) -> str:
        return f"PolicyEvaluation(action={self.action!r}, policies={self.policies!r})"
