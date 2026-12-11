"""Builders for synthetic pyperf result files."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
import json
from pathlib import Path
import random
from typing import Any
from typing import Optional


ENVIRONMENT = {
    "aslr": "Full randomization",
    "cpu_config": "idle:none",
    "cpu_count": 4,
    "hostname": "bench-host",
    "platform": "Linux-6.8.0-aarch64-with-glibc2.36",
    "python_implementation": "cpython",
    "python_version": "3.12.10 (64-bit)",
    "timer": "clock_gettime(CLOCK_MONOTONIC), resolution: 1.00 ns",
}

START = datetime(2026, 11, 25, 20, 0, 0)


def process_values(
    center: float,
    processes: int = 20,
    values_per_process: int = 3,
    noise: float = 0.005,
    seed: int = 0,
) -> list[list[float]]:
    """Values for each worker process, with independent per-process and per-value noise."""
    rng = random.Random(seed)
    out = []
    for _ in range(processes):
        process_center = center * (1 + rng.gauss(0, noise))
        out.append([process_center * (1 + rng.gauss(0, noise / 4)) for _ in range(values_per_process)])
    return out


def pyperf_document(
    per_process: list[list[float]],
    name: str = "bench-config",
    environment: Optional[dict[str, Any]] = None,
    gap_s: float = 1.0,
    gaps: Optional[dict[int, float]] = None,
    unseen: Optional[dict[int, float]] = None,
    load: float = 1.0,
) -> dict[str, Any]:
    """Build a pyperf result document.

    gaps overrides the wall-clock gap before a given worker (by position among measured workers);
    unseen adds wall-clock time before a worker that uptime does not advance by, like a VM suspend.
    """
    gaps, unseen = gaps or {}, unseen or {}
    runs: list[dict[str, Any]] = [
        {"metadata": {"calibrate_loops": 1024, "date": START.isoformat(sep=" "), "uptime": 1000.0}, "warmups": []}
    ]
    wall = START
    uptime = 1000.0
    for position, values in enumerate(per_process):
        gap = gaps.get(position, gap_s)
        wall += timedelta(seconds=gap + unseen.get(position, 0.0))
        uptime += gap
        runs.append(
            {
                "metadata": {
                    "date": wall.isoformat(sep=" "),
                    "uptime": uptime,
                    "duration": 0.5,
                    "load_avg_1min": load,
                },
                "values": values,
                "warmups": [[1, values[0]]],
            }
        )
    metadata = dict(ENVIRONMENT if environment is None else environment, name=name, loops=1024, unit="second")
    return {"benchmarks": [{"runs": runs}], "metadata": metadata, "version": "1.0"}


def write(path: Path, document: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))
    return path
