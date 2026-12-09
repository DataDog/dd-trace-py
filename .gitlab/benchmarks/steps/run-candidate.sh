#!/usr/bin/env bash
set -ex -o pipefail

# Use a dedicated pip cache subdirectory so that baseline and candidate pip
# installs — which run concurrently — don't corrupt each other's cache.
# Both subdirectories live under the GitLab-cached .cache/pip, so the existing
# cache config (paths: [.cache/pip]) still captures them without changes.
export PIP_CACHE_DIR="${PIP_CACHE_DIR:-.cache/pip}/candidate"

python3 -m venv .venv_candidate
source .venv_candidate/bin/activate
# Retry the install: transient index errors (e.g. "Connection broken:
# InvalidChunkLength" from the depot) otherwise kill the run.
for attempt in 1 2 3; do
  if pip install "${CANDIDATE_WHL}" -r requirements.txt; then
    break
  fi
  if [ "$attempt" -eq 3 ]; then
    echo "pip install failed after 3 attempts"
    exit 1
  fi
  echo "pip install failed (attempt $attempt/3), retrying in 10s"
  sleep 10
done
python run.py "$ARTIFACTS_DIR/candidate"
