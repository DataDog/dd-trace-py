#!/usr/bin/env bash
set -ex -o pipefail

# Resolve the script directory now, before the cd below makes the
# invocation-relative path unresolvable.
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

export ARTIFACTS_DIR="/artifacts/${CI_JOB_ID}-${SCENARIO}"
mkdir -p "${ARTIFACTS_DIR}"
mkdir -p "${ARTIFACTS_DIR}/baseline"
mkdir -p "${ARTIFACTS_DIR}/candidate"

# Setup benchmark scenario code
mkdir -p "/app/benchmarks"
cp -a "${CI_PROJECT_DIR:-.}/benchmarks/base/." "/app/benchmarks/"
cp -a "${CI_PROJECT_DIR:-.}/benchmarks/bm" "/app/benchmarks/"
cp -a "${CI_PROJECT_DIR:-.}/benchmarks/$SCENARIO/." "/app/benchmarks/"
cd /app/benchmarks

# Run candidate benchmarks
export CANDIDATE_WHL="${CI_PROJECT_DIR}/${CANDIDATE_WHL}"
if [ ! -f "$CANDIDATE_WHL" ]; then
  echo "Candidate wheel not found: $CANDIDATE_WHL"
  exit 1
fi

# Assign 10 CPUs to the candidate
# CPU cores 0-23 are used for Gitlab / OS-specific things and are on CPU socket 0,
# cores 24-47 are for benchmarks and are on separate CPU socket 1.
# CPU 24 is skipped because it is noisier than the other cores, and CPU 25 is skipped so the
# candidate and baseline each get the same number of CPUs.
CPU_AFFINITY=26-35 "$SCRIPT_DIR/run-candidate.sh" &
candidate_pid=$!

# Run baseline benchmarks
export BASELINE_WHL="${CI_PROJECT_DIR}/${BASELINE_WHL}"
if [ -f "$BASELINE_WHL" ]; then

  # Assign 10 CPUs to the baseline
  # CPU cores 0-23 are used for Gitlab / OS-specific things and are on CPU socket 0,
  # cores 24-47 are for benchmarks and are on separate CPU socket 1.
  # CPUs 36-37 are skipped to match the candidate's CPU count.
  CPU_AFFINITY=38-47 "$SCRIPT_DIR/run-baseline.sh" &
  baseline_pid=$!

else
  echo "Baseline wheel not found: $BASELINE_WHL"
fi

# Wait for each run and report which one failed. Waiting on the pid list
# (`wait $pids`) only returns the last pid's status, so a candidate failure
# is silently swallowed when the baseline succeeds and the job later dies
# with an unrelated jq error on the missing results files.
status=0
wait "$candidate_pid" || { echo "Candidate benchmark run failed"; status=1; }
if [ -n "${baseline_pid:-}" ]; then
  wait "$baseline_pid" || { echo "Baseline benchmark run failed"; status=1; }
fi
if [ "$status" -ne 0 ]; then
  exit 1
fi
echo "All tasks finished"
