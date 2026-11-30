"""Campaign budget, confirmation, minimization and the non-AI strategies, against a fake session."""

from __future__ import annotations

from perf_explorer import oracle
from perf_explorer import strategies
from perf_explorer import workloads
from perf_explorer.campaign import Budget
from perf_explorer.campaign import BudgetExhausted
from perf_explorer.campaign import Campaign
import pytest


class FakeSession:
    """Reports a regression of `effect` whenever predicate(spec) holds, and no change otherwise."""

    def __init__(self, predicate, effect=0.06):
        self.predicate = predicate
        self.effect = effect
        self.runs = []

    def run(self, target, spec, processes=20, order_seed=None, settings=None):
        self.runs.append(spec)
        hit = self.predicate(spec)
        effect = self.effect if hit else 0.001
        return {
            "verdict": oracle.REGRESSION if hit else oracle.NO_CHANGE,
            "effect": effect,
            "ci_low": effect - 0.01 if hit else -0.01,
            "ci_high": effect + 0.01,
            "p_value": 0.001 if hit else 0.5,
            "baseline": {"median_of_process_means": 1e-5},
            "candidate": {"median_of_process_means": 1e-5 * (1 + effect)},
            "issues": [],
            "provenance": {"experiment": f"exp-{len(self.runs):04d}"},
            "elapsed_s": 0.0,
        }


def _campaign(tmp_path, predicate, budget=40, target="sampling"):
    return Campaign(FakeSession(predicate), target, tmp_path / "c", Budget(budget), strategy="test")


def test_invalid_spec_costs_no_budget(tmp_path):
    campaign = _campaign(tmp_path, lambda s: True)
    result = campaign.measure({"rules": 0})
    assert result["error"] == "invalid spec"
    assert campaign.budget.used == 0


def test_a_failed_experiment_is_recorded_and_does_not_end_the_campaign(tmp_path):
    class FlakySession(FakeSession):
        def run(self, *args, **kwargs):
            if not self.runs:
                self.runs.append("crashed")
                raise RuntimeError("worker failed")
            return super().run(*args, **kwargs)

    campaign = Campaign(FlakySession(lambda s: False), "sampling", tmp_path / "c", Budget(5), strategy="test")
    first = campaign.measure({})
    assert first["error"] == "experiment failed" and campaign.budget.used == 1
    assert campaign.history[0]["result"]["verdict"] == "error"
    assert campaign.measure({})["verdict"] == oracle.NO_CHANGE


def test_budget_is_enforced(tmp_path):
    campaign = _campaign(tmp_path, lambda s: False, budget=2)
    campaign.measure({})
    campaign.measure({})
    with pytest.raises(BudgetExhausted):
        campaign.measure({})


def test_confirm_requires_a_majority_of_slow_repeats(tmp_path):
    results = iter([True, False, True])
    campaign = _campaign(tmp_path, lambda s: next(results))
    confirmation = campaign.confirm({})
    assert confirmation["confirmed"] and confirmation["regressions"] == 2
    results = iter([True, False, False])
    campaign = _campaign(tmp_path, lambda s: next(results))
    assert not campaign.confirm({})["confirmed"]


def test_minimize_resets_everything_for_a_constant_cost_regression(tmp_path):
    # Mirrors the smoke campaign: span_tags could only be reset after rule_tags, which needs a second pass.
    campaign = _campaign(tmp_path, lambda s: True)
    spec, _ = workloads.validate(
        "sampling", {"rules": 7, "services": 300, "span_tags": 28, "rule_tags": 3, "stream": 900, "seed": 5}
    )
    minimized, changed = campaign.minimize(spec, effect=0.06)
    defaults = workloads.SAMPLING.defaults()
    assert changed
    assert {k: v for k, v in minimized.items() if k != "seed"} == {k: v for k, v in defaults.items() if k != "seed"}


def test_minimize_keeps_the_fields_the_regression_needs(tmp_path):
    campaign = _campaign(tmp_path, lambda s: s["span_tags"] >= 10 and s["services"] > 256)
    spec, _ = workloads.validate("sampling", {"rules": 5, "services": 1000, "span_tags": 20, "rule_tags": 2})
    minimized, changed = campaign.minimize(spec, effect=0.06)
    assert changed
    assert minimized["span_tags"] == 20 and minimized["services"] == 1000
    assert minimized["rules"] == 1 and minimized["rule_tags"] == 0


def test_minimize_never_measures_inactive_fields_or_repeats_a_trial(tmp_path):
    campaign = _campaign(tmp_path, lambda s: s["rules"] > 1)
    spec, _ = workloads.validate("sampling", {"rules": 4, "access": "cyclic", "zipf_s": 2.9})
    campaign.minimize(spec, effect=0.06)
    notes = [e["note"] for e in campaign.history]
    assert not any("zipf_s" in n for n in notes)
    measured = [workloads.spec_id("sampling", s) for s in campaign.session.runs]
    assert len(measured) == len(set(measured))


def test_minimize_leaves_budget_for_reconfirmation(tmp_path):
    campaign = _campaign(tmp_path, lambda s: True, budget=5)
    spec, _ = workloads.validate("sampling", {"rules": 7, "services": 300, "stream": 900})
    campaign.minimize(spec, effect=0.06)
    assert campaign.budget.remaining >= campaign.confirm_repeats


def test_investigate_records_a_minimized_confirmed_finding(tmp_path):
    campaign = _campaign(tmp_path, lambda s: s["rules"] >= 4)
    spec, _ = workloads.validate("sampling", {"rules": 6, "stream": 700})
    outcome = campaign.investigate(spec, hypothesis="many rules")
    assert outcome["status"] == "confirmed"
    finding = outcome["finding"]
    assert finding["minimized"] and finding["spec"]["rules"] == 6 and finding["spec"]["stream"] == 100
    assert (tmp_path / "c" / "findings.jsonl").read_text().count("\n") == 1


@pytest.mark.parametrize("strategy_cls", [strategies.RandomStrategy, strategies.HeuristicStrategy])
@pytest.mark.parametrize("target", sorted(workloads.TARGETS))
def test_strategies_only_propose_valid_specs(strategy_cls, target):
    proposals = strategy_cls(target, seed=3).proposals()
    for _ in range(40):
        spec, note = next(proposals)
        assert workloads.validate(target, spec)[1] == [], note


@pytest.mark.parametrize("target", sorted(workloads.TARGETS))
def test_heuristic_strategy_never_proposes_the_same_workload_twice(target):
    proposals = strategies.HeuristicStrategy(target, seed=0).proposals()
    ids = [workloads.spec_id(target, next(proposals)[0]) for _ in range(30)]
    assert len(ids) == len(set(ids))


def test_heuristic_strategy_finds_a_single_factor_regression(tmp_path):
    campaign = _campaign(tmp_path, lambda s: s["pattern"] == "glob", budget=60)
    summary = strategies.run_search(campaign, strategies.HeuristicStrategy("sampling", seed=0))
    assert len(summary["findings"]) == 1
    assert summary["findings"][0]["spec"]["pattern"] == "glob"


def test_run_search_stops_when_the_budget_is_spent(tmp_path):
    campaign = _campaign(tmp_path, lambda s: False, budget=7, target="encoding")
    summary = strategies.run_search(campaign, strategies.RandomStrategy("encoding", seed=1))
    assert summary["measurements"] == 7 and summary["findings"] == []


def test_run_search_stops_on_a_strategy_that_only_proposes_invalid_specs(tmp_path):
    # Invalid proposals cost no budget, so without a guard this would loop forever.
    campaign = _campaign(tmp_path, lambda s: False, budget=7, target="sampling")
    with pytest.raises(strategies.StrategyError, match="invalid proposals in a row"):
        strategies.run_search(campaign, strategies.RandomStrategy("encoding", seed=1))
    assert campaign.budget.used == 0


def test_run_search_skips_failed_experiments_without_crashing(tmp_path):
    # A failed experiment returns an error without "problems"; it must not count as an invalid
    # proposal (which once raised KeyError after enough failures in a row).
    class BrokenSession(FakeSession):
        def run(self, *args, **kwargs):
            raise RuntimeError("container gone")

    campaign = Campaign(BrokenSession(lambda s: False), "sampling", tmp_path / "c", Budget(30), strategy="test")
    summary = strategies.run_search(campaign, strategies.RandomStrategy("sampling", seed=1), max_invalid_in_a_row=3)
    assert summary["measurements"] == 30 and summary["findings"] == []
