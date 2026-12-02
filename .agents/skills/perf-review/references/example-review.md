# Example review: PR #22215

This is one worked review, end to end, on a real ledger entry. PR #22215,
"perf(telemetry): make the error log skipped-suffix regex linear", changes a
regex in `DDTelemetryErrorHandler.emit()`. The diff is small, and the review
exercises all three lessons in [posture.md](posture.md#lessons-from-evaluation).

The first part shows the workflow steps from [SKILL.md](../SKILL.md). The
second part is the report. The third part shows the finding the same checks
give on the code before the fix.

## Part 1: the workflow

### Step 1: get the code

```bash
gh pr diff 22215 --repo DataDog/dd-trace-py
gh pr view 22215 --repo DataDog/dd-trace-py --json title,body,files --jq '.files[].path'
```

Three files change: `ddtrace/internal/telemetry/logging.py`,
`scripts/check_constant_log_message.py`, and
`tests/telemetry/test_writer.py`. Only the first is shipped runtime code. The
runtime hunk:

```diff
+# The lookbehind keeps sub() linear on long whitespace runs; the output is unchanged.
+_SKIPPED_SUFFIX = re.compile(r"(?<!\s)\s*\[\d+ skipped\]$")
...
-                msg = re.sub(r"\s*\[\d+ skipped\]$", "", record.msg)
+                msg = _SKIPPED_SUFFIX.sub("", record.msg)
```

### Step 2: read the claims

The PR body makes four claims:

1. The old regex takes quadratic time on a message that ends in a long
   whitespace run followed by another character.
2. The new regex is linear.
3. The output is the same for every message.
4. The compile now runs at import on every default startup and takes tens
   of microseconds. The CI `startup` microbenchmark job reports 0 regressions
   across 619 metrics.

### Step 3: read the full files

`ddtrace/internal/telemetry/logging.py` is about 25 lines. To find the
callers, search for the handler:

```bash
grep -rn "DDTelemetryErrorHandler" ddtrace
```

`TelemetryWriter.enable()` in `ddtrace/internal/telemetry/writer.py` adds
the handler to the `ddtrace` logger. Records reach it after the rate-limit
`log_filter` in `ddtrace/internal/logger.py`. That filter also builds
`record.msg`: for product logs it joins the message, extra details, stack
text, and formatted traceback text.

### Step 4: map onto hot paths

Two code paths change, with two multipliers:

- The `re.sub` in `emit()`: runs per ERROR record that passes
  `log_filter`. By default that is at most one record per call site every
  60 seconds. This is positive evidence of cold ([hotness.md](hotness.md#what-counts-as-evidence-of-cold)).
  The input is a constant message, except for product logs, whose
  traceback text has no fixed length.
- The module-level `re.compile`: runs once per process, at import.
  `writer.py` imports `.logging` at module level, and the PR body says this
  import happens on every default startup. Startup is its own hot path
  (SEV-2).

### Step 5: apply the checks

The diff changes a regex, so load [checks/regex.md](checks/regex.md). The
diff does not touch threads, fork hooks, or patching, so `lifecycle.md` and
`patching.md` stay unloaded. The always-on checks that apply are `eager-work`
(the compile at import) and `recompute` (the removed per-call `re.sub`).

### Step 6: resolve

- **`regex-backtracking` on the new pattern.** Trace the matcher on `n`
  spaces followed by `x`. At each position inside the run, the lookbehind
  `(?<!\s)` fails at once, because the character before is a space. At the
  first position of the run, `\s*` takes all `n` spaces, fails on `\[`, and
  backs off `n` steps. That happens once. The total is linear. The output is
  unchanged: in the old pattern, the leftmost match also started at the
  beginning of the run, because the greedy `\s*` can take the whole run. The
  PR ships a test that bounds 40,000 spaces plus `x` at 1 s, and the PR body
  reports about 2.9 s for that input with the old pattern. Cleared, with
  shipped evidence.
- **`eager-work` on the compile at import.** The cost is real and it is on
  the startup path. It is also by design: the fix needs a compiled pattern
  with a lookbehind, and one compile per process is the cheapest place for
  it. The PR states the cost and cites the `startup` benchmark. Shipped
  evidence covers the mechanism, so there is no finding.
- **`recompute` on the removed line.** `re.sub(r"...", ...)` inside `emit()`
  looks like a regex compiled per call. It is not. The `re` module caches
  compiled patterns, so each call costs a cache lookup. Also, the call is
  rate-limited. Surface resemblance, on a cold path: no finding.
- **Contestable tradeoff.** The change moves a cost from the first ERROR
  record to every startup. It ships its own measurement, so no soft note.

## Part 2: the report

```markdown
# Perf review: PR #22215

**Scope reviewed:** `DDTelemetryErrorHandler.emit()` in
`ddtrace/internal/telemetry/logging.py` (per ERROR record that passes
`log_filter`; rate-limited to one per call site per 60 s by default), and the
module-level compile of `_SKIPPED_SUFFIX` (once per process, on the default
startup path).
**PR text:** read. Claims: quadratic before, linear after, same output,
compile cost of tens of microseconds with 0 `startup` regressions.
**Conditional checks loaded:** regex.md.

## Confirmed findings

None.

## Correctly suppressed (not flagged)

- The removed `re.sub(r"\s*\[\d+ skipped\]$", "", record.msg)` looks like
  `recompute` (a regex compiled per call). The `re` module caches compiled
  patterns, and `log_filter` rate-limits the call. Surface resemblance on a
  cold path.
- The new module-level `re.compile` is `eager-work` on the startup path. It
  is a one-time cost of tens of microseconds, required by the fix, and the PR
  cites the `startup` microbenchmark with 0 regressions.

## Checked, no issue

- `regex-backtracking`: `(?<!\s)\s*\[\d+ skipped\]$` lets a match start only
  at the beginning of a whitespace run. One back-off per run, so linear. The
  shipped test bounds 40,000 spaces plus `x` at 1 s.
- Output equivalence: the leftmost match of the old pattern also started at
  the beginning of the run. The shipped behavior tests cover tabs, a final
  newline, a non-final suffix, and a suffix-only message.
- `scripts/check_constant_log_message.py` and the test file are not shipped
  runtime code.
- No new state, threads, fork hooks, or patching.

## Summary

0 findings. Claims 1 to 3 confirmed from the mechanism and the shipped
tests. Claim 4 rests on the cited CI benchmark run. This review did not run
it again.
```

## Part 3: the same checks on the parent commit

Suppose the user had asked, before the fix, "review
`DDTelemetryErrorHandler.emit` for perf". Get that code with:

```bash
git show 6aa4f3b69c6b87f6a2d3486d89db68c17264d5be^:ddtrace/internal/telemetry/logging.py
```

The same checks give one finding. The rate limit makes the path cold, but a
low call rate does not cap a super-linear cost on input with no fixed length
([checks/regex.md](checks/regex.md)).

```markdown
### 1. Unanchored greedy run before the suffix lets `re.sub` go quadratic

    msg = re.sub(r"\s*\[\d+ skipped\]$", "", record.msg)

- **Confidence:** flag-with-confidence
- **Reachability:** ERROR record on a `ddtrace` logger -> `log_filter` (builds
  `record.msg`, including traceback text for product logs) ->
  `DDTelemetryErrorHandler.emit()` -> `re.sub`. No length bound on that path.
- **Check:** regex-backtracking
- **Severity:** SEV-3. ddtrace builds the message, and the slow case needs a
  long whitespace run near the end of it. One such call can still take
  seconds.
- **Fix / verify with:** anchor the run with a lookbehind so a match starts
  only at the beginning of a whitespace run, and compile it once at module
  level. Verify with a timing test on a long run of spaces followed by `x`.
```

That is the fix #22215 merged.
