# Findings log

Append-only. The `perf-find` skill adds one entry per scan at the end of
this file, in the format below. It never edits or deletes an earlier entry.

Every proposed update is a proposal, never a silent edit. A human reviews
the log and folds accepted updates into the check files in
[../../perf-review/references/checks/](../../perf-review/references/checks/)
or the hints in [search-hints.md](search-hints.md). The skill never edits check
files itself.

One caveat for measurement runs: because entries name the findings they
produced, reading this file before a scan hands the scaner the answers.
Keep entries, but a blind evaluation must run against a tree without them.

Run `date +%Y-%m-%d` for the date and `git rev-parse --short HEAD` for
the commit.

## Entry format

```markdown
## <YYYY-MM-DD>, <check ID>, commit <short SHA>

- **Query hints used:** `<pattern>` (<hits>, <how it was narrowed or widened>); one item per pattern, including the ast or ctags queries.
- **Instances found:** `<file>:<qualname>` (<SEV>, <confidence>, <fix state: new, in flight #PR, partly covered by #PR, fixed upstream #PR>); or "none".
- **False leads:** `<file>:<qualname>`: <why it failed: cold path with the evidence, bounded input, by-design cost, upstream guard, surface resemblance>; or "none".
- **Proposed check-file updates:** `<checks/file.md or search-hints.md>`: <new instance worth citing, pattern variant the check missed, or hint that produced too much noise, and the exact change proposed>; or "none".
```

## Entries
## 2026-12-04, state-and-scope, commit 8c5634f9de

- **Query hints used:** the state-never-shrinks `ast` query (37 candidates with contrib included, read in full); `lru_cache\(maxsize=None|functools\.cache|@cache\b` (2, both zero-arity functions, cache holds one entry); `max_depth|max_frames|max_nframes` (114, narrowed to profiling/debugging paths, all pass the limit to the producer); `\[:[A-Za-z_]+\]` (69, read 50, all truncation at format time or a rare branch); `current_root_span\(\)` (16, read in full); `context_provider\.active\(\)` (36, read in full); `core\.find_item\(` (43, read 40); `get_active_asm_context\(` (20).
- **Instances found:** `ddtrace/_trace/tracer.py:Tracer.start_span` (SEV-3, flag-with-confidence, new; per-span `current_root_span()` for the version tag when DD_VERSION is set; no fix attempted because every cheaper lookup changes the tag in the manual cross-trace parenting edge case); `ddtrace/appsec/_processor.py:AppSecSpanProcessor.on_span_start` (SEV-3, flag-with-confidence, new; re-resolves the ASM environment through `find_item` three to five times right after `start_context()` stored it; no fix attempted in this scan).
- **False leads:** `_SPANS_CREATED_RECORDERS`, `_EXECUTED_SINK_RECORDERS`, `_HTTP_TELEMETRY_RECORDERS`, `_metric_recorders` (closed key domains: integration, vulnerability, and metric names); `_servers_by_stream`, `_STUB_TO_REAL`, `_collected_scripts_by_app` (WeakKeyDictionary, entries die with their keys); `_MIDDLEWARES` (startup-only registration, documented as non-removable); `_CODE_HOOKS` (bounded by the process's code objects); `INSTRUMENTED_FILE_PATHS` (bounded by configured modules); `aws_payload_tagging._tag_object` (str(obj) truncated at max tag depth, bounded); `openai_realtime._slice_b64` (rare branch: only when a truncation lands inside a chunk); `_inferred_base_service.CACHE` (runs once at startup).
- **Proposed check-file updates:** `search-hints.md`: add `@cache\b` to the unbounded-cache spellings note and record that zero-arity `@cache` functions are a quick clear; `search-hints.md` wide-scope-lookup: `context_provider\.active\(\)` is the ambient accessor itself, not a wide lookup; all 36 hits were legitimate ambient access, propose dropping the hint or demoting it to a sibling check of confirmed hits.

## 2026-12-04, regex-backtracking, commit 8c5634f9de

- **Query hints used:** `re\.(sub|search|match|fullmatch|findall|finditer|split)\(` (34, read in full); `\\s\*\\\[` (1, the #22215 pattern, already anchored in this checkout); `\\s\*\(` (31, read in full); `\\s\*[A-Za-z]` (13, read in full); `\.\*\?` (24, read in full); `\|[^|]*\.\*|\.\*[^|]*\|` (38, rules.json dominated).
- **Instances found:** `ddtrace/appsec/_iast/_evidence_redaction/sql_sensitive_analyzer.py:POSTGRESQL_ESCAPED_LITERAL` (SEV-2, flag-with-confidence, fixed upstream #22283, merged 2026-12-02, not an ancestor of the scanned commit).
- **False leads:** `ddtrace/appsec/rules.json` (WAF rules executed by libddwaf, not Python re); `ddtrace/_trace/http_meta.py:_parse_ip_header` (retry positions bounded by literal prefixes, disjoint hex runs, linear); `ddtrace/contrib/internal/grpc/utils.py:_parse_rpc_repr_string` (literal-anchored, `[^"]*` stops at the separator); `ddtrace/llmobs/_integrations/utils.py:REACT_ACTION_REGEX` (literal prefix, linear); `ddtrace/testing/internal/pytest/utils.py:_NODEID_REGEX` (input bounded by pytest node ID length); `ddtrace/internal/security/_constants.py` (covered by the #22016 32 KiB redaction-value guard).
- **Proposed check-file updates:** `search-hints.md`: the alternation sweep `\|[^|]*\.\*|\.\*[^|]*\|` is dominated by `ddtrace/appsec/rules.json` (libddwaf rules, not Python re); propose documenting `--glob '!ddtrace/appsec/rules.json'` in the sweep command.

## 2026-12-04, critical-path, commit 8c5634f9de

- **Query hints used:** `\.getresponse\(|conn\.request\(` (26, read in full); `time\.sleep\(` (9, read in full); `with self\._lock` narrowed by multiline I/O match (4 sections, read in full); `_thread\.join|\.join\(\s*\d|\.join\(timeout` (10, read in full); `for span in ` (23, read in full); `get_metric\(` (7, read in full); core-path heavy-import hint (20, read in full); `when_imported` (9, read in full).
- **Instances found:** `ddtrace/_trace/processor/__init__.py:TraceTagsProcessor.process_trace` (SEV-2/3, flag-with-confidence, in flight #22296, draft).
- **False leads:** `ddtrace/aiguard/_api_client.py:_execute_request` (synchronous POST with a configured timeout is the guard product's function); `ddtrace/llmobs/_prompts/manager.py` (HTTP on background refresh threads; the join runs at exit with a timeout); span-aggregator and datastreams lock sections (already publish under the lock and do I/O outside it, the #21429 remedy); `_encoding.pyx` flush under the encoder lock (native buffer swap, no I/O); eager-work import hits on the core path (json, dataclasses, inspect are small stdlib modules the path needs unconditionally).
- **Proposed check-file updates:** none.

## 2026-12-04, thread-fork-churn, commit 8c5634f9de

- **Query hints used:** `def periodic\(self\)` (19, read in full); `forksafe\.register` family (30, each child hook read for a join, wait, or I/O); `class \w+\(.*Periodic` not needed after the first two cleared.
- **Instances found:** none.
- **False leads:** `ddtrace/internal/periodic.py:67` (the base-class no-op, not a wired callback); child hooks in `tracer.py`, `llmobs/_llmobs.py`, `telemetry/writer.py` (recreate state and defer thread restarts through `ThreadRestartTimer`, by design; none blocks).
- **Proposed check-file updates:** none.

## 2026-12-04, repeat-work, commit 8c5634f9de

- **Query hints used:** `inspect\.signature\(|\bsignature\(` (16, read in full); `iscoroutinefunction\(` (14, read in full); `parse_version\(` (7 excluding vendor, read in full); `\.resolve\(\)` (30, read in full); `_get_str_attributes\(|_get_numeric_attributes\(` (verified the known instance); `is_wrapped_with\(|is_wrapped\(` (25, all guards, the remedy shape); `_queue\.put\(` (3).
- **Instances found:** `ddtrace/llmobs/decorators.py:_llmobs_decorator.<locals>.inner` four wrappers (SEV-2/3, flag-with-confidence, new; fixed in draft PR #22390; draft #22119 touches the file but adds a new `signature(func)` site instead of fixing these); `ddtrace/internal/tracemethods.py:trace_wrapper` (SEV-2/3, flag-with-confidence, new; fixed in draft PR #22391); `ddtrace/contrib/internal/openai/_endpoint_hooks.py:_BaseCompletionHook._handle_streamed_response` and `_record_request` (SEV-3, flag-with-confidence, new; fixed in draft PR #22392); `ddtrace/internal/_encoding.pyx:MsgpackEncoderV04._pack_meta`/`_pack_metrics` (SEV-2, in flight #22302, draft); `ddtrace/debugging/_signal/tracing.py:SpanSignal.enter` (`Path.resolve()` per dynamic-instrumentation span, SEV-3, new, no fix attempted).
- **False leads:** `ddtrace/contrib/internal/ddtrace_api/patch.py:_params_for_fn` (memoized on a closed key domain); `ddtrace/aiguard/_listener.py:488` (patch-time); `ddtrace/contrib/internal/algoliasearch/patch.py` (module level, once); `aws_payload_tagging.py:166` deepcopy (justified: callers pass user-visible request params and response objects); `ddtrace/internal/settings/_config.py:_add_extra_service` (the #13651 sent-set fix is in place).
- **Proposed check-file updates:** `checks/repeat-work.md`: `debugging/_signal/tracing.py:98` is a live sibling of the #11118 example (`Path.resolve()` per frame for a code-origin tag), worth citing as the same pattern in a second module.

## 2026-12-04, interpreter-hot-path, commit 8c5634f9de

- **Query hints used:** `ObjectProxy` (17, read in full); `forksafe\.Lock\(|forksafe\.RLock\(|forksafe\.Event\(` (42, read in full); `_cache\s*(:\s*[^=]+)?=\s*\{\}` (5, read in full); `deepcopy\(` (24, read in full); `\.update\(kwargs\)|\.update\(\*\*` (0 on this commit); the preallocation `ast` query (read in full); `.format\(` narrowed to `ddtrace/internal/utils/http.py` and the span path (4 in the w3c tracestate builders).
- **Instances found:** `ddtrace/_trace/utils_botocore/span_pointers/dynamodb.py:_identify_dynamodb_batch_write_item_processed_items` (SEV-2/3, in flight #22300, draft).
- **False leads:** `TracedCursor`/`TracedConnection` ObjectProxy dispatch (design-level; no existing remedy without a behavioral redesign); all `forksafe.*Lock()` hits (per-instance or module-level, created once); the hand-written caches (bounded or closed-domain); the preallocation `ast` hits (small per-call lists, Python has no reserve call; native maps already reserve after #18119); the w3c tracestate `.format(` sites (flag-as-measure formatting choice, below the confidence bar).
- **Proposed check-file updates:** none.

## 2026-12-04, instrument-everything, commit 8c5634f9de

- **Query hints used:** `allocate_lock|_ProfiledLock` (22, read in full); `get_rasp_capability\(|_must_block\(` (18, read in full); `wrap_function_wrapper|wrapt\.wrap` (72 with contrib; not read in full after the first two hints cleared the category's testable leads).
- **Instances found:** none.
- **False leads:** `ddtrace/profiling/collector/_lock.pyx:_profiled_allocate_lock` (the #16922 exclusion sets are in place, plus always-excluded stdlib modules); the `get_rasp_capability` call sites (the early-exit guard itself, the remedy shape).
- **Proposed check-file updates:** `search-hints.md`: note that the `wrap_function_wrapper` sweep alone does not surface useless-target instances; the two prior hits in this category (lock profiler, RASP guards) both came from the targeted hints, and the wrap sweep stayed unread for lack of a named useless target.
