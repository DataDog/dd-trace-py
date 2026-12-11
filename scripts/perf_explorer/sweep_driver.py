"""Measure several workload specs on one or two builds, interleaved, inside the benchmark container.

Each round runs every (build, spec) pair once, in a fresh random order, as its own worker process,
so slow drift in the machine spreads evenly over specs and builds. Each worker process also gets a
random amount of environment padding, so its memory layout differs from run to run. Loop counts are
calibrated once per spec, on the first build, and shared, so both builds time the same work. Volume
is measured once per pair, untimed; memory in the first --memory-rounds rounds, for traced specs
without writer encoding only.

Prints one JSON object: per "<build>:<spec path>", the per-process mean seconds per loop, the
volume and the memory samples.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import random
import statistics
import subprocess  # nosec B404 - runs the worker
import sys
from typing import Any
from typing import Sequence


WORKER = str(Path(__file__).with_name("worker.py"))
PAD_VARIABLE = "PERF_EXPLORER_LAYOUT_PAD"


def _worker(python: str, mode: str, spec: str, extra: Sequence[str], timeout: float, pad: int = 0) -> dict[str, Any]:
    cmd = [python, "-I", WORKER, mode, "--spec", spec, *extra]
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", PAD_VARIABLE: "x" * pad}
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)  # nosec B603
    if result.returncode != 0:
        raise RuntimeError(f"worker failed ({mode}, {spec}):\n{result.stderr[-3000:]}")
    parsed: dict[str, Any] = json.loads(result.stdout.strip().splitlines()[-1])
    return parsed


def _measures_memory(spec_path: str) -> bool:
    spec = json.loads(Path(spec_path).read_text())
    return bool(spec["tracing"] and spec["writer_encoding"] == "none")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--python", required=True, nargs="+", help="<build>=<python path>, one per build")
    parser.add_argument("--specs", required=True, nargs="+", help="spec JSON files")
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--values", type=int, default=3)
    parser.add_argument("--warmups", type=int, default=1)
    parser.add_argument("--min-time", type=float, default=0.05)
    parser.add_argument("--memory-rounds", type=int, default=3)
    parser.add_argument("--memory-repeat", type=int, default=20)
    parser.add_argument("--max-pad", type=int, default=4096, help="maximum environment padding in bytes")
    parser.add_argument("--order-seed", type=int, default=0)
    parser.add_argument("--timeout", type=float, default=600)
    args = parser.parse_args()

    pythons = dict(p.split("=", 1) for p in args.python)
    first = next(iter(pythons.values()))
    timeout = args.timeout
    loops = {
        s: _worker(first, "calibrate", s, ["--min-time", str(args.min_time)], timeout)["loops"] for s in args.specs
    }
    pairs = [(build, spec) for build in pythons for spec in args.specs]
    results: dict[str, dict[str, Any]] = {
        f"{b}:{s}": {
            "loops": loops[s],
            "process_means": [],
            "memory": [],
            "volume": _worker(pythons[b], "volume", s, [], timeout)["volume"],
        }
        for b, s in pairs
    }
    memory = {s: _measures_memory(s) for s in args.specs}
    rng = random.Random(args.order_seed)  # nosec B311 - reproducible ordering, not security
    pad_rng = random.Random(args.order_seed + 1)  # nosec B311
    for round_index in range(args.rounds):
        order = list(pairs)
        rng.shuffle(order)
        for b, s in order:
            run = ["--loops", str(loops[s]), "--values", str(args.values), "--warmups", str(args.warmups)]
            out = _worker(pythons[b], "run", s, run, timeout, pad=pad_rng.randint(0, args.max_pad))
            results[f"{b}:{s}"]["process_means"].append(statistics.fmean(out["values"]))
            if memory[s] and round_index < args.memory_rounds:
                held = _worker(pythons[b], "memory", s, ["--repeat", str(args.memory_repeat)], timeout)
                results[f"{b}:{s}"]["memory"].append(held["memory"])
    print(json.dumps({"specs": results}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
