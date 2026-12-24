"""CLI: dispatch, exit codes and evidence files."""

from __future__ import annotations

import json

from package_split.cli import _scope_dir
from package_split.cli import main

from ._support import make_tree


FILES = {
    "__init__.py": "",
    "lib.py": "def f():\n    pass\n",
    "consumer.py": "from pkg.lib import f\nf()\n",
}


def test_no_command_exits_two(capsys):
    assert main([]) == 2


def test_api_usage_writes_evidence(tmp_path, monkeypatch, capsys):
    make_tree(tmp_path, "pkg", FILES)
    monkeypatch.chdir(tmp_path)

    assert main(["--output", "out", "api-usage", "--module", "pkg.lib", "--source-path", "pkg"]) == 0

    data = json.loads((tmp_path / "out" / "api-usage" / _scope_dir(["pkg"]) / "pkg.lib" / "api-usage.json").read_text())
    assert data["target"] == "pkg.lib"
    assert data["source_paths"] == ["pkg"]
    assert data["consumer_files"] == 1
    assert set(data["symbols"]) == {"f"}


def test_evidence_is_scoped_and_never_clobbers(tmp_path, monkeypatch, capsys):
    # The workflow inventories the same target over several scopes
    # (production, then tests); each scope writes its own evidence file so
    # earlier runs survive instead of being silently overwritten.
    make_tree(tmp_path, "pkg", FILES)
    monkeypatch.chdir(tmp_path)

    assert main(["--output", "out", "api-usage", "--module", "pkg.lib", "--source-path", "pkg"]) == 0
    assert main(["--output", "out", "api-usage", "--module", "pkg.lib", "--source-path", "."]) == 0

    scoped = tmp_path / "out" / "api-usage" / _scope_dir(["pkg"]) / "pkg.lib" / "api-usage.json"
    whole = tmp_path / "out" / "api-usage" / _scope_dir(["."]) / "pkg.lib" / "api-usage.json"
    assert scoped.is_file() and whole.is_file()
    assert json.loads(scoped.read_text())["source_paths"] == ["pkg"]
    assert json.loads(whole.read_text())["source_paths"] == ["."]


def test_scope_encoding_distinguishes_ambiguous_paths():
    assert _scope_dir(["foo/bar"]) != _scope_dir(["foo_bar"])
    assert _scope_dir(["foo", "bar"]) != _scope_dir(["foo__bar"])
    assert _scope_dir(["/foo"]) != _scope_dir(["foo"])


def test_api_surface_writes_evidence(tmp_path, monkeypatch, capsys):
    make_tree(tmp_path, "pkg", FILES)
    monkeypatch.chdir(tmp_path)

    assert main(["--output", "out", "api-surface", "--source-path", "pkg"]) == 0
    assert (tmp_path / "out" / "api-surface" / _scope_dir(["pkg"]) / "api-surface.json").is_file()


def test_missing_source_path_exits_two(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    assert main(["api-usage", "--module", "pkg.lib", "--source-path", "missing"]) == 2
    assert "source path does not exist" in capsys.readouterr().err


def test_missing_explicit_zones_exits_two(tmp_path, monkeypatch, capsys):
    make_tree(tmp_path, "pkg", FILES)
    monkeypatch.chdir(tmp_path)

    assert main(["api-surface", "--source-path", "pkg", "--zones", "missing.json"]) == 2


def test_import_roots_follow_src_layout(tmp_path, monkeypatch, capsys):
    make_tree(tmp_path / "src", "pkg", FILES)
    monkeypatch.chdir(tmp_path)

    assert main(["--output", "out", "api-surface", "--source-path", "src/pkg"]) == 0
    data = json.loads((tmp_path / "out" / "api-surface" / _scope_dir(["src/pkg"]) / "api-surface.json").read_text())
    assert data["report"]["roots"] == ["pkg"]


def test_current_directory_source_path(tmp_path, monkeypatch, capsys):
    make_tree(tmp_path, "pkg", FILES)
    monkeypatch.chdir(tmp_path)

    assert main(["--output", "out", "api-usage", "--module", "pkg.lib", "--source-path", "."]) == 0


def test_allow_absent_target_scans_consumer_only_scope(tmp_path, monkeypatch, capsys):
    # tests/ contains consumers of a module that lives under ddtrace/ (or
    # here: pkg-consumers of a target defined outside the scanned scope).
    make_tree(tmp_path, "pkg", FILES)
    consumer_only = tmp_path / "tests" / "test_it.py"
    consumer_only.parent.mkdir(parents=True)
    consumer_only.write_text("from pkg.lib import f\nf()\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    # Without the flag this fails closed (typo protection).
    assert main(["--output", "out", "api-usage", "--module", "pkg.lib", "--source-path", "tests"]) == 2
    assert "--allow-absent-target" in capsys.readouterr().err

    assert (
        main(["--output", "out", "api-usage", "--module", "pkg.lib", "--source-path", "tests", "--allow-absent-target"])
        == 0
    )
    data = json.loads(
        (tmp_path / "out" / "api-usage" / _scope_dir(["tests"]) / "pkg.lib" / "api-usage.json").read_text()
    )
    assert data["consumer_files"] == 1
    assert set(data["symbols"]) == {"f"}


def test_api_migration_joins_calls_through_reexports(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path.parent)
    pkg = tmp_path / "consumer"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "facade.py").write_text("from consumer.paths import relative_path as relative_path\n", encoding="utf-8")
    (pkg / "wildcard.py").write_text("from consumer.paths import *\n", encoding="utf-8")
    (pkg / "uses.py").write_text(
        "from consumer.facade import relative_path as relative\n"
        "class C:\n"
        "    def report(self, path, root, options):\n"
        "        a = relative(path, root)\n"
        "        b = relative(path, root, **options)\n"
        "        c = relative(path, root, x='test', y='secret fixture value')\n"
        "        return a, b, c\n",
        encoding="utf-8",
    )
    change = {
        "symbol": "consumer.paths.relative_path",
        "distribution": "provider-dist",
        "kind": "signature_changed",
        "before": {
            "parameters": [{"name": "y", "kind": "keyword-only", "default": "None"}],
            "returns": "str | None",
            "overloads": [],
        },
        "after": {
            "parameters": [
                {"name": "x", "kind": "keyword-only", "default": None},
                {"name": "y", "kind": "keyword-only", "default": None},
            ],
            "returns": "str",
            "overloads": [],
        },
    }
    artifact = tmp_path / "api-diff.json"
    artifact.write_text(json.dumps({"schema_version": 1, "changes": [change]}), encoding="utf-8")
    args = ["api-migration", "--changes", str(artifact), "--consumer-root", str(tmp_path), "--source-path", "consumer"]
    assert main(args) == 0
    output = capsys.readouterr().out
    assert "secret fixture value" not in output
    report = json.loads(output)
    assert report["files_scanned"] == 4
    (result,) = report["changes"]
    assert result["before"]["returns"] == "str | None"
    calls = [use for use in result["usages"] if use["kind"] == "call"]
    assert [use["location"] for use in calls] == ["consumer/uses.py:4", "consumer/uses.py:5", "consumer/uses.py:6"]
    assert all(use["caller"] == "consumer.uses.C.report" for use in calls)
    assert calls[0]["callee"] == "relative"
    assert [use["missing_new_required_keywords"] for use in calls] == [["x", "y"], [], []]
    (wildcard,) = [use for use in result["usages"] if use["wildcard_module"]]
    assert wildcard["location"] == "consumer/wildcard.py:1"


def test_api_migration_rejects_unknown_schema(tmp_path, capsys):
    artifact = tmp_path / "api-diff.json"
    artifact.write_text('{"schema_version": 2, "changes": []}', encoding="utf-8")
    assert main(["api-migration", "--changes", str(artifact)]) == 2
    assert "schema_version 1" in capsys.readouterr().err


def test_invalid_target_cannot_escape_output(tmp_path, monkeypatch, capsys):
    make_tree(tmp_path, "pkg", FILES)
    monkeypatch.chdir(tmp_path)
    outside = tmp_path / "outside"
    assert main(["--output", "out", "api-usage", "--module", str(outside), "--allow-absent-target"]) == 2
    assert not outside.exists()
    assert "dotted module name" in capsys.readouterr().err


def test_zones_values_must_be_strings(tmp_path, monkeypatch, capsys):
    make_tree(tmp_path, "pkg", FILES)
    (tmp_path / "layers.json").write_text('{"zones": {"pkg": []}}', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert main(["api-surface", "--source-path", "pkg", "--zones", "layers.json"]) == 2
    assert "map strings to strings" in capsys.readouterr().err


def test_zones_file_without_mapping_exits_two(tmp_path, monkeypatch, capsys):
    make_tree(tmp_path, "pkg", FILES)
    (tmp_path / "layers.json").write_text('{"zone": {}}', encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert main(["api-surface", "--source-path", "pkg", "--zones", "layers.json"]) == 2
    assert "no 'zones' mapping" in capsys.readouterr().err


def test_unparsable_files_are_skipped_and_reported(tmp_path, monkeypatch, capsys):
    make_tree(tmp_path, "pkg", FILES | {"broken.py": "def (:\n"})
    monkeypatch.chdir(tmp_path)

    assert main(["--output", "out", "api-usage", "--module", "pkg.lib", "--source-path", "pkg"]) == 0
    assert "pkg/broken.py" in capsys.readouterr().err
    data = json.loads((tmp_path / "out" / "api-usage" / _scope_dir(["pkg"]) / "pkg.lib" / "api-usage.json").read_text())
    assert data["consumer_files"] == 1
    assert data["unparsed"][0].startswith("pkg/broken.py")
