"""perf-explore costs: the breakdown, the two-build comparison, the report and the CLI, without Docker."""

from __future__ import annotations

import json
import random
import subprocess

from perf_explorer import compare
from perf_explorer import costs
from perf_explorer import explore_cli
from perf_explorer import workloads
import pytest


# Seconds per timed call for each condition: app 1.0 ms, span work 0.8 ms, encoding 0.2 ms.
TRUE = {"off": 1.0e-3, "none": 1.8e-3, "put": 2.0e-3}


def _point(condition, noise=0.01, rounds=10, scale=1.0, rng=None):
    rng = rng or random.Random(1)
    return {
        "process_means": [TRUE[condition] * scale * (1 + rng.gauss(0, noise)) for _ in range(rounds)],
        "memory": [{"rss_bytes": 50_000, "python_bytes": 20_000, "operations": 20, "spans": 1400}] * 3
        if condition == "none"
        else [],
        "volume": {
            "spans_per_op": 70,
            "payload_bytes_per_op": 5000,
            "span_size_bytes_per_op": 21_000,
            "analyzed_spans": 70,
            "span_kinds": {
                "sqlite.query": {
                    "spans_per_op": 25,
                    "bytes_per_span": 379.0,
                    "bytes_share": 0.45,
                    "tags": {"db.system": {"bytes_per_span": 17.0}},
                }
            },
        }
        if condition != "off"
        else None,
        "loops": 8,
    }


def test_the_breakdown_recovers_known_costs_per_request():
    s = costs.analyze_side({c: _point(c) for c in costs.CONDITIONS}, requests=5)
    t = s["time"]
    for key, truth in {"tracer": 0.2e-3, "span_work": 0.16e-3, "encoding": 0.04e-3, "app": 0.2e-3}.items():
        assert t[key]["seconds"] == pytest.approx(truth, rel=0.25), key
        assert t[key]["ci95"][0] <= t[key]["seconds"] <= t[key]["ci95"][1]
    assert s["memory"]["rss_bytes"] == pytest.approx(500)  # 50 KB held by 20 operations of 5 requests
    assert s["spans"] == 14 and s["span_size_bytes"] == 4200 and s["wire_bytes"] == 1000


def test_two_builds_flag_slowdowns_only_past_the_threshold():
    base = costs.analyze_side({c: _point(c) for c in costs.CONDITIONS}, 5)
    slow = costs.analyze_side({c: _point(c, scale=1.10, rng=random.Random(2)) for c in costs.CONDITIONS}, 5)
    same = costs.analyze_side({c: _point(c, scale=1.01, rng=random.Random(3)) for c in costs.CONDITIONS}, 5)
    assert costs.compare_sides(base, slow)["verdict"] == "slower"
    assert costs.compare_sides(base, same)["verdict"] == "no change"
    assert costs.compare_sides(base, base)["volume_verdict"] == "same"


def _output(tmp_path):
    results = []
    for w in workloads.WORKLOADS[:3]:
        requests = workloads.validate("request", w.spec)[0]["requests"]
        entry = {"workload": w.name, "description": w.description, "spec": w.spec}
        entry["baseline"] = costs.analyze_side({c: _point(c) for c in costs.CONDITIONS}, requests)
        results.append(entry)
    labels = {"baseline": "v4.18.0rc1"}
    return {
        "costs": "t",
        "labels": labels,
        "rounds": 10,
        "results": results,
        "provenance": {"labels": labels, "heads": {s: "a" * 40 for s in labels}},
        "report": str(tmp_path / ".perf-explorer" / "costs" / "t" / "report.md"),
    }


def test_report_and_summary_for_one_build(tmp_path):
    output = _output(tmp_path)
    text = costs.render(output)
    headings = ["## Cost per span", "## Tags per span kind", "## Cost per request", "## Bytes by span kind"]
    assert [text.index(h) for h in headings] == sorted(text.index(h) for h in headings)
    assert "# Tracer costs: `v4.18.0rc1`" in text and "## How to read this" in text
    # 200 µs of tracer time over 14 spans.
    assert "| typical | 14 | 14.3 (" in text
    assert "| `sqlite.query` | `db.system` | 100% | 17 |" in text
    assert "| typical | 14 | 200 (" in text
    lines = costs.summarize(tmp_path, output).splitlines()
    assert len(lines) == 2 + 3 + 1
    assert lines[-1] == "Report: .perf-explorer/costs/t/report.md"


def _compare_output(tmp_path, scale=1.2, bigger=False):
    results = []
    for w in workloads.WORKLOADS[:3]:
        requests = workloads.validate("request", w.spec)[0]["requests"]
        base = compare._side(_point("put"), requests)
        cand_point = _point("put", scale=scale, rng=random.Random(9))
        if bigger:
            cand_point["volume"] = dict(cand_point["volume"], payload_bytes_per_op=6000)
            cand_point["volume"]["span_kinds"] = {
                "sqlite.query": dict(cand_point["volume"]["span_kinds"]["sqlite.query"], bytes_per_span=420.0)
            }
        cand = compare._side(cand_point, requests)
        results.append(
            {
                "workload": w.name, "description": w.description, "spec": w.spec,
                "baseline": base, "candidate": cand, "comparison": costs.compare_sides(base, cand),
                "span_kind_changes": compare.kind_changes(base, cand, requests),
            }
        )  # fmt: skip
    labels = {"baseline": "v4.18.0rc1", "candidate": "main"}
    return {
        "compare": "c", "labels": labels, "rounds": 10, "results": results,
        "provenance": {"labels": labels, "heads": {s: "a" * 40 for s in labels}},
        "report": str(tmp_path / ".perf-explorer" / "compares" / "c" / "report.md"),
    }  # fmt: skip


def test_compare_flags_slower_and_bigger_workloads(tmp_path):
    output = _compare_output(tmp_path, scale=1.2, bigger=True)
    text = compare.render(output)
    assert "**Slower:** typical" in text and "**bigger:** typical" in text
    assert "## Span kinds whose bytes changed" in text and "| `sqlite.query` | 5 → 5 | 379 → 420 |" in text
    lines = compare.summarize(tmp_path, output).splitlines()
    assert len(lines) == 1 + 3 + 2 and "SLOWER" in lines[1] and "bytes +20.0%" in lines[1]
    assert lines[-1] == "Report: .perf-explorer/compares/c/report.md"


def test_compare_without_changes_says_so(tmp_path):
    output = _compare_output(tmp_path, scale=1.0)
    assert "No workload slower (5% threshold); data volume unchanged." in compare.summarize(tmp_path, output)
    assert "None: every span kind" in compare.render(output)


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "test")
    (tmp_path / "f").write_text("x")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def _wheel(root, label, **manifest):
    d = root / ".perf-explorer" / "wheels" / label
    d.mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps(manifest))


def test_refs_reuse_existing_wheels_and_build_missing_ones(repo, monkeypatch):
    head = _git(repo, "rev-parse", "HEAD")
    _wheel(repo, "built", head=head, source="git-ref")
    built = []
    monkeypatch.setattr(explore_cli.build, "build_ref", lambda root, label, sha: built.append(label))
    assert explore_cli.wheel_for(repo, "built") == "built"
    assert explore_cli.wheel_for(repo, "main") == "built"
    (repo / "f").write_text("y")
    _git(repo, "commit", "-qam", "next")
    assert explore_cli.wheel_for(repo, "main").startswith("ref-") and len(built) == 1
    _git(repo, "tag", "v4.18.0rc1")
    _git(repo, "tag", "v4.9.0")
    assert explore_cli.latest_release_tag(repo) == "v4.18.0rc1"
    with pytest.raises(SystemExit, match="unknown ref"):
        explore_cli.wheel_for(repo, "no-such-branch")


def test_cli_lists_workloads_and_rejects_bad_arguments(capsys, tmp_path):
    assert explore_cli.main(["workloads"], root=tmp_path) == 0
    out = capsys.readouterr().out
    assert len(out.splitlines()) == len(workloads.WORKLOADS) == 8 and out.startswith("typical")
    # costs measures one build; compare takes a baseline and a candidate, or just a candidate.
    with pytest.raises(SystemExit):
        explore_cli.main(["costs", "a", "b"], root=tmp_path)
    with pytest.raises(SystemExit):
        explore_cli.main(["compare", "a", "b", "c"], root=tmp_path)
    with pytest.raises(SystemExit, match="unknown workload"):
        explore_cli.main(["costs", "x", "--workload", "nope"], root=tmp_path)
    with pytest.raises(SystemExit, match="unknown workload"):
        explore_cli.main(["compare", "a", "b", "--workload", "nope"], root=tmp_path)
