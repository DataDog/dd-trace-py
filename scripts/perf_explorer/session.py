"""A benchmark container holding one or two ddtrace installs, for interleaved measurements.

Installing the builds once and then running many workloads against them costs seconds per
workload. Results are written under the session directory and analyzed on the host.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess  # nosec B404
from typing import Any
from typing import Optional
from typing import Sequence
import uuid

from . import build
from . import workloads


SESSIONS_DIR = Path(".perf-explorer") / "sessions"
# Equal-length paths: the interpreter path ends up in argv and the environment, and a one-character
# difference in it measurably shifted timings between two installs of the same wheel.
VENVS = {"baseline": "/opt/explorer/a", "candidate": "/opt/explorer/b"}


class SessionError(RuntimeError):
    pass


def wheel_for_label(root: Path, label: str) -> tuple[Path, dict[str, Any]]:
    directory = root / build.WHEELS_DIR / label
    wheels = sorted(directory.glob("ddtrace-*.whl"))
    if len(wheels) != 1:
        raise SessionError(f"no single wheel for label {label!r} in {directory}")
    manifest = json.loads((directory / "manifest.json").read_text())
    return wheels[0], manifest


class Session:
    """One build ("baseline"), or two ("baseline" and "candidate"), installed in one container."""

    def __init__(
        self,
        root: Path,
        labels: Sequence[str],
        image: Optional[str] = None,
        requirements: Sequence[str] = workloads.REQUEST.requirements,
    ) -> None:
        if not 1 <= len(labels) <= 2:
            raise SessionError("a session holds one or two builds")
        self.root = root.resolve()
        self.requirements = tuple(requirements)
        self.labels = dict(zip(("baseline", "candidate"), labels))
        self.wheels: dict[str, Path] = {}
        self.manifests: dict[str, dict[str, Any]] = {}
        for side, label in self.labels.items():
            self.wheels[side], self.manifests[side] = wheel_for_label(self.root, label)
        self.image = image or build.ensure_image(self.root)
        self.id = uuid.uuid4().hex[:10]
        self.dir = self.root / SESSIONS_DIR / self.id
        self.container = f"perf-explorer-{self.id}"
        self.sweeps = 0
        self.started = False
        self.installs: dict[str, dict[str, Any]] = {}

    def _exec(self, *args: str, timeout: float = 900) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # nosec B603, B607
            ["docker", "exec", self.container, *args], capture_output=True, text=True, timeout=timeout
        )

    def start(self) -> Session:
        self.dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(  # nosec B603, B607
            [
                "docker", "run", "-d", "--rm", "--name", self.container, "--network", "host",
                "-v", f"{self.root}:/src:ro", "-v", f"{self.dir}:/out",
                "--entrypoint", "sleep", self.image, "infinity",
            ],
            check=True,
            capture_output=True,
        )  # fmt: skip
        self.started = True
        try:
            for side in self.labels:
                venv = VENVS[side]
                wheel = build.container_path(self.root, str(self.wheels[side].relative_to(self.root)))
                # Pinned requirements are installed with each wheel, so every build runs the same app.
                result = self._exec(
                    "bash",
                    "-c",
                    f"python -m venv {venv} && {venv}/bin/pip install -q --retries 10 --timeout 120 {wheel} "
                    + " ".join(self.requirements),
                )
                if result.returncode != 0:
                    raise SessionError(f"installing the {side} wheel failed:\n{result.stderr[-2000:]}")
            self._verify_installs()
            (self.dir / "session.json").write_text(json.dumps(self.describe(), indent=2) + "\n")
        except BaseException:
            # __exit__ never runs when start() fails inside __enter__, so remove the container here;
            # otherwise it keeps running and adds load to later benchmarks.
            self.close()
            raise
        return self

    def _verify_installs(self) -> None:
        # Each environment must import its own install, not another copy of ddtrace.
        probe = "import json, ddtrace; print(json.dumps({'version': ddtrace.__version__, 'file': ddtrace.__file__}))"
        for side in self.labels:
            venv = VENVS[side]
            result = self._exec(f"{venv}/bin/python", "-I", "-c", probe)
            if result.returncode != 0:
                raise SessionError(f"could not import the {side} install:\n{result.stderr[-2000:]}")
            info = json.loads(result.stdout.strip().splitlines()[-1])
            if not info["file"].startswith(venv):
                raise SessionError(f"{side} imported ddtrace from {info['file']}, not from {venv}")
            self.installs[side] = info

    def describe(self) -> dict[str, Any]:
        return {
            "session": self.id,
            "image": self.image,
            "labels": self.labels,
            "heads": {side: m.get("head") for side, m in self.manifests.items()},
            "wheel_sha256": {side: m["wheel_sha256"] for side, m in self.manifests.items()},
            "installs": self.installs,
            "requirements": list(self.requirements),
        }

    def sweep(
        self, specs: list[dict[str, Any]], rounds: int = 10, order_seed: int = 0, timeout: float = 7200
    ) -> list[dict[str, dict[str, Any]]]:
        """Measure every spec on every build, interleaved in a new random order each round.

        Returns, in spec order, {side: {"process_means", "memory", "volume", "loops"}} per spec.
        """
        if not self.started:
            raise SessionError("session not started")
        self.sweeps += 1
        name = f"sweep-{self.sweeps:04d}"
        out_dir = self.dir / name
        out_dir.mkdir(parents=True, exist_ok=True)
        paths = []
        for i, spec in enumerate(specs):
            full, errors = workloads.validate("request", spec)
            if errors:
                raise SessionError(f"invalid spec {i}: " + "; ".join(errors))
            (out_dir / f"spec-{i:02d}.json").write_text(json.dumps(full, sort_keys=True))
            paths.append(f"/out/{name}/spec-{i:02d}.json")
        pythons = [f"{side}={VENVS[side]}/bin/python" for side in self.labels]
        result = self._exec(
            "python", "-I", "/src/scripts/perf_explorer/sweep_driver.py",
            "--rounds", str(rounds), "--order-seed", str(order_seed),
            "--python", *pythons, "--specs", *paths,
            timeout=timeout,
        )  # fmt: skip
        if result.returncode != 0:
            raise SessionError(f"{name} failed:\n{result.stderr[-3000:]}")
        raw = json.loads(result.stdout.strip().splitlines()[-1])["specs"]
        (out_dir / "sweep.json").write_text(json.dumps(raw, indent=2) + "\n")
        return [{side: raw[f"{side}:{path}"] for side in self.labels} for path in paths]

    def close(self) -> None:
        if self.started:
            subprocess.run(["docker", "rm", "-f", self.container], capture_output=True)  # nosec B603, B607
            self.started = False

    def __enter__(self) -> Session:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.close()
