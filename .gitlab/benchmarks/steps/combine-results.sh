#!/usr/bin/env bash
set -exo pipefail

ARTIFACTS_DIR="${1}"

# Configs that called bm.skip() leave skipped.<config> markers from run.py instead of results; with
# no results there is nothing to combine. A directory with neither still fails below: the runs crashed.
if ! compgen -G "${ARTIFACTS_DIR}/results.*.json" > /dev/null && compgen -G "${ARTIFACTS_DIR}/skipped.*" > /dev/null; then
  echo "Every config in ${ARTIFACTS_DIR} was skipped; nothing to combine"
  exit 0
fi

# Combine all the individual results into a single results fule.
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
' $ARTIFACTS_DIR/results.*.json > "${ARTIFACTS_DIR}/results.json"
