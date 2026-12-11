"""Send a request workload's traces through a real Datadog Agent and compare byte counts.

The explorer's volume numbers are what the tracer would send. This measures, for one workload,
what a local Agent receives from the tracer and forwards to Datadog, so tracer bytes can be
translated into forwarded (ingested) bytes.

The Agent gets its credentials only through `docker run --env-file`: the Docker CLI reads the file
and passes it into the container's environment. This module never reads the file and never prints
the Agent's environment or configuration. From the Agent it reads only the numeric counters of the
trace-agent's receiver statistics, and the byte counts in its "Flushed traces" debug log lines
(matched by an exact pattern; other log lines are kept only for diagnosis, and any line that mentions
a key is dropped).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess  # nosec B404 - runs docker
import threading
import time
from typing import Any
from typing import Optional

from . import build
from . import workloads
from .session import wheel_for_label


AGENT_IMAGE = "datadog/agent:7.60.0"
NETWORK = "perf-explorer-calibrate"
AGENT = "perf-explorer-agent"
CALIBRATIONS_DIR = Path(".perf-explorer") / "calibrations"

# Runs inside the Agent container with the Agent's embedded Python. Prints only the numeric
# counters of the receiver section, so no configuration value can be printed.
STATS_PROBE = r"""
import json, urllib.request
data = json.load(urllib.request.urlopen("http://localhost:5012/debug/vars", timeout=5))
def numeric(d):
    return {k: v for k, v in d.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
receiver = data.get("receiver") or []
received = {}
for entry in receiver if isinstance(receiver, list) else []:
    for k, v in numeric(entry).items():
        received[k] = received.get(k, 0) + v
print(json.dumps({"receiver": received}))
"""


def _docker(*args: str, check: bool = True, timeout: float = 600) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=timeout)  # nosec B603 B607


def _agent_stats() -> dict[str, Any]:
    result = _docker("exec", AGENT, "/opt/datadog-agent/embedded/bin/python3", "-c", STATS_PROBE, check=False)
    if result.returncode != 0:
        return {}
    parsed: dict[str, Any] = json.loads(result.stdout.strip().splitlines()[-1])
    return parsed


LOG_KEEP = ("| error |", "| warn |", "flush", "writer", "payload", "sampl", "intake", "forward", "drop", "sent")
LOG_SKIP = ("workloadmeta collector", "could not start", "connection refused", "retrying the first update")


def _agent_log_excerpt(limit: int = 60) -> list[str]:
    """Agent log lines about errors, sampling and forwarding. Lines that mention a key are dropped."""
    result = _docker("logs", AGENT, check=False)
    lines = []
    for line in (result.stdout + result.stderr).splitlines():
        lower = line.lower()
        if "key" in lower or any(skip in lower for skip in LOG_SKIP):
            continue
        if any(word in lower for word in LOG_KEEP):
            lines.append(line[:300])
    return lines[-limit:]


FLUSHED_TRACES = re.compile(r"Flushed traces to the API; time: [^,]+, bytes: (\d+)")
SERIALIZED_PAYLOADS = re.compile(r"Serializing (\d+) tracer payloads")


def _agent_forwarded() -> dict[str, int]:
    """Trace payloads the Agent sent to Datadog, from its debug log: compressed bytes and counts."""
    result = _docker("logs", AGENT, check=False)
    text = result.stdout + result.stderr
    return {
        "flushes": len(FLUSHED_TRACES.findall(text)),
        "tracer_payloads": sum(int(n) for n in SERIALIZED_PAYLOADS.findall(text)),
        "bytes_compressed": sum(int(n) for n in FLUSHED_TRACES.findall(text)),
    }


def _cleanup() -> None:
    _docker("rm", "-f", AGENT, check=False)
    _docker("network", "rm", NETWORK, check=False)


def calibrate(
    root: Path,
    label: str,
    spec: dict[str, Any],
    env_file: Path,
    repeat: int = 20,
    name: Optional[str] = None,
    image: Optional[str] = None,
    settle_s: float = 60,
    env_tag: str = "perf-explorer",
) -> dict[str, Any]:
    root = root.resolve()
    image = image or build.ensure_image(root)
    if not env_file.is_file():
        raise SystemExit(f"perf-explore: no Agent credentials file at {env_file}")
    full, errors = workloads.validate("request", spec)
    if errors:
        raise SystemExit("perf-explore: invalid spec: " + "; ".join(errors))
    wheel, manifest = wheel_for_label(root, label)
    wheel_in_container = build.container_path(root, str(wheel.relative_to(root)))
    spec_dir = root / CALIBRATIONS_DIR
    spec_dir.mkdir(parents=True, exist_ok=True)
    name = name or f"{label}-{workloads.spec_id('request', full)}"
    (spec_dir / f"{name}.spec.json").write_text(json.dumps(full, sort_keys=True))
    spec_in_container = build.container_path(root, str((spec_dir / f"{name}.spec.json").relative_to(root)))
    requirements = " ".join(workloads.REQUEST.requirements)

    _cleanup()
    _docker("network", "create", NETWORK)
    try:
        _docker(
            "run", "-d", "--rm", "--name", AGENT, "--network", NETWORK,
            "--env-file", str(env_file),
            "-e", "DD_APM_ENABLED=true",
            "-e", "DD_APM_NON_LOCAL_TRAFFIC=true",
            "-e", "DD_HOSTNAME=perf-explorer",
            "-e", f"DD_ENV={env_tag}",
            "-e", "DD_LOGS_ENABLED=false",
            "-e", "DD_PROCESS_AGENT_ENABLED=false",
            # Forwarded bytes are read from debug log lines, so the Agent must log at debug level.
            "-e", "DD_LOG_LEVEL=debug",
            AGENT_IMAGE,
        )  # fmt: skip
        # Wait for the trace-agent to accept traces, from inside the workload's network.
        wait = (
            "import time, urllib.request\n"
            "for _ in range(120):\n"
            "    try:\n"
            f"        urllib.request.urlopen('http://{AGENT}:8126/info', timeout=2); break\n"
            "    except Exception: time.sleep(1)\n"
            "else: raise SystemExit('the Agent did not start')\n"
        )
        script = (
            "set -e; python -m venv /tmp/v >/dev/null; "
            "/tmp/v/bin/pip install -q --retries 10 --timeout 120 "
            f"{wheel_in_container} {requirements} >/dev/null 2>&1; "
            f'python -c "$WAIT"; '
            f"/tmp/v/bin/python -I /src/scripts/perf_explorer/worker.py send --target request "
            f"--spec {spec_in_container} --repeat {repeat}"
        )
        timeline: list[dict[str, Any]] = []
        polling = threading.Event()

        def poll() -> None:
            started = time.monotonic()
            while not polling.is_set():
                stats = _agent_stats()
                if stats:
                    timeline.append(dict(stats, t=round(time.monotonic() - started, 1)))
                polling.wait(2)

        poller = threading.Thread(target=poll, daemon=True)
        poller.start()
        before = _agent_stats()
        result = _docker(
            "run", "--rm", "--network", NETWORK, "-v", f"{root}:/src:ro",
            "-e", f"DD_TRACE_AGENT_URL=http://{AGENT}:8126", "-e", f"WAIT={wait}", "-e", f"DD_ENV={env_tag}",
            "--entrypoint", "bash", image, "-c", script,
            check=False, timeout=1800,
        )  # fmt: skip
        if result.returncode != 0:
            raise SystemExit(f"perf-explore: the workload failed:\n{result.stderr[-2000:]}")
        sent = json.loads(result.stdout.strip().splitlines()[-1])
        tracer_volume = sent["volume"]

        # The Agent batches and forwards on its own schedule: wait until it has flushed traces and
        # nothing more arrives.
        deadline = time.monotonic() + settle_s
        forwarded, previous = _agent_forwarded(), None
        while time.monotonic() < deadline:
            time.sleep(5)
            forwarded = _agent_forwarded()
            if forwarded["flushes"] and forwarded == previous:
                break
            previous = forwarded
        stats = _agent_stats()
    finally:
        if "polling" in locals():
            polling.set()
            poller.join(timeout=10)
        log_excerpt = _agent_log_excerpt()
        _cleanup()

    received = stats.get("receiver", {})
    base_received = (before or {}).get("receiver", {})

    def delta(now: dict[str, Any], then: dict[str, Any], key: str) -> Optional[float]:
        return now[key] - then.get(key, 0) if key in now else None

    tracer_bytes = tracer_volume["payload_bytes_per_op"]
    outcome = {
        "calibration": name,
        "label": label,
        "wheel_sha256": manifest["wheel_sha256"],
        "spec": full,
        "operations": sent["operations"],
        "agent_image": AGENT_IMAGE,
        "env_tag": env_tag,
        "tracer": {
            "encoding": tracer_volume["encoding"],
            "spans": tracer_volume["spans_per_op"],
            "payload_bytes": tracer_bytes,
            "span_size_bytes": tracer_volume.get("span_size_bytes_per_op"),
            "bytes_per_span": tracer_volume["bytes_per_span"],
        },
        "agent_received": {
            "spans": delta(received, base_received, "SpansReceived"),
            "traces": delta(received, base_received, "TracesReceived"),
            "bytes": delta(received, base_received, "TracesBytes"),
        },
        "agent_forwarded": forwarded,
        "tracer_breakdown": {k: tracer_volume.get(k) for k in ("breakdown", "by_kind", "span_kinds")},
    }
    sent_bytes = outcome["agent_received"]["bytes"]
    outcome["ratios"] = {
        # What the tracer put on the wire, relative to the explorer's volume estimate.
        "received_per_estimated_byte": round(sent_bytes / tracer_bytes, 4) if sent_bytes and tracer_bytes else None,
        # What the Agent sent on to Datadog (zstd-compressed), relative to what it received.
        "forwarded_compressed_per_received_byte": (
            round(forwarded["bytes_compressed"] / sent_bytes, 4) if sent_bytes else None
        ),
        "forwarded_compressed_bytes_per_span": (
            round(forwarded["bytes_compressed"] / tracer_volume["spans_per_op"], 1)
            if tracer_volume["spans_per_op"]
            else None
        ),
    }
    outcome["agent_timeline"] = timeline
    outcome["agent_log_excerpt"] = log_excerpt
    (spec_dir / f"{name}.json").write_text(json.dumps(outcome, indent=2) + "\n")
    outcome["path"] = str(spec_dir / f"{name}.json")
    return outcome


def default_env_file() -> Path:
    return Path(os.environ.get("PERF_EXPLORER_ENV_FILE", str(Path.home() / ".env")))
