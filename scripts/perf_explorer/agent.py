"""Claude-guided exploration strategy.

A manual tool loop on the Messages API. The harness, not the model, owns the measurement budget,
the ledger and the stopping rules, so the agent is compared with random and heuristic search on
exactly the same terms: every measurement goes through Campaign.measure / Campaign.investigate,
and every model turn's token usage is logged for the cost side of the evaluation.

The history is append-only: each assistant turn is appended unchanged (thinking blocks included)
and nothing earlier is edited, which keeps prompt caching effective and satisfies the API's check
on replayed thinking blocks. Budget status reaches the model inside tool results, not by editing
earlier messages.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import time
from typing import Any
from typing import Optional

from . import workloads
from .campaign import BudgetExhausted
from .campaign import Campaign


DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_READ_LINES = 400

# Per-million-token prices used for the cost estimate; cache writes are the 5-minute rate.
PRICES = {
    "claude-opus-5-5": {"input": 4.00, "output": 20.00, "cache_read": 0.20, "cache_write": 5.00},
}

# Source the agent may read for each target. The seed registry and the explorer's own code are
# deliberately absent: the agent must find regressions by measuring, not by reading the answer.
SOURCES = {
    "sampling": (
        "ddtrace/_trace/sampling_rule.py",
        "ddtrace/_trace/sampler.py",
        "ddtrace/internal/glob_matching.py",
        "ddtrace/internal/utils/cache.py",
        "ddtrace/_trace/span.py",
    ),
    "encoding": (
        "ddtrace/internal/_encoding.pyx",
        "ddtrace/internal/_encoding.pyi",
        "ddtrace/internal/encoding.py",
        "ddtrace/internal/_utils.pxd",
        "ddtrace/_trace/span.py",
    ),
}


def system_prompt(target: str, campaign: Campaign, show_diff: bool) -> str:
    schema = workloads.describe(target)
    diff_line = (
        "You can read the source diff between the two builds with get_candidate_diff."
        if show_diff
        else "You cannot see the candidate's source changes; find the regression by measuring."
    )
    return f"""You are investigating a possible performance regression in the dd-trace-py tracer.

Two builds of the tracer are installed: a baseline and a candidate. Your job is to find a workload \
on which the candidate is measurably slower than the baseline, confirm it, and report it. \
{diff_line}

Target: {target}. {schema["description"]}
Timed operation: {schema["timed_operation"]}

How measurement works:
- run_experiment runs one workload spec on both builds: 20 interleaved worker processes per \
build, 3 timed values each. It returns a verdict (regression, improvement, no_change or invalid), \
the effect (candidate median / baseline median - 1), a 95% confidence interval and a p-value.
- Each run_experiment call costs one measurement from a budget of {campaign.budget.measurements}. \
Specs that fail validation cost nothing and return the problems.
- Single measurements are noisy. On this machine the run-to-run noise in the effect is roughly \
0.4 percentage points for sampling and 1 to 2 points for encoding, so small effects and one-off \
verdicts are weak evidence. Rebuilding the tracer with no behavior change can also shift unrelated \
workloads by a few percent, so only slowdowns of at least {campaign.settings.min_effect:.0%} count as regressions.
- investigate confirms a suspected regression with {campaign.confirm_repeats} fresh repeats, then \
simplifies the spec toward the defaults while the regression persists. It costs \
{campaign.confirm_repeats} measurements plus one per field it tries to simplify, so use it only \
on a spec you believe is a real regression. A confirmed investigation is recorded as a finding.
- Call finish when you have a confirmed finding, or when the budget is nearly spent.

Use the effect sizes, not only the verdicts, to decide what to try next. Read the relevant source \
to form hypotheses about which workload properties make the code do more work, then vary those \
properties decisively. Do not re-run an identical spec unless you are deliberately checking noise. \
Keep your messages short; the measurements are what matter."""


def tool_definitions(target: str, show_diff: bool) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "name": "read_source",
            "description": (
                "Read lines from a tracer source file relevant to this target. Allowed files: "
                + ", ".join(SOURCES[target])
                + f". Returns at most {MAX_READ_LINES} lines per call, with line numbers."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "one of the allowed repository-relative paths"},
                    "start_line": {"type": "integer", "description": "first line to return, 1-based"},
                    "end_line": {"type": "integer", "description": "last line to return, inclusive"},
                },
                "required": ["path"],
            },
        },
        {
            "name": "get_workload_schema",
            "description": "Return the workload spec schema: every field, its type, bounds and default.",
            "input_schema": {"type": "object", "properties": {}},
        },
        {
            "name": "run_experiment",
            "description": (
                "Measure one workload spec on the baseline and candidate builds. Costs one measurement. "
                "Omitted fields take their defaults."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "spec": {"type": "object", "description": "workload spec fields and values"},
                    "hypothesis": {"type": "string", "description": "what you expect this spec to show, and why"},
                },
                "required": ["spec", "hypothesis"],
            },
        },
        {
            "name": "investigate",
            "description": (
                "Confirm a suspected regression with fresh repeats and simplify it to a minimal reproduction. "
                "Costs several measurements. Records a finding if it is confirmed."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "spec": {"type": "object", "description": "the spec that showed the regression"},
                    "hypothesis": {"type": "string", "description": "why you think this is a real regression"},
                },
                "required": ["spec", "hypothesis"],
            },
        },
        {
            "name": "finish",
            "description": "End the investigation with a short summary of what you found and why.",
            "input_schema": {
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
            },
        },
    ]
    if show_diff:
        tools.insert(
            2,
            {
                "name": "get_candidate_diff",
                "description": "Return the source diff between the baseline and candidate builds.",
                "input_schema": {"type": "object", "properties": {}},
            },
        )
    return tools


class ToolError(Exception):
    pass


class AgentTools:
    """Executes the agent's tool calls against the campaign and the source tree."""

    def __init__(self, campaign: Campaign, root: Path, show_diff: bool, candidate_diff: str) -> None:
        self.campaign = campaign
        self.root = root
        self.show_diff = show_diff
        self.candidate_diff = candidate_diff
        self.finished: Optional[str] = None

    def read_source(self, path: str, start_line: int = 1, end_line: Optional[int] = None) -> str:
        if path not in SOURCES[self.campaign.target]:
            raise ToolError(f"{path!r} is not readable; allowed: {', '.join(SOURCES[self.campaign.target])}")
        try:
            lines = (self.root / path).read_text().splitlines()
        except OSError as e:
            raise ToolError(f"could not read {path}: {e.strerror}") from None
        start = max(1, start_line)
        end = min(len(lines), end_line or len(lines), start + MAX_READ_LINES - 1)
        body = "\n".join(f"{n:5d}  {lines[n - 1]}" for n in range(start, end + 1))
        more = f"\n... {len(lines) - end} more lines" if end < len(lines) else ""
        return f"{path} lines {start}-{end} of {len(lines)}\n{body}{more}"

    def get_workload_schema(self) -> dict[str, Any]:
        return workloads.describe(self.campaign.target)

    def get_candidate_diff(self) -> str:
        if not self.show_diff:
            raise ToolError("the candidate diff is not available in this campaign")
        return self.candidate_diff or "(no source changes recorded)"

    def run_experiment(self, spec: Any, hypothesis: str) -> dict[str, Any]:
        if not isinstance(spec, dict):
            raise ToolError("spec must be an object")
        return self.campaign.measure(spec, purpose="explore", note=hypothesis)

    def investigate(self, spec: Any, hypothesis: str) -> dict[str, Any]:
        if not isinstance(spec, dict):
            raise ToolError("spec must be an object")
        _, errors = workloads.validate(self.campaign.target, spec)
        if errors:
            return {"error": "invalid spec", "problems": errors}
        return self.campaign.investigate(spec, hypothesis=hypothesis)

    def finish(self, summary: str) -> str:
        self.finished = summary
        return "Investigation ended."

    def call(self, name: str, arguments: dict[str, Any]) -> Any:
        handler = getattr(self, name, None)
        if name.startswith("_") or name == "call" or not callable(handler):
            raise ToolError(f"unknown tool {name!r}")
        try:
            return handler(**arguments)
        except TypeError as e:
            raise ToolError(f"bad arguments for {name}: {e}") from None


def _usage(response: Any) -> dict[str, int]:
    usage = response.usage
    return {
        "input_tokens": getattr(usage, "input_tokens", 0) or 0,
        "output_tokens": getattr(usage, "output_tokens", 0) or 0,
        "cache_read_input_tokens": getattr(usage, "cache_read_input_tokens", 0) or 0,
        "cache_creation_input_tokens": getattr(usage, "cache_creation_input_tokens", 0) or 0,
    }


def estimated_cost(model: str, totals: dict[str, int]) -> Optional[float]:
    prices = PRICES.get(model)
    if prices is None:
        return None
    return (
        totals["input_tokens"] * prices["input"]
        + totals["output_tokens"] * prices["output"]
        + totals["cache_read_input_tokens"] * prices["cache_read"]
        + totals["cache_creation_input_tokens"] * prices["cache_write"]
    ) / 1_000_000


HEADERS_ENV = "PERF_EXPLORER_API_HEADERS"


def parse_headers(pairs: list[str], environ: Optional[dict[str, str]] = None) -> dict[str, str]:
    """Extra request headers, for gateways that require them (for example an org-id header).

    Taken from PERF_EXPLORER_API_HEADERS (comma-separated KEY=VALUE pairs), then from each
    --api-header KEY=VALUE, with later values winning.
    """
    environ = dict(os.environ) if environ is None else environ
    items = [p for p in environ.get(HEADERS_ENV, "").split(",") if p.strip()] + list(pairs)
    headers: dict[str, str] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise ValueError(f"expected KEY=VALUE for an API header, got {item!r}")
        headers[key.strip()] = value.strip()
    return headers


def make_client(headers: Optional[dict[str, str]] = None) -> Any:
    """Create the SDK client using its standard credential resolution (environment or ant profile)."""
    import anthropic

    return anthropic.Anthropic(default_headers=headers) if headers else anthropic.Anthropic()


def _block_log(block: Any) -> dict[str, Any]:
    kind = getattr(block, "type", None)
    if kind == "text":
        return {"type": "text", "text": block.text}
    if kind == "thinking":
        return {"type": "thinking", "summary": getattr(block, "thinking", "")}
    if kind == "tool_use":
        return {"type": "tool_use", "name": block.name, "input": block.input}
    return {"type": kind}


def run_agent(
    campaign: Campaign,
    root: Path,
    args: Any,
    client: Any = None,
    candidate_diff: str = "",
) -> dict[str, Any]:
    """Run the agent until it finishes, the budget is spent, or enough findings are confirmed."""
    client = client if client is not None else make_client(parse_headers(getattr(args, "api_header", None) or []))
    model = getattr(args, "model", DEFAULT_MODEL)
    effort = getattr(args, "effort", "high")
    show_diff = bool(getattr(args, "show_diff", False))
    use_fallbacks = not getattr(args, "no_fallbacks", False)
    stop_after = getattr(args, "stop_after", 1)
    max_turns = getattr(args, "max_turns", None) or campaign.budget.measurements * 3 + 10

    tools_impl = AgentTools(campaign, root, show_diff, candidate_diff)
    tools = tool_definitions(campaign.target, show_diff)
    system = [
        {
            "type": "text",
            "text": system_prompt(campaign.target, campaign, show_diff),
            "cache_control": {"type": "ephemeral"},
        }
    ]
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": (
                f"Begin. Budget: {campaign.budget.measurements} measurements. "
                f"Workload schema:\n{json.dumps(workloads.describe(campaign.target), indent=1)}"
            ),
        }
    ]
    log_path = campaign.dir / "agent_turns.jsonl"
    totals = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    stop = "max_turns"
    turn = 0

    for turn in range(1, max_turns + 1):
        request: dict[str, Any] = {
            "model": model,
            "max_tokens": 16000,
            "system": system,
            "tools": tools,
            "messages": messages,
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": effort},
            "cache_control": {"type": "ephemeral"},
        }
        if use_fallbacks:
            request.update(betas=[FALLBACK_BETA], fallbacks="default")
        started = time.monotonic()
        response = client.beta.messages.create(**request)
        usage = _usage(response)
        for key, value in usage.items():
            totals[key] += value
        messages.append({"role": "assistant", "content": response.content})

        tool_uses = [b for b in response.content if getattr(b, "type", None) == "tool_use"]
        results = []
        for block in tool_uses:
            try:
                output = tools_impl.call(block.name, dict(block.input or {}))
                content = output if isinstance(output, str) else json.dumps(output, default=str)
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": content})
            except BudgetExhausted as e:
                results.append(
                    {"type": "tool_result", "tool_use_id": block.id, "content": f"Error: {e}", "is_error": True}
                )
            except ToolError as e:
                results.append(
                    {"type": "tool_result", "tool_use_id": block.id, "content": f"Error: {e}", "is_error": True}
                )

        with log_path.open("a") as f:
            f.write(
                json.dumps(
                    {
                        "turn": turn,
                        "model": getattr(response, "model", model),
                        "stop_reason": response.stop_reason,
                        "seconds": round(time.monotonic() - started, 2),
                        "usage": usage,
                        "blocks": [_block_log(b) for b in response.content],
                        "budget_used": campaign.budget.used,
                    },
                    default=str,
                )
                + "\n"
            )

        if response.stop_reason == "refusal":
            stop = "refusal"
            break
        if response.stop_reason == "pause_turn":
            continue
        if results:
            messages.append({"role": "user", "content": results})
        if tools_impl.finished is not None:
            stop = "finished"
            break
        if len(campaign.findings) >= stop_after:
            stop = "finding_confirmed"
            break
        if campaign.budget.remaining <= 0:
            stop = "budget_exhausted"
            break
        if not tool_uses:
            stop = "end_turn" if response.stop_reason == "end_turn" else str(response.stop_reason)
            break

    return {
        "strategy": "agent",
        "model": model,
        "effort": effort,
        "show_diff": show_diff,
        "stop": stop,
        "turns": turn,
        "measurements": campaign.budget.used,
        "findings": [f.to_dict() for f in campaign.findings],
        "agent_summary": tools_impl.finished,
        "usage": totals,
        "estimated_cost_usd": estimated_cost(model, totals),
        "verdict_counts": _verdict_counts(campaign),
    }


def _verdict_counts(campaign: Campaign) -> dict[str, int]:
    counts: dict[str, int] = {}
    for entry in campaign.history:
        verdict = entry["result"]["verdict"]
        counts[verdict] = counts.get(verdict, 0) + 1
    return counts
