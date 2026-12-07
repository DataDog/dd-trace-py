---
name: perf-optimize
description: >
  Turn verified dd-trace-py performance findings into measured draft PRs.
  Given findings from perf-scan (or a named hot frame), write the fix on
  its own worktree, verify it in the skill's order (tests, mechanism gone,
  behavior preserved), measure it per the create-benchmarks selection
  rule, estimate the impact, and open at most the capped number of draft
  PRs. Use whenever the user asks to fix a perf finding, hill-climb a
  finding, or "make the PR" for a perf-scan result. Finding and ranking
  belong to perf-scan; this skill owns the fix, the measurement, and the
  PR.
allowed-tools:
  - Bash
  - Read
  - Edit
  - Write
  - Grep
  - Glob
---

# Performance optimize

The input is a verified finding (from `perf-scan`, a profile, or the
user). The output is a draft PR with the fix, its tests, its measurement,
and its impact estimate, or a log entry saying why there is none.

## Rules

- **One worktree per fix, off `origin/main`.** Never branch off a skill
  branch: a fix PR must not contain skill files. Before opening the PR,
  check the diff only contains the fix.
- **Attempts are variants, not retries.** Each attempt is a different
  approach to removing the cost, measured. A broken build or a timeout
  consumes nothing. At most 3 variants per finding, then the finding goes
  to the run's notes file with its reason.
- **A fix agent that times out mid-fix gets replayed, not restarted.**
  Read its saved state, its uncommitted state in its worktree, recommit
  what was uncommitted, and continue from there.
- **Route by fix substrate.** A Python edit gets the variant loop. A
  native change (Rust, C++, Cython) or a packaging change does not: it is
  a different blast radius. Write it to the run's notes file with the
  mechanism and a proposed owner instead.
- **A failing test must fail on `origin/main` too before it is
  environmental.** Re-run it against the base before blaming the
  environment or the diff.
- **Benchmarks serialize on the host.** Acquire
  `while ! mkdir ~/bench.lock 2>/dev/null; do sleep 20; done`, release
  with `rmdir ~/bench.lock`, break the lock if it is older than one hour.
  Concurrent runs skew each other by 6 to 8% same-code.
- **Resolve the baseline from a local checkout inside the worktree
  mount.** The benchmark container sees only the mount; GitHub-ref
  baselines have failed in practice.

## Workflow

### Step 1: Write the fix

Read the finding's report fields and evidence links first. Write the
fix from the remedy in
[remedies.md](../perf-review/references/remedies.md), minimal before
structural: the minimal fix ships first; the structural option gets
earned only when the minimal fix's measured ceiling is insufficient.

### Step 2: Verify, in order

1. The tests covering the change pass (`scripts/run-tests`).
2. The mechanism is gone.
3. The behavior is preserved.

### Step 3: Measure

Pick the measurement with the first section of
[create-benchmarks](../create-benchmarks/SKILL.md): an existing scenario,
a before and after profile compare, or a new scenario when the fix needs
a durable gate. A `timeit` call is hypothesis evidence, not a
measurement. Set the kill criterion up front (for example: drop the
change if the gain is under 1% outside noise) and honor it.

### Step 4: Estimate the impact

Per [profiles.md](../perf-scan/references/profiles.md): with a profile
source, the finding's frame self share in its lab service bounds the
saving. Without one, per-call saving times a stated call rate. A
hygiene-level fix (under about 0.1% of a service's CPU) goes to the
run's notes file, not to a PR. Latency and lock fixes are judged on the
defect, not on CPU
share; say so in the estimate.

### Step 5: Open the PR

Run `sdk-review` and a self review on the committed fix, as the repo
AGENTS.md requires. Then `gh pr create --draft`. The body leads with the
win: the finding, the fix, the tests, the measurement, and the impact
estimate. Titles follow Conventional Commits and the repo pull request
template. Add a release note by default for fixes and performance
changes, per the repo AGENTS.md.

**PR body rules.** Never reference or link a pre-existing PR or issue
(`#NNNNN` notifies its authors); describe precedents in plain text.
Disclose the state of the commits (unsigned on workspaces; the owner
re-signs at merge). At most 3 PRs per run; everything else goes to the
run's notes file.

## Report

One entry per finding, appended to the run's notes file:

```markdown
## <finding>: <OUTCOME>

- Fix: <commit, branch, or "dropped: <reason>">
- Tests: <suites, counts, pre-existing failures verified against origin/main>
- Measurement: <instrument, runs, before/after, significance>
- Impact: <estimate per profiles.md, and the bar's verdict>
- PR: <link, or the reason there is none>
```

Findings that came from perf-scan fold into
[.agents/skills/perf-scan/references/findings-log.md](../perf-scan/references/findings-log.md)
by a human, per the write-back-is-a-proposal rule.
