"""Needs a built ddtrace (the checkout's native extension). Run with the venv that has it."""

import json
import os
import subprocess
import sys

import pytest


HERE = os.path.dirname(__file__)
sys.path.insert(0, HERE)
pytest.importorskip("ddtrace._trace.processor")

import distributed as d  # noqa: E402
from signature import DependencyTree  # noqa: E402
from signature import Rec  # noqa: E402


def run(scenario, role, *args):
    out = subprocess.run(
        [sys.executable, os.path.join(HERE, "worker.py"), scenario, role, *args],
        capture_output=True,
        text=True,
        check=True,
        cwd=HERE,
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


def _two_process(scenario):
    a = run(scenario, "A")
    b = run(scenario, "B", json.dumps(a["headers"]))
    full = DependencyTree([Rec(**r) for r in a["recs"] + b["recs"]])
    return a, b, full


def test_propagated_tag_travels_in_x_datadog_tags():
    a = run("a_b", "A")
    assert "_dd.p.sig=" in a["headers"].get("x-datadog-tags", "")


@pytest.mark.parametrize("scenario", ["a_b", "a_b_db"])
def test_two_process_summaries_reproduce_full_tree_hash(scenario):
    a, b, full = _two_process(scenario)
    hashes, dk = d.assemble([a["summary"], b["summary"]])
    assert dk == full.diversity_key() and hashes == sorted(full.root_hashes())
    # compact: one record per dependency node, fewer than spans
    assert (
        len(a["summary"]["nodes"]) + len(b["summary"]["nodes"])
        <= a["summary"]["span_count"] + b["summary"]["span_count"]
    )


def test_neither_process_alone_has_the_final_hash():
    a, b, full = _two_process("a_b")
    only_a = d.assemble([a["summary"]]) if a["summary"]["nodes"] else None
    assert only_a is None or only_a[1] != full.diversity_key()
    # A alone still emits a provisional inferred node for the b call: wrong without B
    assert any(n["kind"] == 1 and n["leaf_span_id"] for n in a["summary"]["nodes"])


def test_fork_above_remote_call_is_detected_not_silently_wrong():
    a, b, full = _two_process("wrapped_sibling")
    # naive assembly gives a different (wrong) key than the full tree ...
    _, naive = d.assemble([a["summary"], b["summary"]], strict=False)
    assert naive != full.diversity_key()
    # ... so the strict assembler refuses and says raw spans are needed
    with pytest.raises(d.NeedRawSpans):
        d.assemble([a["summary"], b["summary"]])


def test_hook_sees_chunks_before_sampling_and_partial_flush():
    out = subprocess.run(
        [sys.executable, os.path.join(HERE, "chunks_probe.py")], capture_output=True, text=True, check=True, cwd=HERE
    )
    info = json.loads(out.stdout.strip().splitlines()[-1])
    assert info["partial_chunks"] >= 1 and info["complete_chunks"] >= 1
    # the first chunk reaches the hook before the sampling decision; later chunks see it already set
    assert info["first_chunk_priority_seen_by_hook"] is None
    assert info["later_chunks_priority_seen_by_hook"] == [1]
    assert info["dropped_trace_still_seen"] is True
    assert info["partial_hashes_differ_from_full"] is True
