# Hunt seeds

Where to start grepping for each check ID. The check files in
[../../perf-review/references/checks/](../../perf-review/references/checks/)
decide what is a finding. This file only decides where to look. Do not copy
check text here; propose seed changes through the
[findings log](findings-log.md).

## How to read an entry

- **Seeds** are `rg` patterns for the default scope (`ddtrace/` without
  `ddtrace/contrib/` and `tests/`). Each carries its hit count on commit
  `19b9546c1a`, so you can tell at once whether it fits under the 50-hit
  cap. Counts drift; recount before you rely on one.
- **Eval instance** names a real instance from our eval that the seed
  lands on, as `file:qualname`. The eval found these through
  similarity-search leads and a full-context triage, not through grep. The
  seeds were then checked against each instance on `19b9546c1a`: each seed
  listed with an instance hits that function or the callee it goes
  through. Five triaged real instances plus the pre-#22215
  telemetry regex give six instances over five check IDs.
- **Catalog hint** marks a seed taken from the perf-fix catalog's
  detection hint that has not produced a real instance yet. Treat it as
  untested, and log what it produces.
- **Narrow with** says how to cut a seed that is over the cap.

The base commands are in [../SKILL.md](../SKILL.md#search-interface-rules).

## Repeated work ([repeat-work.md](../../perf-review/references/checks/repeat-work.md))

### `recompute`

- Seeds:
  - `inspect\.signature\(|\bsignature\(` (18). Eval instance:
    `ddtrace/llmobs/decorators.py:_llmobs_decorator.decorator.inner.wrapper`,
    which runs `signature(func)` on every call of a decorated function
    though `func` is fixed when `inner()` runs. The triage measured about
    7.7 us of a 9.8 us signature-and-bind. Draft PR #22119 only partly
    overlaps.
  - `iscoroutinefunction\(` (13). Eval instance:
    `ddtrace/internal/tracemethods.py:trace_wrapper`, which checks
    `inspect.iscoroutinefunction(wrapped)` and runs a function-local
    `from ddtrace.trace import tracer` on every call.
  - `parse_version\(` (2) and `\.resolve\(\)` (30). Catalog hints.
- Narrow with: pair the call with a wrapper or handler name in the same
  function (`def wrapper`, `def __call__`, `def on_span_`), or restrict
  `--glob` to the hot-path map's directories.
- Sibling sweep: in `llmobs/decorators.py`, the same `signature(func)` call
  repeats in the generator wrappers. Expect repeats in one module.

### `same-work-twice`

- Seeds: `is_wrapped_with\(|is_wrapped\(` (25), `forksafe\.register`
  (30), `_queue\.put\(` (3). Catalog hints.
- The strongest instances of this check live in `ddtrace/contrib/`
  (two integrations wrapping one call). Hunt it with contrib included when
  the user allows it.

### `revalidation`

- Seeds: `_get_str_attributes\(|_get_numeric_attributes\(` (19), then read
  for an `isinstance` chain right after the getter. Catalog hint.
- Do not seed on `isinstance\(` alone (over 1,500 hits) or on
  `set_tag\(` for measured spans: the `span-set-tag-measured` ast-grep rule
  already covers that.

## Interpreter cost ([interpreter-hot-path.md](../../perf-review/references/checks/interpreter-hot-path.md))

### `interpreter-bound`

- Seeds: `ObjectProxy` (17), `_cache\s*(:\s*[^=]+)?=\s*\{\}` (6, a
  hand-written cache), `\.format\(` (103). Catalog hints.
- Narrow with: `--glob` on the hot-path directories. `ddtrace/_trace/` and
  `ddtrace/propagation/` have one `.format(` hit between them, so the
  remaining hits are mostly off the span path.

### `copy`

- Seeds: `\.update\(kwargs\)|\.update\(\*\*` (1), `deepcopy\(` (24),
  `copy\.copy\(|\.copy\(\)` (55). Catalog hints.
- Narrow with: functions reached per span or per context; read the callers
  for aliasing before you call a copy needless.

### `preallocation`

- Seeds: native code under `ddtrace/internal/datadog/profiling/` and
  `src/native/`: `std::unordered_map|HashMap::new\(\)` (53 under
  `ddtrace/`), and `\.reserve\(` (35) to see which maps already reserve.
  Catalog hints. Python has no reserve call, so Python hits are containers
  built inside per-item loops; grep cannot see a loop, so read the
  per-sample functions in the hot-path map instead.

## Critical path ([critical-path.md](../../perf-review/references/checks/critical-path.md))

### `no-early-exit`

- Seeds:
  - `for span in ` (23) and `get_metric\(` (7). Eval instance:
    `ddtrace/_trace/processor/__init__.py:TraceTagsProcessor.process_trace`,
    which scans every span for `_SINGLE_SPAN_SAMPLING_MECHANISM` whenever
    stats computation is on, though only span sampling rules set that
    metric. The cheap guard is whether any span sampling rule is
    configured.
- Narrow with: per-span loops in span processors and trace handlers; look
  for the cheap condition that the loop could check first.

### `blocking-hot-thread`

- Seeds: `urlopen\(|\.getresponse\(` (17), `time\.sleep\(` (7),
  `\.flush\(\)` (24), `with self\._lock` (113). Catalog hints.
- Narrow with: for `with self\._lock`, read only the lock sections whose
  body has I/O, a flush, or a join. Then decide which thread runs each hit:
  a ddtrace thread is fine unless the application also takes that lock.

### `eager-work`

- Seeds: `^import (json|subprocess|http\.client|importlib\.metadata|inspect)$`
  (110), `when_imported` (9). Catalog hints.
- Narrow with: the default import graph, not text. Run
  `python -X importtime -c "import ddtrace" 2>&1 | sort -t'|' -k2 -n | tail -30`
  and grep only the modules it lists.

## State and scope ([state-and-scope.md](../../perf-review/references/checks/state-and-scope.md))

### `state-never-shrinks` (grep-poor)

The anti-pattern is a removal that does not exist, and grep cannot find an
absence. Do not start from text. Start from the state containers in the
hot-path map's modules (span aggregator, core event hub, telemetry metrics,
profiling collectors, IAST taint maps), and from this `ast` query, which
lists module-level containers that grow inside a function with no removal
call in the same module:

```bash
python3 - ddtrace <<'EOF'
import ast, pathlib, sys

CONTAINERS = {"dict", "list", "set", "defaultdict", "OrderedDict", "deque", "WeakKeyDictionary", "WeakValueDictionary"}
GROW = {"append", "add", "update", "setdefault", "extend", "insert", "appendleft"}
SHRINK = {"pop", "popitem", "remove", "discard", "clear", "popleft"}
SKIP = ("ddtrace/contrib/", "/tests/")

for path in sorted(pathlib.Path(sys.argv[1]).rglob("*.py")):
    if any(part in str(path) for part in SKIP):
        continue
    tree = ast.parse(path.read_text(), str(path))
    names = {}
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            func = getattr(node.value, "func", None)
            ctor = getattr(func, "id", None) or getattr(func, "attr", None)
            if isinstance(node.value, (ast.Dict, ast.List, ast.Set)) or ctor in CONTAINERS:
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    if isinstance(target, ast.Name):
                        names[target.id] = node.lineno
    grows, shrinks = {}, set()
    for func in ast.walk(tree):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(func):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                name, method = node.func.value.id, node.func.attr
                if name in names and method in GROW:
                    grows.setdefault(name, node.lineno)
                if name in names and method in SHRINK:
                    shrinks.add(name)
            elif isinstance(node, (ast.Assign, ast.AugAssign)):
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    base = target.value if isinstance(target, ast.Subscript) else target if isinstance(node, ast.AugAssign) else None
                    if isinstance(base, ast.Name) and base.id in names:
                        grows.setdefault(base.id, node.lineno)
            elif isinstance(node, ast.Delete):
                for target in node.targets:
                    if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                        shrinks.add(target.value.id)
    for name, lineno in grows.items():
        if name not in shrinks:
            print(f"{path}:{lineno} {name} (defined line {names[name]}, grows in a function, no removal in this module)")
EOF
```

On `19b9546c1a` it prints 28 candidates, under the cap. Most are bounded
by a closed key domain (integration names, metric names, warned keys),
which the check file says is not a finding. Its blind spots are real:
`ddtrace/internal/forksafe.py:_registry` shows up although
`unregister()` removes from it through a local alias, and the query does
not see instance attributes or native registries. Read the removal side
before you trust a line. Supplementary text seeds: `global \w+` (292, too
wide alone) and `\+= ` on a module-level name.

### `output-discarded`

- Seeds: `max_depth|max_frames|max_nframes` (105) and
  `\[:[A-Za-z_]+\]` (69, a truncation after the work). Catalog hints.
- The `recompute` eval instance in `llmobs/decorators.py` is also an
  instance of this check: the signature is computed even when automatic
  I/O annotation is off and the result is dropped.
- Narrow with: profiler and code-origin paths for the frame seeds; read
  where the limit is applied relative to where the work is done.

### `wide-scope-lookup` (grep-poor)

The anti-pattern is a lookup wider than where the data lives; the code
reads like an ordinary accessor call. Start from the context machinery
instead of from the anti-pattern: list the calls to the wide accessors,
then check where each key or object is actually set.

- Seeds (machinery names, not anti-pattern tokens):
  - `current_root_span\(\)` (13) and `context_provider\.active\(\)` (23).
    Eval instance: `ddtrace/_trace/tracer.py:Tracer.start_span`, which
    calls `current_root_span()` to tag the version even though `parent` is
    in the frame, so `Tracer.trace()` resolves the active context twice
    per span.
  - `core\.find_item\(` (34) and `get_active_asm_context\(` (20). Eval
    instance: `ddtrace/appsec/_processor.py:AppSecSpanProcessor.on_span_start`,
    where `get_ip()`, `get_headers()`, and `get_headers_case_sensitive()`
    each walk to the ASM context right after `start_context()` stored those
    values. `get_active_asm_context\(` hits the call in `on_span_start`
    and the getters' bodies. `core\.find_item\(` lands on the serverless
    branch of the same method, a walk the triage found justified, because
    a parent context sets that flag.
- The machinery: `ExecutionContext.find_item()` walks parents and
  `get_item()` reads only the current context
  (`ddtrace/internal/core/__init__.py`); `Tracer.current_root_span()` and
  `current_span()` go through the context provider
  (`ddtrace/_trace/tracer.py`).

## Regex ([regex.md](../../perf-review/references/checks/regex.md))

### `regex-backtracking`

- Seeds:
  - `re\.(sub|search|match|fullmatch|findall|finditer|split)\(` (29), the
    call sites with a pattern string.
  - Shape seeds that cut straight to risky patterns: `\\s\*\\\[` (1, an
    unanchored greedy run before a literal) and `\.\*\?` (25, a lazy group).
  - `re\.compile\(` (121) is over the cap alone; combine it with the shape
    seeds, or list only compiles whose pattern you can read on the line.
  - Eval instance: the pre-#22215
    `ddtrace/internal/telemetry/logging.py:DDTelemetryErrorHandler.emit`.
    The walk is in [example-hunt.md](example-hunt.md).
- Then trace the input of each risky pattern to where it is built: the
  check needs unbounded or external input, not only a bad shape.

## Lifecycle ([lifecycle.md](../../perf-review/references/checks/lifecycle.md))

### `thread-fork-churn`

- Seeds: `def periodic\(self\)` (19, read for an empty or no-op body),
  `forksafe\.register` (30, read each child hook for a join, a wait, or
  I/O). `PeriodicService|PeriodicThread` (126) is over the cap; narrow it
  to subclasses with `class \w+\(.*Periodic` (21). Catalog hints.
- Restarting threads after a fork is by design. The eval triage cleared
  four fork hooks in `ddtrace/internal/threads.py` on that ground.

## Patching ([patching.md](../../perf-review/references/checks/patching.md))

### `instrument-everything`

- Seeds: `wrap_function_wrapper|wrapt\.wrap` (18), `when_imported` (9),
  `allocate_lock|_ProfiledLock` (22). Catalog hints.
- Most patching lives in `ddtrace/contrib/`, which the default scope
  excludes. Include contrib when the user asks for this category.
