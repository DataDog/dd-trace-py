# Example scan: `regex-backtracking`

One worked scan, end to end, on commit `19b9546c1a`, whose tracer code is
upstream `main` as of `1481176660`. It walks from the grep hints to one
verified instance, `DDTelemetryErrorHandler.emit` in
`ddtrace/internal/telemetry/logging.py`, and then finds that PR #22215
already fixed it upstream. The point: a verified mechanism
is not a new finding until you have checked the fix state.

The steps follow [../SKILL.md](../SKILL.md#workflow). perf-review's
[example-review.md](../../perf-review/references/example-review.md) reviews
the same fix as a diff; read it for the regex trace in full.

## Steps 1 and 2: category, commit, check, hints

```bash
git rev-parse --short HEAD   # 19b9546c1a
```

From [checks/regex.md](../../perf-review/references/checks/regex.md), keep
three things in mind: the risky shapes (nested quantifiers, alternatives
joined by `.+` or `.*`, a lazy group that crosses a separator, an
unanchored greedy run before a literal), the two conditions that make a
shape expensive (unbounded or external input, and the shape), and the "not
a finding" list (a string pattern inside a function is not a compile per
call; bounded input is fine). From [search-hints.md](search-hints.md), take the
call-site hint, the shape hints, and the advice on `re.compile(`.

## Steps 2 and 3: grep, then narrow

```bash
SCOPE=(--glob '!ddtrace/contrib/**' --glob '!**/tests/**')
rg -c "${SCOPE[@]}" -e 're\.(sub|search|match|fullmatch|findall|finditer|split)\(' ddtrace | awk -F: '{n += $2} END {print n}'   # 29
rg -c "${SCOPE[@]}" -e 're\.compile\(' ddtrace | awk -F: '{n += $2} END {print n}'                                           # 121
rg -n "${SCOPE[@]}" -e '\\s\*\\\[' ddtrace                                                                                  # 1 hit
```

- The call-site hint returns 29 hits, under the cap. List and read them.
- `re.compile(` returns 121, over the cap. Do not skim it. Narrow it with
  the shape hints instead.
- The shape hint for an unanchored greedy run before a literal returns one
  hit:

```text
ddtrace/internal/telemetry/logging.py:20:                msg = re.sub(r"\s*\[\d+ skipped\]$", "", record.msg)
```

The lazy-group hint, `\.\*\?`, returns 25 hits. This example follows the
first two hints only; a full scan reads those 25 the same way and logs them.

## Step 3: read the hits by shape

Sort the 29 call sites by pattern shape before you read any callers. Most
fall away in one line each:

| Hits | Shape | Why it clears |
|---|---|---|
| `ext/git.py` (7), `testing/internal/git.py` (2), `llmobs/_experiment.py:273`, `vendor/jsonpath/pointer.py:185` | anchored match of fixed classes and lengths (commit SHAs, `refs/pull/N/merge`, `^[a-zA-Z0-9_-]+$`) | no quantifier overlap; linear |
| `propagation/http.py:862`, `testing/internal/pytest/utils.py:90`, `internal/profiling/remoteconfig.py:170`, `appsec/_iast/taint_sinks/stacktrace_leak.py:117`, `vendor/dogstatsd/format.py:33` | a single class run or a literal (`[^\x20-\x7E]+`, ` at 0[xX][0-9a-fA-F]+`, `\.py$`) | each start position fails or matches at once; linear |
| `appsec/_asm_request_context.py:278` | `([^/;]+/[^/;]+)...` with `re.match` | the classes exclude the separators, and the caller skips parts over 128 characters |
| `internal/ci_visibility/recorder.py:113`, `testing/internal/session_manager.py:1166`, `ext/ci/__init__.py:464`, `testing/internal/ci.py:350`, `vendor/packaging/version.py:138`, `internal/ci_visibility/utils.py:206` | patterns over git remotes, branch names, versions, or logger names | short, bounded input, matched once per session or once per log record |
| `debugging/_redaction.py:120`, `debugging/_expressions.py:316`, `internal/symbol_db/symbols.py:741`, `:759` | the pattern comes from user configuration or a user probe | the shape is the user's, not ddtrace's; out of this check |
| `llmobs/_evaluators/llm_judge.py:879` | lazy `\{\{(.+?)\}\}` | the input is the evaluator's prompt template, written by the developer, rendered per LLM evaluation (a large-denominator domain) |
| `internal/telemetry/logging.py:20` | unanchored `\s*` before the literal `\[` and `$` | **candidate** |

Now read the candidate in a bounded window. The whole module is 21 lines:

```python
class DDTelemetryErrorHandler(logging.Handler):
    ...
    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno >= logging.ERROR:
            if getattr(record, "send_to_telemetry", None) in (None, True):
                # we do not want to send the [x skipped] part to telemetry
                msg = re.sub(r"\s*\[\d+ skipped\]$", "", record.msg)
                self.telemetry_writer.add_error_log(msg, record.exc_info)
```

The shape: `re.sub` retries the pattern from each position. On a message
that ends in a long whitespace run followed by any other character, each
start inside the run lets `\s*` take the rest of the run and then fail, so
the work is quadratic in the length of the run.

Then the callers. `rg -n "DDTelemetryErrorHandler" ddtrace` finds one:
`TelemetryWriter.enable()` in `ddtrace/internal/telemetry/writer.py` adds
the handler to the `ddtrace` logger. Records reach it after `log_filter` in
`ddtrace/internal/logger.py`, which `get_logger()` attaches to every ddtrace
logger. The sibling sweep finds nothing else: the module has one method.

## Step 5: verify

Apply the four resolve steps from
[perf-review's SKILL.md](../../perf-review/SKILL.md#step-6-resolve-then-report):

1. **Reachability.** ERROR record on a ddtrace logger -> `log_filter` ->
   `DDTelemetryErrorHandler.emit()` -> `re.sub`. This is not a hot path:
   `log_filter` lets one record per call site through every 60 seconds by
   default, which is positive evidence of cold
   ([hotness.md](../../perf-review/references/hotness.md#what-counts-as-evidence-of-cold)).
2. **Guards.** No length bound on `record.msg` on that path.
3. **The input, followed to where it is built.** For most records,
   `record.msg` is a constant format string. For product logs (records
   with `extra={"product": ...}`), `log_filter` replaces it with the
   message, the extra details, the stack text, and the formatted exception,
   joined with newlines. That text has no fixed length and carries
   exception messages.
4. **Mechanism, not resemblance.** The string pattern inside `emit()` is
   not a compile per call; that part is surface resemblance. The shape is
   the real risk, and
   [regex.md](../../perf-review/references/checks/regex.md) says a low call
   rate does not cap a super-linear cost on unbounded input. One call on
   one long message can take seconds.

Verdict: a real `regex-backtracking` instance. SEV-3, flag-with-confidence:
ddtrace builds the message, and the slow case needs a long whitespace run
near its end. Fix: anchor the run with a lookbehind and compile the pattern
once at module level. Verify with a timing test on a long run of spaces
followed by `x`.

The third item is where a shortcut goes wrong. The eval's triage
labelled this exact lead false, on the grounds that the path is
rate-limited and `record.msg` is a ddtrace format string. Both hold for
most records. The product-log branch of `log_filter` is what makes the
input unbounded, and only reading where the input is built shows it.

## Step 6: check the fix state

```bash
gh api "repos/DataDog/dd-trace-py/commits?path=ddtrace/internal/telemetry/logging.py&per_page=3" \
  --jq '.[] | .sha[0:10] + " " + (.commit.message | split("\n")[0])'
```

```text
6aa4f3b69c perf(telemetry): make the error log skipped-suffix regex linear (#22215)
6f87e75361 chore(telemetry): remove skipped and remove some logs from telemetry (#15192)
f6c014ad42 chore(telemetry): telemetry log messages must be constant (#14642)
```

```bash
gh pr list --repo DataDog/dd-trace-py --state all --search "DDTelemetryErrorHandler" \
  --json number,state,isDraft,title,mergedAt --limit 10
git merge-base --is-ancestor 6aa4f3b69c HEAD; echo $?   # 1
```

- #22215, "perf(telemetry): make the error log skipped-suffix regex
  linear", is merged (2026-12-01). It compiles
  `(?<!\s)\s*\[\d+ skipped\]$` at module level, the fix from Step 6, and
  ships a test that bounds 40,000 spaces plus `x` at 1 s.
- The fix commit is not an ancestor of `HEAD`: this checkout predates it by
  130 commits (`gh api repos/DataDog/dd-trace-py/compare/1481176660...6aa4f3b69c`
  reports `ahead_by=130`).
- #22248, open, touches the same handler. Its diff only adds typing and
  keeps `_SKIPPED_SUFFIX` as #22215 left it, so it is not a second fix.
  Reading the diff, not the title, is what tells you that.

So the instance is fixed upstream. Report it under **Correctly
suppressed**, not as a finding. Had the scan run while #22215 was still
open, the instance would have been in flight: still suppressed, with the PR
link, because reporting a fix that is already in review as new sends a
second person to do the same work.

## Step 8: the report

```markdown
# Perf scan: regex-backtracking, 19b9546c1a

**Scope scaned:** ddtrace/ without contrib and tests.
**Search hints:** `re\.(sub|search|match|fullmatch|findall|finditer|split)\(` (29, read in full);
`re\.compile\(` (121, over the cap, narrowed by shape); `\\s\*\\\[` (1); `\.\*\?` (25, not read in this scan).
**Fix state checked:** upstream commits for the candidate's file, and a PR search for its class name.

## Confirmed findings

None new.

## Correctly suppressed (not flagged)

- `ddtrace/internal/telemetry/logging.py:DDTelemetryErrorHandler.emit`: a real
  `regex-backtracking` instance (unanchored `\s*` before `\[\d+ skipped\]$`, on
  product-log messages with no length bound), already fixed upstream by #22215
  (merged 2026-12-01). This checkout predates the fix.
- `ddtrace/llmobs/_evaluators/llm_judge.py`: lazy `\{\{(.+?)\}\}` over the
  developer's own prompt template, per LLM evaluation.
- Patterns from user configuration or user probes in `debugging/` and
  `internal/symbol_db/`: the shape is the user's.

## Checked, no issue

- `regex-backtracking`: 23 call sites with anchored fixed-shape patterns, single
  class runs, or short bounded input (git refs, branch names, versions, a
  content-type part capped at 128 characters).

## Summary

0 new findings; 1 verified instance already fixed upstream. The lazy-group
hint is unread and is the next step for this category.
```

## Step 8, continued: the log entry

The entry this scan appends to [findings-log.md](findings-log.md). It is
shown here as an illustration; the log itself starts empty.

```markdown
## 2026-12-02, regex-backtracking, commit 19b9546c1a

- **Query hints used:** `re\.(sub|search|match|fullmatch|findall|finditer|split)\(` (29, read in full); `re\.compile\(` (121, over the cap, not listed); `\\s\*\\\[` (1, led to the instance); `\.\*\?` (25, not read).
- **Instances found:** `ddtrace/internal/telemetry/logging.py:DDTelemetryErrorHandler.emit` (SEV-3, flag-with-confidence, fixed upstream #22215).
- **False leads:** `ddtrace/llmobs/_evaluators/llm_judge.py:LLMJudge._render`: lazy group, but the input is the developer's prompt template; `ddtrace/appsec/_asm_request_context.py:278`: the caller skips content-type parts over 128 characters.
- **Proposed check-file updates:** `search-hints.md`: `re\.compile\(` alone is over the cap at 121 hits; propose listing only compiles whose pattern matches a shape hint. `checks/regex.md`: none; #22215 is already its cited fix.
```
