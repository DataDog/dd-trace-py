# Migrating an integration to OTel instrumentation

Use this guide for an opt-in adapter under `ddtrace/contrib/internal/v2/`.
Pair it with the [v1/v2 audit](V1_V2_AUDIT.md) and the [current support table](README.md#subfeature-coverage).
The audit is a snapshot of the five prototypes, not a promise that they already meet this checklist.

## Intended contract

Upstream instrumentation chooses when to create an operation span and which parent or
links it uses. It calls the OTel API through the existing Datadog provider. Datadog
continues to own native context management, deactivate-on-finish behavior, span
processing, sampling, and encoding. A product adapter enriches that same operation
and preserves application behavior. It must not create a duplicate operation span.

OTel owns the operation's semantic attributes as well as its creation model.
Products should read those attributes or receive raw inputs through their events.
Add product-specific findings, payloads, and correlation data instead of copying
HTTP/database/messaging fields into a parallel Datadog attribute scheme. Native
classification needed to route product processing is separate from OTel semantics.

This experiment does not change the OTel-to-Datadog span/context bridge. If upstream
instrumentation requires behavior the bridge does not implement, record the gap.
Do not hide it by changing parents, creating a replacement trace, or finishing an
operation early. A future bridge change needs its own scope and validation.

Event names alone do not establish parity. An event is a contract covering its
arguments, return values, active span, execution context, timing, and error behavior.
A different event can preserve that contract. Replaying an existing event can break
it if a subscriber creates another span or expects state that no longer exists.

## 1. Freeze the comparison

- [ ] Record the v1 source revision, v2 revision, Python version, application library,
  upstream instrumentation, OTel API, semantic conventions, and helper package versions.
- [ ] List the exact APIs covered: constructors, sync/async methods, convenience APIs,
  streaming, batch/pipeline operations, callbacks, and object types.
- [ ] List supported configuration, defaults, per-object overrides, service/resource
  naming, and distributed propagation settings. Record which v2 settings are honored.
- [ ] Identify the provider and propagators actually selected at runtime. Installing
  an upstream package is not evidence that its instrumentation is active.
- [ ] Preserve existing v1 instrumentation and defaults. Keep v2 explicitly opt-in,
  and reject or prevent native/upstream double instrumentation.

Do not start from the v1 patch file alone. Follow its helpers, wrappers, inherited
proxy classes, typed events, lifecycle subscribers, and product listeners. Check the
existing tests for behavior that the implementation makes hard to see.

## 2. Inventory events and effects

Create one row for every explicit dispatch, generated execution-context event, typed
event lifecycle, and direct helper with an observable tracing or product effect.
Expand dynamically constructed event names. Include events emitted on error and at
stream completion, not just the successful request path.

| Contract | Producer and condition | Payload / results | Listener and required context | Timing / effect | V2 mapping and evidence |
| --- | --- | --- | --- | --- | --- |
| Exact event or helper | File, line, API and feature gate | Arguments, mutation, return value, `allow_raise` | Owner, active span, context fields | Before/after which side effect; success/error behavior | Preserved, replaced, intentionally changed, missing, or unknown |

- [ ] Search `dispatch`, `dispatch_with_results`, `dispatch_event`, `context_with_data`, and
  `context_with_event` in every reachable integration/helper module.
- [ ] Include `context.started.<identifier>` and `context.ended.<identifier>` generated
  by execution contexts. Check deferred end dispatch and exception arguments.
- [ ] Inspect typed event definitions and their subscribers. Determine whether the
  tracing subscriber creates a span or only enriches an existing one.
- [ ] Find every registration for each event. Read the callback, including shared
  helper callbacks registered through bundles or partial functions.
- [ ] Record event results, shared-context mutations, request/header/query changes,
  blocking exceptions, and downstream events emitted by listeners.
- [ ] Include patch/unpatch notifications, native span-start/finish callbacks, and
  security wrappers installed by product startup.
- [ ] Mark “no listener in this revision” separately from “safe to remove.” An event
  may be an extension point or have a conditionally registered listener.

Review outcomes rather than matching event counts. For example, an ordinary database
span does not establish SQL RASP support. A DSM pathway header does not establish
commit, delivery-error, batch, or cluster-attribution parity.

## 3. Choose lifecycle and hook ownership

Use the narrowest upstream hook that exposes the original inputs, the real operation
span, and the required time window. Prefer a public request/response hook. Use a
small wrapper when a hook cannot mutate the outgoing operation or stop it in time.
Document any dependency on upstream private classes.

| Required effect | Required time window | Migration rule |
| --- | --- | --- |
| Classify a native web or LLM span | Before product admission and child work | Account for native start callbacks running before OTel attributes are applied. Admit exactly once. |
| Inspect/block a request or query | Before the protected action | Preserve blocking exceptions and result handling. An export-time processor is too late. |
| Add DBM comments or DSM headers | After inspection of original input, before send | Preserve argument forms and caller-owned data. Mutate only the actual outgoing operation. |
| Record response/usage or row counts | After the library returns, before operation finish | Keep the raw result available to the product; do not consume user streams to obtain it. |
| Finish a stream, generator, callback, or batch | At its actual completion boundary | Do not use the initial method return or an unrelated parent request's end. |
| Submit product data | Through the existing product finish/export path | Reuse the native operation; do not add another exporter or submit twice. |

- [ ] Identify the span creator, activator, finisher, error recorder, and product-data
  owner for each API. There must be one clear owner for each action.
- [ ] Inspect upstream internals for API-only assumptions: SDK-only span fields,
  concrete SDK processors, context detach behavior, and instrumentation suppression.
- [ ] Keep OTel-owned names, semantic attributes, status, parents/links and lifetime
  intact. Audit every added field for an existing upstream equivalent.
- [ ] For HTTP data forwarding, use `set_http_meta(..., set_tracing_tags=False)`.
  It retains the existing security event without the helper's tracing writes.
  Keep product admission and source/sink hooks separate from metadata forwarding.
- [ ] Reuse an existing helper and product event when their contract fits. Add a
  product-specific helper only when different inputs, timing, or behavior require it.
- [ ] Confirm that hooks receive the operation span rather than an active parent,
  stale consumer span, finished span, or no-op span.
- [ ] Keep context alive until all dependent finish callbacks complete. Restore
  caller state on success, failure, cancellation, and partial initialization.
- [ ] Check wrapper order. Input checks must precede the protected call; response
  extraction and output blocking must precede upstream span finish.
- [ ] Do not replay a span-creating typed tracing event around an OTel-created span.
  Add a neutral product-admission hook or a product-owned adapter when needed.
- [ ] Keep product implementation in its owning package. Contrib emits neutral
  events; it does not import AppSec, IAST, AI Guard, or LLMObs implementations.
- [ ] Preserve exception type, return value, retry behavior, callbacks, and argument
  validation. Disabled products must not change ordinary application behavior.
- [ ] Preserve callable metadata used by upstream instrumentation, including method
  names that select batch handling or parameter-capture behavior.

## 4. Review each applicable product

These are investigation prompts, not a requirement to enable every product for every library.
For each row, record support, exclusions, and evidence at the API level.

| Area | What must be compared |
| --- | --- |
| Tracing | Operation count/kind, parent and links, propagation format, service/resource, peer metadata, errors and stack details, measured/analytics behavior, configuration overrides. |
| HTTP / AppSec | Request admission, all relevant addresses, body availability, response timing, blocking/redirect action, framework error handling, streaming, nested requests, RASP events. |
| IAST | Request quota/admission/release, source tainting, propagation, original unmodified sinks, vulnerability attachment, disabled behavior, request cleanup. |
| DBM | Service/full propagation modes, actual native query span ID, database/host/user metadata, composable/bytes SQL, executemany/batches, fetch spans, asynchronous drivers. |
| DSM | Producer/consumer checkpoints, pathway parent, header preservation, cluster/topic/group identity, byte size, serialization, callbacks and failed deliveries, automatic/explicit commit and rebalance behavior. |
| Cache | Commands and pipelines, sync/async and cluster clients, command/resource formatting, row counts, analytics and connection metadata, product listeners on command completion. |
| AI Guard | Before/after events, framework suppression, input/output/tool conversion, prompt/output DENY, streaming/cancellation, hosted tool approvals, evaluator errors, async blocking. |
| LLMObs | Admission and parent correlation, content/privacy controls, model/provider, usage and cache/reasoning metrics, tools/results/media, errors, stream finish, disabled shadow tags, routing/sampling and submission. |

## 5. Make the comparison reproducible

- [ ] Run the same application operation through v1 and v2 in separate processes.
  Keep configuration, dependency versions, inputs, and synthetic responses fixed.
- [ ] Capture application results, normalized span graphs, event order/arguments,
  native error details, product payloads, and actual outgoing headers/SQL/body.
- [ ] Normalize timestamps and generated IDs for comparison, while retaining the
  parent/link relationships and the correspondence to propagated IDs.
- [ ] Cover success, library exception, product rejection, empty/no-op results,
  retry, timeout, and cancellation where the library supports them.
- [ ] Cover explicit root and parent contexts, remote parent extraction, detached
  work, nested operations, and concurrent requests/tasks without cross-talk.
- [ ] Exercise sync and async separately. A matching method name is not evidence
  of matching context or cancellation behavior.
- [ ] Exercise streaming exhaustion, early close, context-manager exit, and errors
  during consumption. Check that user iteration and duration remain correct.
- [ ] Exercise positional and keyword arguments, batches/pipelines, custom object
  factories, connection pools, subclasses, and lazy-loaded resources as applicable.
- [ ] Compare one-shot iterables and lazy content before and after consumption.
  Verify both the actual wire payload and retained telemetry content.
- [ ] Verify default, disabled, enabled, per-object, and conflicting configuration.
  Validate settings with behavior, rather than only inspecting registered values.
- [ ] Verify patch twice, unpatch twice, repatch, partial patch failure, existing
  objects, cached methods, and operations in flight across unpatch.
- [ ] Decode native output and inspect product payloads. Importing a handler or
  observing an event does not prove that its data was submitted correctly.
- [ ] Distinguish local fixture proof from real library, broker, Agent, and backend
  qualification. Store the commands, dependency versions, and expected observations.

For repository validation, use `scripts/run-tests` and `scripts/lint` through the
corresponding skills. Do not run raw `pytest` or standalone lint tools. The present
prototype defers new regression tests; that exception does not establish release
readiness for future migrations.

## 6. Record the decision and handoff

- [ ] Publish a feature/event matrix with **verified equivalent**, **implemented but
  unvalidated**, **intentional difference**, **missing**, and **not applicable** rows.
  “Unknown” remains an investigation item, not an implicit pass.
- [ ] Label the cause of each difference: v2 adapter, upstream instrumentation,
  unchanged provider/context bridge, product contract, configuration, or evidence gap.
- [ ] Explain changed behavior relative to OTel documentation, upstream implementation,
  and v1 separately. Neither implementation is automatically the correctness oracle.
- [ ] Give every intentional difference a reason and a user-visible contract.
  Preserve a better v1 behavior through a product hook when appropriate, or document
  why it cannot fit the chosen upstream lifecycle.
- [ ] Open separate, focused follow-up changes for missing contracts. State the
  failing scenario and acceptance evidence. Distinguish absent implementation from
  absent evidence, and give each its own acceptance criteria.
- [ ] Update optional extras, bootstrap discovery, documentation, skill references,
  dependency constraints, and supported-version qualification where applicable.
- [ ] Run required checks and follow the signed-commit workflow before updating the
  draft PR. Keep v1 available and keep the PR draft unless explicitly told otherwise.

## Agent handoff template

Copy this into a migration task and fill in the concrete library and revisions:

```text
Goal: Add an opt-in OTel-backed adapter for <library> beside v1.
Baseline: <v1 SHA>, <v2 SHA>, <Python/library/upstream package versions>.
Covered APIs: <explicit list>. Excluded APIs: <explicit list>.
Architecture: OTel operation creation; existing ddtrace provider, context, native
lifecycle, processors, sampling, and encoding. Do not change the translation bridge.
Inputs: event/effect inventory, listener map, v1 test scenarios, upstream hook map.
Work: preserve each required contract or document its intentional difference;
keep product code in its owner; avoid duplicate operation spans and submissions.
Evidence: compare v1/v2 application behavior, span graphs, emitted events, actual
propagation, native errors, and product payloads for each covered scenario.
Deliverables: adapter, reproduction commands, updated support matrix, unresolved
gaps with acceptance criteria, required checks, and a draft PR.
```
