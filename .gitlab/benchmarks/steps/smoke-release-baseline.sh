#!/usr/bin/env bash
set -euo pipefail

work_dir=$(mktemp -d)
trap 'rm -rf -- "$work_dir"' EXIT

# Resolve once so every scenario checks the same published release.
python3.12 -m pip download --only-binary=:all: --no-deps --dest "$work_dir" ddtrace
release_wheels=("$work_dir"/ddtrace-*.whl)
release_wheel=${release_wheels[0]}

benchmarks_dir="$CI_PROJECT_DIR/benchmarks"
read -r -a scenarios <<< "$SCENARIOS"
for scenario in "${scenarios[@]}"; do
    echo "Checking $scenario with ${release_wheel##*/}"
    scenario_dir="$work_dir/$scenario"
    mkdir "$scenario_dir"
    cp -a "$benchmarks_dir/base/." "$scenario_dir/"
    cp -a "$benchmarks_dir/$scenario/." "$scenario_dir/"
    (
        cd "$scenario_dir"
        python3.12 -m venv .venv
        .venv/bin/python -m pip install --no-compile "$release_wheel" -r requirements.txt
        PYTHONPATH="$benchmarks_dir" .venv/bin/python scenario.py --help >/dev/null
    )
done
