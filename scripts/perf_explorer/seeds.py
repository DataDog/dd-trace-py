"""Seeded regressions for calibrating the oracle and developing the explorer.

Each seed changes one tracer code path, with a strength n. The resulting slowdown is measured,
not assumed, because it depends on the machine and the workload.

Two kinds:

- Calibration seeds add a constant cost to every call. They measure detection power: any
  strategy finds them on its first measurement.
- Workload-dependent seeds cost something only in part of the workload space, through paths that
  default workloads never exercise. They are what makes search strategies distinguishable, and
  each one carries an approximate trigger predicate for scoring findings.

These are a development set: the explorer is built and tuned against them. Realistic held-out
regressions for the final evaluation should live outside this repository, so nothing tuned here,
and no agent reading the code, has seen them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from typing import Callable
from typing import Optional


MARKER_PREFIX = "perf-seed:"

# Matches the default maxsize of ddtrace.internal.utils.cache.cachedmethod.
DEFAULT_CACHE_SIZE = 256
LONG_STRING_THRESHOLD = 64

ENCODING_COMPILED_OUTPUTS = (
    "ddtrace/internal/_encoding.c",
    "build/lib*/ddtrace/internal/_encoding.*.so",
    "build/temp*/ddtrace/internal/_encoding.o",
)


@dataclass(frozen=True)
class Seed:
    name: str
    description: str
    path: str
    # Exact text that must occur once in the file. By default the body is inserted immediately
    # before it; with replace=True the anchor itself is replaced by the body.
    anchor: str
    body: Callable[[int], str]
    replace: bool = False
    # Optional text appended to the end of the file, for helper definitions.
    trailer: Optional[str] = None
    # Glob patterns, relative to the repository root, for outputs of the wheel build that may hold
    # patched code and must be deleted after reverting. Only build-private files belong here: the
    # wheel build never writes in-place extensions, and deleting those breaks the developer checkout.
    compiled_outputs: tuple[str, ...] = ()
    # Wheel members the seed is allowed to change, as glob patterns. Any other difference between a
    # baseline wheel and a seeded wheel means the two builds diverged for some other reason.
    wheel_members: tuple[str, ...] = ()
    # Module that exposes _PERF_SEED_MARKER when the seed is compiled in. Compiled seeds are verified
    # by importing this module, because Cython may store string constants compressed in the binary.
    runtime_module: Optional[str] = None
    # Workload target the seed affects, and an approximate predicate over that target's specs for
    # where the regression should appear (None for calibration seeds, which affect every spec).
    target: Optional[str] = None
    trigger: Optional[Callable[[dict[str, Any], int], bool]] = None
    trigger_description: Optional[str] = None

    @property
    def marker(self) -> str:
        return MARKER_PREFIX + self.name

    @property
    def workload_dependent(self) -> bool:
        return self.trigger is not None


def _marker_comment(name: str, n: int, indent: str) -> str:
    return f"{indent}# {MARKER_PREFIX}{name} n={n}\n"


def _compiled_trailer(name: str) -> str:
    return f'''

_PERF_SEED_MARKER = "{MARKER_PREFIX + name}"


def _perf_seed_spin(n):
    # Python-object arithmetic: Cython emits C API calls that the C compiler cannot remove.
    x = 0
    for _ in range(n):
        x = x + 1
    return x
'''


# Calibration seeds.


def _sampling_stores_body(n: int) -> str:
    # CPython does not remove dead stores, so each statement costs one LOAD_CONST/STORE_FAST pair.
    return _marker_comment("sampling-matches-stores", n, " " * 8) + "        _perf_seed = 0\n" * n


def _encoder_put_body(n: int) -> str:
    return f"        _perf_seed_spin({n})\n\n"


# Workload-dependent seeds.


def _cache_shrink_body(n: int) -> str:
    return (
        _marker_comment("sampling-cache-shrink", n, " " * 4)
        + f"    @cachedmethod(maxsize={n})\n"
        + "    def name_match(self, key: tuple[Optional[str], str, Optional[str]]) -> bool:\n"
    )


def _visited_keys(spec: dict[str, Any]) -> int:
    # Distinct (service, name, resource) keys a timed call touches: the stream visits at most
    # `stream` spans of the population. The caches persist across loops, so every visited key is
    # revisited on the next loop.
    return int(min(max(spec["services"], spec["names"], spec["resources"]), spec["stream"]))


def _cache_shrink_trigger(spec: dict[str, Any], n: int) -> bool:
    # A miss the original cache would have avoided needs between n and DEFAULT_CACHE_SIZE live keys,
    # and rules whose tag check lets name_match run at all.
    return bool(n < _visited_keys(spec) <= DEFAULT_CACHE_SIZE and spec["rule_tags"] == 0)


GLOB_STAR_ANCHOR = (
    '                elif char == "*":  # zero-or-more-character wildcard\n                    nextPx = px\n'
)


def _glob_slowpath_body(n: int) -> str:
    # Inside the * branch of the match loop, so patterns without * run no added code at all. A check
    # at the top of match() would itself be a regression on every cache miss, whatever the pattern.
    return (
        '                elif char == "*":  # zero-or-more-character wildcard\n'
        + _marker_comment("sampling-glob-slowpath", n, " " * 20)
        + f"                    for _perf_seed in range({n}):\n"
        + "                        pass\n"
        + "                    nextPx = px\n"
    )


def _glob_slowpath_trigger(spec: dict[str, Any], n: int) -> bool:
    # GlobMatcher.match is cached per matcher (LRU), so only more live values than the cache holds
    # make it miss, whatever the access order; only patterns containing * take the slow path.
    return bool(spec["pattern"] in ("glob", "mixed") and _visited_keys(spec) > DEFAULT_CACHE_SIZE)


LONG_STRING_ANCHOR = "                    break\n                ret = pack_text(&self.pk, v)\n"


TAG_SCAN_ANCHOR = (
    "        if not self.tags:\n            return True\n\n        for tag_key, pattern in self.tags.items():\n"
)


def _tag_scan_body(n: int) -> str:
    # After the early return for rules without tags, so rules that require no tags (the default)
    # never reach the added code. Imitates a change that walks every span tag instead of looking up
    # only the keys the rule needs.
    return (
        "        if not self.tags:\n"
        "            return True\n"
        "\n"
        + _marker_comment("sampling-tag-scan", n, " " * 8)
        + "        for _perf_seed_key in span._get_str_attributes():\n"
        + f"            for _perf_seed in range({n}):\n"
        + "                pass\n"
        + "        for tag_key, pattern in self.tags.items():\n"
    )


def _tag_scan_trigger(spec: dict[str, Any], n: int) -> bool:
    # Any rule that requires tags pays a little per call; the cost grows with the tags on each span.
    return bool(spec["rule_tags"] >= 1 and spec["span_tags"] >= 1)


def _long_string_body(n: int) -> str:
    # Replaces the anchor: keep the key's break, check the value's length, then pack the value.
    return (
        "                    break\n"
        + _marker_comment("encoder-long-string", n, " " * 16)
        + f"                if len(v) > {LONG_STRING_THRESHOLD}:\n"
        + f"                    _perf_seed_spin({n})\n"
        + "                ret = pack_text(&self.pk, v)\n"
    )


def _long_string_trigger(spec: dict[str, Any], n: int) -> bool:
    # The added length check runs for every v0.4 meta value, so any tagged workload pays a little
    # (about 2.7% measured); values longer than the threshold also pay for the spin, which dominates.
    return bool(spec["encoding"] == "v0.4" and spec["tags_per_span"] > 0)


def _table_miss_body(n: int) -> str:
    return _marker_comment("encoder-v05-table-miss", n, " " * 8) + f"        _perf_seed_spin({n})\n"


def _table_miss_trigger(spec: dict[str, Any], n: int) -> bool:
    # Every string not yet in the v0.5 string table is a miss; the table resets with each payload.
    return bool(spec["encoding"] == "v0.5")


SEEDS = {
    seed.name: seed
    for seed in (
        Seed(
            name="sampling-matches-stores",
            description="adds n dead local stores to every SamplingRule.matches() call",
            path="ddtrace/_trace/sampling_rule.py",
            anchor=(
                "        return self.tags_match(span) and self.name_match((span.service, span.name, span.resource))\n"
            ),
            body=_sampling_stores_body,
            wheel_members=("ddtrace/_trace/sampling_rule.py",),
        ),
        Seed(
            name="encoder-put-spin",
            description="adds n Python integer additions to every msgpack encoder put() of a trace",
            path="ddtrace/internal/_encoding.pyx",
            anchor=(
                "        with self._lock:\n"
                "            len_before = self.pk.length\n"
                "            size_before = self._current_size()\n"
            ),
            body=_encoder_put_body,
            trailer=_compiled_trailer("encoder-put-spin"),
            compiled_outputs=ENCODING_COMPILED_OUTPUTS,
            wheel_members=("ddtrace/internal/_encoding.*.so",),
            runtime_module="ddtrace.internal._encoding",
        ),
        Seed(
            name="sampling-cache-shrink",
            description="shrinks the SamplingRule.name_match cache from 256 entries to n",
            path="ddtrace/_trace/sampling_rule.py",
            anchor=(
                "    @cachedmethod()\n"
                "    def name_match(self, key: tuple[Optional[str], str, Optional[str]]) -> bool:\n"
            ),
            body=_cache_shrink_body,
            replace=True,
            wheel_members=("ddtrace/_trace/sampling_rule.py",),
            target="sampling",
            trigger=_cache_shrink_trigger,
            trigger_description=(
                "between n and 256 distinct (service, name, resource) keys visited per call, "
                "with rules that require no tags"
            ),
        ),
        Seed(
            name="sampling-glob-slowpath",
            description="adds an n-iteration loop each time GlobMatcher.match steps over a * on a cache miss",
            path="ddtrace/internal/glob_matching.py",
            anchor=GLOB_STAR_ANCHOR,
            body=_glob_slowpath_body,
            replace=True,
            wheel_members=("ddtrace/internal/glob_matching.py",),
            target="sampling",
            trigger=_glob_slowpath_trigger,
            trigger_description="glob or mixed patterns with more than 256 distinct values visited per call",
        ),
        Seed(
            name="sampling-tag-scan",
            description="rescans every span tag, doing n iterations of work per tag, when a rule requires tags",
            path="ddtrace/_trace/sampling_rule.py",
            anchor=TAG_SCAN_ANCHOR,
            body=_tag_scan_body,
            replace=True,
            wheel_members=("ddtrace/_trace/sampling_rule.py",),
            target="sampling",
            trigger=_tag_scan_trigger,
            trigger_description="rules that require tags; the cost grows with the number of tags on each span",
        ),
        Seed(
            name="encoder-long-string",
            description=(
                f"adds n Python integer additions per v0.4 meta value longer than {LONG_STRING_THRESHOLD} chars"
            ),
            path="ddtrace/internal/_encoding.pyx",
            anchor=LONG_STRING_ANCHOR,
            body=_long_string_body,
            replace=True,
            trailer=_compiled_trailer("encoder-long-string"),
            compiled_outputs=ENCODING_COMPILED_OUTPUTS,
            wheel_members=("ddtrace/internal/_encoding.*.so",),
            runtime_module="ddtrace.internal._encoding",
            target="encoding",
            trigger=_long_string_trigger,
            trigger_description=(
                "v0.4 encoding with tagged spans; much stronger for tag values longer than "
                f"{LONG_STRING_THRESHOLD} chars"
            ),
        ),
        Seed(
            name="encoder-v05-table-miss",
            description="adds n Python integer additions to every v0.5 string-table insertion",
            path="ddtrace/internal/_encoding.pyx",
            anchor=(
                "        _id = self._next_id\n        ret = PyDict_SetItem(self._table, string, PyLong_FromLong(_id))\n"
            ),
            body=_table_miss_body,
            trailer=_compiled_trailer("encoder-v05-table-miss"),
            compiled_outputs=ENCODING_COMPILED_OUTPUTS,
            wheel_members=("ddtrace/internal/_encoding.*.so",),
            runtime_module="ddtrace.internal._encoding",
            target="encoding",
            trigger=_table_miss_trigger,
            trigger_description="v0.5 encoding; the cost grows with the number of distinct strings",
        ),
    )
}


def get(name: str) -> Seed:
    try:
        return SEEDS[name]
    except KeyError:
        raise KeyError(f"unknown seed {name!r}; known seeds: {', '.join(sorted(SEEDS))}") from None
