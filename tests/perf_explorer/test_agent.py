"""The agent loop, driven by a scripted fake model and a fake benchmark session."""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from perf_explorer import agent
from perf_explorer.campaign import Budget
from perf_explorer.campaign import Campaign

from .test_campaign import FakeSession


@dataclass
class Block:
    type: str
    text: str = ""
    thinking: str = ""
    id: str = ""
    name: str = ""
    input: dict[str, Any] = field(default_factory=dict)


def tool(name, **arguments):
    return Block(type="tool_use", id=f"toolu_{name}_{len(json.dumps(arguments))}", name=name, input=arguments)


def response(*blocks, stop_reason="tool_use", input_tokens=1000, output_tokens=200):
    return SimpleNamespace(
        content=list(blocks),
        stop_reason=stop_reason,
        model="claude-opus-5-5",
        usage=SimpleNamespace(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=500,
            cache_creation_input_tokens=0,
        ),
    )


class FakeClient:
    """Returns scripted responses in order and records every request."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **request):
        # Copy the message list: the agent appends to it after each call.
        self.requests.append(dict(request, messages=list(request["messages"])))
        return self.responses.pop(0)


REPO_ROOT = Path(__file__).resolve().parents[2]


def _args(**overrides):
    defaults = dict(model="claude-opus-5-5", effort="high", show_diff=False, no_fallbacks=False, stop_after=1)
    return SimpleNamespace(**dict(defaults, **overrides))


def _campaign(tmp_path, predicate, budget=30):
    return Campaign(FakeSession(predicate), "sampling", tmp_path / "c", Budget(budget), strategy="agent")


def _results(request):
    """Tool results the agent sent in the last user message of a request."""
    return {r["tool_use_id"]: r for r in request["messages"][-1]["content"]}


def test_agent_explores_investigates_and_stops_on_a_confirmed_finding(tmp_path, monkeypatch):
    campaign = _campaign(tmp_path, lambda s: s["rules"] >= 8)
    read = tool("read_source", path=agent.SOURCES["sampling"][0], end_line=5)
    client = FakeClient(
        [
            response(Block(type="thinking", thinking="read the rule code"), read),
            response(tool("run_experiment", spec={}, hypothesis="baseline defaults")),
            response(tool("run_experiment", spec={"rules": 16, "rule_position": "none"}, hypothesis="more rules")),
            response(tool("investigate", spec={"rules": 16, "rule_position": "none"}, hypothesis="rules scale cost")),
        ]
    )
    summary = agent.run_agent(campaign, REPO_ROOT, _args(), client=client)

    assert summary["stop"] == "finding_confirmed"
    read_result = _results(client.requests[1])[read.id]
    assert not read_result.get("is_error") and "lines 1-5 of" in read_result["content"]
    assert len(summary["findings"]) == 1
    assert summary["findings"][0]["hypothesis"] == "rules scale cost"
    assert summary["turns"] == 4 and len(client.requests) == 4
    assert summary["usage"]["input_tokens"] == 4000 and summary["usage"]["output_tokens"] == 800
    assert summary["estimated_cost_usd"] > 0
    # The ledger records the agent's hypothesis for each measurement.
    notes = [e["note"] for e in campaign.history if e["purpose"] == "explore"]
    assert notes == ["baseline defaults", "more rules"]
    turns = (tmp_path / "c" / "agent_turns.jsonl").read_text().splitlines()
    assert len(turns) == 4 and json.loads(turns[0])["blocks"][0]["type"] == "thinking"


def test_requests_use_opus_with_adaptive_thinking_effort_caching_and_fallbacks(tmp_path):
    campaign = _campaign(tmp_path, lambda s: False)
    client = FakeClient([response(tool("finish", summary="nothing"))])
    agent.run_agent(campaign, tmp_path, _args(effort="medium"), client=client)
    request = client.requests[0]
    assert request["model"] == "claude-opus-5-5"
    assert request["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert request["output_config"] == {"effort": "medium"}
    assert request["betas"] == [agent.FALLBACK_BETA] and request["fallbacks"] == "default"
    assert request["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "tool_choice" not in request
    assert {t["name"] for t in request["tools"]} == {
        "read_source",
        "get_workload_schema",
        "run_experiment",
        "investigate",
        "finish",
    }


def test_history_is_append_only(tmp_path):
    campaign = _campaign(tmp_path, lambda s: False)
    first = response(Block(type="thinking", thinking="plan"), tool("run_experiment", spec={}, hypothesis="h"))
    client = FakeClient([first, response(tool("finish", summary="done"))])
    agent.run_agent(campaign, tmp_path, _args(), client=client)
    before, after = client.requests[0]["messages"], client.requests[1]["messages"]
    assert after[: len(before)] == before
    # The assistant turn, thinking block included, is passed back unchanged.
    assert after[len(before)]["content"] is first.content


def test_no_fallbacks_option_omits_the_beta(tmp_path):
    campaign = _campaign(tmp_path, lambda s: False)
    client = FakeClient([response(tool("finish", summary="x"))])
    agent.run_agent(campaign, tmp_path, _args(no_fallbacks=True), client=client)
    assert "fallbacks" not in client.requests[0] and "betas" not in client.requests[0]


def test_seed_registry_and_other_files_are_not_readable(tmp_path):
    campaign = _campaign(tmp_path, lambda s: False)
    blocked = tool("read_source", path="scripts/perf_explorer/seeds.py")
    client = FakeClient([response(blocked), response(tool("finish", summary="x"))])
    agent.run_agent(campaign, tmp_path, _args(), client=client)
    result = _results(client.requests[1])[blocked.id]
    assert result["is_error"] and "not readable" in result["content"]


def test_diff_tool_only_exists_when_enabled(tmp_path):
    names = {t["name"] for t in agent.tool_definitions("encoding", show_diff=True)}
    assert "get_candidate_diff" in names
    assert "get_candidate_diff" not in {t["name"] for t in agent.tool_definitions("encoding", show_diff=False)}
    campaign = _campaign(tmp_path, lambda s: False)
    call = tool("get_candidate_diff")
    client = FakeClient([response(call), response(tool("finish", summary="x"))])
    agent.run_agent(campaign, tmp_path, _args(show_diff=True), client=client, candidate_diff="--- a\n+++ b\n")
    assert _results(client.requests[1])[call.id]["content"] == "--- a\n+++ b\n"


def test_invalid_specs_and_bad_arguments_come_back_as_tool_results(tmp_path):
    campaign = _campaign(tmp_path, lambda s: False)
    bad_spec = tool("run_experiment", spec={"rules": 0}, hypothesis="h")
    bad_args = tool("run_experiment", spec={}, wrong="x")
    unknown = tool("delete_everything")
    client = FakeClient([response(bad_spec, bad_args, unknown), response(tool("finish", summary="x"))])
    agent.run_agent(campaign, tmp_path, _args(), client=client)
    results = _results(client.requests[1])
    assert json.loads(results[bad_spec.id]["content"])["error"] == "invalid spec"
    assert results[bad_args.id]["is_error"] and "bad arguments" in results[bad_args.id]["content"]
    assert results[unknown.id]["is_error"] and "unknown tool" in results[unknown.id]["content"]
    assert campaign.budget.used == 0
    # All results for one assistant turn go back together in a single user message.
    assert len(client.requests[1]["messages"][-1]["content"]) == 3


def test_budget_exhaustion_stops_the_loop(tmp_path):
    campaign = _campaign(tmp_path, lambda s: False, budget=2)
    client = FakeClient(
        [
            response(tool("run_experiment", spec={}, hypothesis="a")),
            response(tool("run_experiment", spec={"rules": 2}, hypothesis="b")),
        ]
    )
    summary = agent.run_agent(campaign, tmp_path, _args(), client=client)
    assert summary["stop"] == "budget_exhausted" and summary["measurements"] == 2


def test_refusal_stops_without_reading_content(tmp_path):
    campaign = _campaign(tmp_path, lambda s: False)
    client = FakeClient([response(stop_reason="refusal")])
    assert agent.run_agent(campaign, tmp_path, _args(), client=client)["stop"] == "refusal"


def test_end_turn_without_tools_stops(tmp_path):
    campaign = _campaign(tmp_path, lambda s: False)
    client = FakeClient([response(Block(type="text", text="I am done."), stop_reason="end_turn")])
    assert agent.run_agent(campaign, tmp_path, _args(), client=client)["stop"] == "end_turn"


def test_read_source_returns_numbered_bounded_lines(tmp_path):
    path = agent.SOURCES["sampling"][0]
    (tmp_path / path).parent.mkdir(parents=True)
    (tmp_path / path).write_text("\n".join(f"line {i}" for i in range(1, 1001)))
    tools = agent.AgentTools(_campaign(tmp_path, lambda s: False), tmp_path, False, "")
    out = tools.read_source(path, start_line=10)
    assert out.startswith(f"{path} lines 10-{10 + agent.MAX_READ_LINES - 1} of 1000")
    assert "   10  line 10" in out and out.endswith("more lines")


def test_api_headers_come_from_the_environment_and_flags():
    environ = {agent.HEADERS_ENV: "org-id=12, x-team = perf "}
    assert agent.parse_headers([], environ) == {"org-id": "12", "x-team": "perf"}
    assert agent.parse_headers(["org-id=34"], environ)["org-id"] == "34"
    assert agent.parse_headers([], {}) == {}


def test_malformed_api_headers_are_rejected():
    import pytest

    with pytest.raises(ValueError, match="KEY=VALUE"):
        agent.parse_headers(["org-id"], {})
