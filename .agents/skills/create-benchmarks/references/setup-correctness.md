# Setup correctness

The setup half of the verification checklist. The design half is in
[benchmark-design.md](benchmark-design.md). Run D after the scenario is
registered and before the report.


- [ ] **D1. A CI trigger exists.** The scenario has an entry in
  `benchmarks/suitespec.yml` with specific paths, and the generator puts it
  in a matrix entry. Evidence: `scripts/lint suitespec-check` passes, and
  `scripts/gen_gitlab_config.py --file benchmarks/<name>/scenario.py
  --verbose` lists the scenario in
  `.gitlab/benchmarks/microbenchmarks-gen.yml`. Do not commit the generated
  files.
- [ ] **D2. Each config has an SLO entry.** The name is
  `<lowercased class name>-<config name>`, and the threshold comes from a
  recorded run. Evidence: the SLO entry and the run ID.
- [ ] **D3. The scenario runs on the baseline wheel.** CI runs the scenario
  against the candidate and the baseline. Every import must resolve on
  both. Evidence: a run against the published baseline, or a guarded
  import.
- [ ] **D4. Results report to the Benchmarking Platform UI.** Evidence: the
  `benchmarks-pr-comment` table or the BP UI lists each new config.
  Pending until the user has a pipeline.
- [ ] **D5. The CI job is green after the scenario is added.** Evidence:
  the `microbenchmarks` job and `check-slo-breaches` pass. The first
  pipeline compares against a baseline without the new configs, so it has
  nothing to compare; the next commit is gated normally. Pending until the
  user has a pipeline.

