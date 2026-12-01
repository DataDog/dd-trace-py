"""replay and reproduce against campaigns recorded with real pyperf-format files, without Docker."""

from __future__ import annotations

import json
from types import SimpleNamespace

from perf_explorer import agent
from perf_explorer import oracle
from perf_explorer import replay
from perf_explorer import strategies
from perf_explorer import workloads
from perf_explorer.campaign import Budget
from perf_explorer.campaign import Campaign
import pytest

from . import _support
from .test_agent import FakeClient
from .test_agent import response
from .test_agent import tool


class FileSession:
    """Writes pyperf result files and verdicts the way Session.run does, with a synthetic slowdown."""

    def __init__(self, root, session_id, predicate, slowdown=1.3):
        self.root = root
        self.id = session_id
        self.dir = root / ".perf-explorer" / "sessions" / session_id
        self.predicate = predicate
        self.slowdown = slowdown
        self.experiments = 0
        self.labels = {"baseline": "a", "candidate": "b"}
        self.manifests = {"baseline": {}, "candidate": {}}

    def run(self, target, spec, processes=20, order_seed=None, settings=None):
        self.experiments += 1
        name = f"exp-{self.experiments:04d}"
        exp_dir = self.dir / name
        factor = self.slowdown if self.predicate(spec) else 1.0
        seed = order_seed or self.experiments
        base = _support.process_values(50e-6, seed=seed)
        cand = [[v * factor for v in p] for p in _support.process_values(50e-6, seed=seed + 7)]
        _support.write(exp_dir / "baseline.json", _support.pyperf_document(base, name="w"))
        _support.write(exp_dir / "candidate.json", _support.pyperf_document(cand, name="w"))
        provenance = {"session": self.id, "experiment": name, "spec_id": workloads.spec_id(target, spec)}
        verdict = oracle.compare_files(exp_dir / "baseline.json", exp_dir / "candidate.json", settings, provenance)
        record = verdict.to_dict()
        record.update({"spec": spec, "elapsed_s": 1.0, "loops": 1})
        (exp_dir / "verdict.json").write_text(json.dumps(record, default=str))
        return record


def _record(root, name, strategy, predicate, run):
    session = FileSession(root, f"s-{name}", predicate)
    directory = root / ".perf-explorer" / "campaigns" / name
    campaign = Campaign(session, "sampling", directory, Budget(20), strategy=strategy)
    config = {
        "campaign": name,
        "target": "sampling",
        "strategy": strategy,
        "budget": 20,
        "seed": 3,
        "processes": 20,
        "confirm_repeats": 3,
        "session": {"session": session.id, "labels": session.labels, "wheel_sha256": {}},
    }
    (directory / "campaign.json").write_text(json.dumps(config))
    run(campaign)
    return directory


@pytest.mark.parametrize("strategy_cls", [strategies.RandomStrategy, strategies.HeuristicStrategy])
def test_search_campaigns_replay_identically(tmp_path, strategy_cls):
    name = strategy_cls.name

    def run(campaign):
        strategies.run_search(campaign, strategy_cls("sampling", 3))

    _record(tmp_path, name, name, lambda s: s["rules"] >= 8 or s["pattern"] != "exact", run)
    result = replay.replay(tmp_path, name)
    assert result["comparison"]["identical"], result
    assert result["comparison"]["findings_match"] is True
    assert result["original_findings"] == result["replayed_findings"]


def test_agent_campaigns_replay_identically_without_model_calls(tmp_path):
    def run(campaign):
        client = FakeClient(
            [
                response(tool("run_experiment", spec={}, hypothesis="defaults")),
                response(tool("run_experiment", spec={"rules": 12}, hypothesis="many rules")),
                response(tool("investigate", spec={"rules": 12}, hypothesis="rules scale cost")),
            ]
        )
        args = SimpleNamespace(model="m", effort="high", show_diff=False, no_fallbacks=True, stop_after=1)
        agent.run_agent(campaign, tmp_path, args, client=client)

    _record(tmp_path, "ag", "agent", lambda s: s["rules"] >= 8, run)
    result = replay.replay(tmp_path, "ag")
    assert result["comparison"]["identical"], result
    assert result["replayed_findings"] and result["comparison"]["findings_match"]


def test_replay_reports_the_first_divergence(tmp_path):
    directory = _record(
        tmp_path,
        "rnd",
        "random",
        lambda s: False,
        lambda c: strategies.run_search(c, strategies.RandomStrategy("sampling", 3)),
    )
    ledger = (directory / "ledger.jsonl").read_text().splitlines()
    tampered = json.loads(ledger[2])
    tampered["spec_id"] = "000000000000"
    ledger[2] = json.dumps(tampered)
    (directory / "ledger.jsonl").write_text("\n".join(ledger) + "\n")
    result = replay.replay(tmp_path, "rnd")
    assert not result["comparison"]["identical"]
    assert "step 3" in result["comparison"]["divergence"]


def test_replay_recomputes_verdicts_from_raw_results(tmp_path):
    # A changed oracle setting in the recorded verdict is honored: replay re-scores from raw data.
    directory = _record(
        tmp_path,
        "rs",
        "random",
        lambda s: False,
        lambda c: strategies.run_search(c, strategies.RandomStrategy("sampling", 3)),
    )
    session_dir = tmp_path / ".perf-explorer" / "sessions" / "s-rs"
    first = json.loads((directory / "ledger.jsonl").read_text().splitlines()[0])
    stored = json.loads((session_dir / first["experiment"] / "verdict.json").read_text())
    record = replay.ReplaySession(tmp_path, json.loads((directory / "campaign.json").read_text()), [first]).run(
        "sampling", first["spec"]
    )
    assert record["effect"] == stored["effect"] and record["verdict"] == stored["verdict"]


def test_replay_refuses_to_overwrite(tmp_path):
    _record(
        tmp_path,
        "x",
        "random",
        lambda s: False,
        lambda c: strategies.run_search(c, strategies.RandomStrategy("sampling", 3)),
    )
    replay.replay(tmp_path, "x")
    with pytest.raises(SystemExit, match="already exists"):
        replay.replay(tmp_path, "x")
    assert replay.replay(tmp_path, "x", into="x-again")["comparison"]["identical"]


def _wheel(root, label, sha):
    d = root / ".perf-explorer" / "wheels" / label
    d.mkdir(parents=True)
    (d / "ddtrace-1.0-py3-none-any.whl").write_bytes(b"w")
    (d / "manifest.json").write_text(json.dumps({"wheel_sha256": sha}))


def test_reproduce_refuses_rebuilt_wheels(tmp_path):
    _wheel(tmp_path, "a", "1" * 64)
    _wheel(tmp_path, "b", "2" * 64)
    config = {
        "session": {
            "labels": {"baseline": "a", "candidate": "b"},
            "wheel_sha256": {"baseline": "1" * 64, "candidate": "9" * 64},
        }
    }
    with pytest.raises(SystemExit, match="candidate wheel 'b' was rebuilt"):
        replay.check_wheels(tmp_path, config)
    config["session"]["wheel_sha256"]["candidate"] = "2" * 64
    replay.check_wheels(tmp_path, config)


def test_reproduce_reconfirms_a_finding_with_new_seeds(tmp_path, monkeypatch):
    def run(campaign):
        campaign.investigate({"rules": 12}, hypothesis="h")

    directory = _record(tmp_path, "f", "random", lambda s: s["rules"] >= 8, run)
    _wheel(tmp_path, "a", "1" * 64)
    _wheel(tmp_path, "b", "2" * 64)
    seen_seeds = []

    class FakeSession(FileSession):
        def __init__(self, root, baseline, candidate):
            super().__init__(root, "repro", lambda s: s["rules"] >= 8)

        def run(self, target, spec, processes=20, order_seed=None, settings=None):
            seen_seeds.append(order_seed)
            return super().run(target, spec, processes, order_seed, settings)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

    monkeypatch.setattr(replay, "Session", FakeSession)
    result = replay.reproduce(tmp_path, "f")
    assert result["reproduced"] and result["regressions"] == "3/3"
    assert all(s >= 50_000 for s in seen_seeds)
    assert (directory / "reproductions.jsonl").read_text().count("\n") == 1
    # A second reproduction uses different seeds again.
    replay.reproduce(tmp_path, "f")
    assert len(set(seen_seeds)) == 6


def test_reproduce_without_findings_errors(tmp_path):
    _record(tmp_path, "none", "random", lambda s: False, lambda c: None)
    with pytest.raises(SystemExit, match="no findings"):
        replay.reproduce(tmp_path, "none")
