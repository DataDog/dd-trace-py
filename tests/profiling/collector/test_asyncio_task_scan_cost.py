"""Per-sample cost of the asyncio task scan.

Each scenario runs in its own interpreter and reports the stack sampler's average capture CPU time per sampling
cycle. The tests compare scenarios with the same number of tasks, so they do not depend on the speed of the machine.
"""

import json
import os
from pathlib import Path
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
DURATION_S = 1.0


async def wait_for(awaitable):
    await awaitable


async def nest(depth, future):
    if depth == 0:
        await future
    else:
        await nest(depth - 1, future)


def suspend_tasks_on_other_loop():
    # The tasks stay pending on a loop that no thread runs, so they are only found through the task sources
    # shared by every event loop.
    other_loop = asyncio.new_event_loop()
    future = other_loop.create_future()
    tasks = [other_loop.create_task(nest(OTHER_LOOP_COROUTINE_DEPTH, future)) for _ in range(N_TASKS)]
    other_loop.run_until_complete(asyncio.sleep(0))
    return other_loop, tasks


async def main():
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    tasks = []
    if scenario == "own_loop_independent":
        tasks = [loop.create_task(wait_for(future)) for _ in range(N_TASKS)]
    elif scenario == "own_loop_chain":
        # Task i awaits task i + 1. The last task awaits a future.
        awaitables = [None] * N_TASKS

        async def wait_for_next(i):
            await awaitables[i]

        tasks = [loop.create_task(wait_for_next(i)) for i in range(N_TASKS)]
        for i in range(N_TASKS - 1):
            awaitables[i] = tasks[i + 1]
        awaitables[-1] = future
    await asyncio.sleep(DURATION_S)
    return tasks


kept_alive = None
if scenario == "other_loop_deep":
    kept_alive = suspend_tasks_on_other_loop()

p = profiler.Profiler()
p.start()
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


def _capture_us_per_cycle(scenario: str, tmp_path: Path) -> float:
    env = dict(os.environ)
    env.update(
        DD_PROFILING_OUTPUT_PPROF=str(tmp_path / scenario),
        DD_PROFILING_UPLOAD_INTERVAL="1",
        # Keep the sampling interval fixed so that every scenario samples the same way.
        _DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED="false",
    )
    # The pending tasks the scenario leaves behind are reported on stderr at exit, so show stderr only on failure.
    result = subprocess.run([sys.executable, "-c", _SCENARIO_SCRIPT, scenario], env=env, capture_output=True)
    assert result.returncode == 0, result.stderr.decode()
    return float(json.loads(result.stdout.decode().strip().splitlines()[-1])["capture_us_per_cycle"])


def test_asyncio_task_scan_cost_independent_of_waiter_chains_and_other_loops(tmp_path: Path) -> None:
    # Each task of a chain of tasks awaiting each other is snapshotted once per sample, as are tasks awaiting a
    # future. Tasks of a loop that the sampled thread does not run are skipped before their coroutine chain is walked,
    # so the depth of that chain does not add to the cost of a sample.
    independent = _capture_us_per_cycle("own_loop_independent", tmp_path)
    chain = _capture_us_per_cycle("own_loop_chain", tmp_path)
    other_loop_deep = _capture_us_per_cycle("other_loop_deep", tmp_path)
    assert chain < 3 * independent, ("waiter chain", chain, independent)
    assert other_loop_deep < 3 * independent, ("other loop", other_loop_deep, independent)
