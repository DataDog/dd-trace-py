"""Oracle verdicts and contamination checks on synthetic pyperf results."""

from perf_explorer import oracle
from perf_explorer import results
import pytest

from . import _support


CENTER = 50e-6


def _compare(tmp_path, base_doc, cand_doc, **settings):
    base = _support.write(tmp_path / "baseline.json", base_doc)
    cand = _support.write(tmp_path / "candidate.json", cand_doc)
    return oracle.compare_files(base, cand, oracle.Settings(**settings))


def _doc(factor=1.0, seed=0, **kwargs):
    values = [[v * factor for v in p] for p in _support.process_values(CENTER, seed=seed)]
    return _support.pyperf_document(values, **kwargs)


def _codes(verdict):
    return {(i.code, i.fatal) for i in verdict.issues}


def test_unchanged_code_is_no_change(tmp_path):
    verdict = _compare(tmp_path, _doc(seed=1), _doc(seed=2))
    assert verdict.verdict == oracle.NO_CHANGE
    assert verdict.ci_low < 0 < verdict.ci_high


@pytest.mark.parametrize("factor,expected", [(1.05, oracle.REGRESSION), (0.95, oracle.IMPROVEMENT)])
def test_clear_shift_is_detected(tmp_path, factor, expected):
    verdict = _compare(tmp_path, _doc(seed=1), _doc(factor, seed=2))
    assert verdict.verdict == expected
    assert verdict.effect == pytest.approx(factor - 1, abs=0.01)
    assert verdict.p_value < 0.05


def test_min_effect_suppresses_small_significant_change(tmp_path):
    verdict = _compare(tmp_path, _doc(seed=1), _doc(1.05, seed=2), min_effect=0.10)
    assert verdict.verdict == oracle.NO_CHANGE
    assert "below the minimum effect" in verdict.reason


def test_single_slow_process_does_not_create_a_verdict(tmp_path):
    # Mirrors an observed A/A run: one worker ran about 2.8x slower on all of its values.
    values = _support.process_values(CENTER, seed=1)
    values[5] = [v * 2.8 for v in values[5]]
    verdict = _compare(tmp_path, _support.pyperf_document(values), _doc(seed=2))
    assert verdict.verdict == oracle.NO_CHANGE
    assert ("outlier_processes", False) in _codes(verdict)


def test_many_outlier_processes_are_invalid(tmp_path):
    values = _support.process_values(CENTER, seed=1)
    for i in range(6):
        values[i] = [v * 3 for v in values[i]]
    verdict = _compare(tmp_path, _support.pyperf_document(values), _doc(seed=2))
    assert verdict.verdict == oracle.INVALID
    assert ("outlier_processes", True) in _codes(verdict)


def test_suspend_is_invalid(tmp_path):
    # Mirrors an observed run: 13 minutes of wall-clock time passed that the VM's uptime never saw.
    verdict = _compare(tmp_path, _doc(seed=1), _doc(seed=2, unseen={18: 760.0}))
    assert verdict.verdict == oracle.INVALID
    assert ("suspended", True) in _codes(verdict)
    assert verdict.effect is None


def test_stall_without_suspend_is_invalid(tmp_path):
    verdict = _compare(tmp_path, _doc(seed=1), _doc(seed=2, gaps={10: 120.0}))
    assert verdict.verdict == oracle.INVALID
    assert ("stall", True) in _codes(verdict)
    assert ("suspended", True) not in _codes(verdict)


def test_too_few_processes_is_invalid(tmp_path):
    short = _support.pyperf_document(_support.process_values(CENTER, processes=5, seed=2))
    verdict = _compare(tmp_path, _doc(seed=1), short)
    assert verdict.verdict == oracle.INVALID
    assert ("too_few_processes", True) in _codes(verdict)


def test_environment_mismatch_is_invalid(tmp_path):
    other = dict(_support.ENVIRONMENT, python_version="3.13.1 (64-bit)")
    verdict = _compare(tmp_path, _doc(seed=1), _doc(seed=2, environment=other))
    assert verdict.verdict == oracle.INVALID
    assert ("environment_mismatch", True) in _codes(verdict)


def test_name_mismatch_is_invalid(tmp_path):
    verdict = _compare(tmp_path, _doc(seed=1), _doc(seed=2, name="other-config"))
    assert verdict.verdict == oracle.INVALID
    assert ("name_mismatch", True) in _codes(verdict)


def test_baseline_far_from_reference_is_invalid(tmp_path):
    verdict = _compare(tmp_path, _doc(2.5, seed=1), _doc(2.5, seed=2), reference_median=CENTER)
    assert verdict.verdict == oracle.INVALID
    assert ("baseline_out_of_range", True) in _codes(verdict)


def test_candidate_far_from_reference_is_still_compared(tmp_path):
    # A large regression is exactly what the explorer looks for, so only the baseline is range-checked.
    verdict = _compare(tmp_path, _doc(seed=1), _doc(3.0, seed=2), reference_median=CENTER)
    assert verdict.verdict == oracle.REGRESSION


def test_high_load_is_a_warning_only(tmp_path):
    verdict = _compare(tmp_path, _doc(seed=1), _doc(seed=2, load=20.0))
    assert verdict.verdict == oracle.NO_CHANGE
    assert ("high_load", False) in _codes(verdict)


def test_verdict_is_reproducible_and_records_provenance(tmp_path):
    base = _support.write(tmp_path / "b.json", _doc(seed=1))
    cand = _support.write(tmp_path / "c.json", _doc(1.02, seed=2))
    provenance = {"baseline_ref": "abc", "candidate_ref": "def", "workload_seed": "7"}
    first = oracle.compare_files(base, cand, provenance=provenance).to_dict()
    second = oracle.compare_files(base, cand, provenance=provenance).to_dict()
    assert first == second
    assert first["provenance"] == provenance
    assert first["baseline"]["sha256"] == results.load(base).sha256
    assert first["oracle_version"] == oracle.ORACLE_VERSION


def test_load_rejects_multi_benchmark_files(tmp_path):
    doc = _doc(seed=1)
    doc["benchmarks"].append(doc["benchmarks"][0])
    path = _support.write(tmp_path / "multi.json", doc)
    with pytest.raises(ValueError):
        results.load(path)


def test_load_skips_calibration_runs(tmp_path):
    path = _support.write(tmp_path / "r.json", _doc(seed=1))
    loaded = results.load(path)
    assert loaded.calibration_runs == 1
    assert len(loaded.processes) == 20
    assert all(len(p.values) == 3 for p in loaded.processes)
