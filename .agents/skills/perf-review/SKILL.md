---
name: perf-review
description: >
  Advisory, read-only performance review of a dd-trace-py diff, branch, PR,
  or pasted code. Maps the changed code onto the tracer's hot paths (span
  creation and finishing, tags, context propagation, core event dispatch,
  integration wrappers, encoders, writers, IAST aspects, profiler samplers,
  startup, fork hooks, periodic threads) and checks it against anti-patterns
  mined from merged dd-trace-py performance fixes: repeated work, interpreter
  overhead, missing early exits, blocking or eager work, unbounded state,
  thread and fork churn, super-linear regexes, and instrument-everything
  patching. Use when the user asks for a performance, overhead, latency,
  memory, startup, or hot-path review, or asks "review this for perf", even
  without naming the rubric. Reports ranked, verify-first findings. Never
  edits code.
allowed-tools:
  - Bash
  - Read
  - Grep
  - Glob
---

# Performance review

This skill reviews code changes for performance overhead in dd-trace-py. It
is an advisory nudge, not a gate. It reports findings and stops. It never
edits code, and it never runs a benchmark or a profile itself. It tells the
reader what to measure.

Use `run-benchmarks` to measure a finding and `profile` to explain it. This
skill only decides where to look.

## The rubric

Read these two files before you look at the diff. They set the posture:

- [references/posture.md](references/posture.md): do no harm, assume hot,
  precision over recall, verify-don't-verdict, the confidence axis, the
  severity scale, and the lessons from the skill's evaluation.
- Read the diff's own tree, not your checkout. Files and symbols in
  review findings must exist on the branch under review; verify a name
  before flagging it.
- [references/hotness.md](references/hotness.md): the dd-trace-py hot-path
  map, the multiplier for each path, and what counts as evidence of cold.

Then read the check files. Each check has a short ID that the report cites.

| File | Check IDs | Load |
|---|---|---|
| [checks/repeat-work.md](references/checks/repeat-work.md) | `recompute`, `same-work-twice`, `revalidation` | always |
| [checks/interpreter-hot-path.md](references/checks/interpreter-hot-path.md) | `interpreter-bound`, `copy`, `preallocation` | always |
| [checks/critical-path.md](references/checks/critical-path.md) | `no-early-exit`, `blocking-hot-thread`, `eager-work` | always |
| [checks/state-and-scope.md](references/checks/state-and-scope.md) | `state-never-shrinks`, `output-discarded`, `wide-scope-lookup` | always |
| [checks/regex.md](references/checks/regex.md) | `regex-backtracking` | the diff adds or changes a regex, or new code calls a `re` function |
| [checks/lifecycle.md](references/checks/lifecycle.md) | `thread-fork-churn` | the diff touches threads, periodic services, fork hooks, or remote config subscribers |
| [checks/patching.md](references/checks/patching.md) | `instrument-everything` | the diff touches patching, wrapping, import hooks, IAST AST patching, or profiler collectors |
| [remedies.md](references/remedies.md) | fix toolkit | always, to route each finding to a fix that exists |

Each check reads as: **pattern**, **expensive when** (the interprocedural
condition to trace), **confidence**, **severity**, **fix**, and one real
**example** from a merged dd-trace-py PR. A remedy routes a finding you
already have. It is not a new trigger.

## Workflow

### Step 1: Get the code to review

If the user points at files, a function, or pasted code, review that code.
Skip the diff. Go to Step 2 with the same hot-path map and checks.

If the user names a PR, get its diff and text:

```bash
gh pr diff <number> --repo DataDog/dd-trace-py
gh pr view <number> --repo DataDog/dd-trace-py --json title,body,files
```

Otherwise, review the current branch against the merge-base with the
upstream `main`:

```bash
UPSTREAM=$(git remote -v | grep -E 'DataDog/dd-trace-py(\.git)?\s' | head -1 | awk '{print $1}')
[ -z "$UPSTREAM" ] && UPSTREAM="origin"
MERGE_BASE=$(git merge-base HEAD "$UPSTREAM/main")
echo "Reviewing changes since $MERGE_BASE"
git diff "$MERGE_BASE" --stat
git diff "$MERGE_BASE" --name-status
```

If there are no changes, say so and stop.

### Step 2: Read the performance claims

A claim can live only in the PR title or body. The diff does not show it.

```bash
gh pr view --json title,body 2>/dev/null       # the branch's PR, if it has one
git log --format='%s%n%b' "$MERGE_BASE"..HEAD   # commit messages
```

Note every claim ("faster", "linear", "no overhead", a benchmark number). The
review checks each claim against the mechanism in the code. If the branch has
no PR, or `gh` cannot reach it, say in the summary that the PR text was not
available. If the user asks for an independent review, ignore the PR text
except to find claims.

### Step 3: Read the full files

Read the diff and the full content of each changed source file, not only the
hunks. The condition that makes code expensive usually lives outside the
diff window: who calls the function, what a helper does, where a callback
lands. Use `grep` to find callers of each changed function.

### Step 4: Map the changed code onto hot paths

For each changed function, decide which multiplier applies before you flag
anything. Use [references/hotness.md](references/hotness.md).

Unchanged code is in scope when the diff changes what it costs. It now runs
more often, under a new lock, or on the application thread instead of a
ddtrace thread. Flag it as *carried in by this change*.

### Step 5: Apply the checks

Run the changed hot-path code against the check files in the table. Load a
conditional file only when its condition holds. Say in **Scope reviewed**
which conditional files you loaded.

### Step 6: Resolve, then report

Before you write a finding:

1. Confirm the reachability path from a hot entry point.
2. Confirm that no guard upstream skips the code on that path.
3. Follow each callback, hook, or core event to its sink.
4. Confirm the mechanism. A pattern that looks like a check is not a finding
   until the callers and callees show the cost
   ([posture.md](references/posture.md#core-rules)).

Drop anything that resolves to benign. Then report in the format below.

Scale the number of findings with the diff size:

- **Small, focused diff:** report every high-confidence finding, ranked by
  severity.
- **Large PR:** lead with the one to three highest-severity findings. Say
  that lower-severity findings can exist.

The gate is confidence, not a count. Silence on uncertain cases is what makes
the review credible.

## Output format

Follow this structure.
[references/example-review.md](references/example-review.md) has a full
worked instance. The suppressed and cleared sections are not filler. They
show the precision that makes the findings worth reading.

When you post a finding as a code review comment, start the comment with
`perf: `.

```markdown
# Perf review: <branch / PR>

**Scope reviewed:** <the hot functions, why they are hot, and the multiplier>
**PR text:** <read / not available / ignored on request>; claims: <list or "none">
**Conditional checks loaded:** <regex.md, lifecycle.md, patching.md, or "none">

## Confirmed findings

### 1. <one-line title>
<the code, as a short fenced snippet>
- **Confidence:** flag-with-confidence | flag-as-measure
- **Reachability:** <hot from X via A -> B -> C, no guard on that path>
- **Check:** <check ID>
- **Severity:** SEV-<n>
- **Fix / verify with:** <the fix from remedies.md, and the benchmark scenario or profile that confirms it>

## Correctly suppressed (not flagged)
<lookalikes you left silent and why: a cold path, a bounded input, a by-design cost>

## Checked, no issue
<what you examined and cleared, by check ID>

## Summary
<count and severity spread, and which claims you confirmed or could not confirm>
```

If nothing passes the confidence bar, say so plainly: "No high-confidence
hot-path findings. Here is what I checked and cleared." A clean review is a
valid result.
