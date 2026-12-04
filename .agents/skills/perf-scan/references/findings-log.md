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
