"""Bounded observation of hosted Responses work on a confirmed Live session."""

from collections import deque
from dataclasses import dataclass
from dataclasses import field
from typing import Any
from typing import Optional

from ddtrace.llmobs._constants import CACHE_READ_INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import INPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import OUTPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import REASONING_OUTPUT_TOKENS_METRIC_KEY
from ddtrace.llmobs._constants import TOTAL_TOKENS_METRIC_KEY
from ddtrace.llmobs.types import _SpanLink


_MAX_DELEGATIONS = 64
_MAX_RESPONSES = 128
_MAX_ITEMS = 512
_MAX_TOOLS = 32
_MAX_TEXT = 4096
_TERMINAL = {"response.completed", "response.failed", "response.incomplete", "response.cancelled"}
_RESPONSE_PROGRESS = {"queued": 0, "created": 1, "in_progress": 2}
_LIFECYCLE = _TERMINAL | {"response." + status for status in _RESPONSE_PROGRESS}
_TOOL_TYPES = {
    "function_call",
    "custom_tool_call",
    "web_search_call",
    "file_search_call",
    "code_interpreter_call",
    "mcp_call",
    "mcp_approval_request",
    "computer_call",
    "shell_call",
    "apply_patch_call",
    "tool_search_call",
    "image_generation_call",
}
_TOOL_RESULTS = {
    "function_call_output",
    "custom_tool_call_output",
    "computer_call_output",
    "shell_call_output",
    "apply_patch_call_output",
    "tool_search_output",
    "mcp_approval_response",
}


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _identifier(value: Any) -> str:
    # IDs are correlation keys. Dropping an overlong ID avoids collisions from truncation.
    return value if isinstance(value, str) and 0 < len(value) <= 256 else ""


def tool_result_id(event: dict[str, Any]) -> str:
    item = _object(event.get("item"))
    item_type = item.get("type")
    if isinstance(item_type, str) and item_type in _TOOL_RESULTS:
        return _identifier(item.get("call_id")) or _identifier(item.get("approval_request_id"))
    return ""


def _counter(value: Any) -> Optional[int]:
    return value if type(value) is int and 0 <= value <= (1 << 63) - 1 else None


def _usage(value: Any) -> dict[str, int]:
    usage = _object(value)
    fields = (
        (INPUT_TOKENS_METRIC_KEY, usage.get("input_tokens")),
        (OUTPUT_TOKENS_METRIC_KEY, usage.get("output_tokens")),
        (TOTAL_TOKENS_METRIC_KEY, usage.get("total_tokens")),
        (CACHE_READ_INPUT_TOKENS_METRIC_KEY, _object(usage.get("input_tokens_details")).get("cached_tokens")),
        (REASONING_OUTPUT_TOKENS_METRIC_KEY, _object(usage.get("output_tokens_details")).get("reasoning_tokens")),
    )
    return {key: n for key, value in fields if (n := _counter(value)) is not None}


@dataclass
class DelegatedResponse:
    id: str
    start_ns: int
    end_ns: int
    model: str = ""
    status: str = "unknown"
    terminal: bool = False
    finish_reason: str = ""
    error_code: str = ""
    metrics: dict[str, int] = field(default_factory=dict)
    output: str = ""
    text_truncated: bool = False
    # A cursor covers replay of the ordered text stream without retaining every delta.
    text_sequence: int = -1


@dataclass
class Delegation:
    id: str
    start_ns: int
    end_ns: int
    offset_ms: Optional[int]
    configured_model: str
    first_backend_ns: Optional[int] = None
    last_terminal_ns: Optional[int] = None
    error_code: str = ""
    interrupted: bool = False
    truncated: bool = False
    responses: dict[str, DelegatedResponse] = field(default_factory=dict)
    active_response_ids: set[str] = field(default_factory=set)
    tools: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def waiting_for_tools(self) -> int:
        return sum(tool["status"] == "requested" for tool in self.tools.values())

    @property
    def partial(self) -> bool:
        return self.interrupted or not self.responses or bool(self.active_response_ids) or self.waiting_for_tools > 0


class DelegationTracker:
    """Track one Live session. Callers serialize access with the capture lock."""

    def __init__(self, session_id: str, epoch_ns: Optional[int], clock_ns: int, monotonic: float) -> None:
        self.session_id = session_id
        self._epoch_ns = epoch_ns
        self._clock_ns = clock_ns
        self._monotonic = monotonic
        self._saturated = False
        self._windows: deque[tuple[int, int, str, str]] = deque(maxlen=32)
        self._seen_delegations: set[str] = set()
        self.delegations: dict[str, Delegation] = {}
        self._response_owners: dict[str, str] = {}
        self._items: dict[str, str] = {}
        self._calls: dict[str, tuple[str, str]] = {}
        self._finished = False

    def finish(self, interrupted: bool) -> list[Delegation]:
        if self._finished:
            return []
        self._finished = True
        records = list(self.delegations.values())
        for record in records:
            record.interrupted = interrupted
            record.truncated |= self._saturated
        self.delegations.clear()
        self._items.clear()
        self._calls.clear()
        return records

    def resume(self) -> None:
        self._finished = False

    def observation_ns(self, monotonic: float) -> int:
        return self._clock_ns + max(0, int((monotonic - self._monotonic) * 1_000_000_000))

    def record_window(self, start_ns: int, end_ns: int, trace_id: str, span_id: str) -> None:
        self._windows.append((start_ns, end_ns, trace_id, span_id))

    def handoff_link(self, record: Delegation) -> Optional[_SpanLink]:
        if self._epoch_ns is None or record.offset_ms is None:
            return None
        handoff_ns = self._epoch_ns + record.offset_ms * 1_000_000
        matches = [(trace_id, span_id) for start, end, trace_id, span_id in self._windows if start <= handoff_ns < end]
        if len(matches) == 1:
            trace_id, span_id = matches[0]
            return _SpanLink(trace_id=trace_id, span_id=span_id, attributes={"from": "output", "to": "input"})
        return None

    def observe(self, event: dict[str, Any], kind: str, outgoing: bool, now_ns: int, model: str) -> None:
        if self._finished:
            return
        if outgoing:
            if kind == "response.item.create":
                self.tool_result_sent(tool_result_id(event), now_ns)
        elif kind == "session.delegation.created":
            self._start(event, now_ns, model)
        elif kind == "response.event":
            self._backend(event, now_ns)
        elif kind == "error":
            owner = self.delegations.get(_identifier(event.get("delegation_id")))
            code = _identifier(_object(event.get("error")).get("code"))
            if owner is not None and code and owner.error_code != code:
                owner.error_code = code
                owner.end_ns = max(owner.end_ns, now_ns)

    def tracks_tool_call(self, call_id: str) -> bool:
        delegation_id, _ = self._calls.get(call_id, ("", ""))
        return bool(delegation_id)

    def tool_result_sent(self, call_id: str, now_ns: int) -> None:
        delegation_id, key = self._calls.get(call_id, ("", ""))
        owner = self.delegations.get(delegation_id)
        tool = owner.tools.get(key) if owner is not None else None
        if tool is not None and owner is not None and tool["status"] == "requested":
            tool["status"] = "result_sent"
            owner.end_ns = max(owner.end_ns, now_ns)

    def _start(self, event: dict[str, Any], now_ns: int, model: str) -> None:
        data = _object(event.get("delegation"))
        delegation_id = _identifier(data.get("id"))
        if data.get("target") != "responses" or not delegation_id or delegation_id in self._seen_delegations:
            return
        if len(self._seen_delegations) >= _MAX_DELEGATIONS:
            self._saturated = True
            return
        record = Delegation(delegation_id, now_ns, now_ns, _counter(event.get("offset_ms")), model)
        self._seen_delegations.add(delegation_id)
        self.delegations[delegation_id] = record
        response_id = _identifier(data.get("response_id"))
        if response_id and response_id not in self._response_owners and len(self._response_owners) < _MAX_RESPONSES:
            # This is an ownership hint. Wait for a nested response event before emitting an LLM span.
            self._response_owners[response_id] = delegation_id

    def _backend(self, envelope: dict[str, Any], now_ns: int) -> None:
        event = _object(envelope.get("event"))
        kind = event.get("type")
        if not isinstance(kind, str):
            return
        snapshot = _object(event.get("response"))
        item = _object(event.get("item"))
        item_id = _identifier(item.get("id")) or _identifier(event.get("item_id"))
        explicit_id = _identifier(snapshot.get("id")) or _identifier(event.get("response_id"))
        item_response = self._items.get(item_id, "")
        if explicit_id and item_response and explicit_id != item_response:
            return
        response_id = explicit_id or item_response
        delegation_id = _identifier(envelope.get("delegation_id"))
        known_owner = self._response_owners.get(response_id, "")
        if delegation_id and known_owner and delegation_id != known_owner:
            return
        owner = self.delegations.get(delegation_id or known_owner)
        if owner is None:
            return
        if not response_id:
            # Item events often identify only the delegation. Associate a new item
            # only when there's one active response and no conflicting item mapping.
            if len(owner.active_response_ids) != 1:
                return
            response_id = next(iter(owner.active_response_ids))
        response = owner.responses.get(response_id)
        if response is None:
            if kind not in _LIFECYCLE or not explicit_id:
                return
            if response_id not in self._response_owners and len(self._response_owners) >= _MAX_RESPONSES:
                owner.truncated = True
                return
            self._response_owners[response_id] = owner.id
            response = DelegatedResponse(response_id, now_ns, now_ns)
            owner.responses[response_id] = response
            owner.active_response_ids.add(response_id)
            if owner.first_backend_ns is None:
                owner.first_backend_ns = now_ns

        if response.terminal:
            return
        if kind in _LIFECYCLE:
            response.model = _identifier(snapshot.get("model")) or response.model
            status = kind.rsplit(".", 1)[-1]
            terminal = kind in _TERMINAL
            if not terminal and _RESPONSE_PROGRESS[status] <= _RESPONSE_PROGRESS.get(response.status, -1):
                return
            response.status = status
            if terminal:
                response.terminal = True
                owner.active_response_ids.remove(response_id)
                response.metrics = _usage(snapshot.get("usage"))
                response.finish_reason = _identifier(_object(snapshot.get("incomplete_details")).get("reason"))
                owner.last_terminal_ns = now_ns
                response.error_code = _identifier(_object(snapshot.get("error")).get("code"))
        elif kind == "response.output_text.delta":
            sequence = _counter(event.get("sequence_number"))
            delta = event.get("delta")
            if sequence is None or sequence <= response.text_sequence or not isinstance(delta, str) or not delta:
                return
            response.text_sequence = sequence
            if item_id and not item_response:
                if len(self._items) >= _MAX_ITEMS:
                    owner.truncated = True
                    return
                self._items[item_id] = response_id
            remaining = _MAX_TEXT - len(response.output)
            response.output += delta[:remaining]
            response.text_truncated |= len(delta) > remaining
        elif kind in ("response.output_item.added", "response.output_item.done"):
            if item_id and not item_response:
                if len(self._items) < _MAX_ITEMS:
                    self._items[item_id] = response_id
                else:
                    owner.truncated = True
            if not self._tool(owner, response, item, item_id, kind, now_ns):
                return
        elif not self._hosted_progress(owner, item_id, kind, now_ns):
            return
        response.end_ns = max(response.end_ns, now_ns)
        owner.end_ns = max(owner.end_ns, now_ns)

    def _tool(
        self, owner: Delegation, response: DelegatedResponse, item: dict[str, Any], item_id: str, kind: str, now_ns: int
    ) -> bool:
        tool_type = item.get("type")
        if not isinstance(tool_type, str) or tool_type not in _TOOL_TYPES:
            return False
        call_id = _identifier(item.get("call_id"))
        if tool_type == "mcp_approval_request":
            call_id = item_id
        known_call = self._calls.get(call_id)
        key = known_call[1] if known_call and known_call[0] == owner.id else item_id or call_id
        if not key:
            return False
        tool = owner.tools.get(key)
        new = tool is None
        if tool is None:
            if len(owner.tools) >= _MAX_TOOLS:
                owner.truncated = True
                return False
            tool = {"type": tool_type, "response_id": response.id, "status": "observed", "start_ns": now_ns}
            owner.tools[key] = tool
            tool["item_id"] = item_id or key
        if call_id:
            tool["call_id"] = call_id
            known_key = self._calls.get(call_id)
            if known_key is None and len(self._calls) < _MAX_ITEMS:
                self._calls[call_id] = (owner.id, key)
            elif known_key is not None and known_key != (owner.id, key):
                self._calls[call_id] = ("", "")
        name = _identifier(item.get("name"))
        if name:
            tool["name"] = name
        if kind.endswith(".added"):
            return new
        status = item.get("status")
        requires_client_result = (
            tool_type
            in {"function_call", "custom_tool_call", "computer_call", "apply_patch_call", "mcp_approval_request"}
            or (tool_type == "shell_call" and _object(item.get("environment")).get("type") == "local")
            or (tool_type == "tool_search_call" and item.get("execution") == "client")
        )
        if requires_client_result:
            status = "requested"
        elif status not in ("completed", "failed", "incomplete", "in_progress"):
            status = "observed"
        if tool["status"] in ("completed", "failed", "result_sent", "requested"):
            return False
        if "last_observed_ns" in tool and tool["status"] == status:
            return False
        tool["status"] = status
        tool["last_observed_ns"] = now_ns
        return True

    @staticmethod
    def _hosted_progress(owner: Delegation, item_id: str, kind: str, now_ns: int) -> bool:
        # Hosted progress events refer to the item ID from output_item.added.
        tool = owner.tools.get(item_id)
        if tool is None or not kind.startswith("response." + tool["type"] + "."):
            return False
        status = kind.rsplit(".", 1)[-1]
        if (
            status not in ("in_progress", "searching", "interpreting", "completed", "failed")
            or tool["status"] in ("completed", "failed", "result_sent")
            or tool["status"] == status
        ):
            return False
        tool["status"] = status
        tool["last_observed_ns"] = now_ns
        return True
