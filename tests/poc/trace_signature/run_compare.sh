#!/bin/sh
# Reproduce the Go/Python comparison. Needs: python with xxhash+pytest; Go (>=1.22) for the oracle.
set -e
cd "$(dirname "$0")"
if command -v go >/dev/null 2>&1; then
  (cd go_oracle && go build -o ../.oracle .)
  export TRACESIG_GO_ORACLE="$PWD/.oracle"
else
  echo "go not found: oracle tests will be skipped (golden tests still run)" >&2
fi
exec "${PYTHON:-python3}" -m pytest --noconftest -p no:cacheprovider -v test_hash_parity.py "$@"
