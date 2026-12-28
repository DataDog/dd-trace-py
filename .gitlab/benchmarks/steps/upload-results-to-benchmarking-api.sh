#!/usr/bin/env bash

source $(dirname "$0")/config-benchmark-analyzer.sh

PROJECT=dd-trace-py

function upload_results_to_api() {
  set -e

  PREFIX=$1
  BASELINE_PREFIX=$2
  CONVERTED_JSON="$PREFIX.converted.json"

  if [ ! -f "$CONVERTED_JSON" ]; then
    echo "FAIL! ${CONVERTED_JSON} was not found, uploading failed!"
    return
  fi

  if [ -f "${BASELINE_PREFIX}.converted.json" ]; then
    BASELINE_COMMIT_SHA=$(cat "${BASELINE_PREFIX}.converted.json" | jq -c '.benchmarks[0].parameters.git_commit_sha' | tr -d '''"' )
    BASELINE_CI_PIPELINE_ID=$(cat "${BASELINE_PREFIX}.converted.json" | jq -c '.benchmarks[0].parameters.ci_pipeline_id' | tr -d '''"' )
  fi

  STATUSCODE=$(curl -s --fail --retry 5 --retry-delay 2 --retry-connrefused --output /dev/stderr --write-out "%{http_code}" --form file=@"$CONVERTED_JSON" "https://benchmarking-service.us1.prod.dog/benchmarks/upload/$PROJECT?baseline_commit_sha=$BASELINE_COMMIT_SHA&baseline_ci_pipeline_id=$BASELINE_CI_PIPELINE_ID")
  if test $STATUSCODE -ne 200; then
    echo "FAIL! Uploading $CONVERTED_JSON returned HTTP $STATUSCODE"
    exit 1
  fi

  echo "SUCCESS! Uploaded $CONVERTED_JSON to Benchmarking Platform service!"
}

function upload_pair() {
  fcandidate=$1
  fbaseline=$(echo "$fcandidate" | sed "s#candidate#baseline#g")

  if [[ -f "$fbaseline.converted.json" ]]; then
    upload_results_to_api $fbaseline ""
    upload_results_to_api $fcandidate $fbaseline
  else
    upload_results_to_api $fcandidate ""
  fi
}

export PROJECT
export -f upload_results_to_api upload_pair

# Each upload takes up to ~25s and there are dozens of them, so upload pairs in
# parallel. A pair stays sequential so the baseline lands before its candidate.
cd "$REPORTS_DIR"
for fcandidate in candidate-*.converted.json; do
    [ -e "$fcandidate" ] || continue
    echo "$fcandidate" | sed "s#$REPORTS_DIR/##g" | sed "s#\\.converted\\.json##g"
done | xargs -r -P 8 -I{} bash -c 'upload_pair "$1"' _ {}
