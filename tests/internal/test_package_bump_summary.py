"""Tests for scripts/package_bump_summary.py, the body of the batch package-bump PR.

Git and PyPI are replaced by in-memory data so the tests stay hermetic.
"""

import datetime as dt
import importlib.util
import io
import json
import pathlib
import sys

import pytest


_SCRIPT_PATH = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "package_bump_summary.py"
NOW = dt.datetime(2026, 12, 3, 12, tzinfo=dt.timezone.utc)


@pytest.fixture(scope="module")
def summary():
    spec = importlib.util.spec_from_file_location("package_bump_summary", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def supported_versions(*entries):
    return json.dumps(
        [
            {"integrationName": integration, "libraryName": library, "versions": [{"tested": tested}]}
            for integration, library, tested in entries
        ]
    )


@pytest.fixture
def files(summary, monkeypatch):
    """Serve {(ref, path): content} instead of git."""
    content = {}
    monkeypatch.setattr(summary, "read_file", lambda ref, path: content.get((ref, path)))
    return content


def test_version_key_orders_like_pep440(summary):
    versions = ["10.0", "1.0.1", "1.0", "1.0.post1", "1.0rc1", "0.9", "1.0.dev3"]
    assert summary.sort_versions(versions) == ["0.9", "1.0.dev3", "1.0rc1", "1.0", "1.0.post1", "1.0.1", "10.0"]


def test_integration_changes_compare_tested_versions_across_runtimes(summary, files):
    files[("base", "supported_versions.json")] = supported_versions(
        ("flask", "flask", ["2.0.0", "3.1.0"]),
        ("redis", "redis", ["5.0.0"]),
        ("mariadb", "mariadb", []),
    )
    files[("new", "supported_versions.json")] = supported_versions(
        ("flask", "flask", ["2.0.0", "3.1.2"]),
        ("redis", "redis", ["5.0.0"]),
        ("mariadb", "mariadb", ["1.1.15"]),
    )

    changes = summary.integration_changes("base", "new")

    assert [(c["integration"], c["previous"], c["new"], c["latest_tested"]) for c in changes] == [
        ("flask", ["3.1.0"], ["3.1.2"], "3.1.2"),
        ("mariadb", [], ["1.1.15"], "1.1.15"),
    ]


def test_lock_changes_aggregate_pins_and_normalize_names(summary, files):
    files[("base", "tests/requirements_locks/a.txt")] = "# header\nFlask==3.1.0\ncoverage[toml]==7.17.3\nmock==5.1\n"
    files[("new", "tests/requirements_locks/a.txt")] = "# header\nflask==3.1.2\ncoverage[toml]==7.18.0\nmock==5.1\n"
    files[("base", "tests/requirements_locks/b.txt")] = "coverage==7.16.0\n"
    files[("new", "tests/requirements_locks/b.txt")] = "coverage==7.18.0\nnew-dep==1.0\n"
    paths = ["tests/requirements_locks/a.txt", "tests/requirements_locks/b.txt", "supported_versions.json"]

    changes = summary.lock_changes("base", "new", paths)

    assert dict(changes) == {
        "flask": {"previous": {"3.1.0"}, "new": {"3.1.2"}, "locks": 1},
        "coverage": {"previous": {"7.17.3", "7.16.0"}, "new": {"7.18.0"}, "locks": 2},
        "new-dep": {"previous": set(), "new": {"1.0"}, "locks": 1},
    }


def test_render_lists_updates_cooldown_other_deps_and_dropped(summary):
    integrations = [
        {"integration": "litellm", "package": "litellm", "previous": ["1.111.0"], "new": ["1.111.1"],
         "latest_tested": "1.111.1"},
    ]  # fmt: skip
    locks = {
        "litellm": {"previous": {"1.111.0"}, "new": {"1.111.1"}, "locks": 3},
        "coverage": {"previous": {"7.17.3"}, "new": {"7.18.0"}, "locks": 10},
    }
    releases = {
        "litellm": {
            "1.111.1": dt.datetime(2026, 11, 29, tzinfo=dt.timezone.utc),
            # A backport published inside the cooldown window is not a newer version.
            "1.108.22": dt.datetime(2026, 12, 2, tzinfo=dt.timezone.utc),
            "1.112.0": dt.datetime(2026, 12, 2, tzinfo=dt.timezone.utc),
            "1.113.0rc1": dt.datetime(2026, 12, 3, tzinfo=dt.timezone.utc),
        }
    }

    body = summary.render(integrations, locks, releases, ["redis"], NOW)

    assert "| litellm | litellm | 1.111.0 | 1.111.1 | 2026-11-29 |" in body
    assert "| litellm | litellm | 1.111.1 | 1.112.0 | 2026-12-02 | 1 |" in body
    assert "1.108.22" not in body
    assert "1.113.0rc1" not in body
    # The integration package is not repeated under the other dependencies.
    assert "<summary><b>Other dependency updates</b> (1 packages)</summary>" in body
    assert "| coverage | 7.17.3 | 7.18.0 | 10 |" in body
    assert "- `redis`" in body


def test_render_escapes_unexpected_values(summary):
    integrations = [
        {"integration": "x", "package": "@team|<b>", "previous": [], "new": ["1.0"], "latest_tested": "1.0"},
    ]

    body = summary.render(integrations, {}, {}, ["`evil`"], NOW)

    assert "@team" not in body
    assert "`evil`" not in body
    assert "| ? | x | - | 1.0 | - |" in body


def test_render_truncates_other_dependencies_only(summary):
    locks = {f"pkg{i}": {"previous": {"1.0"}, "new": {"2.0"}, "locks": 1} for i in range(5000)}

    body = summary.render([], locks, {}, ["redis"], NOW)

    assert len(body) <= summary.MAX_BODY
    assert "- `redis`" in body
    assert body.rstrip().endswith(summary.TRUNCATED + "\n\n</details>")


def test_pypi_releases_keeps_first_upload_per_version(summary, monkeypatch):
    payload = {
        "releases": {
            "1.0": [
                {"upload_time_iso_8601": "2026-11-02T10:00:00.000000Z"},
                {"upload_time_iso_8601": "2026-11-01T10:00:00.000000Z"},
            ],
            "0.9": [],
        }
    }
    monkeypatch.setattr(summary.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(payload).encode()))

    assert summary.pypi_releases("pkg") == {"1.0": dt.datetime(2026, 11, 1, 10, tzinfo=dt.timezone.utc)}


def test_pypi_releases_is_empty_when_pypi_fails(summary, monkeypatch):
    def fail(*args, **kwargs):
        raise summary.urllib.error.URLError("down")

    monkeypatch.setattr(summary.urllib.request, "urlopen", fail)

    assert summary.pypi_releases("pkg") == {}


def test_main_writes_fallback_body_on_error(summary, monkeypatch, tmp_path):
    def fail(*args):
        raise RuntimeError("git failed")

    output = tmp_path / "body.md"
    monkeypatch.setattr(summary, "changed_paths", fail)
    monkeypatch.setattr(sys, "argv", ["package_bump_summary.py", "--output", str(output)])

    assert summary.main() == 0
    assert output.read_text().startswith(summary.HEADER)
    assert "could not be generated" in output.read_text()
