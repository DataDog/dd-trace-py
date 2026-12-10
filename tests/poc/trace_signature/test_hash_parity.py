"""Python vs Go parity for the DiversityKey POC. No ddtrace import needed.

Reproduce: ``tests/poc/trace_signature/run_compare.sh`` (needs Go for the oracle tests).
"""

import json
import os
import random
import shutil
import subprocess
import sys

import pytest


sys.path.insert(0, os.path.dirname(__file__))

import fixtures as fx  # noqa: E402
from signature import DependencyTree  # noqa: E402
from signature import TreeError  # noqa: E402
from signature import compute_diversity_key  # noqa: E402
from signature import compute_signature_hash  # noqa: E402
from signature import export_nodes  # noqa: E402


@pytest.mark.parametrize("name", list(fx.GOLDEN))
def test_root_hash_matches_go_golden(name):
    build, want = fx.GOLDEN[name]
    assert DependencyTree(build()).root_hashes() == want


@pytest.mark.parametrize("name", list(fx.GOLDEN))
def test_stable_under_span_shuffle(name):
    build, want = fx.GOLDEN[name]
    rng = random.Random(42)
    for _ in range(10):
        spans = build()
        rng.shuffle(spans)
        assert DependencyTree(spans).root_hashes() == want


def test_diversity_key_goldens_from_go():
    # processor_test.go TestComputeDiversityKey_Golden / TestComputeSignatureHash_Golden
    assert compute_diversity_key([0x0123456789ABCDEF]) == 0xEA3C52081E9843EC
    assert compute_diversity_key([1, 2, 0xFEDCBA9876543210]) == 0xB9AFA2ABB8C042F8
    assert compute_signature_hash(0, 0x0123456789ABCDEF) == 0x0123456789ABCDEF
    assert compute_signature_hash(0x0123456789ABCDEF, 0xFEDCBA9876543210) == 0x733DB3B88F7671C0


def test_topology_change_changes_hash():
    base = DependencyTree(fx.service_to_service()).diversity_key()
    changed = DependencyTree(fx.a_calls_b_then_c()).diversity_key()
    assert base != changed


def test_sibling_order_and_duplicate_subtrees_do_not_matter():
    a = DependencyTree(fx.fan_out(["root", "cb", "b", "cc", "c"])).diversity_key()
    b = DependencyTree(fx.fan_out(["c", "cc", "b", "cb", "root"])).diversity_key()
    assert a == b
    # Go sorts + compacts child hashes: two identical sibling calls hash like one.
    one = [
        fx.span(1, 0, "A", "server", "x"),
        fx.span(2, 1, "A", "client", "q", "peer.hostname", "d"),
        fx.span(3, 2, "B", "server", "q"),
    ]
    two = one + [fx.span(4, 1, "A", "client", "q", "peer.hostname", "d"), fx.span(5, 4, "B", "server", "q")]
    assert DependencyTree(one).diversity_key() == DependencyTree(two).diversity_key()


def test_childless_root_is_dropped_and_broken_trace_has_two_roots():
    assert DependencyTree([fx.span(1, 0, "A", "server", "x")]).roots == []
    t = DependencyTree(fx.broken_two_roots())
    assert len(t.root_hashes()) == 2


def test_tree_errors_match_go_sentinels():
    with pytest.raises(TreeError):
        DependencyTree([fx.span(1, 0, "A", "server", "x"), fx.span(1, 0, "A", "server", "y")])
    with pytest.raises(TreeError):
        DependencyTree([fx.span(1, 0, "A", "server", "x"), fx.span(2, 0, "B", "server", "y")])
    with pytest.raises(TreeError):
        DependencyTree([fx.span(1, 2, "A", "server", "x"), fx.span(2, 1, "A", "server", "y")])


ORACLE = os.environ.get("TRACESIG_GO_ORACLE") or shutil.which("tracesig-oracle")


@pytest.mark.skipif(not ORACLE, reason="set TRACESIG_GO_ORACLE to the built go_oracle binary")
def test_python_matches_go_oracle_on_all_cases():
    payload, expected = {}, {}
    for name, build in fx.CASES_FOR_ORACLE.items():
        t = DependencyTree(build())
        payload[name] = export_nodes(t)
        expected[name] = (sorted(str(h) for h in t.root_hashes()), str(t.diversity_key()))
    out = json.loads(
        subprocess.run([ORACLE], input=json.dumps(payload), capture_output=True, text=True, check=True).stdout
    )
    for name, (roots, dk) in expected.items():
        assert sorted(out[name]["root_hashes"]) == roots, name
        assert out[name]["diversity_key"] == dk, name
