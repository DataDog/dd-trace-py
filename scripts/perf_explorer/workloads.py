"""The request workload: its fields, and the ten workloads perf-explore costs measures.

A spec is a flat JSON object. Every field is bounded and has a default, so a spec can only describe
a workload that is safe to run, and the same spec always builds the same workload.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any
from typing import Optional


@dataclass(frozen=True)
class Field:
    name: str
    kind: str  # "int", "choice" or "bool"
    default: Any
    description: str
    lo: Optional[int] = None
    hi: Optional[int] = None
    choices: tuple[Any, ...] = ()

    def validate(self, value: Any) -> Optional[str]:
        if self.kind == "bool":
            return None if isinstance(value, bool) else f"{self.name} must be true or false"
        if self.kind == "choice":
            return None if value in self.choices else f"{self.name} must be one of {list(self.choices)}"
        if isinstance(value, bool) or not isinstance(value, int):
            return f"{self.name} must be an integer"
        if self.lo is not None and value < self.lo or self.hi is not None and value > self.hi:
            return f"{self.name} must be between {self.lo} and {self.hi}"
        return None

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.kind, "default": self.default, "description": self.description}
        if self.choices:
            out["choices"] = list(self.choices)
        if self.lo is not None:
            out["min"], out["max"] = self.lo, self.hi
        return out


@dataclass(frozen=True)
class Target:
    name: str
    description: str
    timed_operation: str
    fields: tuple[Field, ...]
    # Upper bound on spans per timed call, to keep every workload's run time reasonable.
    max_spans: int
    # Pinned packages the benchmark environments need besides ddtrace.
    requirements: tuple[str, ...] = ()

    def defaults(self) -> dict[str, Any]:
        return {f.name: f.default for f in self.fields}

    def field(self, name: str) -> Field:
        for f in self.fields:
            if f.name == name:
                return f
        raise KeyError(name)


REQUEST = Target(
    name="request",
    description=(
        "Traced web requests to a Flask app (scripts/perf_explorer/apps/flask_db.py) with the flask, "
        "sqlite3 and redis integrations enabled. Each request runs db_queries SQL queries and cache_calls "
        "cache commands (child sqlite.query and redis.command spans), and can add custom tags, raise an "
        "error, create manual child spans, arrive with distributed tracing headers, and run under "
        "sampling rules. Finished traces are encoded as the writer would (see writer_encoding) and then "
        "dropped, so nothing is sent."
    ),
    timed_operation="for n in range(requests): client.get(<route n>).close()",
    fields=(
        Field("requests", "int", 5, "requests per timed call", 1, 50),
        Field("db_queries", "int", 5, "SQL queries per request (child sqlite.query spans)", 0, 100),
        Field("query_length", "int", 60, "approximate length of each SQL statement", 40, 4000),
        Field("distinct_queries", "int", 1, "distinct SQL statements cycled through", 1, 1000),
        Field("cache_calls", "int", 0, "cache commands per request (child redis.command spans)", 0, 100),
        Field("cache_key_length", "int", 16, "length of each cache key", 8, 256),
        Field("cache_value_length", "int", 32, "length of the cached value", 1, 4096),
        Field("custom_tags", "int", 0, "custom string tags set on the request span", 0, 64),
        Field("custom_tag_length", "int", 32, "length of each custom tag value", 1, 1024),
        Field("error", "bool", False, "the handler raises an exception, so the request span records it"),
        Field("error_depth", "int", 10, "call depth at which the exception is raised (stack length)", 1, 200),
        Field("manual_spans", "int", 0, "child spans the handler creates with tracer.trace()", 0, 2000),
        Field("distributed", "bool", False, "requests carry Datadog and W3C trace context and baggage headers"),
        Field("span_links", "int", 0, "span links added to the request span", 0, 16),
        Field("sampling_rules", "int", 0, "glob sampling rules (DD_TRACE_SAMPLING_RULES), all keeping traces", 0, 16),
        Field("sampling_rule_kind", "choice", "resource", "what the rules match", choices=("resource", "tags")),
        Field("distinct_routes", "int", 1, "distinct URL routes requests are spread over", 1, 2000),
        Field("tracing", "bool", True, "trace the requests; false runs the same app untraced, as a baseline"),
        Field(
            "writer_encoding",
            "choice",
            "put",
            "encoding inside the timed requests: none; put, which encodes each finished trace into a buffer "
            "as the writer does on the request thread; or put_flush, which also finalizes the payload",
            choices=("none", "put", "put_flush"),
        ),
        Field("encoding", "choice", "v0.5", "msgpack encoding; v0.5 is the tracer's default", choices=("v0.4", "v0.5")),
        Field("seed", "int", 1, "random seed for generating the workload", 0, 2**31 - 1),
    ),
    max_spans=20_000,
    requirements=("flask==3.1.0", "redis==5.2.1", "fakeredis==2.26.2"),
)

TARGETS = {REQUEST.name: REQUEST}


@dataclass(frozen=True)
class Workload:
    name: str
    description: str
    spec: dict[str, Any]


# The workloads perf-explore costs measures: a typical request, then realistic shapes that are
# expensive for the tracer or that exercise its thresholds (the sampling-rule matcher's cache).
WORKLOADS: tuple[Workload, ...] = (
    Workload("typical", "5 short SQL queries per request", {}),
    Workload("n-plus-one", "40 SQL queries per request", {"db_queries": 40}),
    Workload(
        "long-sql",
        "10 distinct SQL statements of about 2,000 characters",
        {"db_queries": 10, "query_length": 2000, "distinct_queries": 10},
    ),
    Workload(
        "cache-heavy",
        "30 cache commands with 512-byte values, no SQL",
        {"db_queries": 0, "cache_calls": 30, "cache_value_length": 512},
    ),
    Workload(
        "custom-tags",
        "30 custom tags of 64 characters on the request span",
        {"custom_tags": 30, "custom_tag_length": 64},
    ),
    Workload("error-stack", "an exception raised 40 calls deep", {"error": True, "error_depth": 40}),
    Workload(
        "batch-trace",
        "one request creating 1,000 manual child spans, like a background job",
        {"requests": 1, "db_queries": 0, "manual_spans": 1000},
    ),
    Workload(
        "distributed",
        "incoming trace context and baggage, 4 span links",
        {"distributed": True, "span_links": 4},
    ),
    Workload(
        "sampling-many-routes",
        "8 glob sampling rules over 1,000 distinct routes, past the rule matcher's 256-entry cache",
        {"requests": 20, "sampling_rules": 8, "distinct_routes": 1000},
    ),
    Workload(
        "sampling-tag-rules",
        "8 tag-matching sampling rules, 10 custom tags per request",
        {"sampling_rules": 8, "sampling_rule_kind": "tags", "custom_tags": 10},
    ),
)


def workload(name: str) -> Workload:
    for w in WORKLOADS:
        if w.name == name:
            return w
    raise KeyError(f"unknown workload {name!r}; choose from {', '.join(w.name for w in WORKLOADS)}")


def spans_per_call(spec: dict[str, Any]) -> int:
    """About how many spans one timed call creates: Flask's own spans, plus the children."""
    children = spec["db_queries"] + spec["cache_calls"] + spec["manual_spans"]
    return int(spec["requests"] * (11 + children))


def inactive_fields(target_name: str, spec: dict[str, Any]) -> set[str]:
    """Fields that have no effect on the workload the rest of the spec describes."""
    inactive = set() if spec["tracing"] else {"writer_encoding"}
    if spec["db_queries"] == 0:
        inactive |= {"query_length", "distinct_queries"}
    if spec["cache_calls"] == 0:
        inactive |= {"cache_key_length", "cache_value_length"}
    if spec["custom_tags"] == 0:
        inactive.add("custom_tag_length")
    if not spec["error"]:
        inactive.add("error_depth")
    if spec["sampling_rules"] == 0:
        inactive.add("sampling_rule_kind")
    return inactive


def validate(target_name: str, spec: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Return the canonical spec with defaults filled in, and a list of problems (empty when valid)."""
    target = TARGETS.get(target_name)
    if target is None:
        return spec, [f"unknown target {target_name!r}; choose one of {sorted(TARGETS)}"]
    known = {f.name for f in target.fields}
    errors = [f"unknown field {k!r}" for k in spec if k not in known]
    full = dict(target.defaults(), **{k: v for k, v in spec.items() if k in known})
    for f in target.fields:
        problem = f.validate(full[f.name])
        if problem:
            errors.append(problem)
    if not errors and spans_per_call(full) > target.max_spans:
        errors.append(f"workload too large: about {spans_per_call(full)} spans per call, limit {target.max_spans}")
    if not errors:
        # Reset inactive fields, so equivalent workloads share one spec_id.
        full.update({name: target.field(name).default for name in inactive_fields(target_name, full)})
    return full, errors


def spec_id(target_name: str, spec: dict[str, Any]) -> str:
    """Stable short identifier for a fully specified workload."""
    canonical = json.dumps({"target": target_name, "spec": spec}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:12]


def describe(target_name: str) -> dict[str, Any]:
    """Machine-readable schema."""
    target = TARGETS[target_name]
    return {
        "target": target.name,
        "description": target.description,
        "timed_operation": target.timed_operation,
        "max_spans_per_call": target.max_spans,
        "fields": {f.name: f.describe() for f in target.fields},
    }
