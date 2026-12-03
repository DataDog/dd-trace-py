#!/usr/bin/env bash
set -euo pipefail

poc_directory="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
poc_repository="$(cd "$poc_directory/../.." && pwd)"
poc_python="$poc_repository/.venv-poc/bin/python"
poc_output="${1:-$poc_repository/poc-output}"
mkdir -p "$poc_output"
poc_output="$(cd "$poc_output" && pwd)"

if [[ ! -x "$poc_python" ]]; then
    uv venv --python 3.12.8 "$poc_repository/.venv-poc"
fi
uv pip install --python "$poc_python" --reinstall-package ddtrace -r "$poc_directory/requirements.lock"
"$poc_python" "$poc_directory/overlay.py" > "$poc_output/overlay-manifest.json"

cd "${TMPDIR:-/tmp}"
env -i HOME="$HOME" PATH="$PATH" \
    POC_REPOSITORY="$poc_repository" POC_OUTPUT="$poc_output" \
    "$poc_python" "$poc_directory/run.py"
