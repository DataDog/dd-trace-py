"""Build ddtrace wheels from git refs for benchmarking.

Each ref is checked out in a detached worktree under .perf-explorer/refs/<sha> and built inside the
benchmark image, so every wheel shares one toolchain. The Cargo target directory is shared by every
commit with the same Cargo.lock, Cargo.toml and toolchain, and the Cargo registry and git checkouts
by every build, so a new commit recompiles only the workspace crate instead of all its dependencies.
Each tree is mounted at its own container path: Cargo keys path crates by their path and judges them
fresh by mtime, so trees sharing one path could reuse another commit's _native build. The target
directory is keyed by the lockfile because the Rust build writes the libdatadog C headers, which
the profiler is compiled against, to one unhashed place in it, and only reruns that step when its
own dependencies change. Cython is pinned through PIP_CONSTRAINT, because extensions
compiled with different Cython versions were found to differ, and Rust through RUSTUP_TOOLCHAIN,
because setup.py compares rustc versions as strings and rejects Rust 1.100 and later.
"""

from __future__ import annotations

import contextlib
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess  # nosec B404
from typing import Any
from typing import Iterator
from typing import Optional


DEFAULT_IMAGE_SCENARIO = "sampling_rule_matches"
WHEELS_DIR = Path(".perf-explorer") / "wheels"
REFS_DIR = Path(".perf-explorer") / "refs"
CONSTRAINTS_FILE = Path(".perf-explorer") / "build-constraints.txt"
CARGO_CACHE_DIR = Path(".perf-explorer") / "cargo"
# Build-isolation dependencies that change generated code. Rebuild every wheel when this changes.
BUILD_CONSTRAINTS = ("cython==3.3.2",)
RUST_TOOLCHAIN = os.environ.get("PERF_EXPLORER_RUST_TOOLCHAIN", "1.94.0")
# The benchmark image's Python, which names setup.py's default Cargo target directory.
IMAGE_PYTHON = "3.12"


class BuildError(RuntimeError):
    pass


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)  # nosec B603, B607
    return result.stdout.strip()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def container_path(root: Path, path: str, mount: str = "/src") -> str:
    """Where a container that mounts the tree at mount sees a path under the tree."""
    return f"{mount}/" + str((root / path).resolve().relative_to(root.resolve()))


def cargo_target_key(tree: Path) -> str:
    """Which shared Cargo target directory a tree builds into: one per lockfile, manifest and toolchain."""
    digest = hashlib.sha256(RUST_TOOLCHAIN.encode())
    for name in ("Cargo.lock", "Cargo.toml"):
        digest.update(b"\0" + (tree / "src" / "native" / name).read_bytes())
    return digest.hexdigest()[:16]


@contextlib.contextmanager
def _exclusive(lock_path: Path) -> Iterator[None]:
    """Hold an exclusive lock: Cargo's own package-cache lock lives outside the mounted directories."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def ensure_image(root: Path, scenario: str = DEFAULT_IMAGE_SCENARIO) -> str:
    tag = f"dd-trace-py/perf-{scenario}"
    subprocess.run(  # nosec B603, B607
        ["scripts/perf-build-scenario", scenario, tag], cwd=root, check=True, capture_output=True
    )
    return tag


def _resolved_build_dependencies(log_path: Path) -> dict[str, str]:
    """Versions pip installed into the build-isolation environment, parsed from a verbose build log."""
    resolved: dict[str, str] = {}
    for line in log_path.read_text(errors="replace").splitlines():
        if "Successfully installed" in line:
            for item in line.split("Successfully installed", 1)[1].split():
                name, _, version = item.rpartition("-")
                if name and re.match(r"\d", version):
                    resolved[name.lower()] = version
    return resolved


def build_wheel(tree: Path, out_dir: Path, image: str, log_path: Path, cargo_cache: Optional[Path] = None) -> Path:
    """Build a ddtrace wheel from the tree inside the benchmark image, sharing Cargo state under cargo_cache."""
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    constraints = tree / CONSTRAINTS_FILE
    constraints.parent.mkdir(parents=True, exist_ok=True)
    constraints.write_text("".join(f"{c}\n" for c in BUILD_CONSTRAINTS))
    mount = f"/refs/{tree.resolve().name}"
    cache_mounts: list[str] = []
    if cargo_cache is not None:
        target = cargo_cache / "target" / cargo_target_key(tree)
        for host in (target, cargo_cache / "registry", cargo_cache / "git"):
            host.mkdir(parents=True, exist_ok=True)
        # Mounted at setup.py's default target directory rather than redirected with
        # _DD_NATIVE_CARGO_TARGET_DIR: the profiler's FindLibNative.cmake always reads the Rust
        # headers from src/native/target<python>/include, whatever the target directory is.
        cache_mounts = [
            "-v", f"{target.resolve()}:{mount}/src/native/target{IMAGE_PYTHON}",
            "-v", f"{(cargo_cache / 'registry').resolve()}:/root/.cargo/registry",
            "-v", f"{(cargo_cache / 'git').resolve()}:/root/.cargo/git",
        ]  # fmt: skip
    cmd = [
        "docker", "run", "--rm", "--network", "host",
        "-v", f"{tree.resolve()}:{mount}/", "-w", mount,
        *cache_mounts,
        "-e", f"CMAKE_BUILD_PARALLEL_LEVEL={os.environ.get('CMAKE_BUILD_PARALLEL_LEVEL', '12')}",
        "-e", f"CARGO_BUILD_JOBS={os.environ.get('CARGO_BUILD_JOBS', '12')}",
        # Applies to the build-isolation environment too, which is where Cython is installed.
        "-e", f"PIP_CONSTRAINT={container_path(tree, str(CONSTRAINTS_FILE), mount)}",
        # rustup installs the pinned toolchain on first use inside the container.
        "-e", f"RUSTUP_TOOLCHAIN={RUST_TOOLCHAIN}",
        # The mounted tree can appear owned by another user inside the container (after a Colima restart, for
        # example), and git then refuses the repositories CMake clones into it ("dubious ownership").
        "-e", "GIT_CONFIG_COUNT=1",
        "-e", "GIT_CONFIG_KEY_0=safe.directory",
        "-e", "GIT_CONFIG_VALUE_0=*",
        "--entrypoint", "pip", image,
        "wheel", "--verbose", "--no-deps", "--retries", "10", "--timeout", "120",
        "-w", container_path(tree, str(out_dir.resolve().relative_to(tree.resolve())), mount), f"{mount}/",
    ]  # fmt: skip
    lock = (cargo_cache / ".lock") if cargo_cache is not None else None
    with contextlib.ExitStack() as stack:
        if lock is not None:
            stack.enter_context(_exclusive(lock))
        with log_path.open("w") as log:
            result = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT)  # nosec B603
    if result.returncode != 0:
        raise BuildError(f"wheel build failed with exit code {result.returncode}; see {log_path}")
    wheels = sorted(out_dir.glob("ddtrace-*.whl"))
    if len(wheels) != 1:
        raise BuildError(f"expected one ddtrace wheel in {out_dir}, found {[w.name for w in wheels]}")
    return wheels[0]


def build_ref(root: Path, label: str, ref: str, image: Optional[str] = None) -> dict[str, Any]:
    """Build a wheel from a git ref (branch, tag, SHA or fetched PR head) under label; returns its manifest."""
    root = root.resolve()
    try:
        sha = _git(root, "rev-parse", "--verify", f"{ref}^{{commit}}")
    except subprocess.CalledProcessError:
        raise BuildError(
            f"unknown git ref {ref!r}; fetch it first (for a PR: git fetch origin pull/<n>/head)"
        ) from None
    tree = root / REFS_DIR / sha[:12]
    if not (tree / ".git").exists():
        tree.parent.mkdir(parents=True, exist_ok=True)
        _git(root, "worktree", "add", "--detach", str(tree), sha)
    image = image or ensure_image(root)
    out_dir = root / WHEELS_DIR / label
    log_path = root / WHEELS_DIR / f"{label}.build.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started = datetime.datetime.now(datetime.timezone.utc)
    staging = tree / WHEELS_DIR / label
    wheel = build_wheel(tree, staging, image, log_path, cargo_cache=root / CARGO_CACHE_DIR)
    resolved = _resolved_build_dependencies(log_path)
    for constraint in BUILD_CONSTRAINTS:
        name, _, version = constraint.partition("==")
        if resolved.get(name.lower()) != version:
            raise BuildError(
                f"build used {name} {resolved.get(name.lower())!r}, not the pinned {version}; see {log_path}"
            )
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(staging), str(out_dir))
    wheel = out_dir / wheel.name
    manifest = {
        "label": label,
        "ref": ref,
        "head": sha,
        "source": "git-ref",
        "image": image,
        "wheel": str(wheel.relative_to(root)),
        "wheel_sha256": _sha256(wheel),
        "build_constraints": list(BUILD_CONSTRAINTS),
        "rust_toolchain": RUST_TOOLCHAIN,
        "build_dependencies": resolved,
        "build_log": str(log_path.relative_to(root)),
        "started": started.isoformat(),
        "finished": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest
