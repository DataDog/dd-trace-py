"""Seed application, revert, and wheel marker checks, without Docker."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import zipfile

from perf_explorer import seeding
from perf_explorer import seeds
from perf_explorer import workloads
import pytest


SEED = seeds.Seed(
    name="test-seed",
    description="test",
    path="pkg/mod.py",
    anchor="    return value\n",
    body=lambda n: "".join(["    # perf-seed:test-seed\n"] + ["    _ = 0\n"] * n),
)

COMPILED = seeds.Seed(
    name="test-compiled",
    description="test",
    path="pkg/mod.py",
    anchor="    return value\n",
    body=lambda n: "    spin()\n",
    trailer="\nMARKER = 'perf-seed:test-compiled'\n",
    compiled_outputs=("build/lib*/pkg/mod.*.so",),
)

SOURCE = "def f(value):\n    return value\n"


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text(SOURCE)

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")
    return tmp_path


def test_patched_text_inserts_body_before_anchor():
    text = seeding.patched_text(SOURCE, SEED, 2)
    assert text == "def f(value):\n    # perf-seed:test-seed\n    _ = 0\n    _ = 0\n    return value\n"


def test_patched_text_appends_trailer():
    assert seeding.patched_text(SOURCE, COMPILED, 1).endswith("MARKER = 'perf-seed:test-compiled'\n")


@pytest.mark.parametrize("source", ["def f():\n    pass\n", SOURCE + SOURCE])
def test_patched_text_requires_a_unique_anchor(source):
    with pytest.raises(seeding.SeedError, match="occurs"):
        seeding.patched_text(source, SEED, 1)


def test_patched_text_rejects_negative_strength():
    with pytest.raises(seeding.SeedError):
        seeding.patched_text(SOURCE, SEED, -1)


def test_applied_patches_then_restores(repo):
    target = repo / "pkg" / "mod.py"
    with seeding.applied(repo, SEED, 1) as diff:
        assert "perf-seed:test-seed" in target.read_text()
        assert diff.startswith("--- a/pkg/mod.py\n+++ b/pkg/mod.py\n")
    assert target.read_text() == SOURCE


def test_applied_restores_after_an_error(repo):
    target = repo / "pkg" / "mod.py"
    with pytest.raises(ValueError):
        with seeding.applied(repo, SEED, 1):
            raise ValueError("build failed")
    assert target.read_text() == SOURCE


def test_applied_removes_build_outputs_but_keeps_in_place_extensions(repo):
    in_place = repo / "pkg" / "mod.cpython-312-aarch64-linux-gnu.so"
    built = repo / "build" / "lib.linux-aarch64-cpython-312" / "pkg" / "mod.cpython-312-aarch64-linux-gnu.so"
    other = repo / "build" / "lib.linux-aarch64-cpython-312" / "pkg" / "other.cpython-312-aarch64-linux-gnu.so"
    for path in (in_place, built, other):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\x7fELF")
    with seeding.applied(repo, COMPILED, 1):
        pass
    assert not built.exists()
    # The developer checkout still needs its in-place extension.
    assert in_place.exists()
    assert other.exists()


def test_force_recompile_moves_source_past_existing_outputs(repo):
    source = repo / "pkg" / "mod.py"
    in_place = repo / "pkg" / "mod.cpython-312-aarch64-linux-gnu.so"
    in_place.write_bytes(b"\x7fELF")
    future = source.stat().st_mtime + 3600
    os.utime(in_place, (future, future))
    seeding.force_recompile(repo, COMPILED)
    assert source.stat().st_mtime > in_place.stat().st_mtime
    assert in_place.exists()
    assert source.read_text() == SOURCE


def test_force_recompile_ignores_pure_python_seeds(repo):
    source = repo / "pkg" / "mod.py"
    before = source.stat().st_mtime
    assert seeding.force_recompile(repo, SEED) == []
    assert source.stat().st_mtime == before


def test_applied_refuses_a_dirty_target(repo):
    target = repo / "pkg" / "mod.py"
    target.write_text(SOURCE + "# local edit\n")
    with pytest.raises(seeding.SeedError, match="uncommitted"):
        with seeding.applied(repo, SEED, 1):
            pass
    assert target.read_text().endswith("# local edit\n")


def _wheel(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return path


def test_baseline_wheel_must_not_contain_any_marker(tmp_path, monkeypatch):
    monkeypatch.setitem(seeds.SEEDS, SEED.name, SEED)
    clean = _wheel(tmp_path / "clean.whl", {"pkg/mod.py": SOURCE.encode()})
    assert seeding.verify_markers(clean, None) == {}
    dirty = _wheel(tmp_path / "dirty.whl", {"pkg/mod.py": b"# perf-seed:test-seed\n"})
    with pytest.raises(seeding.SeedError, match="should not"):
        seeding.verify_markers(dirty, None)


def test_seeded_wheel_must_contain_its_marker(tmp_path, monkeypatch):
    monkeypatch.setitem(seeds.SEEDS, SEED.name, SEED)
    missing = _wheel(tmp_path / "missing.whl", {"pkg/mod.py": SOURCE.encode()})
    with pytest.raises(seeding.SeedError, match="missing"):
        seeding.verify_markers(missing, SEED)
    present = _wheel(tmp_path / "present.whl", {"pkg/mod.py": b"# perf-seed:test-seed\n"})
    assert seeding.verify_markers(present, SEED) == {SEED.marker: ["pkg/mod.py"]}


def test_compiled_seed_does_not_require_a_plain_byte_marker(tmp_path, monkeypatch):
    # Cython can store string constants compressed, so compiled seeds are verified at runtime instead.
    seed = seeds.Seed(**{**COMPILED.__dict__, "runtime_module": "pkg.mod"})
    monkeypatch.setitem(seeds.SEEDS, seed.name, seed)
    compiled = _wheel(tmp_path / "compiled.whl", {"pkg/mod.cpython-312.so": b"\x00compressed\x00"})
    assert seeding.verify_markers(compiled, seed) == {}


RUNTIME = seeds.Seed(
    name="test-runtime",
    description="test",
    path="pkg/mod.pyx",
    anchor="x",
    body=lambda n: "",
    runtime_module="pkg.mod",
)


def test_verify_runtime_accepts_the_expected_marker(monkeypatch):
    monkeypatch.setattr(seeds, "SEEDS", {RUNTIME.name: RUNTIME})
    seeding.verify_runtime({"pkg.mod": RUNTIME.marker}, RUNTIME)
    seeding.verify_runtime({"pkg.mod": None}, None)


def test_verify_runtime_rejects_a_seed_that_was_not_compiled_in(monkeypatch):
    monkeypatch.setattr(seeds, "SEEDS", {RUNTIME.name: RUNTIME})
    with pytest.raises(seeding.SeedError, match="not compiled in"):
        seeding.verify_runtime({"pkg.mod": None}, RUNTIME)


def test_verify_runtime_rejects_a_marker_in_the_baseline(monkeypatch):
    monkeypatch.setattr(seeds, "SEEDS", {RUNTIME.name: RUNTIME})
    with pytest.raises(seeding.SeedError, match="unexpectedly"):
        seeding.verify_runtime({"pkg.mod": RUNTIME.marker}, None)


def test_wheel_differences_and_allowed_members(tmp_path):
    a = _wheel(tmp_path / "a.whl", {"pkg/mod.so": b"1", "pkg/other.so": b"x", "d.dist-info/RECORD": b"r1"})
    b = _wheel(
        tmp_path / "b.whl", {"pkg/mod.so": b"2", "pkg/other.so": b"x", "d.dist-info/RECORD": b"r2", "extra": b""}
    )
    differences = seeding.wheel_differences(a, b)
    assert differences == ["d.dist-info/RECORD", "extra", "pkg/mod.so"]
    seed = seeds.Seed(**{**COMPILED.__dict__, "wheel_members": ("pkg/mod.*",)})
    assert seeding.unexpected_differences(differences, seed) == ["extra"]
    # A baseline rebuild may differ only in RECORD.
    assert seeding.unexpected_differences(differences, None) == ["extra", "pkg/mod.so"]


def test_resolved_build_dependencies_parses_pip_output(tmp_path):
    log = tmp_path / "build.log"
    log.write_text(
        "Collecting cython\n"
        "  Successfully installed Cython-3.3.2 cmake-3.31.4 setuptools-80.9.0 setuptools-rust-1.10.2\n"
        "Successfully installed ddtrace-4.18.0rc1\n"
    )
    resolved = seeding._resolved_build_dependencies(log)
    assert resolved["cython"] == "3.3.2"
    assert resolved["setuptools-rust"] == "1.10.2"


def test_registered_seed_anchors_match_the_tree():
    root = Path(__file__).resolve().parents[2]
    for seed in seeds.SEEDS.values():
        assert (root / seed.path).read_text().count(seed.anchor) == 1, seed.name


def test_container_path(tmp_path):
    assert seeding.container_path(tmp_path, ".perf-explorer/wheels/a/x.whl") == "/src/.perf-explorer/wheels/a/x.whl"


REPLACING = seeds.Seed(
    name="test-replace",
    description="test",
    path="pkg/mod.py",
    anchor="    return value\n",
    body=lambda n: f"    # perf-seed:test-replace n={n}\n    return value * {n}\n",
    replace=True,
)


def test_replace_mode_substitutes_the_anchor():
    text = seeding.patched_text(SOURCE, REPLACING, 3)
    assert text == "def f(value):\n    # perf-seed:test-replace n=3\n    return value * 3\n"


def test_workload_dependent_seeds_declare_a_target_and_trigger():
    dependent = [s for s in seeds.SEEDS.values() if s.workload_dependent]
    assert {s.name for s in dependent} == {
        "sampling-cache-shrink",
        "sampling-tag-scan",
        "sampling-glob-slowpath",
        "encoder-long-string",
        "encoder-v05-table-miss",
    }
    for seed in dependent:
        assert seed.target in workloads.TARGETS and seed.trigger_description


@pytest.mark.parametrize("name", [n for n, s in seeds.SEEDS.items() if s.workload_dependent])
def test_workload_dependent_seeds_do_not_trigger_on_defaults(name):
    # A seed that fires on the default workload would be found by any strategy immediately.
    seed = seeds.get(name)
    spec, _ = workloads.validate(seed.target, {})
    assert not seed.trigger(spec, 32)


@pytest.mark.parametrize(
    "name,raw,n",
    [
        ("sampling-cache-shrink", {"services": 128, "stream": 2000, "span_tags": 0, "rule_tags": 0}, 32),
        # A large population read through a short stream: only 100 keys are ever live (found by the heuristic).
        ("sampling-cache-shrink", {"services": 5000, "stream": 100}, 32),
        (
            "sampling-glob-slowpath",
            {"pattern": "glob", "services": 2000, "access": "uniform", "stream": 2000, "span_tags": 0, "rule_tags": 0},
            40,
        ),
        ("sampling-tag-scan", {"span_tags": 16, "rule_tags": 1}, 10),
        ("encoder-long-string", {"spans_per_trace": 500, "tags_per_span": 8, "tag_value_length": 128}, 6),
        ("encoder-v05-table-miss", {"encoding": "v0.5"}, 10),
    ],
)
def test_workload_dependent_seeds_trigger_in_their_region(name, raw, n):
    seed = seeds.get(name)
    spec, errors = workloads.validate(seed.target, raw)
    assert errors == []
    assert seed.trigger(spec, n)


@pytest.mark.parametrize("name", sorted(seeds.SEEDS))
def test_every_registered_seed_patches_cleanly(name):
    seed = seeds.get(name)
    root = Path(__file__).resolve().parents[2]
    original = (root / seed.path).read_text()
    patched = seeding.patched_text(original, seed, 5)
    assert patched != original and seed.marker in patched
