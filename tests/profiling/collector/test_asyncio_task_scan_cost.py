"""Per-sample cost of the asyncio task scan.

Each scenario runs in its own interpreter and reports the stack sampler's average capture CPU time per sampling
cycle. The tests compare scenarios with the same number of tasks, so they do not depend on the speed of the machine.
"""

import json
import os
import subprocess
import sys


_SCENARIO_SCRIPT = r"""
import asyncio
import json
import os
import sys

from ddtrace.profiling import profiler
from tests.profiling.collector import pprof_utils

scenario = sys.argv[1]
N_TASKS = 200
OTHER_LOOP_COROUTINE_DEPTH = 100
DURATION_S = 3.0


async def wait_for(awaitable):
    await awaitable


async def nest(depth, future):
    if depth == 0:
        await future
    else:
        await nest(depth - 1, future)


def suspend_tasks_on_other_loop(depth):
    # The tasks stay pending on a loop that no thread runs, so they are only found through the task sources
    # shared by every event loop.
    other_loop = asyncio.new_event_loop()
    future = other_loop.create_future()
    tasks = [other_loop.create_task(nest(depth, future)) for _ in range(N_TASKS)]
    other_loop.run_until_complete(asyncio.sleep(0))
    return other_loop, tasks


async def main():
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    tasks = []
    if scenario == "own_loop_independent":
        tasks = [loop.create_task(wait_for(future)) for _ in range(N_TASKS)]
    elif scenario in ("own_loop_chain", "own_loop_cycle"):
        # Task i awaits task i + 1. The last task awaits a future, or the first task for a cycle.
        awaitables = [None] * N_TASKS

        async def wait_for_next(i):
            await awaitables[i]

        tasks = [loop.create_task(wait_for_next(i)) for i in range(N_TASKS)]
        for i in range(N_TASKS - 1):
            awaitables[i] = tasks[i + 1]
        awaitables[-1] = tasks[0] if scenario == "own_loop_cycle" else future
    await asyncio.sleep(DURATION_S)
    return tasks


kept_alive = None
if scenario == "other_loop_shallow":
    kept_alive = suspend_tasks_on_other_loop(0)
elif scenario == "other_loop_deep":
    kept_alive = suspend_tasks_on_other_loop(OTHER_LOOP_COROUTINE_DEPTH)

p = profiler.Profiler()
p.start()
# Leave the tasks pending: cancelling a cycle of tasks awaiting each other recurses without end.
loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)
pending = loop.run_until_complete(main())
p.stop()

capture_us = 0
cycles = 0
for f in pprof_utils.get_internal_metadata_files(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid())):
    with open(f) as fp:
        metadata = json.load(fp)
    capture_us += metadata["sample_capture_cpu_time_us"]
    cycles += metadata["sampling_event_count"]
assert cycles > 0
print(json.dumps({"capture_us_per_cycle": capture_us / cycles}))
"""


def _capture_us_per_cycle(scenario: str) -> float:
    env = dict(os.environ)
    env.update(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_asyncio_task_scan_cost_" + scenario,
        DD_PROFILING_UPLOAD_INTERVAL="1",
        # Keep the sampling interval fixed so that every scenario samples the same way.
        _DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED="false",
    )
    # The pending tasks the scenario leaves behind are reported on stderr at exit, so show stderr only on failure.
    result = subprocess.run([sys.executable, "-c", _SCENARIO_SCRIPT, scenario], env=env, capture_output=True)
    assert result.returncode == 0, result.stderr.decode()
    return float(json.loads(result.stdout.decode().strip().splitlines()[-1])["capture_us_per_cycle"])


def test_asyncio_task_waiter_chain_cost_is_linear() -> None:
    # Each task of a chain, or of a cycle, of tasks awaiting each other is snapshotted once per sample, as are tasks
    # awaiting a future.
    independent = _capture_us_per_cycle("own_loop_independent")
    chain = _capture_us_per_cycle("own_loop_chain")
    cycle = _capture_us_per_cycle("own_loop_cycle")
    assert chain < 3 * independent, (chain, independent)
    assert cycle < 3 * independent, (cycle, independent)


def test_asyncio_tasks_of_other_loop_coroutines_not_walked() -> None:
    # Tasks of a loop that the sampled thread does not run are skipped before their coroutine chain is walked, so
    # the depth of that chain does not change the cost of a sample.
    shallow = _capture_us_per_cycle("other_loop_shallow")
    deep = _capture_us_per_cycle("other_loop_deep")
    assert deep < 3 * shallow, (deep, shallow)
