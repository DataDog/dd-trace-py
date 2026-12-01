"""A long-lived benchmark container holding one baseline and one candidate install.

Installing two builds once and then running many workloads against them costs seconds per
experiment, where a fresh run-benchmarks invocation costs about a minute. Every experiment's
results are written under the session directory and compared on the host by the oracle.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess  # nosec B404
import time
from typing import Any
from typing import Optional
import uuid

from . import oracle
from . import seeding
from . import seeds
from . import workloads


SESSIONS_DIR = Path(".perf-explorer") / "sessions"
# Equal-length paths: the interpreter path ends up in argv and the environment, and a one-character
# difference in it measurably shifted encoder timings between two installs of the same wheel.
VENVS = {"baseline": "/opt/explorer/a", "candidate": "/opt/explorer/b"}


class SessionError(RuntimeError):
    pass


def wheel_for_label(root: Path, label: str) -> tuple[Path, dict[str, Any]]:
    directory = root / seeding.WHEELS_DIR / label
    wheels = sorted(directory.glob("ddtrace-*.whl"))
    if len(wheels) != 1:
        raise SessionError(f"no single wheel for label {label!r} in {directory}")
    manifest = json.loads((directory / "manifest.json").read_text())
    return wheels[0], manifest


class Session:
    def __init__(
        self,
        root: Path,
        baseline_label: str,
        candidate_label: str,
        image: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> None:
        self.root = root.resolve()
        self.labels = {"baseline": baseline_label, "candidate": candidate_label}
        self.wheels: dict[str, Path] = {}
        self.manifests: dict[str, dict[str, Any]] = {}
        for side, label in self.labels.items():
            self.wheels[side], self.manifests[side] = wheel_for_label(self.root, label)
        self.image = image or seeding.ensure_image(self.root)
        self.id = session_id or uuid.uuid4().hex[:10]
        self.dir = self.root / SESSIONS_DIR / self.id
        self.container = f"perf-explorer-{self.id}"
        self.experiments = 0
        self.started = False
        self.markers: dict[str, dict[str, Any]] = {}

    def _exec(self, *args: str, timeout: float = 900) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # nosec B603, B607
            ["docker", "exec", self.container, *args], capture_output=True, text=True, timeout=timeout
        )

    def start(self) -> Session:
        self.dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(  # nosec B603, B607
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--name",
                self.container,
                "--network",
                "host",
                "-v",
                f"{self.root}:/src:ro",
                "-v",
                f"{self.dir}:/out",
                "--entrypoint",
                "sleep",
                self.image,
                "infinity",
            ],
            check=True,
            capture_output=True,
        )
        self.started = True
        try:
            for side, venv in VENVS.items():
                wheel = seeding.container_path(self.root, str(self.wheels[side].relative_to(self.root)))
                result = self._exec(
                    "bash",
                    "-c",
                    f"python -m venv {venv} && {venv}/bin/pip install -q --retries 10 --timeout 120 {wheel}",
                )
                if result.returncode != 0:
                    raise SessionError(f"installing the {side} wheel failed:\n{result.stderr[-2000:]}")
            self._verify_builds()
            (self.dir / "session.json").write_text(json.dumps(self.describe(), indent=2) + "\n")
        except BaseException:
            # __exit__ never runs when start() fails inside __enter__, so remove the container here;
            # otherwise it keeps running and adds load to later benchmarks.
            self.close()
            raise
        return self

    def _verify_builds(self) -> None:
        # The installed modules must report exactly the seed each wheel was built with.
        for side, venv in VENVS.items():
            probe = (
                "import json, ddtrace; from ddtrace.internal import _encoding; "
                "print(json.dumps({'version': ddtrace.__version__, 'file': ddtrace.__file__, "
                "'encoder_marker': getattr(_encoding, '_PERF_SEED_MARKER', None)}))"
            )
            result = self._exec(f"{venv}/bin/python", "-I", "-c", probe)
            if result.returncode != 0:
                raise SessionError(f"could not import the {side} install:\n{result.stderr[-2000:]}")
            info = json.loads(result.stdout.strip().splitlines()[-1])
            if not info["file"].startswith(venv):
                raise SessionError(f"{side} imported ddtrace from {info['file']}, not from {venv}")
            seed_name = self.manifests[side].get("seed")
            seed = seeds.get(seed_name) if seed_name else None
            expected = seed.marker if seed and seed.runtime_module == "ddtrace.internal._encoding" else None
            if info["encoder_marker"] != expected:
                raise SessionError(f"{side} reports encoder marker {info['encoder_marker']!r}, expected {expected!r}")
            self.markers[side] = info

    def describe(self) -> dict[str, Any]:
        return {
            "session": self.id,
            "image": self.image,
            "labels": self.labels,
            "wheel_sha256": {side: m["wheel_sha256"] for side, m in self.manifests.items()},
            "seeds": {side: (m.get("seed"), m.get("n")) for side, m in self.manifests.items()},
            "head": self.manifests["baseline"]["head"],
            "installs": self.markers,
        }

    def run(
        self,
        target: str,
        spec: dict[str, Any],
        processes: int = 20,
        order_seed: Optional[int] = None,
        settings: Optional[oracle.Settings] = None,
    ) -> dict[str, Any]:
        """Run one validated spec on both sides and return the oracle verdict with timing details."""
        if not self.started:
            raise SessionError("session not started")
        full, errors = workloads.validate(target, spec)
        if errors:
            raise SessionError("invalid spec: " + "; ".join(errors))
        self.experiments += 1
        name = f"exp-{self.experiments:04d}"
        exp_dir = self.dir / name
        exp_dir.mkdir(parents=True, exist_ok=True)
        (exp_dir / "spec.json").write_text(json.dumps(full, sort_keys=True))
        order_seed = self.experiments if order_seed is None else order_seed
        started = time.monotonic()
        result = self._exec(
            "python",
            "-I",
            "/src/scripts/perf_explorer/driver.py",
            "--target",
            target,
            "--spec",
            f"/out/{name}/spec.json",
            "--baseline-python",
            f"{VENVS['baseline']}/bin/python",
            "--candidate-python",
            f"{VENVS['candidate']}/bin/python",
            "--out",
            f"/out/{name}",
            "--name",
            f"{target}-{workloads.spec_id(target, full)}",
            "--processes",
            str(processes),
            "--order-seed",
            str(order_seed),
        )
        elapsed = time.monotonic() - started
        if result.returncode != 0:
            raise SessionError(f"{name} failed:\n{result.stderr[-3000:]}")
        driver = json.loads(result.stdout.strip().splitlines()[-1])
        verdict = oracle.compare_files(
            exp_dir / "baseline.json",
            exp_dir / "candidate.json",
            settings=settings,
            provenance={
                "session": self.id,
                "experiment": name,
                "target": target,
                "spec_id": workloads.spec_id(target, full),
                "baseline": self.labels["baseline"],
                "candidate": self.labels["candidate"],
                "order": driver["order"],
            },
        )
        record = verdict.to_dict()
        record.update({"spec": full, "elapsed_s": round(elapsed, 2), "loops": driver["loops"]})
        (exp_dir / "verdict.json").write_text(json.dumps(record, indent=2, default=str) + "\n")
        return record

    @classmethod
    def attach(cls, root: Path, session_id: str) -> Session:
        """Reconnect to a session container started by an earlier process (see perf-explore start)."""
        root = root.resolve()
        info = json.loads((root / SESSIONS_DIR / session_id / "session.json").read_text())
        session = cls(
            root, info["labels"]["baseline"], info["labels"]["candidate"], image=info["image"], session_id=session_id
        )
        state = subprocess.run(  # nosec B603, B607
            ["docker", "inspect", "-f", "{{.State.Running}}", session.container], capture_output=True, text=True
        )
        if state.returncode != 0 or state.stdout.strip() != "true":
            raise SessionError(f"session container {session.container} is not running; start a new campaign")
        session.started = True
        session.markers = info.get("installs", {})
        session.experiments = len(list(session.dir.glob("exp-*")))
        return session

    def close(self) -> None:
        if self.started:
            subprocess.run(["docker", "rm", "-f", self.container], capture_output=True)  # nosec B603, B607
            self.started = False

    def __enter__(self) -> Session:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.close()


def current_load() -> float:
    return os.getloadavg()[0]
