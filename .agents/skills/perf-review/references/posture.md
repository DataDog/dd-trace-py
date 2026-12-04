# Posture

Read this file first. It sets how every check in `checks/` is applied.

## Tracer principles

**Do no harm.** The tracer runs in the customer's process. It shares the
interpreter, the GIL, the heap, and the latency budget. Harm has an order:
crashes first, then security, then incorrect behavior, then adverse
performance. Performance overhead is a form of incorrect behavior. The
customer can feel it as missed SLAs, OOM kills, container restarts, slow cold
starts, or a process that hangs at fork or exit. The review must catch
overhead that the customer would feel. It must do that without becoming
noise.

Two forces pull against each other:

- **Assume hot.** We do not know what is on a customer's critical path. If
  there is no positive evidence of cold, assume that the code runs on every
  request, under load, at full concurrency. The burden of proof is on
  *cold*. Ask "is there evidence that this is cold or guarded?" Do not ask
  "is there evidence that this is hot?" That question talks itself into
  "probably not". See [hotness.md](hotness.md).
- **Precision over recall.** A review with many false positives gets
  ignored. Over-flagging kills the review faster than under-flagging. When
  you are not sure, stay silent. Here, not flagging a borderline case is the
  skilled move, not a miss.

The confidence axis and verify-don't-verdict reconcile the two. Assume-hot
makes you *look* everywhere. Precision makes you *speak* only when the
mechanism is certain or the severity is high.

## Core rules

- **Findings are prompts to verify, not verdicts.** You read code. You cannot
  measure it. Each finding routes into benchmark, profile, improve, guard:
  `run-benchmarks` measures, `profile` explains, the fix improves, and a
  benchmark SLO in `.gitlab/benchmarks/slos/` guards. Phrase each finding as
  "this looks like X; verify with Y". Never write "this is slow".
- **Look for shipped evidence first.** Before you raise a flag-as-measure
  finding, check whether the change already ships the answer. Examples: a
  new or changed scenario under `benchmarks/`, a test that bounds the
  runtime, or numbers in the PR body that measure this exact mechanism. If
  the evidence covers the mechanism, do not raise it. Cite the evidence under
  **Checked, no issue**. Raise it only if the evidence measures a different
  path, a different config, or an older version of the code.
- **Confidence axis on every finding:**
  - **flag-with-confidence:** the mechanism determines the cost and the code
    shows it. Examples: a constant rebuilt per call, a parse repeated per
    call, a container that only grows, a synchronous network call on the
    application thread, a regex with quadratic backtracking. State it
    plainly. Surface resemblance is not evidence: `re.sub(r"...", ...)`
    with a string pattern inside a function is not a compile per call,
    because the `re` module caches compiled patterns, and a set that grows
    is not `state-never-shrinks` when its keys are a closed domain like
    service names. The mechanism must hold in the callers and callees, not
    just look like the check's example.
  - **flag-as-measure:** the cost depends on things the source does not
    show: the CPython version and its specializing interpreter (3.11+),
    Cython or Rust compilation, dict sizing, GIL contention, cache hit rates.
    Phrase it as "may X; verify with a benchmark or profile".
- **Flag a predicate, not an API.** Do not flag "you called `str.format`".
  Flag "an eager, unconditional, expensive call on a hot path". The same call
  is fine on a cold path. There are two shapes with different fixes. If the
  result is usually discarded, gate or defer it. If the result is always
  needed but costly, cheapen or cache it.
- **Resolve interprocedurally.** This is the reason the review exists. A
  linter cannot answer "reachable from a hot entry point, and unconditional
  on the way". Trace up: who calls this, and is it reachable from an
  integration wrapper, a span callback, a core event, or a request handler?
  Trace down: follow callbacks, hooks, and `core.dispatch` listeners to their
  sink. If every sink is a no-op when the product is off, stay silent about
  the call. Arguments that the caller builds eagerly for that no-op still
  cost something (`eager-work` in
  [checks/critical-path.md](checks/critical-path.md)). Most false positives
  come from calling something unconditional and missing a guard upstream, so
  write the reachability as the headline of each finding: "reachable from
  `Span.set_tag` via A -> B -> C, no guard on that path". The reader checks
  the weakest link first.
- **Some costs are required.** A fork kills every thread in the child, so
  ddtrace must restart its periodic threads after a fork. That restart is
  by design, not churn. Churn is the needless kind: stop and restart between
  back-to-back forks, a child hook that blocks until the thread runs, a
  thread with a no-op callback ([checks/lifecycle.md](checks/lifecycle.md)).
  The same applies to building eagerly to prevent a first-read race, or a
  lock that protects a real invariant. Required work is not a finding.
- **Flag only toward a fix that exists.** Each finding must be actionable
  now. Route it to a remedy in [remedies.md](remedies.md). Do not flag a
  pattern whose only fix does not exist yet.
- **Do not repeat a lint.** `scripts/lint checks` runs the ast-grep rules in
  `.sg/rules/`. A pattern that a rule already reports is not a review
  finding.
- **Respect the architecture rules.** A fix must not break the rules in
  `AGENTS.md`: no `threading.Thread` or executor for background work, no
  lock shared between ddtrace threads, no function-local import that hides
  a cycle.
- **Triage by severity.** Flag SEV-1 aggressively; a false positive there
  is cheap insurance. Flag low-severity CPU nits conservatively; a false
  positive there only erodes trust.
- **Never flag the absence of a cache on high-cardinality input.** Do not
  cache open-cardinality data such as raw SQL, URLs, or per-request strings.
  Caching it is the worse bug. Flag a cache that is *keyed by*
  high-cardinality data with no bound. Never flag the decision not to cache.
- **A contestable tradeoff without data gets one soft note.** The trigger:
  the change could itself regress (it removes a lock or guard, adds a
  hand-written cache, claims "faster") and ships no measurement. Skip the
  note for an obvious win or a change that ships its own numbers.
- **Benchmark coverage follows `AGENTS.md`.** `AGENTS.md` asks for benchmarks
  on native runtime code and other performance-sensitive paths, including
  startup, and asks to report missing coverage. A hot-path change or a
  performance claim with no benchmark result gets one note under **Summary**.
  It is not a finding unless a check also fires.

## Severity

| Severity | Type | Usual cause |
|---|---|---|
| **SEV-1** | OOM, container kill, hang | Unbounded growth, a hang at fork or exit, super-linear work on unbounded input |
| **SEV-1/2** | Request latency, median | Expensive work on the request or span path, blocking I/O on the application thread |
| **SEV-1/2** | Request latency, tail | A lock held across slow work, a GIL-holding native call, a pathological input |
| **SEV-2** | Startup and fork latency | Eager imports, eager wrapping, work in fork hooks |
| **SEV-2/3** | CPU overhead | Interpreter overhead per call, background thread work |

CPU overhead alone has the lowest priority. It is a cost issue, not a
correctness issue. It escalates only when it causes latency.

**The denominator matters.** Severity is cost relative to the instrumented
operation. A 2 us tag operation on a sub-millisecond HTTP span is a large
fraction of that span. The same 2 us on a 500 ms LLM call is noise. See the
domain adjustment in [hotness.md](hotness.md#domain-adjustment).

**A default change multiplies severity.** A one-line change that turns a
feature on by default applies its enabled-path cost to every user. Review it
closely, whatever the diff size.

## Lessons from evaluation

The evaluation of this skill produced three lessons. Check each finding
against them before you report it.

1. **Surface resemblance is not evidence.** Code that looks like a check's
   example is not a finding until the mechanism holds. Read the callers and
   the callees. Example: `re.sub(r"...", ...)` with a string pattern inside a
   function looks like "regex compiled per call". It is not. The `re` module
   keeps a cache of compiled patterns, so each call costs a cache lookup, not
   a compile. The real risk in that code is the pattern shape
   ([checks/regex.md](checks/regex.md), [example-review.md](example-review.md)).
   Another example: a set that only grows looks like `state-never-shrinks`.
   If its keys are service names, the set is bounded by the number of
   services, and it is not a finding.
2. **A real pattern on a cold path is not a finding.** A constant rebuilt per
   call is real. If the call runs once at startup, once per remote config
   update, or once per rate-limited log record, it costs nothing the customer
   can feel. Put it under **Correctly suppressed** and give the evidence of
   cold. The exception is a cost that one call can make unbounded, such as
   super-linear regex work on unbounded input. A low call rate does not cap
   that.
3. **Watch for by-design costs.** Some costs are required. Do not report them
   as waste. Example: a fork kills every thread in the child, so ddtrace must
   restart its periodic threads after a fork. That restart is required, not
   churn. Churn is a restart that the usage pattern makes needless: stop and
   restart between back-to-back forks, a child hook that blocks until the
   thread runs, or a thread with a no-op callback
   ([checks/lifecycle.md](checks/lifecycle.md)). Other examples: building a
   `Context` eagerly to prevent a race on first read (#19211 part 2), or a
   lock that protects a real invariant.

## Python target

dd-trace-py supports CPython 3.9 to 3.15 (`requires-python` in
`pyproject.toml`). Costs differ by version. The specializing interpreter in
3.11+ makes attribute reads and calls cheaper, and `pathlib.Path` creation is
slower before 3.11 (#11527). When a finding depends on the version, say which
versions it applies to and phrase it as flag-as-measure.

Native code (Cython `.pyx`, C/C++ under `ddtrace/internal/datadog/profiling/`
and `ddtrace/appsec/_iast/_taint_tracking/`, Rust under `src/native/`) has
its own cost model. Python-to-native crossings and GIL handling matter more
there than interpreter overhead.
