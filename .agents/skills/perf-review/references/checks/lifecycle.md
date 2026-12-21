# Thread and fork lifecycle

Check ID: `thread-fork-churn`. SEV-1 to SEV-3.

Load this file when the diff touches threads, `PeriodicService`,
`PeriodicThread`, fork hooks, or remote config subscribers. Read the fork
safety and thread rules in `AGENTS.md` and `docs/contributing-architecture.rst`
first. This check covers their cost. The `architecture-review` skill covers
their correctness.

## `thread-fork-churn`: thread and fork work the usage pattern makes needless

- **Pattern:** a background thread runs a no-op callback. One thread starts
  per product or per registration. Every fork pays a full thread stop and
  restart. An after-fork hook in the child blocks, joins, or waits for a
  thread to start. A ddtrace thread imports `threading` after module cloning.
- **Expensive when:**
  - The process forks often: pre-fork servers that recycle workers,
    `multiprocessing` pools, Celery prefork. The `fork_time` benchmark
    scenario measures this path.
  - Many products are on, and each one adds a thread.
  - The child hook runs before the application's first statement after
    `fork()`, so any wait there delays the child.
- **Confidence:** flag-with-confidence for a periodic callback that does
  nothing and for a child-side fork hook that blocks or does I/O.
  flag-as-measure for the cost of a restart.
- **Severity:** SEV-1 for a hang or a failed child start (#18636 reports
  intermittent `ForkException` and worker ping timeouts; #21184 part 1 hangs
  at exit on Python < 3.13). SEV-2 for fork latency. SEV-2/3 for the
  overhead of an extra thread.
- **Fix:** let a thread that already exists drive the work (#14288). Run one
  shared subscriber and dispatch to per-product callbacks (#16299). Coalesce
  restarts after back-to-back forks (#14163 adds `ThreadRestartTimer` in
  `ddtrace/internal/threads.py`). Make the child-side restart non-blocking
  (#18636). Tag wake-ups with a reason so a pre-fork stop does not look like
  a real wake-up (#16545). Use the `ddtrace.internal.threads` re-exports
  instead of importing `threading` on a ddtrace thread (#21184 part 1).
- **Not a finding:**
  - Restarting periodic threads after a fork. A fork leaves only the forking
    thread alive in the child, so the product must restart its threads
    there. That cost is by design. Flag only the needless part: a blocking
    restart, a restart between back-to-back forks, or a second hook that
    repeats the first (#21557).
  - A dormant thread. `AGENTS.md` says a disabled product's threads go
    dormant instead of stopping and restarting.
- **Example (#14288):** `MemoryCollector` inherited from
  `PeriodicCollector`. That started an extra thread with a no-op callback,
  though the main profiling thread already collected the memory snapshots.

```diff
-class MemoryCollector(collector.PeriodicCollector):
+class MemoryCollector:
-    _DEFAULT_INTERVAL = 0.5
     def __init__(self, ...):
-        super().__init__()
-        self._interval: float = _interval
...
-    def _start_service(self):
+    def start(self):
```
