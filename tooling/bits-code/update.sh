#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$script_dir/../.."

source "$script_dir/toolkit.sh"

identity_url=https://github.com/DataDog/dd-trace-py.git
if git remote get-url dd-apm-identity >/dev/null 2>&1; then
  test "$(git remote get-url dd-apm-identity)" = "$identity_url"
else
  git remote add dd-apm-identity "$identity_url"
fi
