"""Read back what Datadog counted as ingested for a calibration run, from its estimated usage metrics.

A calibration run sends traces tagged with an environment of its own (calibrate.calibrate(env_tag=...)),
so their ingestion can be told apart from everything else in the organization. This module queries
the APM estimated usage metrics for that environment through the metrics query API.

The query runs inside a throwaway container started with `docker run --env-file`: the Docker CLI
reads the credentials file (DD_API_KEY, DD_APP_KEY, DD_SITE) and passes it into the container's
environment, so this module never reads it. The container prints only metric names, scopes, numbers
and HTTP status codes.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess  # nosec B404 - runs docker
import time
from typing import Any
from typing import Callable
from typing import Optional


METRICS = (
    "datadog.estimated_usage.apm.ingested_bytes",
    "datadog.estimated_usage.apm.ingested_spans",
)

# Runs in the container. Reads the credentials from its environment and prints only numbers.
QUERY_PROBE = r"""
import json, os, urllib.error, urllib.parse, urllib.request
site = os.environ.get("DD_SITE", "datadoghq.com")
out = {}
for metric in json.loads(os.environ["METRICS"]):
    query = f"sum:{metric}{{{os.environ['SCOPE']}}}.as_count()"
    url = f"https://api.{site}/api/v1/query?" + urllib.parse.urlencode(
        {"from": os.environ["FROM"], "to": os.environ["TO"], "query": query}
    )
    request = urllib.request.Request(url, headers={
        "DD-API-KEY": os.environ.get("DD_API_KEY", ""),
        "DD-APPLICATION-KEY": os.environ.get("DD_APP_KEY", ""),
    })
    try:
        body = json.load(urllib.request.urlopen(request, timeout=30))
    except urllib.error.HTTPError as e:
        out[metric] = {"http_status": e.code}
        continue
    total = 0.0
    points = 0
    for series in body.get("series") or []:
        for _, value in series.get("pointlist") or []:
            if value is not None:
                total += value
                points += 1
    out[metric] = {"total": total, "points": points, "series": len(body.get("series") or [])}
print(json.dumps(out))
"""


def query(env_file: Path, image: str, scope: str, start: int, end: int) -> dict[str, Any]:
    """Totals of the usage metrics for scope (for example env:perf-explorer-cal-1*) between start and end.

    End an env scope with *: for traces with a remote parent, the exact env:<tag> scope counts the
    spans but reports 0 ingested bytes, which env:<tag>* finds.
    """
    result = subprocess.run(  # nosec B603 B607
        [
            "docker", "run", "--rm", "--env-file", str(env_file),
            "-e", f"METRICS={json.dumps(METRICS)}", "-e", f"SCOPE={scope}",
            "-e", f"FROM={start}", "-e", f"TO={end}",
            "--entrypoint", "python", image, "-I", "-c", QUERY_PROBE,
        ],
        capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    if result.returncode != 0:
        # Only the last line: a Python traceback from the probe, which never includes the environment.
        raise RuntimeError(f"usage query failed: {result.stderr.strip().splitlines()[-1:]}")
    parsed: dict[str, Any] = json.loads(result.stdout.strip().splitlines()[-1])
    return parsed


def wait_for_ingestion(
    env_file: Path,
    image: str,
    scope: str,
    start: int,
    timeout_s: float = 1800,
    interval_s: float = 60,
    progress: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """Poll until both metrics are reported and stop changing, or until timeout_s; returns the last totals.

    Usage metrics arrive minutes after the data: the totals are final once two polls in a row agree.
    """
    began = time.monotonic()
    previous: Optional[dict[str, Any]] = None
    history = []
    latest: dict[str, Any] = {}
    while time.monotonic() - began < timeout_s:
        latest = query(env_file, image, scope, start, int(time.time()) + 60)
        elapsed = round(time.monotonic() - began)
        history.append({"elapsed_s": elapsed, **{m: v.get("total") for m, v in latest.items()}})
        errors = {m: v["http_status"] for m, v in latest.items() if "http_status" in v}
        if errors:
            raise RuntimeError(f"usage query rejected: {errors}")
        if progress:
            progress(
                f"ingestion after {elapsed}s: "
                + ", ".join(f"{m.rsplit('.', 1)[-1]}={v['total']:,.0f}" for m, v in latest.items())
            )
        totals = {m: v["total"] for m, v in latest.items()}
        if all(totals.values()) and totals == previous:
            return {"totals": totals, "settled_after_s": elapsed, "history": history}
        previous = totals
        time.sleep(interval_s)
    return {"totals": {m: v.get("total") for m, v in latest.items()}, "settled_after_s": None, "history": history}


def wait_for_all(
    env_file: Path,
    image: str,
    scopes: list[str],
    start: int,
    timeout_s: float = 2400,
    interval_s: float = 60,
    progress: Optional[Callable[[str], None]] = None,
) -> dict[str, Optional[dict[str, float]]]:
    """Poll every scope each interval until each one's totals are non-zero and stop changing.

    Returns each scope's settled totals, or None for a scope that had not settled by timeout_s.
    Polling the scopes together means a batch of calibration runs waits about as long as one.
    """
    began = time.monotonic()
    previous: dict[str, dict[str, float]] = {}
    settled: dict[str, Optional[dict[str, float]]] = {scope: None for scope in scopes}
    while time.monotonic() - began < timeout_s:
        time.sleep(interval_s)
        for scope in [s for s in scopes if settled[s] is None]:
            latest = query(env_file, image, scope, start, int(time.time()) + 60)
            errors = {m: v["http_status"] for m, v in latest.items() if "http_status" in v}
            if errors:
                raise RuntimeError(f"usage query rejected: {errors}")
            totals = {m.rsplit(".", 1)[-1]: v.get("total") or 0 for m, v in latest.items()}
            if all(totals.values()) and totals == previous.get(scope):
                settled[scope] = totals
            previous[scope] = totals
        waiting = [s for s in scopes if settled[s] is None]
        if progress:
            progress(
                f"ingestion after {round(time.monotonic() - began)}s: "
                f"{len(scopes) - len(waiting)} of {len(scopes)} settled"
            )
        if not waiting:
            break
    return settled
