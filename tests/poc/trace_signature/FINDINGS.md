# POC: reproducing the trace-signature `DiversityKey` from dd-trace-py spans

Test-only exploration. Nothing here is imported by `ddtrace` and nothing changes runtime behaviour.

## Reproduce

```sh
# Go/Python comparison (needs Go >= 1.22 for the oracle; python needs xxhash + pytest)
PYTHON=python3 tests/poc/trace_signature/run_compare.sh

# hook, two-process and OTel checks (need ddtrace built from this checkout, and opentelemetry-sdk)
python -m pytest --noconftest tests/poc/trace_signature/test_ddtrace_hook.py tests/poc/trace_signature/test_otel_processor.py
```

Validation actually run when this was written: 14 parity tests (incl. the Go oracle) and 7 ddtrace/OTel tests passed.
`scripts/run-tests` was not used: these tests need no riot environment, so they ran with plain pytest (`--noconftest`) in a scratch venv with the checkout built editable (`ddtrace 4.18.0rc1`, aarch64).

## What the Go code does (current behaviour, read from the code)

References are to `ddoghq/dd-go` branch `prod` and `ddoghq/dd-source` `main`.

* `DiversityKey` = xxhash64 over the sorted, de-duplicated **root dependency-node hashes**, each 8 bytes little-endian:
  `processors/signature/processor.go` `buildTraceSignature` -> `computeDiversityKey`
  (`trace/apps/trace-router/`). Roots come from `DependencyTree.GetRootHashes()`.
* A node hash is xxhash64 of a length-prefixed layout, computed bottom-up:
  `model/dependency_tree.go` `ComputeTreeHashes` / `writeNodeHash`. Fields: `env`, primary tags (chunk host groups
  minus `env:`), node kind, service (base service, or the display peer tag for inferred nodes), `ResourceHash`,
  span name, `view.name`, resolution keys, sorted+deduped child hashes.
* Which spans become nodes: `model/tree.go` `isServiceEntrySpan` (root, orphan, or `_dd.base_service`/`service`
  differs from the parent); `model/dependency_tree.go` `markUsefulSpans` / `createSubtree` (inferred node at a leaf
  whose branch has a *client-kind* span with `peer.*` tags). Subservice nodes are behind a flag that is off by default
  and are not ported.
* Ordering: children are sorted and de-duplicated before hashing, so sibling order and duplicate identical subtrees
  do not change the hash (`TestHashEncoding_StableUnderSpanShuffle`).
* Incomplete traces: `Partial` payloads are skipped (`process`, `skip_partial`); orphaned spans make a *broken* trace
  with several roots, which is still hashed; childless roots are dropped; duplicate span IDs, cycles and multiple
  parent-0 spans are rejected (`NewTraceTree`).
* AccuPath (`trace/pkg/accupath/hashes.go`, `extract.go`) keys *paths/edges*, not whole traces: `NodeResourceHashBytes`
  (FNV-1 64) chained with the parent's resource hash, `NodeEntityHashBytes`, `ComputeInferredHashes` and the peer
  hash (FNV-1a 64). Its `RootHash` identifies only the root node. The whole-trace shape key is the trace-signature
  `DiversityKey` / `RootHashes` (`dd-source/domains/apm/shared/libs/proto/trace/platform/trace_signature.proto`).
  Not checked: the design docs, and the accupath-web consumers beyond `internal/tracesig/client.go`'s imports and
  constants.

## Q1. Can Python reproduce the existing hash?

Yes, for the covered subset, from completed-span fields, **provided two inputs are supplied that the tracer does not
produce**.

* `signature.py` ports the tree builder and hashing. It matches the four pinned golden root hashes from
  `dependency_tree_hash_encoding_test.go` (`hashGoldenCases`) and the `computeDiversityKey` / `computeSignatureHash`
  goldens from `processor_test.go`. Those are outputs of the production Go tree builder, so they validate the tree
  construction, not only the byte layout.
* `go_oracle/main.go` copies `writeNodeHash`, `computeDiversityKey` and `computeSignatureHash` verbatim. Python's tree
  exports are hashed by it for six trees (including a topology change and a broken two-root trace) with identical
  results. The oracle checks the *encoding*; tree construction for those six is checked only by Python's own logic
  plus the four goldens.
* Topology change (`A->B` vs `A->B->C`) changes the key; reordering or duplicating siblings does not.
* Not tracer data: `ResourceHash` (no `resource_hash` anywhere in `ddtrace/` or `src/native/`) and host groups (primary
  tags). The POC uses `"rh-" + resource` as a stand-in. Where intake computes the real value was not traced, so a
  production-equal hash needs that algorithm or the value.
* Not ported / not verified: subservice nodes, IP quantisation of peer tag values, UTF-8 normalisation, span-count and
  depth limits, and real traffic. Only fixtures were compared.

## Q2. What can the SDK compute before export, across sampling and partial flush?

Findings from `hook.py` (a `TraceProcessor` via `tracer.configure(trace_processors=...)`) and `chunks_probe.py`:

* The earliest viable point is `SpanAggregator.on_span_finish` (`ddtrace/_trace/processor/__init__.py`): the chain runs
  `dd_processors` (`PeerServiceProcessor`, `BaseServiceProcessor`), then user processors, then
  `TraceSamplingProcessor`. A user processor therefore sees `_dd.base_service` and defaulted `peer.service` already
  set, and sees chunks **before** the sampling processor. The probe shows the first chunk with the sampling priority
  still `None`, and a trace dropped with `manual.drop` still reaches the hook.
* A chunk is only this process's finished spans for one trace. With partial flush
  (`partial_flush_min_spans`, `_dd.py.partial_flush`) one local trace arrives in several chunks, each of which hashes
  to a different (wrong) value than the whole local trace.
* Completed spans give everything except `ResourceHash` and host groups: ids, service, name, resource, type, `env`
  (set on every span in `Tracer._start_span`), `span.kind`, `peer.*`, `_dd.base_service`, `view.name`. `_is_top_level`
  (native) compares `service`, not base service, so it is not a drop-in for Go's service-entry test.
* No native hook was needed: everything above is reachable from Python on finished spans. The native path
  (`TraceBuffer.write(spans)` in `ddtrace/internal/native/_native.pyi`, `src/native/data_pipeline/trace_buffer.rs`)
  sits after the Python processor chain; I did not evaluate whether it would add anything beyond avoiding
  Python-side copies.
* OTel: `test_otel_processor.py` shows an upstream `SpanProcessor.on_end` reproduces the `service to service` golden
  from OTel-SDK fields only (service/env from `Resource`, `SpanKind` mapped to a string, `peer.hostname` and
  `resource.name` as attributes). It is per span, with no chunk-complete or partial-flush notion; service is per
  provider; `_dd.base_service`, the Datadog peer-service defaults and resource naming exist only if Datadog-specific
  code sets them.

## Q3. Distributed trace across two processes

`worker.py` runs each role in its own process (own `DD_SERVICE`); `distributed.py` builds summaries and assembles them.

* Each process emits one record per **local dependency node** (not per span). A propagated tag
  `_dd.p.sig` carries the caller's resolution keys; it travelled in both `x-datadog-tags` and W3C `tracestate`
  (`t.sig`) in the test.
* Why a tag is needed: a service-entry node's hash includes the caller's resolution keys, which depend on the *calling*
  process's client spans. Those are path-only (siblings do not change them), so the caller can compute them at inject
  time.
* What the caller cannot know: whether a client leaf becomes an *inferred* node, since that depends on whether a remote
  service entry hangs under it. It emits a provisional inferred node (with its leaf span id); assembly drops it when
  the callee's remote parent id matches. For `A->B` and `A->B->db`, assembled summaries equal the full-tree hash.
* Where it breaks: if a client span with `peer.*` tags sits above a fork where one branch is the remote call, Go
  clears the sibling branch's inherited tags when a downstream service entry exists, so the caller's sibling nodes
  change. The scenario `wrapped_sibling` gives a different key under naive assembly; the strict assembler raises
  `NeedRawSpans` instead of returning a wrong key. Compact node summaries do not cover this case.
* Neither process alone has the final key; the earliest the full key exists is when all summaries meet.

## Recommendation (evidence-based, with limits)

1. **Assembly downstream** is the safe default for the exact production key: the key needs both the intake-only
   `ResourceHash`/host groups and cross-process information the SDK cannot see.
2. Within the SDK, the minimum useful emit is a per-process **node summary** from a Python `TraceProcessor` over
   finished spans (before sampling, so dropped traces count), buffered until the *local* trace completes (a partial
   flush chunk alone is not hashable), plus a propagated `_dd.p.*` tag for the caller keys. That reproduces the key for
   simple call shapes and must fall back to raw spans for the fork case above.
3. An **OTel-compatible processor** can supply the same fields, but only with Datadog-specific data added
   (`_dd.base_service`, resource name, peer defaults), so it would be a Datadog-aware processor, not a plain upstream one.
4. A native-path helper is not justified by this POC: no required field was missing from the Python side. Measuring
   cost on the span-finish path was not done.

## Files

`signature.py` (port) - `fixtures.py` (Go golden fixtures + extra cases) - `test_hash_parity.py` - `go_oracle/` -
`hook.py` / `chunks_probe.py` (hook, partial flush, sampling) - `worker.py` / `distributed.py` /
`test_ddtrace_hook.py` (two processes) - `test_otel_processor.py` - `run_compare.sh`.
