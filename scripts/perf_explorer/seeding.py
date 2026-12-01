"""Apply a seeded regression to the source tree and build wheels for benchmarking.

The seed is applied in place, so the build reuses the tree's warm native-extension cache, and is
always reverted afterwards. Because the build skips extensions whose outputs are newer than their
sources, a reverted file could otherwise leave a stale patched extension behind; reverting
therefore also deletes the seed's compiled outputs, and every wheel is inspected for seed
markers after it is built.

Baseline and seeded wheels must also be compiled identically. Every build recompiles the
extensions that any compiled seed touches, by deleting the wheel build's own outputs for them and
updating their source mtimes, and pins Cython through PIP_CONSTRAINT, because an
extension left over from an earlier build was found to differ by about 94 KB from the same source
compiled later with a newer Cython.
"""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
import datetime
import difflib
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess  # nosec B404
from typing import Any
from typing import Optional
import zipfile

from . import seeds as seeds_mod


DEFAULT_IMAGE_SCENARIO = "sampling_rule_matches"
WHEELS_DIR = Path(".perf-explorer") / "wheels"
CONSTRAINTS_FILE = Path(".perf-explorer") / "build-constraints.txt"
# Build-isolation dependencies that change generated code. Update deliberately, and rebuild the
# baseline whenever this changes.
DEFAULT_BUILD_CONSTRAINTS = ("cython==3.3.2",)
# The benchmark image installs whatever Rust is current. setup.py compares rustc versions as strings,
# so any Rust 1.100 or later fails its "1.87 or later" check; pin a toolchain both sides share.
DEFAULT_RUST_TOOLCHAIN = os.environ.get("PERF_EXPLORER_RUST_TOOLCHAIN", "1.94.0")
RECORD_SUFFIX = ".dist-info/RECORD"


class SeedError(RuntimeError):
    pass


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)  # nosec B603, B607
    return result.stdout.strip()


# Paths whose contents end up in the wheel; a build must start from HEAD for all of them.
BUILD_INPUTS = ("ddtrace", "src", "setup.py", "pyproject.toml")


def ensure_clean(root: Path, *relative_paths: str) -> None:
    """Refuse to build from paths with uncommitted or untracked changes.

    For the seed target this also protects local edits that the revert would otherwise discard.
    """
    status = _git(root, "status", "--porcelain", "--", *relative_paths)
    if status:
        raise SeedError(f"uncommitted changes in build inputs:\n{status}")


def patched_text(original: str, seed: seeds_mod.Seed, n: int) -> str:
    if n < 0:
        raise SeedError("seed strength n must be non-negative")
    count = original.count(seed.anchor)
    if count != 1:
        raise SeedError(f"anchor for seed {seed.name!r} occurs {count} times in {seed.path}, expected once")
    replacement = seed.body(n) if seed.replace else seed.body(n) + seed.anchor
    text = original.replace(seed.anchor, replacement, 1)
    if seed.trailer:
        text = text.rstrip("\n") + "\n" + seed.trailer
    return text


def force_recompile(root: Path, seed: seeds_mod.Seed) -> list[str]:
    """Make the next build recompile the seed's extension instead of reusing an existing one.

    The build skips an extension whose output is newer than its sources, so the source mtime is
    moved past every existing output. Leftover in-place extensions in the developer checkout are
    left alone; they simply become out of date.
    """
    if not seed.compiled_outputs:
        return []
    removed = remove_compiled_outputs(root, seed)
    source = root / seed.path
    if not source.exists():
        # An older ref may not have the file; there is nothing to recompile then.
        return removed
    newest = max((p.stat().st_mtime for p in source.parent.glob(source.stem + ".*")), default=0.0)
    stamp = max(newest, datetime.datetime.now().timestamp()) + 1
    os.utime(source, (stamp, stamp))
    return removed


def remove_compiled_outputs(root: Path, seed: seeds_mod.Seed) -> list[str]:
    removed = []
    for pattern in seed.compiled_outputs:
        for path in sorted(root.glob(pattern)):
            if path.is_file():
                path.unlink()
                removed.append(str(path.relative_to(root)))
    return removed


@contextlib.contextmanager
def applied(root: Path, seed: seeds_mod.Seed, n: int) -> Iterator[str]:
    """Apply a seed for the duration of the block and yield its unified diff.

    The original file is restored even if the block raises. Restoring writes the file, which
    gives it a new mtime, and the seed's compiled outputs are deleted so they are rebuilt.
    """
    target = root / seed.path
    ensure_clean(root, seed.path)
    original = target.read_text()
    patched = patched_text(original, seed, n)
    diff = "".join(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            patched.splitlines(keepends=True),
            fromfile=f"a/{seed.path}",
            tofile=f"b/{seed.path}",
        )
    )
    target.write_text(patched)
    try:
        yield diff
    finally:
        target.write_text(original)
        remove_compiled_outputs(root, seed)
        if target.read_text() != original:
            raise SeedError(f"failed to restore {seed.path}")


def wheel_markers(wheel: Path) -> dict[str, list[str]]:
    """Map each seed marker found in the wheel to the archive members that contain it."""
    found: dict[str, list[str]] = {}
    markers = {seed.marker.encode(): seed.marker for seed in seeds_mod.SEEDS.values()}
    with zipfile.ZipFile(wheel) as archive:
        for member in archive.namelist():
            data = archive.read(member)
            for raw, marker in markers.items():
                if raw in data:
                    found.setdefault(marker, []).append(member)
    return found


def verify_markers(wheel: Path, expected: Optional[seeds_mod.Seed]) -> dict[str, list[str]]:
    found = wheel_markers(wheel)
    unexpected = sorted(m for m in found if expected is None or m != expected.marker)
    if unexpected:
        raise SeedError(f"{wheel.name} contains markers it should not: {unexpected} in {found}")
    # Compiled seeds are checked by runtime_markers instead: Cython can store string constants
    # compressed, so the marker may not appear in the extension as plain bytes.
    if expected is not None and expected.runtime_module is None and expected.marker not in found:
        raise SeedError(f"{wheel.name} is missing the marker for seed {expected.name!r}")
    return found


def runtime_markers(wheel: Path, root: Path, image: str) -> dict[str, Optional[str]]:
    """Install the wheel in the benchmark image and read _PERF_SEED_MARKER from each compiled seed module."""
    modules = sorted({s.runtime_module for s in seeds_mod.SEEDS.values() if s.runtime_module})
    if not modules:
        return {}
    probe = (
        "import importlib, json, sys; "
        "print(json.dumps({m: getattr(importlib.import_module(m), '_PERF_SEED_MARKER', None) for m in sys.argv[1:]}))"
    )
    wheel_in_container = container_path(root, str(wheel.relative_to(root)))
    script = (
        "python -m venv /tmp/probe >/dev/null && "
        f"/tmp/probe/bin/pip install -q --retries 10 --timeout 120 {wheel_in_container} "
        f'&& /tmp/probe/bin/python -c "{probe}" {" ".join(modules)}'
    )
    cmd = ["docker", "run", "--rm", "--network", "host", "-v", f"{root}:/src/:ro", "--entrypoint", "bash", image]
    result = subprocess.run([*cmd, "-c", script], capture_output=True, text=True)  # nosec B603
    if result.returncode != 0:
        raise SeedError(f"could not import {wheel.name} to verify seeds:\n{result.stderr[-2000:]}")
    found: dict[str, Optional[str]] = json.loads(result.stdout.strip().splitlines()[-1])
    return found


def verify_runtime(found: dict[str, Optional[str]], expected: Optional[seeds_mod.Seed]) -> None:
    for seed in seeds_mod.SEEDS.values():
        if seed.runtime_module is None:
            continue
        value = found.get(seed.runtime_module)
        if expected is not None and seed.runtime_module == expected.runtime_module:
            if value != expected.marker:
                raise SeedError(
                    f"{seed.runtime_module} reports marker {value!r}, expected {expected.marker!r}; "
                    "the seed was not compiled in"
                )
        elif value is not None:
            raise SeedError(f"{seed.runtime_module} unexpectedly reports seed marker {value!r}")


def wheel_differences(a: Path, b: Path) -> list[str]:
    """Archive members that are missing from one wheel or whose contents differ."""
    with zipfile.ZipFile(a) as za, zipfile.ZipFile(b) as zb:
        names_a, names_b = set(za.namelist()), set(zb.namelist())
        differing = sorted(names_a ^ names_b)
        differing += sorted(n for n in names_a & names_b if za.read(n) != zb.read(n))
    return sorted(differing)


def unexpected_differences(differences: list[str], seed: Optional[seeds_mod.Seed]) -> list[str]:
    allowed = seed.wheel_members if seed else ()
    return [
        d
        for d in differences
        if not d.endswith(RECORD_SUFFIX) and not any(fnmatch.fnmatchcase(d, pattern) for pattern in allowed)
    ]


def _write_constraints(root: Path, constraints: tuple[str, ...]) -> Path:
    path = root / CONSTRAINTS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{c}\n" for c in constraints))
    return path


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


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_wheel(root: Path, out_dir: Path, image: str, log_path: Path, constraints_file: Path) -> Path:
    """Build a ddtrace wheel from the tree inside the benchmark image.

    Uses the same image, toolchain and build parallelism as scripts/perf-run-scenario, so the
    wheel matches what a "." install would have produced there.
    """
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    container_out = "/src/" + str(out_dir.resolve().relative_to(root.resolve()))
    cmd = [
        "docker",
        "run",
        "--rm",
        "--network",
        "host",
        "-v",
        f"{root.resolve()}:/src/",
        "-w",
        "/src",
        "-e",
        f"CMAKE_BUILD_PARALLEL_LEVEL={os.environ.get('CMAKE_BUILD_PARALLEL_LEVEL', '12')}",
        "-e",
        f"CARGO_BUILD_JOBS={os.environ.get('CARGO_BUILD_JOBS', '12')}",
        # Applies to the build-isolation environment too, which is where Cython is installed.
        "-e",
        f"PIP_CONSTRAINT={container_path(root, str(constraints_file.relative_to(root)))}",
        # rustup installs the pinned toolchain on first use inside the container.
        "-e",
        f"RUSTUP_TOOLCHAIN={DEFAULT_RUST_TOOLCHAIN}",
        "--entrypoint",
        "pip",
        image,
        "wheel",
        "--verbose",
        "--no-deps",
        "--retries",
        "10",
        "--timeout",
        "120",
        "-w",
        container_out,
        "/src/",
    ]
    with log_path.open("w") as log:
        result = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT)  # nosec B603
    if result.returncode != 0:
        raise SeedError(f"wheel build failed with exit code {result.returncode}; see {log_path}")
    wheels = sorted(out_dir.glob("ddtrace-*.whl"))
    if len(wheels) != 1:
        raise SeedError(f"expected one ddtrace wheel in {out_dir}, found {[w.name for w in wheels]}")
    return wheels[0]


def ensure_image(root: Path, scenario: str = DEFAULT_IMAGE_SCENARIO) -> str:
    tag = f"dd-trace-py/perf-{scenario}"
    subprocess.run(  # nosec B603, B607
        ["scripts/perf-build-scenario", scenario, tag], cwd=root, check=True, capture_output=True
    )
    return tag


def build(
    root: Path,
    label: str,
    seed: Optional[seeds_mod.Seed] = None,
    n: int = 0,
    image: Optional[str] = None,
    constraints: tuple[str, ...] = DEFAULT_BUILD_CONSTRAINTS,
    against: Optional[str] = None,
) -> dict[str, Any]:
    """Build a baseline wheel (seed=None) or a seeded wheel and write its manifest.

    against names an existing wheel label to diff with; the build fails if the wheels differ in
    anything the seed is not allowed to change. Returns the manifest, which records everything
    needed to rebuild the same wheel.
    """
    root = root.resolve()
    ensure_clean(root, *BUILD_INPUTS)
    out_dir = root / WHEELS_DIR / label
    image = image or ensure_image(root)
    head = _git(root, "rev-parse", "HEAD")
    dirty = _git(root, "status", "--porcelain", "--untracked-files=no")
    log_path = root / WHEELS_DIR / f"{label}.build.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started = datetime.datetime.now(datetime.timezone.utc)
    constraints_file = _write_constraints(root, constraints)

    # Recompile every extension a compiled seed touches, in every build, so baseline and seeded
    # wheels never mix extensions compiled at different times or by different toolchains.
    recompiled = sorted({p for s in seeds_mod.SEEDS.values() for p in force_recompile(root, s)})

    if seed is None:
        diff = ""
        wheel = build_wheel(root, out_dir, image, log_path, constraints_file)
    else:
        with applied(root, seed, n) as diff:
            wheel = build_wheel(root, out_dir, image, log_path, constraints_file)

    markers = verify_markers(wheel, seed)
    runtime = runtime_markers(wheel, root, image)
    verify_runtime(runtime, seed)

    resolved = _resolved_build_dependencies(log_path)
    for constraint in constraints:
        name, _, version = constraint.partition("==")
        if version and resolved.get(name.lower()) != version:
            raise SeedError(
                f"build used {name} {resolved.get(name.lower())!r}, not the pinned {version}; see {log_path}"
            )

    comparison = None
    if against is not None:
        other = sorted((root / WHEELS_DIR / against).glob("ddtrace-*.whl"))
        if len(other) != 1:
            raise SeedError(f"no single wheel found for label {against!r}")
        differences = wheel_differences(other[0], wheel)
        unexpected = unexpected_differences(differences, seed)
        if unexpected:
            raise SeedError(f"wheel differs from {against!r} beyond what the seed may change: {unexpected}")
        comparison = {"against": against, "differences": differences}
    manifest = {
        "label": label,
        "seed": seed.name if seed else None,
        "seed_description": seed.description if seed else None,
        "n": n if seed else None,
        "head": head,
        "tracked_changes": dirty.splitlines(),
        "diff": diff,
        "image": image,
        "wheel": str(wheel.relative_to(root)),
        "wheel_sha256": _sha256(wheel),
        "markers": markers,
        "runtime_markers": runtime,
        "build_constraints": list(constraints),
        "rust_toolchain": DEFAULT_RUST_TOOLCHAIN,
        "build_dependencies": resolved,
        "recompiled_outputs_removed": recompiled,
        "comparison": comparison,
        "build_log": str(log_path.relative_to(root)),
        "started": started.isoformat(),
        "finished": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


REFS_DIR = Path(".perf-explorer") / "refs"


def build_ref(root: Path, label: str, ref: str, image: Optional[str] = None) -> dict[str, Any]:
    """Build an unseeded wheel from any git ref (branch, tag, SHA or PR head) and write its manifest.

    The ref is checked out in a detached worktree under .perf-explorer/refs/<sha>, which is kept so a
    later build of the same commit reuses its build cache. The first build of a commit compiles every
    native extension from scratch, which takes several minutes. The wheel is moved into this tree's
    wheels directory under label, so sessions use it like any other build.
    """
    root = root.resolve()
    try:
        sha = _git(root, "rev-parse", "--verify", f"{ref}^{{commit}}")
    except subprocess.CalledProcessError:
        raise SeedError(f"unknown git ref {ref!r}; fetch it first (for a PR: git fetch origin pull/<n>/head)") from None
    tree = root / REFS_DIR / sha[:12]
    if not (tree / ".git").exists():
        tree.parent.mkdir(parents=True, exist_ok=True)
        _git(root, "worktree", "add", "--detach", str(tree), sha)
    # Build in this tree's benchmark image, so every wheel shares one toolchain whatever the ref.
    manifest = build(tree, label, seed=None, image=image or ensure_image(root))
    source_dir = tree / WHEELS_DIR / label
    out_dir = root / WHEELS_DIR / label
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source_dir), str(out_dir))
    log = tree / manifest["build_log"]
    if log.exists():
        shutil.move(str(log), str(root / WHEELS_DIR / f"{label}.build.log"))
    manifest.update(
        ref=ref,
        head=sha,
        source="git-ref",
        source_tree=str(tree.relative_to(root)),
        wheel=str((out_dir / Path(manifest["wheel"]).name).relative_to(root)),
        build_log=str(WHEELS_DIR / f"{label}.build.log"),
    )
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def container_path(root: Path, wheel: str) -> str:
    """The path at which scripts/perf-run-scenario's container sees a wheel under the tree."""
    return "/src/" + str((root / wheel).resolve().relative_to(root.resolve()))
