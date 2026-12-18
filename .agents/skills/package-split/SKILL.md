---
name: package-split
description: Inventory the APIs other modules consume, to choose package-split extraction boundaries.
---
# Package split

Run from the repository root; `--help` lists options. These commands are static, over-approximating
inventories, not compatibility proofs, and exit 0 on success (2 on usage or input errors).
Files the interpreter cannot parse are skipped and listed in the JSON `unparsed` field.

```bash
scripts/package-split api-usage --module ddtrace.internal.coverage [--source-path ddtrace ...]
scripts/package-split api-surface [--source-path ddtrace ...] [--zones <layers.json>] [--top 30]
```

- `api-usage` lists every symbol of the target consumed outside it, with call/subclass/raise/except/read context.
  Run it over production code first, then use `--source-path ddtrace --source-path tests` for a combined inventory.
  For a test-only scan, use `--source-path tests --allow-absent-target`; re-export attribution then depends on facades present in that scope.
- `api-surface` groups consumed symbols by owning module and zone (default:
  `scripts/import-analysis/layers.json`), and suggests modules whose consumers all live in one zone.
- `api-migration --changes api-diff.json` joins a provider API diff to consumer
  imports and calls. It prints JSON to stdout; see the command examples and typing checks in
  [the testing guide](../../../docs/contributing-testing.rst#validating-split-package-api-changes).
- `api-usage` and `api-surface` write their JSON under `.package-split/<command>/<scope>/`;
  `api-usage` also nests it under the target module. Both print the exact path (`--output` changes
  the root) and warn about unparsed files on stderr.

Use the results to propose a narrow supported API for the extraction and get scope and naming
approved before moving code. Report the commands run, the proposed surface, and usages you chose
not to support. Add fixtures for new analysis cases in `tests/package_split/`, then use
`scripts/run-tests` and `scripts/lint`.
