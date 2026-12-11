"""CLI: compare and run-dir commands."""

import json

from perf_explorer.cli import iter_run_dir
from perf_explorer.cli import main
import pytest

from . import _support


def _write_pair(run_dir, scenario, config, factor=1.0, candidate=True):
    base_values = _support.process_values(50e-6, seed=1)
    cand_values = [[v * factor for v in p] for p in _support.process_values(50e-6, seed=2)]
    name = f"{scenario}-{config}"
    _support.write(
        run_dir / scenario / "baseline" / f"results.{config}.json", _support.pyperf_document(base_values, name=name)
    )
    if candidate:
        _support.write(
            run_dir / scenario / "candidate" / f"results.{config}.json",
            _support.pyperf_document(cand_values, name=name),
        )


def test_compare_json_output(tmp_path, capsys):
    _write_pair(tmp_path, "scn", "cfg", factor=1.05)
    base = tmp_path / "scn" / "baseline" / "results.cfg.json"
    cand = tmp_path / "scn" / "candidate" / "results.cfg.json"
    assert main(["compare", str(base), str(cand), "--json", "--baseline-ref", "aaa", "--meta", "seed=4"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["verdict"] == "regression"
    assert out["provenance"] == {"seed": "4", "baseline_ref": "aaa"}


def test_run_dir_ignores_directories_without_both_sides(tmp_path):
    _write_pair(tmp_path, "scn", "cfg")
    (tmp_path / "scn.invalid" / "leftovers").mkdir(parents=True)
    assert [(s, c) for s, c, _, _ in iter_run_dir(tmp_path)] == [("scn", "cfg")]


def test_run_dir_reports_missing_candidate_as_invalid(tmp_path, capsys):
    _write_pair(tmp_path, "scn", "cfg")
    _write_pair(tmp_path, "scn", "other", candidate=False)
    (tmp_path / "scn" / "candidate").mkdir(exist_ok=True)
    assert main(["run-dir", str(tmp_path), "--json"]) == 0
    out = {(e["scenario"], e["config"]): e for e in json.loads(capsys.readouterr().out)}
    assert out[("scn", "cfg")]["verdict"] == "no_change"
    assert out[("scn", "other")]["verdict"] == "invalid"
    assert out[("scn", "other")]["issues"][0]["code"] == "missing_result"


def test_run_dir_text_output(tmp_path, capsys):
    _write_pair(tmp_path, "scn", "cfg", factor=1.05)
    assert main(["run-dir", str(tmp_path)]) == 0
    assert capsys.readouterr().out.startswith("scn/cfg: REGRESSION")


def test_run_dir_without_pairs_errors(tmp_path):
    with pytest.raises(SystemExit):
        main(["run-dir", str(tmp_path)])


def test_bad_meta_errors(tmp_path):
    _write_pair(tmp_path, "scn", "cfg")
    base = tmp_path / "scn" / "baseline" / "results.cfg.json"
    with pytest.raises(SystemExit):
        main(["compare", str(base), str(base), "--meta", "novalue"])
