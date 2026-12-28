# Exception profiling can stop permanently in a forked child

**Status:** reproduced on `a3d978606b` (Python 3.12, Linux arm64). Candidate fix tested, not committed.
**Affects:** Python 3.12+, where exception profiling is on by default. The code dates from #16567 (`37f30b3c27`), first released in v4.7.0.

## Summary

If a process forks while another thread is inside the exception profiler's callback, the child never samples an exception again. Nothing is logged. Stopping and restarting the collector in the child does not help. The parent is not affected.

## Cause

`_on_exception` in `ddtrace/profiling/collector/_exception.pyx` uses a process-wide flag, `_collecting`, to avoid calling itself recursively:

```python
if _collecting:
    return
_collecting = True
try:
    ...
finally:
    _collecting = False
```

The callback runs some Python code, so another thread can take the GIL and fork in the middle of it. The child inherits `_collecting = True`, but the thread that would run the `finally` block does not exist there. Every later callback returns at the first check.

The module already has a fork hook, `_reset_telemetry_after_fork`, but it resets only the telemetry counters. `ExceptionCollector` does not reset the flag on start or stop either.

## Impact

- Affected children report no exception samples for the rest of their life. Their telemetry also shows 0 exceptions seen, so it looks like an application that raises none.
- Children that fork again pass the stuck flag on.
- It needs a multi-threaded parent that raises exceptions while it forks. A user-defined `__str__` is not required, but a slow one makes it much more likely when `collect_message` is on.
- uWSGI workers forked without the Python fork hooks are a separate case: exception profiling is off there on purpose.

## Evidence

**Deterministic:** one thread is held inside `__str__` during the fork (`collect_message=True`, sampling interval 1). Each process then raises 50 exceptions.

| Process | Sampled before the fix | Sampled with the fix |
|---|---|---|
| Child, callback idle at fork | 50 | 50 |
| Child, fork during the callback | **0** | 50 |
| Parent, afterwards | 50 | 50 |

**Stress:** `collect_message=False` (the default). Two threads raise exceptions in a loop while the main thread forks repeatedly for up to 20 s. A child counts as dead if it sees none of the 20 exceptions it raises.

| Sampling interval | Dead children before the fix | Dead children with the fix |
|---|---|---|
| 100 (default) | 9 of 176 | 0 of 164 |
| 1 | 66 of 245 | 0 of 273 |

Restarting the collector recovered none of the 75 dead children. These rates come from a worst-case load. They show that the bug happens with default settings, not how often it happens in production.

## Proposed fix

Reset the flag in the existing fork hook, and rename the hook, since it would no longer reset only telemetry:

```diff
 @forksafe.register
-def _reset_telemetry_after_fork():
-    global _telemetry_events_seen, _telemetry_events_sampled
+def _reset_after_fork():
+    global _telemetry_events_seen, _telemetry_events_sampled, _collecting
     _telemetry_events_seen = 0
     _telemetry_events_sampled = 0
+    # The thread that held the guard at fork does not exist in the child, so nothing else would release it.
+    _collecting = False
```

The tested build had the reset but not the rename.

**Edge case:** if the callback itself forks (a `__str__` that calls `os.fork`), the child is still inside the callback when the hook clears the guard. An exception raised before that callback returns could then be sampled from within it. The `finally` block still leaves the flag cleared. This case was not tested.

## Before merging

- Add the deterministic reproduction as a regression test in `tests/profiling/collector/test_exception.py`. The file has no test that forks today.
- Add a release note.
- Run the profiling test suites. They have not been run with this change.

## Reproduction

```python
import os
import threading

from ddtrace.internal.datadog.profiling import ddup

ddup.config(env="t", service="t", version="t", output_filename="/tmp/exc_fork")
ddup.start()

from ddtrace.profiling.collector import _exception as ex

inside, go = threading.Event(), threading.Event()


class Slow(Exception):
    def __str__(self):
        inside.set()
        go.wait(10)
        return "slow"


def raise_slow():
    try:
        raise Slow()
    except Slow:
        pass


collector = ex.ExceptionCollector(sampling_interval=1, collect_message=True)
collector.start()
thread = threading.Thread(target=raise_slow)
thread.start()
assert inside.wait(10)

pid = os.fork()
if pid == 0:
    for _ in range(50):
        try:
            raise ValueError("x")
        except ValueError:
            pass
    seen, sampled = ex._get_and_reset_exception_telemetry()
    print("child: seen", seen, "sampled", sampled, flush=True)  # 0 and 0 with the bug
    os._exit(0)

os.waitpid(pid, 0)
go.set()
thread.join()
collector.stop()
```
