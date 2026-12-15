"""MCP helpers for model SDK integrations: mcp_servers entries, the decisions taken on OpenAI hosted MCP
approval requests, and the MCP SDK client transport capture.
"""

from collections import OrderedDict
from collections.abc import Iterable
from collections.abc import Sequence
import ipaddress
import re
from types import ModuleType
from typing import Any
from typing import NamedTuple
from typing import Optional
import unicodedata
from urllib import parse

from ddtrace.aiguard._constants import AI_GUARD
from ddtrace.aiguard._types import MCP
from ddtrace.aiguard._types import Action
from ddtrace.aiguard._types import MCPManagedBy
from ddtrace.aiguard._types import MCPServer
from ddtrace.aiguard._types import MCPServerTarget
from ddtrace.aiguard._types import MCPTransport
from ddtrace.aiguard._types import Message
from ddtrace.aiguard._types import ResourceTarget
from ddtrace.aiguard._types import ToolCall
from ddtrace.internal import forksafe
import ddtrace.internal.logger as ddlogger
from ddtrace.internal.module import ModuleWatchdog
from ddtrace.internal.native import uuid4
from ddtrace.internal.utils.http import url_origin
from ddtrace.internal.wrapping import is_wrapped_with
from ddtrace.internal.wrapping import wrap


logger = ddlogger.get_logger(__name__)


# The WHATWG special schemes of MCP servers, whose host and path follow the WHATWG URL Standard.
_SPECIAL_SCHEMES = frozenset(("http", "https", "ws", "wss"))
# The full stops that IDNA treats as label separators.
# The only non-ASCII host characters that are mapped: the WHATWG mapping of every other one cannot be
# reproduced exactly here (for example IDNA deviations such as ß), so such a host gets no url.
_MAPPED_TO_DOT = frozenset("\u3002\uff0e\uff61")
_SOFT_HYPHEN = "\u00ad"
# Characters that make the WHATWG host parser fail, after percent-decoding.
_FORBIDDEN_HOST_CHARS = frozenset("\x00\t\n\r #%/:<>?@[\\]^|\x7f") | frozenset(map(chr, range(0x20)))
# The WHATWG parser strips leading and trailing C0 controls and spaces, and removes tabs and newlines.
_C0_CONTROL_OR_SPACE = "".join(map(chr, range(0x21)))
_TAB_OR_NEWLINE = {ord("\t"): None, ord("\n"): None, ord("\r"): None}
# Printable ASCII outside the WHATWG path percent-encode set, and the dot segments of a path.
_PATH_SAFE = "".join(chr(code) for code in range(0x21, 0x7F) if chr(code) not in '"#<>?^`{}')
_SINGLE_DOT = frozenset((".", "%2e"))
_DOUBLE_DOT = frozenset(("..", ".%2e", "%2e.", "%2e%2e"))


def mcp_url(url: str) -> Optional[str]:
    """URL of a server without userinfo, query or fragment; http, https, ws and wss follow the WHATWG URL Standard.

    Other schemes keep a lowercase host and the path as written. None for an IDN host or an ambiguous or invalid URL.
    """
    url = url.strip(_C0_CONTROL_OR_SPACE).translate(_TAB_OR_NEWLINE)
    origin = url_origin(url)
    if origin is None:
        return None
    parts = parse.urlsplit(url)
    scheme, _, netloc = origin.partition("://")
    if scheme not in _SPECIAL_SCHEMES:
        # Whatever the scheme, an IDN host gets no url, as for http, https, ws and wss.
        if not netloc.isascii():
            return None
        # url_origin lowercases the host only up to its first "%".
        netloc = netloc.lower()
        if any(label.startswith("xn--") for label in netloc.split(".")):
            return None
        return f"{scheme}://{netloc}{parts.path}"
    if "\\" in parts.netloc:
        # WHATWG ends the authority at a backslash and HTTP clients such as httpx do not: they reach different hosts.
        return None
    # url_origin already lowercased the host, dropped a default port and bracketed an IPv6 host.
    host: Optional[str]
    if netloc.startswith("["):
        raw_host, _, rest = netloc[1:].partition("]")
        host = _canonical_ipv6(raw_host)
        port = rest[1:]
    else:
        raw_host, separator, port = netloc.rpartition(":")
        if not separator:
            raw_host, port = netloc, ""
        host = _canonical_domain(raw_host)
    if host is None:
        return None
    netloc = f"{host}:{port}" if port else host
    return f"{scheme}://{netloc}{_whatwg_path(parts.path)}"


def _whatwg_path(path: str) -> str:
    """Path of a special-scheme URL: backslashes as slashes, dot segments resolved, percent-encoded, "/" if empty."""
    segments: list[str] = []
    parts = path.replace("\\", "/").split("/")[1:] or [""]
    for index, part in enumerate(parts, 1):
        lowered = part.lower()
        if lowered not in _SINGLE_DOT and lowered not in _DOUBLE_DOT:
            segments.append(parse.quote(part, safe=_PATH_SAFE))
            continue
        if lowered in _DOUBLE_DOT and segments:
            segments.pop()
        if index == len(parts):
            # A dot segment at the end keeps the trailing slash.
            segments.append("")
    return "/" + "/".join(segments)


def _canonical_domain(host: str) -> Optional[str]:
    host = parse.unquote(host)
    if not host.isascii():
        host = _ascii_mapped(host)
    if not host or any(char in _FORBIDDEN_HOST_CHARS for char in host):
        return None
    host = host.lower()
    labels = host.split(".")
    if any(label.startswith("xn--") for label in labels):
        return None
    # The WHATWG "ends in a number" rule: a numeric last label makes the whole host an IPv4 address.
    if labels[-1] == "" and len(labels) > 1:
        labels = labels[:-1]
    if _is_ipv4_number(labels[-1]):
        return _whatwg_ipv4(labels)
    return host


def _ascii_mapped(host: str) -> str:
    """The ASCII host that the WHATWG domain mapping gives for fullwidth ASCII forms, the ideographic
    full stops and the soft hyphen; an empty string for any other non-ASCII host, which gets no url.
    """
    mapped = []
    for char in host:
        if char == _SOFT_HYPHEN:
            continue
        if char in _MAPPED_TO_DOT:
            mapped.append(".")
        elif "\uff01" <= char <= "\uff5e":
            mapped.append(unicodedata.normalize("NFKC", char))
        elif char.isascii():
            mapped.append(char)
        else:
            return ""
    return "".join(mapped)


def _is_ipv4_number(label: str) -> bool:
    if label.isdigit():
        return True
    return label[:2] == "0x" and all(char in "0123456789abcdef" for char in label[2:])


def _parse_ipv4_number(part: str) -> Optional[int]:
    if not part:
        return None
    base = 10
    if part[:2] == "0x":
        base, part = 16, part[2:]
    elif len(part) > 1 and part[0] == "0":
        base, part = 8, part[1:]
    if not part:
        return 0
    # int() also accepts signs and underscores, which the WHATWG IPv4 parser rejects.
    if any(char not in "0123456789abcdef"[:base] for char in part):
        return None
    try:
        return int(part, base)
    except ValueError:
        return None


def _whatwg_ipv4(labels: list[str]) -> Optional[str]:
    if len(labels) > 4:
        return None
    numbers = [_parse_ipv4_number(label) for label in labels]
    if any(number is None for number in numbers):
        return None
    values: list[int] = numbers  # type: ignore[assignment]
    if any(number > 255 for number in values[:-1]) or values[-1] >= 256 ** (5 - len(values)):
        return None
    address = values[-1]
    for index, number in enumerate(values[:-1]):
        address += number * 256 ** (3 - index)
    return ".".join(str((address >> shift) & 0xFF) for shift in (24, 16, 8, 0))


def _canonical_ipv6(host: str) -> Optional[str]:
    """WHATWG IPv6 serialization: lowercase hex, longest run of two or more zero pieces compressed, no zone."""
    if "%" in host:
        return None
    try:
        packed = ipaddress.IPv6Address(host).packed
    except ValueError:
        return None
    pieces = [int.from_bytes(packed[i : i + 2], "big") for i in range(0, 16, 2)]
    start, length = -1, 1
    index = 0
    while index < 8:
        if pieces[index] == 0:
            end = index
            while end < 8 and pieces[end] == 0:
                end += 1
            if end - index > length:
                start, length = index, end - index
            index = end
        else:
            index += 1
    if start < 0:
        return "[" + ":".join(f"{piece:x}" for piece in pieces) + "]"
    head = ":".join(f"{piece:x}" for piece in pieces[:start])
    tail = ":".join(f"{piece:x}" for piece in pieces[start + length :])
    return f"[{head}::{tail}]"


def mcp_server(
    managed_by: MCPManagedBy,
    transport: MCPTransport,
    name: Optional[str] = None,
    url: Optional[str] = None,
    command: Optional[str] = None,
    args: Sequence[str] = (),
    server_id: str = "mcp_1",
) -> Optional[MCPServer]:
    """An mcp_servers entry with no tools yet; None without a url, command or name to tell the server apart.

    server_id only joins it to the tool calls of its request (mcp_1 when alone); args come from safe_stdio_args.
    """
    url = mcp_url(url) if url else None
    command = (stdio_program(command) or None) if command else None
    if not (url or command or name):
        return None
    server = MCPServer(id=server_id, managed_by=managed_by, transport=transport, tools={})
    if name:
        server["name"] = name
    if url:
        server["url"] = url
    if command:
        server["command"] = command
        if args:
            server["args"] = list(args)
    return server


# Package runners whose first positional argument is the package to run, and their flags with no value.
_PACKAGE_RUNNERS = frozenset(("npx", "bunx", "pnpx", "uvx"))
_RUNNER_FLAGS = frozenset(("-y", "--yes", "-q", "--quiet"))
_PACKAGE_ID = re.compile(r"^(@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*(@[a-z0-9][a-z0-9._+-]*)?$", re.IGNORECASE)
# Script runners: node, nodejs, and python, python3 or python3.N, which also run a module with -m.
_NODE = frozenset(("node", "nodejs"))
_PYTHON = re.compile(r"^python(3(\.[0-9]+)?)?$")
_PYTHON_MODULE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
# Unicode Cc, which the backend rejects, and lone surrogates (undecodable POSIX file names), which UTF-8 can't encode.
_UNSENDABLE_CHAR = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


def _last_path_segment(path: str) -> str:
    """The last segment of path on a slash or a backslash, so Windows and POSIX paths split alike on every OS."""
    return path[max(path.rfind("/"), path.rfind("\\")) + 1 :]


def stdio_program(command: str) -> str:
    """Program name of a stdio command: its last path segment on a slash or a backslash, lowercase, no .exe/.cmd.

    A full path can hold the user name, so it is never sent; no drive-letter rule, so all tracers and OSes agree.
    """
    program = _last_path_segment(command).lower()
    for suffix in (".exe", ".cmd"):
        if program.endswith(suffix):
            program = program[: -len(suffix)]
    return program


def safe_stdio_args(command: str, args: Sequence[str]) -> list[str]:
    """The target of a stdio launch, as the backend keys its policies; no args for any other launch.

    npx/bunx/pnpx/uvx give the package, python -m gives -m and the module, a node or python script its file name.
    """
    program = stdio_program(command)
    if program in _PACKAGE_RUNNERS:
        for arg in args:
            if arg in _RUNNER_FLAGS:
                continue
            return [arg] if isinstance(arg, str) and _PACKAGE_ID.match(arg) else []
    elif _PYTHON.match(program) and len(args) >= 2 and args[0] == "-m":
        module = args[1]
        return ["-m", module] if isinstance(module, str) and _PYTHON_MODULE.match(module) else []
    elif program in _NODE or _PYTHON.match(program):
        return _script_file_name(args)
    return []


def _script_file_name(args: Sequence[str]) -> list[str]:
    """The file name of the script, the first argument after one optional --; never its folder or a flag."""
    if args and args[0] == "--":
        args = args[1:]
    if not args or not isinstance(args[0], str) or args[0].startswith("-"):
        return []
    name = _last_path_segment(args[0])
    return [name] if name and not _UNSENDABLE_CHAR.search(name) else []


def mcp_connect_target(server: MCPServer) -> ResourceTarget:
    """Policy target of a connection to server: its mcp_servers entry without the id and tools."""
    mcp_server = MCPServerTarget(
        operation=AI_GUARD.MCP_OPERATION_CONNECT, managed_by=server["managed_by"], transport=server["transport"]
    )
    if "name" in server:
        mcp_server["name"] = server["name"]
    if "url" in server:
        mcp_server["url"] = server["url"]
    if "command" in server:
        mcp_server["command"] = server["command"]
    if "args" in server:
        mcp_server["args"] = list(server["args"])
    return ResourceTarget(type=AI_GUARD.TARGET_MCP_SERVER, mcp_server=mcp_server)


def mcp_reference(server: MCPServer, tool_name: str, original_name: str) -> MCP:
    """Record tool_name as a tool of server and return the mcp object of its tool call."""
    server["tools"][tool_name] = original_name
    return MCP(server_id=server["id"])


def mcp_servers_for_tool_call(tool_call: ToolCall, server: MCPServer, original_name: str) -> list[MCPServer]:
    """Link a single call to a request-local server entry containing only its tool."""
    entry = server.copy()
    entry["tools"] = {}
    tool_call["mcp"] = mcp_reference(entry, tool_call["function"]["name"], original_name)
    return [entry]


def referenced_mcp_servers(messages: list[Message], servers: Iterable[MCPServer]) -> Optional[list[MCPServer]]:
    """The servers the tool calls of messages reference, with only the tools they call; None if none."""
    by_id = {server["id"]: server for server in servers}
    called: dict[str, MCPServer] = {}
    for message in messages:
        for tool_call in message.get("tool_calls") or []:
            server = by_id.get(tool_call["mcp"]["server_id"]) if "mcp" in tool_call else None
            name = tool_call["function"]["name"]
            if server is None or name not in server["tools"]:
                continue
            entry = called.get(server["id"])
            if entry is None:
                entry = called[server["id"]] = server.copy()
                entry["tools"] = {}
            entry["tools"][name] = server["tools"][name]
    return list(called.values()) or None


def local_tool_call_id() -> str:
    """ID for a tool call no model issued, prefixed so it is never mistaken for a provider ID."""
    return f"dd_mcp_{uuid4().replace('-', '')}"


class ApprovalDecision(NamedTuple):
    blocked: bool
    action: Action
    reason: str
    tags: Optional[list[str]]


class _ApprovalDecisions:
    """Bounded, thread-safe map from OpenAI MCP approval request IDs to their AI Guard decision.

    A miss (another process, eviction, failed evaluation) lets an unreplayed approval through fail-open.
    """

    def __init__(self, max_size: int = 1024) -> None:
        self._max_size = max_size
        self._decisions: OrderedDict[str, ApprovalDecision] = OrderedDict()
        self._lock = forksafe.Lock()

    def record(self, approval_ids: list[str], decision: ApprovalDecision) -> None:
        with self._lock:
            for approval_id in approval_ids:
                self._decisions[approval_id] = decision
                self._decisions.move_to_end(approval_id)
            while len(self._decisions) > self._max_size:
                self._decisions.popitem(last=False)

    def get(self, approval_id: str) -> Optional[ApprovalDecision]:
        with self._lock:
            return self._decisions.get(approval_id)

    def clear(self) -> None:
        with self._lock:
            self._decisions.clear()


approval_decisions = _ApprovalDecisions()


# MCP SDK client transports by module. Their asynccontextmanager functions are wrapped read-only in
# place, so references imported before the wrap are covered too, to record the server their streams reach.
_TRANSPORTS = {
    "mcp.client.stdio": ("stdio_client",),
    "mcp.client.sse": ("sse_client",),
    "mcp.client.streamable_http": ("streamable_http_client", "streamablehttp_client"),
}


# Attribute that carries the server on the read stream a transport yielded, which the ClientSession built on it keeps.
_SERVER_ATTR = "_dd_ai_guard_mcp_server"


def _tagged_stream(stream: Any) -> Any:
    # mcp>=2 HTTP transports yield slotted wrappers that take no attribute; use their inner stream.
    return getattr(stream, "_inner", stream)


def client_mcp_server(
    transport: MCPTransport, name: Any = None, url: Any = None, command: Any = None, args: Any = None
) -> Optional[MCPServer]:
    """The mcp_servers entry of a client-managed server, the only server of its request; None if nothing tells it apart.

    Remote servers report their URL and stdio servers their command and safe args; never headers or env.
    """
    name = name if isinstance(name, str) and name else None
    if transport == "stdio":
        command = command if isinstance(command, str) and command else None
        stdio_args = args if isinstance(args, (list, tuple)) and all(isinstance(arg, str) for arg in args) else ()
        safe_args = safe_stdio_args(command, stdio_args) if command else []
        return mcp_server("client", transport, name=name, command=command, args=safe_args)
    return mcp_server("client", transport, name=name, url=url if isinstance(url, str) else None)


def _transport_server(transport: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Optional[MCPServer]:
    """Server of a transport call: the stdio command and safe args, or the URL. Never headers or env."""
    if transport == "stdio_client":
        params = args[0] if args else kwargs.get("server")
        return client_mcp_server("stdio", command=getattr(params, "command", None), args=getattr(params, "args", None))
    url = args[0] if args else kwargs.get("url")
    return client_mcp_server("sse" if transport == "sse_client" else "streamable_http", url=url)


class _StreamsRecorder:
    """Async generator proxy that records the server of the first streams a transport yields."""

    __slots__ = ("_agen", "_server")

    def __init__(self, agen: Any, server: MCPServer) -> None:
        self._agen = agen
        self._server = server

    async def __anext__(self) -> Any:
        streams = await self._agen.__anext__()
        try:
            setattr(_tagged_stream(streams[0]), _SERVER_ATTR, self._server)
        except Exception:
            logger.debug("AI Guard MCP: failed to record the transport streams", exc_info=True)
        return streams

    def asend(self, value: Any) -> Any:
        return self._agen.asend(value)

    def athrow(self, *args: Any) -> Any:
        return self._agen.athrow(*args)

    def aclose(self) -> Any:
        return self._agen.aclose()


def _transport_capture(transport: str) -> Any:
    def capture(f: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        context_manager = f(*args, **kwargs)
        try:
            server = _transport_server(transport, args, kwargs)
            if server is not None:
                # The generator asynccontextmanager drives; the transport itself runs unchanged.
                context_manager.gen = _StreamsRecorder(context_manager.gen, server)
        except Exception:
            logger.debug("AI Guard MCP: failed to capture the %s parameters", transport, exc_info=True)
        return context_manager

    return capture


_CAPTURES = {
    transport: _transport_capture(transport) for transports in _TRANSPORTS.values() for transport in transports
}


def _wrap_transports(module: ModuleType) -> None:
    for attr in _TRANSPORTS.get(module.__name__, ()):
        try:
            function, capture = getattr(module, attr), _CAPTURES[attr]
            if not is_wrapped_with(function, capture):
                wrap(function, capture)
        except Exception:
            logger.debug("AI Guard MCP: failed to wrap %s.%s", module.__name__, attr, exc_info=True)


def capture_mcp_transports() -> None:
    """Record the server reached by the MCP SDK client transports when their modules are imported.

    Called once when AI Guard starts. The wrappers stay: they only tag the streams they yield.
    """
    for module in _TRANSPORTS:
        ModuleWatchdog.register_module_hook(module, _wrap_transports)


def client_session_server(session: Any) -> Optional[MCPServer]:
    """Server of an MCP ClientSession, from the transport that produced its read stream; None if it is unknown."""
    stream = getattr(session, "_read_stream", None)
    if stream is None:
        # mcp>=2 sessions keep their streams on their dispatcher.
        stream = getattr(getattr(session, "_dispatcher", None), "_read_stream", None)
    if stream is None:
        return None
    server = getattr(_tagged_stream(stream), _SERVER_ATTR, None)
    # A mock or proxy synthesizes any attribute: only a recorded entry counts.
    if isinstance(server, dict):
        from typing import cast

        return cast(MCPServer, server)
    return None
