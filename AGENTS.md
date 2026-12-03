# AGENTS.md — dd-trace-py

Repository instructions for coding assistants. Tool-specific entry points refer here.
Paths below are relative to the repository root.

## Development constraints

- Use the `run-tests` skill and `scripts/run-tests`; never run pytest directly.
  Discover environments with `scripts/run-tests --list <changed-files>` and use the returned hashes.
- Use the `lint` skill and `scripts/lint` for formatting and checks; never invoke raw lint tools.
  Format edited code, run relevant tests, and run `scripts/lint checks` before committing.
- Preserve public API compatibility. Never commit secrets. Remove accidental debugging output.
- Investigate source, tests, and supplied context before asking questions. Ask when unresolved
  business intent or an architectural decision would materially change the implementation.
- Do not remove TODO/NOTE comments without explicit human instruction; update them when related code changes.
- Benchmark changes to native runtime code and other performance-sensitive paths, including
  startup. Documentation, comments, and test-only edits do not require runtime benchmarks.
  Report missing benchmark coverage.
- Update documentation when changing APIs, configuration, or contributor workflows.
  When modifying integrations, review the relevant integration skills and update references that
  describe changed patterns.
- Before committing a change that touches threads, locks, fork hooks, services, writers,
  remote config callbacks, module layout or cross-package imports, run the
  `architecture-review` skill on the diff and fix what it reports.

## Architectural constraints

These hold for all new code. `docs/contributing-architecture.rst` has the full rules (`FS-*`,
`LA-*`) with the reasons behind them; design against them from the start. The
`architecture-review` skill checks a diff against them.

Fork safety and background threads:

- Register fork hooks with `ddtrace.internal.forksafe`, never `os.register_at_fork`. Native
  extensions may instead reset self-contained native state from a `pthread_atfork` handler;
  see FS-1 in `docs/contributing-architecture.rst`. Hooks are fast; after-in-child hooks
  recreate process-local state and never flush or do I/O.
- Run background work on `periodic.PeriodicService`, `threads.Thread` or `periodic.Timer`,
  never on `threading.Thread`, `threading.Timer` or executors. Recreate locks in the child
  rather than releasing inherited ones. Locks taken from weakref/finalizer callbacks are
  `RLock`s.
- Code on application threads acting for the application uses what the application uses,
  gevent-patched or not (`threads.current_thread()`, `threads.Event()`, `threads.local()`).
  Internal ddtrace usage, including anything a ddtrace thread also touches, takes ddtrace's own
  unpatched primitives (`threads.Lock`, `RLock`, `SimpleQueue`, `original_Event`,
  `original_local`, or the `forksafe` equivalents).
- ddtrace threads never synchronize with each other (except remote config toggling products
  and the fork machinery), never fork, and bound every blocking call in their targets with a
  timeout. Application threads never wait on a ddtrace thread outside explicit shutdown;
  `awake()` stays non-blocking.
- Start threads from the product lifecycle, not lazily on first use from an application
  thread. A disabled product's threads go dormant instead of stopping and restarting.
- Code on ddtrace threads does not import `threading`, `uuid`, `subprocess`, `queue`,
  `importlib.metadata` or similar stdlib modules inside functions (module cloning); use the
  `ddtrace.internal.threads` re-exports and `ddtrace.internal.native.uuid4()`.

Layering and imports:

- Dependencies point from products to shared code: `ddtrace/internal` does not import
  products, `ddtrace/contrib` imports no product other than tracing, and products do not import
  each other, except as listed in `scripts/import-analysis/layers.json`. Contrib may import the tracer; tracing never imports
  contrib (the detector does not catch this one). Invert dependencies with a `Protocol`,
  callback or core event registered by the product.
- Do not hide circular imports or layering violations with function-local imports or
  type-checking guards. Fix ownership or dependency direction. Preserve deliberate lazy imports
  for startup cost or gevent compatibility when they are unrelated to a cycle.
- Shared infrastructure contains no product-specific branches, names or cleanup; the consumer
  overrides its own hook. Contrib integrations reach products other than tracing only through
  core events.
- Classify new top-level modules in `layers.json`. New zone exceptions need a stated
  architectural reason for human review.

## Modularity and ownership

Fix a concern in the layer that owns it. Before adding coordination between components,
ask: **what owns this concern, and why doesn't it handle it itself?** Preserve modularity
even when a local workaround looks reasonable or existing code already crosses the boundary.

Pause and reassess the design when:

- A callback reaches into another component's internals or private attributes.
- Component A must be notified about a change to state or resources owned by component B.
- The same repair must be repeated for each product consuming a shared component.
- Safety depends on callers knowing which other component's lock must not be held.
- Review keeps uncovering lost state, missed consumers, ordering dependencies, or hooks
  that undo each other's work, and each finding requires another local patch.

These are cues to investigate ownership, not blanket bans on callbacks, lifecycle hooks,
or documenting lock invariants. Before extending a workaround, compare it with fixing or
refactoring the owning layer. Prefer a shared lifecycle guarantee over requiring every
consumer to repair itself. If the root cause is in a dependency such as libdatadog,
investigate and pursue the fix there; do not treat this repository's boundary as the
architectural boundary. Explain any required dependency change and any temporary workaround.

For example, recovery of a shared native runtime after file descriptors are closed should
be handled by the runtime, preserving its consumers' objects and queued work, rather than
by replacing it and registering a rebuild hook for every product. Likewise, an exporter
should return measurements to its caller so the caller can report them through telemetry's
public API, rather than making the exporter follow telemetry's private worker lifecycle.

Validate the failure that motivated the change, not just the new coordination mechanism.
Regression tests should fail without the fix and check observable recovery and state
preservation, including relevant fork, shutdown, and concurrency behavior. Passing tests
alone do not establish that the component boundaries are sound.

## Docstrings and Comments

Choose the style by **whether Sphinx renders the docstring**, not whether the symbol or module
is private. Check directives and member options in `docs/` when unsure; an underscore alone does
not establish that a docstring is unrendered. Integration `__init__.py` docstrings under
`ddtrace/contrib/internal/` are rendered through `docs/integrations.rst` despite their private path.

Rendered docstrings use reStructuredText, including parameter and exception fields when useful:

```python
def enable(self, flush_interval: float = 1.0) -> None:
    """Start the writer, flushing every ``flush_interval`` seconds.

    :param flush_interval: Seconds between flushes.
    :raises RuntimeError: If the writer is already running.
    """
```

Unrendered helpers (for example, `_flush()` when not included in the docs) and inline comments
use plain prose: write parameter names as-is, without rST emphasis or double backticks.
A short summary is usually enough; field lists are optional for unrendered docstrings.
Explain non-obvious invariants, not the next line of code. Do not add `AIDEV-*` anchors;
`scripts/check_no_new_aidev_anchors.py` enforces this.

## Task-specific guidance

Repository landmarks: tracing implementation is in `ddtrace/_trace/`, public tracing exports
in `ddtrace/trace/`, and startup in `ddtrace/bootstrap/`. Contrib patch modules live in
`ddtrace/contrib/internal/`; LLMObs extraction classes live in `ddtrace/llmobs/_integrations/`.

Shared event dispatch is in `ddtrace/internal/core/`; tracing subscribers are in
`ddtrace/_trace/subscribers/`. Configuration lives in `ddtrace/internal/settings/`, Rust in
`src/native/`, and profiler code in `ddtrace/profiling/`, `ddtrace/internal/profiling/`, and
`ddtrace/internal/datadog/profiling/`.

Use a skill when available; otherwise read its `SKILL.md` and follow its commands.
Shared skills live at `.agents/skills/<name>/SKILL.md` and are discovered directly by Codex,
Cursor, OpenCode, and Pi. `.claude/skills` is a compatibility symlink to `.agents/skills`.
Add and edit skills in `.agents/skills` so every harness uses the same files. Read the relevant
sections and references for the task, rather than loading every guide. Source code defines
current signatures and defaults.

| Task | Skill or reference |
|------|--------------------|
| Test selection, execution, environment rebuilds | `run-tests`; `docs/contributing-testing.rst` |
| Formatting, typing, quality checks | `lint`; `scripts/lint --help` |
| PR release-note decision | `releasenote`; `docs/releasenotes.rst` |
| New or renamed configuration | `add-new-configuration` |
| Contrib integration changes | `apm-integrations`; `.cursor/rules/isolated-responsibility.mdc` |
| LLMObs integration changes | `llmobs-integrations`; also `apm-integrations` when changing contrib plumbing |
| Added/moved modules or new import cycles | `circular-import-analysis` |
| Architectural dependency direction | `dependency-direction-analysis` |
| Architectural review of a change or PR (fork safety, threads, layering) | `architecture-review`; `docs/contributing-architecture.rst` |
| Package-split API inventories | `package-split` |
| Pre-push or PR code review | `sdk-review` |
| CI failures or merge blockers | `review-ci` |
| Runtime performance | `run-benchmarks` |
| Profiling hot spots and optimization opportunities | `profile` |
| Profiler changes (`ddtrace/profiling/`, `ddtrace/internal/profiling/`, `ddtrace/internal/datadog/profiling/`) | `ddtrace/internal/datadog/profiling/docs/README.md` (`Architecture.md` for design; `Testing.md` for build, test, and CI checks; `Standalone.md` for `build_standalone.sh`) |
| Build-cache performance | `debug-build-times` |
| Native crash investigation | `analyze-crash` |
| CPython compatibility | `find-cpython-usage`, then `compare-cpython-versions` |
| AppSec / IAST | `.cursor/rules/appsec.mdc`; `.cursor/rules/iast.mdc` for IAST |
| AI Guard | `.cursor/rules/ai-guard.mdc` |
| C/C++/Rust/Cython changes | `.cursor/rules/native-code.mdc`; `docs/native-code-review.md` |
| Internal APIs, products, threading, fork hooks | Relevant sections of `ddtrace/internal/README.md`; `docs/contributing-architecture.rst` |
| Benchmark CI / SLO configuration | `.gitlab/benchmarks/README.md`, `.gitlab/benchmarks/microbenchmarks.md` |
| Build or installation failures | `docs/troubleshooting.rst` |

## Code Review Rules

Before pushing code or creating a pull request, you must run the [sdk-review](./.claude/skills/sdk-review/SKILL.md) skill on the committed changes unless the user specifically says not to. You must also do a standard self review (using the /review or /code-review skill if available). All other required publication checks still apply.

## Pull requests

Follow the Pull Request Requirements in `docs/contributing.rst` and use
`.github/PULL_REQUEST_TEMPLATE.md`. Titles follow Conventional Commits (`commitlint.config.js`).
Include validation, risks, and relevant issues. Before deciding or answering whether a release
note is needed, invoke `releasenote` (or read `.agents/skills/releasenote/SKILL.md` if skill
invocation is unavailable), including for internal-only refactors. Follow its decision workflow.
Whether a change is customer-facing is the user's decision: ask the user for the customer-facing
impact before choosing the commit type or deciding on a note. Propose a decision with evidence
(files changed, visible effect). Do not pick a commit type, or apply `changelog/no-changelog`, just
to make CI pass. `ci`, `test` and `docs` PRs need neither a note nor the label.

This repository is public. PR text, commits, and release notes must describe the change itself.
Keep internal discussions, other teams' tickets, backend/data-pipeline names, and open internal
questions out of public text. Linking the PR's own Jira ticket is fine.

Before mirroring a fork PR into credentialed CI, review its exact head SHA and be willing to merge
it pending final checks. Follow **Merging Pull Requests from Forks** in `docs/contributing.rst`
for the shadow PR, SHA verification, and cleanup. Never mirror partially reviewed code just to run CI.

## CI scripts

Automatic retries on `main` are infrastructure-only. Jobs needing retries on other branches must
extend `.gitlab/retry-policies.yml`; do not add job-level `retry:` or duplicate jobs by branch.
Manual retries are unaffected.

For `curl` calls in CI, use `--fail` and transient retries (`--retry 5 --retry-delay 2
--retry-connrefused`, or an explicit loop). Download to a file before extracting/executing;
never pipe retried downloads into `tar`/`sh` or merge stderr into captured responses.
Status-aware polling and best-effort lookups may use justified alternatives with visible failure handling.

For `gh` calls in GitLab CI, use `gh_retry` from `.gitlab/scripts/gh-retry.sh` unless a polling
loop already retries the call. Export `GH_TOKEN` instead of `gh auth login`, which calls the API.
