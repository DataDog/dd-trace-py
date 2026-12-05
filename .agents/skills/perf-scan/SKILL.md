---
name: perf-scan
description: >
  Scan the dd-trace-py tree for existing instances of the perf-review
  anti-patterns, category by category: grep the check's hints, read hits
  with callers and callees, verify reachability, then fix the top findings
  and verify each fix. The output is a draft PR per verified fix. Use whenever the user asks to find perf issues,
  scan for perf, look for existing instances of a pattern, or asks "where
  else do we do this?" after a perf fix, even if they never say
  "perf-scan". For a diff, branch, or PR, use perf-review instead.
allowed-tools:
  - Bash
  - Read
  - Edit
  - Write
  - Grep
  - Glob
---

# Performance scan

This skill scans existing instances of the performance anti-patterns that
`perf-review` checks for, across the tree instead of in one diff. Same
rubric, different trigger: `perf-review` reacts to a change, `perf-scan`
goes looking.

The output is a fix. Each verified fix becomes a draft PR, and the PR body
is the report: the finding, the diff, the tests, and the measurement. A
finding without a verified fix goes to the findings log. The skill never
edits check files and never merges.

## The rubric lives in perf-review

The check files are the single source of expertise. Do not restate them
here or in a report; cite the check ID and link the file. Read these before
the first scan in a session:

- [posture.md](../perf-review/references/posture.md): assume hot, precision
  over recall, verify-don't-verdict, confidence, severity, and the lessons
  from evaluation.
- [hotness.md](../perf-review/references/hotness.md): the hot-path map,
  the multipliers, and what counts as evidence of cold. Its "the scope is
  the diff" rule is perf-review's; in a scan the scope is the grep set, and
  the map tells you which hits are hot.
- [remedies.md](../perf-review/references/remedies.md): route each finding
  to a fix that exists.
- The check file for the category you scan:

| Check file | Check IDs |
|---|---|
| [checks/repeat-work.md](../perf-review/references/checks/repeat-work.md) | `recompute`, `same-work-twice`, `revalidation` |
| [checks/interpreter-hot-path.md](../perf-review/references/checks/interpreter-hot-path.md) | `interpreter-bound`, `copy`, `preallocation` |
| [checks/critical-path.md](../perf-review/references/checks/critical-path.md) | `no-early-exit`, `blocking-hot-thread`, `eager-work` |
| [checks/state-and-scope.md](../perf-review/references/checks/state-and-scope.md) | `state-never-shrinks`, `output-discarded`, `wide-scope-lookup` |
| [checks/regex.md](../perf-review/references/checks/regex.md) | `regex-backtracking` |
| [checks/lifecycle.md](../perf-review/references/checks/lifecycle.md) | `thread-fork-churn` |
| [checks/patching.md](../perf-review/references/checks/patching.md) | `instrument-everything` |

This skill's own references hold only scan material:

- [references/search-hints.md](references/search-hints.md): the grep hints for
  each check ID, which hints found real instances in the eval, and where to
  start for the grep-poor categories. Read the entry for each category you
  scan.
- [references/example-scan.md](references/example-scan.md): one worked
  scan, from grep hints to a verified instance and its PR state. Read it
  before your first scan.
- [references/findings-log.md](references/findings-log.md): the
  append-only log. Every scan ends with one entry there.

## Search interface rules

The quality of an agentic search comes from its interface more than from
the model. Keep these rules on every scan:

- **Cap every result list at 50.** Count first, list second. Over 50 hits,
  narrow before you read: add a shape token, restrict `--glob` to the
  hot-path map's directories, or pair the call with its argument. A list
  you cannot read in full gets skimmed, and skimming is where false leads
  come from.
- **Read in bounded windows of about 100 lines.** Use `read` with `offset`
  and `limit` around the hit: the enclosing function, then each caller,
  then each callee. Do not load whole large modules.
- **Make every step report what it did.** Record each pattern with its hit
  count, and why you widened or narrowed it. Those records become the
  "query hints used" field of the log entry.
- **Read every hit under the cap.** If a hint stays over the cap after
  narrowing, say in the report exactly what you read and what you did
  not. Never sample silently.
- **Write nothing but the log.** No edits to `ddtrace/`, to the check
  files, or to [search-hints.md](references/search-hints.md). Proposed changes
  go into the log entry.

The base commands, from the repository root:

```bash
# Default scope: ddtrace/ without tests and contrib. Add contrib only when the user asks.
SCOPE=(--glob '!ddtrace/contrib/**' --glob '!**/tests/**')
rg -c "${SCOPE[@]}" -e '<pattern>' ddtrace | awk -F: '{n += $2} END {print n}'   # count
rg -n "${SCOPE[@]}" -e '<pattern>' ddtrace | head -50                          # list
```

## Workflow

The parts follow the architecture: Localization finds the candidates,
Filtering keeps the real ones, Hypothesize and verify produces the fix,
Resolution publishes it, Learning feeds the scan back in.

## Localization

### Step 1: Pick the categories

scan the check IDs the user names. If the user names a symptom or a
package instead, map it to check IDs with the check-file table and say
which you chose. If the user asks for everything, scan one category at a
time, starting with the checks whose severity reaches SEV-1:
`state-never-shrinks`, `regex-backtracking`, `blocking-hot-thread`,
`thread-fork-churn`, then the rest. Each category
is its own scan, with its own verification pass, report section, and log
entry.

Note the commit you scan (`git rev-parse --short HEAD`). A local checkout
can trail upstream `main` by hundreds of commits.

### Step 2: Read the check, then grep its hints

Read the check's **pattern**, **expensive when**, and **not a finding**
in its check file, and its entry in
[search-hints.md](references/search-hints.md). The check file decides what is a
finding. The hints only decide where to look. Then run each hint with
the count-then-list commands above. Iterate:

- Under the cap and on target: read the hits.
- Over the cap: narrow with a shape token or a hot-path `--glob`.
- Zero or few hits: widen to a variant spelling (`signature(` imported
  bare, a method instead of a module function), or to the callee the
  pattern goes through.
- Still nothing for a semantic category: go to the symbol map in Step 4.

### Step 3: Read each hit with its context

For each hit, read the enclosing function in a bounded window. Then find
its callers by the function's bare name (`rg -n '\bemit\('`) and read
them, and follow its callees, hooks, and `core.dispatch` listeners to their
sinks. Record each candidate
as `file:qualname`, not only `file:line`, because lines drift.

Then expand to the sibling functions in the same module. The same author
and the same idiom tend to repeat, so a confirmed instance often has a
neighbor that the hint did not hit.

### Step 4: Fall back to a symbol map when grep stalls

When the hint tokens miss, navigate by symbol instead of text. List the
definitions in the file or directory and read around the match:

```bash
rg -n '^(class |def |    def |async def )' <path>
```

Use universal-ctags instead when it is installed (`ctags --version |
grep -q Universal`; the macOS system `ctags` is not universal-ctags).
Either gives the qualname for the log and the window for `read`. Qualnames
in this skill drop the `<locals>` segments that `__qualname__` adds.
[search-hints.md](references/search-hints.md) carries a second `ast` query for
`state-never-shrinks`.

## Filtering

### Step 5: Verify each candidate

A candidate is a lead, not a finding. The grep loop feeds the verification
pass; it does not replace it. For each candidate, apply perf-review's
resolve step ([SKILL.md, Step 6](../perf-review/SKILL.md#step-6-resolve-then-report)):

1. Confirm reachability from a hot entry point in
   [hotness.md](../perf-review/references/hotness.md#hot-path-map).
2. Confirm that no guard upstream skips the code on that path.
3. Follow each callback, hook, or core event to its sink.
4. Confirm the mechanism, not the resemblance
   ([posture.md](../perf-review/references/posture.md#core-rules)).
   Drop by-design costs and real patterns on cold paths, unless one call on
   unbounded input makes the cost unbounded.

Rate the multiplier and severity from
[hotness.md](../perf-review/references/hotness.md) and
[posture.md](../perf-review/references/posture.md#severity). Route the fix
through [remedies.md](../perf-review/references/remedies.md).

### Step 6: Check whether someone already fixed it

A scan over an old checkout re-finds fixed code, and a scan over a busy
area finds code with a fix in review. Before you report a verified
instance as new, check upstream and open PRs:

```bash
gh api "repos/DataDog/dd-trace-py/commits?path=<file>&per_page=5" \
  --jq '.[] | .sha[0:10] + " " + (.commit.message | split("\n")[0])'
gh pr list --repo DataDog/dd-trace-py --state all --search "<qualname or symbol>" \
  --json number,state,isDraft,title,mergedAt --limit 10
git merge-base --is-ancestor <fix-sha> HEAD; echo $?   # 1: the fix is not in this checkout
```

- A merged fix: the instance is fixed upstream and the checkout is stale.
  List it under **Correctly suppressed** with the PR number.
- An open PR that fixes the mechanism: the fix is in flight. List it under
  **Correctly suppressed** with the PR link.
- A draft or an open PR that only partly overlaps: report the finding and
  name the PR to coordinate with.

Read the PR diff before you decide. A PR that touches the same function can
leave the mechanism alone.

## Hypothesize and verify

### Step 7: Rank, then fan the fixes out

Rank confirmed findings by severity, then confidence
(flag-with-confidence first), then multiplier. When the Datadog MCP is
available, rank by production share instead: query the fleet call graph
per [profiles.md](references/profiles.md) and order findings by their
frame's `selfPercentOfTotal`. Fix at most the top 3.
Report the rest; do not fix them in this run.

Fix the findings with one worker agent per fix, in parallel, each in its
own worktree from `origin/main`. Give each worker: the finding with its
`file:qualname`, the remedy from
[remedies.md](../perf-review/references/remedies.md), and the rules below.

Each worker writes the fix, then verifies, in order: the tests covering
the change pass (`run-tests`), the mechanism is gone, and the behavior is
preserved. At most 3 attempts per fix. Each worker picks the measurement
with the first section of `create-benchmarks`. A `timeit` call is
hypothesis evidence, not a measurement. Do not open the PR without one.
A fix that does not verify goes to the log with its reason, not to a
fourth try.

## Resolution

### Step 8: Open the PRs and report

Each worker runs `sdk-review` and a self review on its committed fix, as
the repo AGENTS.md requires, then opens its PR with `gh pr create --draft`.
The PR body is the finding's report: its perf-review fields, the tests,
the measurement, and the impact estimate.

**Estimate the impact before opening the PR.** With a profile source,
the finding's frame self share bounds the saving (see
[profiles.md](references/profiles.md)). Without one, per-call saving
times a stated call rate. A hygiene-level fix (under about 0.1% of a
service's CPU) goes to the log, not to a PR. The PR body carries the
estimate.

End the scan with a summary in perf-review's
[output format](../perf-review/SKILL.md#output-format), with these header
changes:

```markdown
# Perf scan: <check IDs>, <commit>

**Scope scanned:** <directories, and whether contrib was included>
**Search hints:** <each pattern with its hit count, and how it was narrowed>
**Fix state checked:** <upstream commits and PR search per finding, or "not available">
```

Each finding cites `file:qualname`, keeps perf-review's fields
(confidence, reachability, check, severity, fix and verify with), and adds
**Fix state:** new, in flight (#PR), or partly covered by #PR. Keep the
**Correctly suppressed** and **Checked, no issue** sections: in a scan they
show which hits the hints produced and why each one fell away.

If nothing passes the confidence bar, say so: "No high-confidence
instances of <check ID>. Here is what I searched and cleared." A clean scan
is a valid result, and its log entry still records the hints.

Link each finding to its PR. Findings without a verified fix stay in the
log.

## Learning

**Then append the log entry.** 
Write-back is a proposal, never a silent edit. The skill appends what it
learns (new instances found, pattern variants the checks missed, hints that
produced too much noise) to
[`.agents/skills/perf-scan/references/findings-log.md`](references/findings-log.md),
one entry per scan, in a fixed format (date, category, query hints used,
instances found with `file:qualname`, false leads with why they failed,
proposed check-file updates). A human reviews the log and folds accepted
updates into the check files; the skill never edits check files itself.

Append with a heredoc, so the write cannot touch another file or an
earlier entry. The full entry template is at the top of the log.

```bash
cat >> .agents/skills/perf-scan/references/findings-log.md <<'EOF'

## <YYYY-MM-DD>, <check ID>, commit <short SHA>
...
EOF
```

End the scan with the ranked findings and the log entry, and stop.
