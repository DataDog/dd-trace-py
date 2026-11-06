#!/usr/bin/env bash
set -euo pipefail

# Source helper functions
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
source "${SCRIPT_DIR}/build-wheel-helpers.sh"
source "${SCRIPT_DIR}/macos-wheel-cache.sh"

if [[ "$(uname -s)" == "Darwin" ]]; then
  source "${SCRIPT_DIR}/setup-libclang-macos.sh"
fi

setup
uv run --no-project python "${SCRIPT_DIR}/check-libclang.py"
macos_cache_mode=$(macos_wheel_cache_mode)
case "${macos_cache_mode}" in
  read) restore_macos_wheel_cache ;;
  publish) ;;
  *) restore_ext_cache ;;
esac
build_wheel
save_ext_cache
if [[ -n "${MACOS_CACHE_SYMBOLS:-}" ]]; then
  repair_wheel --reuse-dsym-from "${MACOS_CACHE_SYMBOLS}"
else
  repair_wheel
fi
if [[ "${macos_cache_mode}" == publish ]]; then
  stage_macos_wheel_cache
fi
finalize
test_wheel
if [[ "${macos_cache_mode}" == publish ]]; then
  publish_macos_wheel_cache
fi

# Show sccache stats if available
if command -v sccache &> /dev/null; then
  sccache --show-stats || true
fi
