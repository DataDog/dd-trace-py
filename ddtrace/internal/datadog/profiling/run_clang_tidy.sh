#!/usr/bin/env bash
# Run clang-tidy on profiling C++ source files
# This script uses run-clang-tidy for parallelization instead of CMake integration
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../../.." && pwd)"
BUILD_DIR="${SCRIPT_DIR}/build"
MEMALLOC_DIR="${REPO_ROOT}/ddtrace/profiling/collector"

echo "Script dir: ${SCRIPT_DIR}"
echo "Repo root: ${REPO_ROOT}"

# Build the rust native library first (required for cmake to find it)
echo "Building rust native library..."
pushd "${REPO_ROOT}"
pip install setuptools_rust
python3 setup.py build_rust --inplace
popd

# Configure cmake for dd_wrapper to generate compile_commands.json
echo "Configuring cmake for dd_wrapper..."
mkdir -p "${BUILD_DIR}/dd_wrapper"
pushd "${BUILD_DIR}/dd_wrapper"
cmake \
    -DCMAKE_EXPORT_COMPILE_COMMANDS=ON \
    -DCMAKE_BUILD_TYPE=Debug \
    -DPython3_ROOT_DIR=$(python3 -c "import sys; print(sys.prefix)") \
    -DEXTENSION_SUFFIX=$(python3 -c "import sysconfig; print(sysconfig.get_config_var('EXT_SUFFIX'))") \
    -DNATIVE_EXTENSION_LOCATION="${REPO_ROOT}/ddtrace/internal/native" \
    "${SCRIPT_DIR}/dd_wrapper"
popd

# Configure cmake for stack (including fuzz harnesses so they are covered by clang-tidy)
echo "Configuring cmake for stack..."
mkdir -p "${BUILD_DIR}/stack"
pushd "${BUILD_DIR}/stack"
cmake \
    -DCMAKE_EXPORT_COMPILE_COMMANDS=ON \
    -DCMAKE_BUILD_TYPE=Debug \
    -DPython3_ROOT_DIR=$(python3 -c "import sys; print(sys.prefix)") \
    -DEXTENSION_SUFFIX=$(python3 -c "import sysconfig; print(sysconfig.get_config_var('EXT_SUFFIX'))") \
    -DNATIVE_EXTENSION_LOCATION="${REPO_ROOT}/ddtrace/internal/native" \
    -DDD_WRAPPER_DIR="${BUILD_DIR}/dd_wrapper" \
    -DBUILD_FUZZING=ON \
    -DSTACK_USE_LIBFUZZER=OFF \
    "${SCRIPT_DIR}/stack"
popd

# memalloc looks up libdd_wrapper at configure time, so dd_wrapper must be built first
echo "Building dd_wrapper for memalloc..."
cmake --build "${BUILD_DIR}/dd_wrapper"

echo "Configuring cmake for memalloc..."
mkdir -p "${BUILD_DIR}/memalloc"
pushd "${BUILD_DIR}/memalloc"
cmake \
    -DCMAKE_EXPORT_COMPILE_COMMANDS=ON \
    -DCMAKE_BUILD_TYPE=Debug \
    -DPython3_ROOT_DIR=$(python3 -c "import sys; print(sys.prefix)") \
    -DEXTENSION_SUFFIX=$(python3 -c "import sysconfig; print(sysconfig.get_config_var('EXT_SUFFIX'))") \
    -DRUST_GENERATED_HEADERS_DIR="${REPO_ROOT}/src/native/target$(python3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")/include" \
    -DDD_WRAPPER_DIR="${BUILD_DIR}/dd_wrapper" \
    "${MEMALLOC_DIR}"
popd

# run-clang-tidy only checks files in the merged compile commands, so without this it skips _gc_pause.cpp.
echo "Configuring cmake for gc_pause..."
mkdir -p "${BUILD_DIR}/gc_pause"
pushd "${BUILD_DIR}/gc_pause"
cmake \
    -DCMAKE_EXPORT_COMPILE_COMMANDS=ON \
    -DCMAKE_BUILD_TYPE=Debug \
    -DPython3_ROOT_DIR=$(python3 -c "import sys; print(sys.prefix)") \
    "${SCRIPT_DIR}/gc_pause"
popd

# Merge compile_commands.json from all build directories
MERGED_COMPILE_COMMANDS="${BUILD_DIR}/compile_commands.json"
echo "Merging compile_commands.json files..."
COMPILE_COMMANDS_FILES=()
for subdir in dd_wrapper stack memalloc ddup gc_pause; do
    if [[ -f "${BUILD_DIR}/${subdir}/compile_commands.json" ]]; then
        COMPILE_COMMANDS_FILES+=("${BUILD_DIR}/${subdir}/compile_commands.json")
    fi
done

if [[ ${#COMPILE_COMMANDS_FILES[@]} -eq 0 ]]; then
    echo "Error: No compile_commands.json files found after cmake configure"
    exit 1
fi

# Merge JSON arrays using jq
if [[ ${#COMPILE_COMMANDS_FILES[@]} -eq 1 ]]; then
    cp "${COMPILE_COMMANDS_FILES[0]}" "${MERGED_COMPILE_COMMANDS}"
else
    jq -s 'add' "${COMPILE_COMMANDS_FILES[@]}" > "${MERGED_COMPILE_COMMANDS}"
fi

echo "Using merged compile_commands.json from: ${BUILD_DIR}"

# Collect all profiling source files, except for  headers, source files, build artifacts.
# Fuzz sources are included so clang-tidy catches compilation regressions in the harnesses
# without the overhead of a full libFuzzer build.
SOURCE_FILES=()
while IFS= read -r -d '' file; do
    SOURCE_FILES+=("$file")
done < <(find "${SCRIPT_DIR}" "${MEMALLOC_DIR}" \
    \( -name "*.cpp" -o -name "*.cc" \) \
    ! -path "*/build/*" \
    ! -path "*/CMakeFiles/*" \
    ! -path "*/test/*" \
    ! -path "*/_vendor/*" \
    -print0)

echo "Found ${#SOURCE_FILES[@]} source files to analyze"

# Clang-tidy checks - focused set for speed
# Exclude checks that are too slow or noisy
CHECKS="bugprone-*,clang-analyzer-*,performance-*,-bugprone-easily-swappable-parameters,-clang-analyzer-security.insecureAPI.*,-performance-avoid-endl"

# Header filter to only analyze our headers, not system headers
HEADER_FILTER="(${SCRIPT_DIR}|${MEMALLOC_DIR})/.*"

# Find run-clang-tidy (may be named differently on different systems)
RUN_CLANG_TIDY=""
for cmd in run-clang-tidy run-clang-tidy-20 run-clang-tidy-19 run-clang-tidy-18; do
    if command -v "$cmd" &>/dev/null; then
        RUN_CLANG_TIDY="$cmd"
        break
    fi
done

# Use parallel jobs
JOBS="${CMAKE_BUILD_PARALLEL_LEVEL:-$(nproc)}"

if [[ -n "${RUN_CLANG_TIDY}" ]]; then
    echo "Using ${RUN_CLANG_TIDY} with ${JOBS} parallel jobs"
    ${RUN_CLANG_TIDY} \
        -p "${BUILD_DIR}" \
        -j "${JOBS}" \
        -checks="${CHECKS}" \
        -header-filter="${HEADER_FILTER}" \
        -warnings-as-errors='*' \
        "${SOURCE_FILES[@]}"
else
    echo "run-clang-tidy not found, falling back to sequential clang-tidy"
    CLANG_TIDY="${CLANG_TIDY:-clang-tidy}"
    FAILED=0
    for file in "${SOURCE_FILES[@]}"; do
        echo "Analyzing: ${file}"
        if ! ${CLANG_TIDY} \
            -p "${BUILD_DIR}" \
            -checks="${CHECKS}" \
            -header-filter="${HEADER_FILTER}" \
            --warnings-as-errors='*' \
            "${file}"; then
            FAILED=1
        fi
    done
    if [[ ${FAILED} -ne 0 ]]; then
        exit 1
    fi
fi

echo "clang-tidy analysis complete"

