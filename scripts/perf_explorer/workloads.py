"""Workload specifications that explorer strategies propose and the worker executes.

A spec is a flat JSON object for one target (sampling-rule matching or encoding). Every field is
bounded, so any strategy, including a language model, can only propose workloads that are safe to
run and comparable in cost. Specs are seeded: the same spec always builds the same workload.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import random
from typing import Any
from typing import Optional


@dataclass(frozen=True)
class Field:
    name: str
    kind: str  # "int", "float", "choice" or "bool"
    default: Any
    description: str
    lo: Optional[float] = None
    hi: Optional[float] = None
    choices: tuple[Any, ...] = ()
    # Sample integers on a log scale when the range spans orders of magnitude.
    log: bool = False

    def validate(self, value: Any) -> Optional[str]:
        if self.kind == "bool":
            return None if isinstance(value, bool) else f"{self.name} must be true or false"
        if self.kind == "choice":
            return None if value in self.choices else f"{self.name} must be one of {list(self.choices)}"
        if self.kind == "int" and (isinstance(value, bool) or not isinstance(value, int)):
            return f"{self.name} must be an integer"
        if self.kind == "float" and (isinstance(value, bool) or not isinstance(value, (int, float))):
            return f"{self.name} must be a number"
        if self.lo is not None and value < self.lo or self.hi is not None and value > self.hi:
            return f"{self.name} must be between {self.lo:g} and {self.hi:g}"
        return None

    def sample(self, rng: random.Random) -> Any:
        if self.kind == "bool":
            return rng.random() < 0.5
        if self.kind == "choice":
            return rng.choice(self.choices)
        if self.lo is None or self.hi is None:
            raise ValueError(f"{self.name} has no bounds to sample from")
        if self.kind == "float":
            return round(rng.uniform(self.lo, self.hi), 3)
        if self.log:
            return int(round(math.exp(rng.uniform(math.log(max(self.lo, 1)), math.log(self.hi)))))
        return rng.randint(int(self.lo), int(self.hi))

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
    # Upper bound on (estimated) elementary operations per timed call, to keep runs comparable.
    max_work: int

    def defaults(self) -> dict[str, Any]:
        return {f.name: f.default for f in self.fields}

    def field(self, name: str) -> Field:
        for f in self.fields:
            if f.name == name:
                return f
        raise KeyError(name)


SAMPLING = Target(
    name="sampling",
    description=(
        "Sampling-rule matching. Builds a population of spans and a list of SamplingRule objects, then "
        "evaluates rules against a stream of spans drawn from the population, stopping at the first "
        "rule that matches each span, as the sampler does."
    ),
    timed_operation="for span in stream: for rule in rules: if rule.matches(span): break",
    fields=(
        Field("rules", "int", 1, "number of sampling rules evaluated per span", 1, 32),
        Field(
            "pattern",
            "choice",
            "exact",
            "how rules match: exact strings, glob patterns (with * and ?), or a mix",
            choices=("exact", "glob", "mixed"),
        ),
        Field("services", "int", 1, "distinct service names in the span population", 1, 5000, log=True),
        Field("names", "int", 1, "distinct operation names in the span population", 1, 5000, log=True),
        Field("resources", "int", 1, "distinct resource names in the span population", 1, 5000, log=True),
        Field("name_length", "int", 6, "length of generated service, name and resource strings", 1, 256, log=True),
        Field("span_tags", "int", 1, "tags set on every span", 0, 32),
        Field("rule_tags", "int", 0, "tags each rule requires (taken from the span tag keys)", 0, 4),
        Field(
            "rule_position",
            "choice",
            "first",
            "which rule matches a typical span: the first, the last, or none (every rule is evaluated)",
            choices=("first", "last", "none"),
        ),
        Field("stream", "int", 100, "spans evaluated per timed call", 10, 5000, log=True),
        Field(
            "access",
            "choice",
            "cyclic",
            "order spans are drawn from the population: cycling through it, uniformly at random, or Zipf-skewed",
            choices=("cyclic", "uniform", "zipf"),
        ),
        Field("zipf_s", "float", 1.2, "Zipf exponent when access is zipf; larger means more repetition", 1.01, 3.0),
        Field("seed", "int", 1, "random seed for generating the workload", 0, 2**31 - 1),
    ),
    max_work=200_000,
)


ENCODING = Target(
    name="encoding",
    description=(
        "Trace encoding. Builds traces of finished spans, then encodes each trace with the msgpack "
        "encoder the agent writer uses."
    ),
    timed_operation="for trace in traces: encoder.put(trace); encoder.encode()",
    fields=(
        Field("traces", "int", 1, "traces encoded per timed call", 1, 50, log=True),
        Field("spans_per_trace", "int", 1000, "spans in each trace", 1, 2000, log=True),
        Field("tags_per_span", "int", 0, "string tags on each span", 0, 64),
        Field("tag_value_length", "int", 16, "length of each tag value", 1, 512, log=True),
        Field("tag_key_pool", "int", 64, "distinct tag keys shared across all spans", 1, 10000, log=True),
        Field("tag_value_pool", "int", 0, "distinct tag values to reuse; 0 makes every value unique", 0, 10000),
        Field("metrics_per_span", "int", 0, "numeric metrics on each span", 0, 48),
        Field("name_pool", "int", 256, "distinct span names", 1, 10000, log=True),
        Field("resource_pool", "int", 256, "distinct resources", 1, 10000, log=True),
        Field("service_pool", "int", 16, "distinct services", 1, 1000, log=True),
        Field("span_links", "int", 0, "span links on each span", 0, 8),
        Field("dd_origin", "bool", False, "set a synthetics origin on the root span's context"),
        Field("encoding", "choice", "v0.4", "msgpack encoding version", choices=("v0.4", "v0.5")),
        Field("seed", "int", 1, "random seed for generating the workload", 0, 2**31 - 1),
    ),
    max_work=400_000,
)


TARGETS = {t.name: t for t in (SAMPLING, ENCODING)}


# The worker draws distinct random strings over this many characters (see worker.ALPHABET).
ALPHABET_SIZE = 36


def _distinct_strings_problem(count: int, length: int, what: str) -> Optional[str]:
    # Rejection sampling needs headroom: with fewer than 2x as many possible strings as required,
    # drawing distinct ones gets slow, and with fewer than 1x it never finishes.
    if count and ALPHABET_SIZE**length < 2 * count:
        return f"{what}: {count} distinct strings need a longer length than {length}"
    return None


# The worker sizes the encoder buffer at twice this, so a valid spec can never overflow it.
MAX_TRACE_BYTES = 16 << 20


def estimated_trace_bytes(spec: dict[str, Any]) -> int:
    """Rough encoded size of one trace, to keep encoding specs within the encoder's buffer."""
    per_span = 160 + spec["tags_per_span"] * (spec["tag_value_length"] + 24) + spec["metrics_per_span"] * 24
    per_span += spec["span_links"] * 64
    return int(spec["spans_per_trace"] * per_span)


def estimated_work(target: Target, spec: dict[str, Any]) -> int:
    """A rough count of elementary operations per timed call, used only to bound workload size."""
    if target is SAMPLING:
        per_span = spec["rules"] * (1 + spec["rule_tags"])
        return int(spec["stream"] * per_span)
    spans = spec["traces"] * spec["spans_per_trace"]
    return int(spans * (4 + spec["tags_per_span"] + spec["metrics_per_span"] + 2 * spec["span_links"]))


def inactive_fields(target_name: str, spec: dict[str, Any]) -> set[str]:
    """Fields that have no effect on the workload the rest of the spec describes."""
    if target_name == "sampling":
        return set() if spec["access"] == "zipf" else {"zipf_s"}
    if target_name == "encoding" and spec["tags_per_span"] == 0:
        return {"tag_value_length", "tag_key_pool", "tag_value_pool"}
    return set()


def canonicalize(target_name: str, spec: dict[str, Any]) -> dict[str, Any]:
    """Reset inactive fields to their defaults, so equivalent workloads share one spec_id."""
    target = TARGETS[target_name]
    return dict(spec, **{name: target.field(name).default for name in inactive_fields(target_name, spec)})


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
    if not errors:
        if target is SAMPLING and full["rule_tags"] > full["span_tags"]:
            errors.append("rule_tags cannot exceed span_tags")
        if target is SAMPLING:
            problem = _distinct_strings_problem(
                max(full["services"], full["names"], full["resources"]), full["name_length"], "name_length"
            )
        else:
            problem = _distinct_strings_problem(full["tag_value_pool"], full["tag_value_length"], "tag_value_length")
        if problem:
            errors.append(problem)
        work = estimated_work(target, full)
        if work > target.max_work:
            errors.append(f"workload too large: estimated {work} operations per call, limit {target.max_work}")
        if target is ENCODING and estimated_trace_bytes(full) > MAX_TRACE_BYTES:
            errors.append(
                f"traces too large: about {estimated_trace_bytes(full)} bytes each, limit {MAX_TRACE_BYTES}; "
                "reduce spans_per_trace, tags_per_span or tag_value_length"
            )
    if not errors:
        full = canonicalize(target_name, full)
    return full, errors


def random_spec(target_name: str, rng: random.Random, attempts: int = 100) -> dict[str, Any]:
    """Draw a valid spec uniformly over the bounded space (log scale where the field says so)."""
    target = TARGETS[target_name]
    for _ in range(attempts):
        spec = {f.name: f.sample(rng) for f in target.fields}
        if target is SAMPLING:
            spec["rule_tags"] = min(spec["rule_tags"], spec["span_tags"])
        full, errors = validate(target_name, spec)
        if not errors:
            return full
    raise RuntimeError(f"could not draw a valid {target_name} spec in {attempts} attempts")


def spec_id(target_name: str, spec: dict[str, Any]) -> str:
    """Stable short identifier for a fully specified workload."""
    canonical = json.dumps({"target": target_name, "spec": spec}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:12]


def describe(target_name: str) -> dict[str, Any]:
    """Machine-readable schema, as given to strategies (including the agent)."""
    target = TARGETS[target_name]
    return {
        "target": target.name,
        "description": target.description,
        "timed_operation": target.timed_operation,
        "max_estimated_work": target.max_work,
        "fields": {f.name: f.describe() for f in target.fields},
    }
