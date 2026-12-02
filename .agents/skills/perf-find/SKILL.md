---
name: perf-find
description: >
  Proactive, read-only hunt for performance anti-patterns across the
  dd-trace-py tree, the repo-wide sibling of perf-review. Takes one or more
  check IDs from the perf-review catalog (recompute, no-early-exit,
  wide-scope-lookup, state-never-shrinks, regex-backtracking,
  thread-fork-churn, instrument-everything, and the rest), greps the
  catalog's seed patterns over ddtrace/, reads each hit with its callers and
  callees, verifies reachability from a hot path, and reports ranked,
  verify-first findings plus a findings-log entry. Use this skill whenever
  the user asks to find perf issues, hunt anti-patterns, scan for perf,
  look for existing instances of a performance pattern, audit a package or
  the whole tree for overhead, or asks "where else do we do this?" after a
  perf fix, even if they never say "perf-find". For a diff, branch, or PR,
  use perf-review instead. Never edits tracer code, never opens PRs.
allowed-tools:
  - Bash
  - Read
  - Grep
  - Glob
---

# Performance hunt

This skill hunts existing instances of the performance anti-patterns that
`perf-review` checks for, across the tree instead of in one diff. Same
rubric, different trigger: `perf-review` reacts to a change, `perf-find`
goes looking.

It reports findings and stops. It never edits tracer code, never opens a PR,
never pushes, and never runs a benchmark or a profile. The only file it
writes is its own findings log. Use `run-benchmarks` to measure a finding
and `profile` to explain it.

## The rubric lives in perf-review

The check files are the single source of expertise. Do not restate them
here or in a report; cite the check ID and link the file. Read these before
the first hunt in a session:

- [posture.md](../perf-review/references/posture.md): assume hot, precision
  over recall, verify-don't-verdict, confidence, severity, and the lessons
  from evaluation.
- [hotness.md](../perf-review/references/hotness.md): the hot-path map,
  the multipliers, and what counts as evidence of cold. Its "the scope is
  the diff" rule is perf-review's; in a hunt the scope is the grep set, and
  the map tells you which hits are hot.
- [remedies.md](../perf-review/references/remedies.md): route each finding
  to a fix that exists.
- The check file for the category you hunt:

| Check file | Check IDs |
|---|---|
| [checks/repeat-work.md](../perf-review/references/checks/repeat-work.md) | `recompute`, `same-work-twice`, `revalidation` |
| [checks/interpreter-hot-path.md](../perf-review/references/checks/interpreter-hot-path.md) | `interpreter-bound`, `copy`, `preallocation` |
| [checks/critical-path.md](../perf-review/references/checks/critical-path.md) | `no-early-exit`, `blocking-hot-thread`, `eager-work` |
| [checks/state-and-scope.md](../perf-review/references/checks/state-and-scope.md) | `state-never-shrinks`, `output-discarded`, `wide-scope-lookup` |
| [checks/regex.md](../perf-review/references/checks/regex.md) | `regex-backtracking` |
| [checks/lifecycle.md](../perf-review/references/checks/lifecycle.md) | `thread-fork-churn` |
| [checks/patching.md](../perf-review/references/checks/patching.md) | `instrument-everything` |

This skill's own references hold only hunt material:

- [references/hunt-seeds.md](references/hunt-seeds.md): the grep seeds for
  each check ID, which seeds found real instances in the eval, and where to
  start for the grep-poor categories. Read the entry for each category you
  hunt.
- [references/example-hunt.md](references/example-hunt.md): one worked
  hunt, from grep seeds to a verified instance and its PR state. Read it
  before your first hunt.
- [references/findings-log.md](references/findings-log.md): the
  append-only log. Every hunt ends with one entry there.

## Why a grep loop works here

Grep finds code when the searcher knows the identifier, and it fails on
symptom queries such as "why is span start slow". Hunt queries are not
symptom queries. Every check carries a pattern, a detection shape, and a
before example from a merged fix, so the identifier is known
(`inspect.signature(`, `re.sub(`, `core.find_item(`). That is the strong
case for grep, and it is why this skill searches text first and reasons
second. In our eval, an embedding search over the tree put 0 of 14 planted
instances in its top 10 and filled half of each top 10 with surface
look-alikes. The grep seeds in [hunt-seeds.md](references/hunt-seeds.md)
land on each real instance that the eval's triage confirmed.

Two categories are the exception. `state-never-shrinks` and
`wide-scope-lookup` are semantic: the anti-pattern is a missing removal or
a lookup wider than the data, and neither has a token. For those, start
from the hot-path map's known state containers and the context machinery,
as [hunt-seeds.md](references/hunt-seeds.md) describes.

## Search interface rules

The quality of an agentic search comes from its interface more than from
the model. Keep these rules on every hunt:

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
- **Read every hit under the cap.** If a seed stays over the cap after
  narrowing, say in the report exactly what you read and what you did
  not. Never sample silently.
- **Write nothing but the log.** No edits to `ddtrace/`, to the check
  files, or to [hunt-seeds.md](references/hunt-seeds.md). Proposed changes
  go into the log entry.

The base commands, from the repository root:

```bash
# Default scope: ddtrace/ without tests and contrib. Add contrib only when the user asks.
SCOPE=(--glob '!ddtrace/contrib/**' --glob '!**/tests/**')
rg -c "${SCOPE[@]}" -e '<pattern>' ddtrace | awk -F: '{n += $2} END {print n}'   # count
rg -n "${SCOPE[@]}" -e '<pattern>' ddtrace | head -50                          # list
```

## Workflow

### Step 1: Pick the categories

Hunt the check IDs the user names. If the user names a symptom or a
package instead, map it to check IDs with the check-file table and say
which you chose. If the user asks for everything, hunt one category at a
time, starting with the checks whose severity reaches SEV-1:
`state-never-shrinks`, `regex-backtracking`, `blocking-hot-thread`,
`thread-fork-churn`, then the rest. Each category
is its own hunt, with its own verification pass, report section, and log
entry.

Note the commit you hunt (`git rev-parse --short HEAD`). A local checkout
can trail upstream `main` by hundreds of commits.

### Step 2: Read the check, then the seeds

Read the check's **pattern**, **expensive when**, and **not a finding**
in its check file, and its entry in
[hunt-seeds.md](references/hunt-seeds.md). The check file decides what is a
finding. The seeds only decide where to look.

### Step 3: Grep, then widen or narrow

Run each seed with the count-then-list commands above. Iterate:

- Under the cap and on target: read the hits.
- Over the cap: narrow with a shape token or a hot-path `--glob`.
- Zero or few hits: widen to a variant spelling (`signature(` imported
  bare, a method instead of a module function), or to the callee the
  pattern goes through.
- Still nothing for a semantic category: go to the symbol map in Step 5.

### Step 4: Read each hit with its context

For each hit, read the enclosing function in a bounded window. Then find
its callers by the function's bare name (`rg -n '\bemit\('`) and read
them, and follow its callees, hooks, and `core.dispatch` listeners to their
sinks. Record each candidate
as `file:qualname`, not only `file:line`, because lines drift.

Then expand to the sibling functions in the same module. The same author
and the same idiom tend to repeat, so a confirmed instance often has a
neighbor that the seed did not hit.

### Step 5: Fall back to a symbol map when grep stalls

When the hint tokens miss, navigate by symbol instead of text. Use
universal-ctags if it is installed (`ctags --version | grep -q Universal`;
the macOS system `ctags` is not universal-ctags). Otherwise build a quick
symbol index with the stdlib `ast` module:

```bash
python3 - ddtrace/internal/telemetry <<'EOF'
import ast, pathlib, sys

def walk(path, node, prefix=""):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = prefix + child.name
            print(f"{path}:{child.lineno}-{child.end_lineno} {name}")
            walk(path, child, name + ".")
        else:
            walk(path, child, prefix)

root = pathlib.Path(sys.argv[1])
for path in sorted([root] if root.is_file() else root.rglob("*.py")):
    walk(path, ast.parse(path.read_text(), str(path)))
EOF
```

It takes a file or a directory and prints `file:start-end qualname` for
every function and class, including functions nested in `if` blocks, which
gives the qualname for the log and the window for `read`. Qualnames in
this skill drop the `<locals>` segments that `__qualname__` adds.
[hunt-seeds.md](references/hunt-seeds.md) carries a second `ast` query for
`state-never-shrinks`.

### Step 6: Verify each candidate

A candidate is a lead, not a finding. The grep loop feeds the verification
pass; it does not replace it. For each candidate, apply perf-review's
resolve step ([SKILL.md, Step 6](../perf-review/SKILL.md#step-6-resolve-then-report)):

1. Confirm reachability from a hot entry point in
   [hotness.md](../perf-review/references/hotness.md#hot-path-map).
2. Confirm that no guard upstream skips the code on that path.
3. Follow each callback, hook, or core event to its sink.
4. Confirm the mechanism, not the resemblance
   ([posture.md](../perf-review/references/posture.md#lessons-from-evaluation)).
   Drop by-design costs and real patterns on cold paths, unless one call on
   unbounded input makes the cost unbounded.

Rate the multiplier and severity from
[hotness.md](../perf-review/references/hotness.md) and
[posture.md](../perf-review/references/posture.md#severity). Route the fix
through [remedies.md](../perf-review/references/remedies.md).

### Step 7: Check whether someone already fixed it

A hunt over an old checkout re-finds fixed code, and a hunt over a busy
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

### Step 8: Rank and report

Rank confirmed findings by severity, then confidence
(flag-with-confidence first), then multiplier. Report in perf-review's
[output format](../perf-review/SKILL.md#output-format), with these header
changes:

```markdown
# Perf hunt: <check IDs>, <commit>

**Scope hunted:** <directories, and whether contrib was included>
**Seeds:** <each pattern with its hit count, and how it was narrowed>
**Fix state checked:** <upstream commits and PR search per finding, or "not available">
```

Each finding cites `file:qualname`, keeps perf-review's fields
(confidence, reachability, check, severity, fix and verify with), and adds
**Fix state:** new, in flight (#PR), or partly covered by #PR. Keep the
**Correctly suppressed** and **Checked, no issue** sections: in a hunt they
show which hits the seeds produced and why each one fell away.

If nothing passes the confidence bar, say so: "No high-confidence
instances of <check ID>. Here is what I searched and cleared." A clean hunt
is a valid result, and its log entry still records the seeds.

### Step 9: Append the log entry

Write-back is a proposal, never a silent edit. The skill appends what it
learns (new instances found, pattern variants the checks missed, hints that
produced too much noise) to
[`.agents/skills/perf-find/references/findings-log.md`](references/findings-log.md),
one entry per hunt, in a fixed format (date, category, query hints used,
instances found with `file:qualname`, false leads with why they failed,
proposed check-file updates). A human reviews the log and folds accepted
updates into the check files; the skill never edits check files itself.

Append with a heredoc, so the write cannot touch another file or an
earlier entry. The full entry template is at the top of the log.

```bash
cat >> .agents/skills/perf-find/references/findings-log.md <<'EOF'

## <YYYY-MM-DD>, <check ID>, commit <short SHA>
...
EOF
```

End the hunt with the ranked findings and the log entry, and stop.
