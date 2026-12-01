"""Interactive campaigns (start / measure / investigate / status / stop / report), without Docker."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess

from perf_explorer import explore_cli
from perf_explorer import seeding
from perf_explorer import seeds
from perf_explorer.campaign import Budget
from perf_explorer.campaign import Campaign
import pytest

from .test_campaign import FakeSession


class FakeInteractiveSession(FakeSession):
    """A FakeSession that start() and attach() hand back, standing in for the container session."""

    instances: dict[str, FakeInteractiveSession] = {}

    def __init__(self, root, baseline, candidate, image=None, session_id="s1"):
        super().__init__(lambda s: s["rules"] >= 8)
        self.id = session_id
        self.labels = {"baseline": baseline, "candidate": candidate}
        self.closed = False
        FakeInteractiveSession.instances[session_id] = self

    def start(self):
        return self

    def describe(self):
        return {"session": self.id, "labels": self.labels, "wheel_sha256": {"baseline": "a" * 64}}

    def close(self):
        self.closed = True

    @classmethod
    def attach(cls, root, session_id):
        return cls.instances[session_id]


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys):
    FakeInteractiveSession.instances = {}
    monkeypatch.setattr(explore_cli, "Session", FakeInteractiveSession)

    def run(*argv):
        assert explore_cli.main(list(argv), root=tmp_path) == 0
        out = capsys.readouterr().out
        try:
            return json.loads(out)
        except ValueError:
            return out

    return run


def test_interactive_campaign_end_to_end(cli, tmp_path):
    started = cli(
        "start", "--target", "sampling", "--baseline", "b", "--candidate", "c", "--budget", "30", "--campaign", "x"
    )
    assert started["campaign"] == "x" and started["budget"] == 30

    miss = cli("measure", "--campaign", "x", "--spec", "{}", "--hypothesis", "defaults")
    assert miss["verdict"] == "no_change" and miss["budget_remaining"] == 29
    hit = cli("measure", "--campaign", "x", "--spec", '{"rules": 12}', "--hypothesis", "many rules")
    assert hit["verdict"] == "regression"

    # Each command is a separate process in real use: state must come back from the files.
    status = cli("status", "--campaign", "x")
    assert status["budget"] == {"used": 2, "remaining": 28}
    assert [e["note"] for e in status["experiments"]] == ["defaults", "many rules"]

    outcome = cli("investigate", "--campaign", "x", "--spec", '{"rules": 12}', "--hypothesis", "rules scale cost")
    assert outcome["status"] == "confirmed" and outcome["finding"]["spec"]["rules"] == 12

    stopped = cli("stop", "--campaign", "x", "--summary", "cost grows with the number of rules")
    assert len(stopped["findings"]) == 1
    assert FakeInteractiveSession.instances["s1"].closed
    report = (tmp_path / ".perf-explorer" / "campaigns" / "x" / "report.md").read_text()
    assert "Verdict: regression found" in report and "`rules=12`" in report
    assert "cost grows with the number of rules" in report

    with pytest.raises(SystemExit, match="is stopped"):
        cli("measure", "--campaign", "x", "--spec", "{}", "--hypothesis", "after stop")


def test_measure_rejects_bad_json_and_unknown_campaigns(cli):
    cli("start", "--target", "sampling", "--baseline", "b", "--candidate", "c", "--campaign", "y")
    with pytest.raises(SystemExit, match="JSON object"):
        cli("measure", "--campaign", "y", "--spec", "[1, 2]", "--hypothesis", "h")
    with pytest.raises(SystemExit, match="no campaign"):
        cli("status", "--campaign", "missing")


def test_report_for_a_campaign_without_findings(cli):
    cli("start", "--target", "sampling", "--baseline", "b", "--candidate", "c", "--campaign", "z")
    cli("measure", "--campaign", "z", "--spec", '{"rules": 2}', "--hypothesis", "two rules")
    text = cli("report", "--campaign", "z")
    assert "no regression found within the budget" in text and "not proof" in text
    assert "| 1 | explore | `rules=2` | no_change |" in text


def test_report_flags_consistent_slowdowns_below_the_threshold(cli, tmp_path):
    class SlightlySlower(FakeInteractiveSession):
        def run(self, target, spec, processes=20, order_seed=None, settings=None):
            record = super().run(target, spec, processes, order_seed, settings)
            # Significant but below the 5% threshold: the oracle would say no_change.
            record.update(verdict="no_change", effect=0.015, ci_low=0.005, ci_high=0.025)
            return record

    explore_cli.Session = SlightlySlower
    cli("start", "--target", "sampling", "--baseline", "b", "--candidate", "c", "--campaign", "small")
    cli("measure", "--campaign", "small", "--spec", "{}", "--hypothesis", "defaults")
    cli("measure", "--campaign", "small", "--spec", '{"seed": 7}', "--hypothesis", "noise check")
    text = cli("report", "--campaign", "small")
    assert "Possible small regression below the threshold" in text and "measurements 1, 2" in text
    # The repeat with a different seed is shown as such, not as the defaults.
    assert "| 2 | explore | `seed=7` |" in text


def test_report_does_not_flag_a_single_or_inconsistent_small_effect(cli):
    cli("start", "--target", "sampling", "--baseline", "b", "--candidate", "c", "--campaign", "noisy")
    cli("measure", "--campaign", "noisy", "--spec", '{"rules": 2}', "--hypothesis", "h")
    assert "Possible small regression" not in cli("report", "--campaign", "noisy")


def test_skill_requires_a_call_path_check():
    skill = (Path(__file__).resolve().parents[2] / ".agents" / "skills" / "investigate-perf" / "SKILL.md").read_text()
    assert "actually reached by the" in skill and "timed operation" in skill
    assert "possible small regression" in skill


def test_resume_restores_budget_history_and_findings(tmp_path):
    first = Campaign(FakeSession(lambda s: s["rules"] >= 4), "sampling", tmp_path / "c", Budget(40), strategy="t")
    first.measure({"rules": 2}, note="a")
    first.investigate({"rules": 6, "stream": 700}, hypothesis="h")
    resumed = Campaign(FakeSession(lambda s: False), "sampling", tmp_path / "c", Budget(40), strategy="t").resume()
    assert resumed.budget.used == first.budget.used
    assert len(resumed.history) == len(first.history)
    assert [f.spec for f in resumed.findings] == [f.spec for f in first.findings]


def test_build_ref_rejects_an_unknown_ref(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    with pytest.raises(seeding.SeedError, match="unknown git ref"):
        seeding.build_ref(tmp_path, "x", "no-such-ref", image="unused")


def test_force_recompile_tolerates_a_seed_file_missing_at_an_older_ref(tmp_path):
    seed = seeds.Seed(
        name="t", description="t", path="pkg/gone.pyx", anchor="x", body=lambda n: "", compiled_outputs=("build/x",)
    )
    assert seeding.force_recompile(tmp_path, seed) == []
    assert not (tmp_path / "pkg" / "gone.pyx").exists()


def test_skill_file_documents_every_interactive_command():
    skill = (Path(__file__).resolve().parents[2] / ".agents" / "skills" / "investigate-perf" / "SKILL.md").read_text()
    for command in ("start", "measure", "investigate", "status", "stop"):
        assert f"scripts/perf-explore {command}" in skill
    assert "scripts/perf-seed build --label" in skill and "--ref" in skill
