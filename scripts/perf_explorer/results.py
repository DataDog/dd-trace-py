"""Load pyperf result files into per-process measurements.

pyperf runs a benchmark in many worker processes. Each worker records a few values that share
its warmup, memory layout and scheduling, so the worker process, not the individual value, is the
independent unit for statistics. This module keeps that grouping intact.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import statistics
from typing import Any
from typing import Optional
from typing import Union


# File-level metadata that must match between baseline and candidate for a comparison to be fair.
ENVIRONMENT_KEYS = (
    "aslr",
    "cpu_config",
    "cpu_count",
    "hostname",
    "platform",
    "python_implementation",
    "python_version",
    "timer",
)


@dataclass
class Process:
    """One pyperf worker process and the values it measured."""

    index: int
    values: list[float]
    date: Optional[datetime]
    uptime: Optional[float]
    duration: Optional[float]
    load_avg_1min: Optional[float]

    @property
    def mean(self) -> float:
        return statistics.mean(self.values)


@dataclass
class Result:
    """A parsed pyperf result file for one side of a comparison."""

    path: str
    sha256: str
    name: str
    unit: str
    loops: Optional[int]
    environment: dict[str, Any]
    processes: list[Process] = field(default_factory=list)
    calibration_runs: int = 0

    @property
    def values(self) -> list[float]:
        return [v for p in self.processes for v in p.values]

    @property
    def process_means(self) -> list[float]:
        return [p.mean for p in self.processes]


def _parse_date(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _float_or_none(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def load(path: Union[str, os.PathLike[str]]) -> Result:
    """Parse a pyperf result file.

    Raises ValueError when the file is not a single-benchmark pyperf result, because silently
    comparing the wrong data is worse than failing.
    """
    path = Path(path)
    raw = path.read_bytes()
    data = json.loads(raw)

    benchmarks = data.get("benchmarks")
    if not isinstance(benchmarks, list) or len(benchmarks) != 1:
        raise ValueError(f"{path}: expected exactly one benchmark, found {len(benchmarks or [])}")

    metadata = data.get("metadata", {})
    result = Result(
        path=str(path),
        sha256=hashlib.sha256(raw).hexdigest(),
        name=metadata.get("name", path.stem),
        unit=metadata.get("unit", "second"),
        loops=metadata.get("loops"),
        environment={k: metadata.get(k) for k in ENVIRONMENT_KEYS},
    )

    for index, run in enumerate(benchmarks[0].get("runs", [])):
        run_metadata = run.get("metadata", {})
        values = run.get("values")
        if not values:
            # Runs without values are pyperf's calibration runs; they hold warmups only.
            result.calibration_runs += 1
            continue
        result.processes.append(
            Process(
                index=index,
                values=[float(v) for v in values],
                date=_parse_date(run_metadata.get("date")),
                uptime=_float_or_none(run_metadata.get("uptime")),
                duration=_float_or_none(run_metadata.get("duration")),
                load_avg_1min=_float_or_none(run_metadata.get("load_avg_1min")),
            )
        )

    return result
