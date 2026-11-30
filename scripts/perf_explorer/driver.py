"""Run one baseline/candidate comparison inside the benchmark container.

Worker processes for the two sides run in interleaved pairs, and a seeded coin decides which side
goes first in each pair. In earlier runs the whole baseline ran before the whole candidate, and
drift between the two halves of a run caused false alarms in unchanged-code comparisons; with
interleaving, drift lands on both sides equally.

Each worker process also gets a random amount of environment padding. Process layout (argv and
environment size, and so stack alignment) shifted encoder timings by 1-3% between two installs of
one wheel; randomizing it per process turns that bias into noise the oracle already accounts for.

Both sides use the same loop count, so their values are directly comparable. Each side is
calibrated and the smaller count is used: a large regression then makes the measurement no slower,
where calibrating on the baseline alone once made a 14x slower candidate take 95 s per measurement.
Writes baseline.json and candidate.json in the pyperf result format that the oracle reads.
Self-contained: uses only the standard library.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import os
from pathlib import Path
import platform
import random
import socket
import subprocess  # nosec B404
import sys
from typing import Any
from typing import Optional


WORKER = str(Path(__file__).with_name("worker.py"))
SIDES = ("baseline", "candidate")


PAD_VARIABLE = "PERF_EXPLORER_LAYOUT_PAD"


def _worker(
    python: str, mode: str, args: argparse.Namespace, extra: Sequence[str] = (), pad: int = 0
) -> dict[str, Any]:
    cmd = [python, "-I", WORKER, mode, "--target", args.target, "--spec", args.spec, *extra]
    env = dict(os.environ)
    env[PAD_VARIABLE] = "x" * pad
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=args.timeout, env=env)  # nosec B603
    if result.returncode != 0:
        raise RuntimeError(f"worker failed ({python}, {mode}):\n{result.stderr[-3000:]}")
    parsed: dict[str, Any] = json.loads(result.stdout.strip().splitlines()[-1])
    return parsed


def _aslr() -> str:
    try:
        value = Path("/proc/sys/kernel/randomize_va_space").read_text().strip()
    except OSError:
        return "unknown"
    return {"0": "No randomization", "1": "Conservative randomization", "2": "Full randomization"}.get(value, value)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", required=True)
    parser.add_argument("--spec", required=True)
    parser.add_argument("--baseline-python", required=True)
    parser.add_argument("--candidate-python", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--processes", type=int, default=20)
    parser.add_argument("--values", type=int, default=3)
    parser.add_argument("--warmups", type=int, default=1)
    parser.add_argument("--min-time", type=float, default=0.05)
    parser.add_argument("--order-seed", type=int, default=0)
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--max-pad", type=int, default=4096, help="maximum environment padding in bytes; 0 disables")
    args = parser.parse_args()

    pythons = {"baseline": args.baseline_python, "candidate": args.candidate_python}
    calibration = ["--min-time", str(args.min_time)]
    loops = min(_worker(pythons[side], "calibrate", args, calibration)["loops"] for side in SIDES)
    run_args = ["--loops", str(loops), "--values", str(args.values), "--warmups", str(args.warmups)]

    # Seeded for reproducible ordering and padding, not for security.
    rng = random.Random(args.order_seed)  # nosec B311
    pad_rng = random.Random(args.order_seed + 1)  # nosec B311
    runs: dict[str, list[dict[str, Any]]] = {side: [] for side in SIDES}
    environments: dict[str, Optional[dict[str, Any]]] = {side: None for side in SIDES}
    order_log = []
    for _ in range(args.processes):
        order = list(SIDES) if rng.random() < 0.5 else list(reversed(SIDES))
        order_log.append(order[0][0])
        for side in order:
            pad = pad_rng.randint(0, args.max_pad) if args.max_pad else 0
            out = _worker(pythons[side], "run", args, run_args, pad=pad)
            out["metadata"]["layout_pad"] = pad
            environments[side] = environments[side] or out["environment"]
            runs[side].append({"metadata": out["metadata"], "values": out["values"], "warmups": []})

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    for side in SIDES:
        env = environments[side]
        if env is None:
            raise RuntimeError(f"no worker output recorded for {side}")
        document = {
            "version": "1.0",
            "metadata": {
                "name": args.name,
                "unit": "second",
                "loops": loops,
                "aslr": _aslr(),
                "cpu_config": "unknown",
                "cpu_count": os.cpu_count(),
                "hostname": socket.gethostname(),
                "platform": env["platform"],
                "python_implementation": env["python_implementation"],
                "python_version": env["python_version"],
                "timer": "time.perf_counter",
                "explorer_driver": {"order": "".join(order_log), "driver_python": platform.python_version()},
                "explorer_environment": env,
            },
            "benchmarks": [{"runs": runs[side]}],
        }
        (out_dir / f"{side}.json").write_text(json.dumps(document))
    print(json.dumps({"loops": loops, "order": "".join(order_log)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
