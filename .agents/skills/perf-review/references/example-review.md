# Example review

Two worked reports, on a real merged PR (#22215, the telemetry regex fix).
The first reviews the fix itself and finds nothing. The second reviews the
code before the fix and produces one finding. Together they show the output
format for both outcomes: a clean review and a review with findings.

## A clean review is a valid result

```markdown
# Perf review: PR #22215

**Scope reviewed:** `DDTelemetryErrorHandler.emit()` in
`ddtrace/internal/telemetry/logging.py` (per ERROR record that passes
`log_filter`; rate-limited to one per call site per 60 s by default), and
the module-level compile of `_SKIPPED_SUFFIX` (once per process, on the
default startup path).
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
  is a one-time cost of tens of microseconds, required by the fix, and the
  PR cites the `startup` microbenchmark with 0 regressions.

## Checked, no issue

- `regex-backtracking`: `(?<!\s)\s*\[\d+ skipped\]$` lets a match start only
  at the beginning of a whitespace run. One back-off per run, so linear.
  The shipped test bounds 40,000 spaces plus `x` at 1 s.
- Output equivalence: the leftmost match of the old pattern also started at
  the beginning of the run. The shipped behavior tests cover tabs, a final
  newline, a non-final suffix, and a suffix-only message.
- `scripts/check_constant_log_message.py` and the test file are not shipped
  runtime code.
- No new state, threads, fork hooks, or patching.

## Summary

0 findings. Claims 1 to 3 confirmed from the mechanism and the shipped
tests. Claim 4 rests on the cited CI benchmark run. This review did not
run it again.
```

## A review with a finding

The same checks, run on the code before the fix (the parent of #22215's
merge commit).

```markdown
# Perf review: `DDTelemetryErrorHandler.emit`

**Scope reviewed:** `emit()` in `ddtrace/internal/telemetry/logging.py`
(per ERROR record that passes `log_filter`, which builds `record.msg`,
including unbounded traceback text for product logs).
**PR text:** not available; reviewed the function on request.
**Conditional checks loaded:** regex.md.

## Confirmed findings

### 1. Unanchored greedy run before the suffix lets `re.sub` go quadratic

    msg = re.sub(r"\s*\[\d+ skipped\]$", "", record.msg)

- **Confidence:** flag-with-confidence
- **Reachability:** ERROR record on a `ddtrace` logger -> `log_filter`
  (builds `record.msg`, including traceback text for product logs) ->
  `DDTelemetryErrorHandler.emit()` -> `re.sub`. No length bound on that
  path.
- **Check:** regex-backtracking
- **Severity:** SEV-3. ddtrace builds the message, and the slow case needs
  a long whitespace run near the end of it. One such call can still take
  seconds.
- **Fix / verify with:** anchor the run with a lookbehind so a match
  starts only at the beginning of a whitespace run, and compile it once at
  module level. Verify with a timing test on a long run of spaces followed
  by `x`.

## Correctly suppressed (not flagged)

- The `re.sub` call site looks like `recompute` (a regex compiled per
  call). The `re` module caches compiled patterns, so each call costs a
  cache lookup, not a compile. The finding is the pattern's shape, not the
  call rate.

## Checked, no issue

- No new state, threads, fork hooks, or patching in the function.

## Summary

1 confirmed finding, SEV-3. Fixed by #22215 with the lookbehind and the
module-level compile, as the fix field suggested.
```
