#!/usr/bin/env bash
set -exo pipefail

ARTIFACTS_DIR="${1}"

# A scenario whose subject does not exist in this ddtrace skips itself and leaves a
# SKIPPED marker instead of results: the baseline of a main or release-branch
# pipeline is the last release, which can predate newly added internal APIs.
# Treat that as no results rather than a failure. An empty directory without the
# marker is still an error, so a run that crashed instead of skipping cannot pass
# silently.
shopt -s nullglob
results_files=("${ARTIFACTS_DIR}"/results.*.json)
shopt -u nullglob
if [ ${#results_files[@]} -eq 0 ]; then
  if [ -f "${ARTIFACTS_DIR}/SKIPPED" ]; then
    echo "No results in ${ARTIFACTS_DIR}: scenario skipped — $(< "${ARTIFACTS_DIR}/SKIPPED")"
    exit 0
  fi
  echo "FAIL! No results files found in ${ARTIFACTS_DIR}" >&2
  exit 1
fi

# Combine all the individual results into a single results file.
# We need:
#   - to merge all the benchmarks into a single list
#   - to keep only one copy of the metadata, removing fields that are per-benchmark specific
#   - add benchmark specific metadata into each benchmark entry
jq -s '
  map(
    . as $file
    | .benchmarks |= map(
        .metadata = ($file.metadata | { name, loops, cpu_affinity, cpu_config, cpu_freq } )
      )
    | {
        benchmarks: .benchmarks,
        leftover_meta: (.metadata | del(.loops, .cpu_affinity, .cpu_config, .cpu_freq))
      }
  )
  |
  {
    benchmarks: (map(.benchmarks) | add),
    metadata:   (first | .leftover_meta)
  }
' "${results_files[@]}" > "${ARTIFACTS_DIR}/results.json"
