#!/usr/bin/env bash
set -e -o pipefail

# Obtains the baseline wheel, in order of preference:
#   1. PyPI, when a compatible wheel exists for the baseline tag.
#   2. The dd-trace-py-builds S3 bucket by commit SHA, waiting for the upload
#      if the merge-base is fresh on main (up to BASELINE_S3_WAIT_MAX_SECONDS).
#   3. A from-scratch build. Last resort: unstripped wheels with different
#      flags bias short (<=100us) microbenchmarks by 5-9%.
#
# Writes the wheel provenance (pypi|s3|source) to wheel-source.txt.

S3_BUCKET="dd-trace-py-builds"
# The suffixed index is uploaded by the pipeline's own "build linux" jobs
# within minutes of a main merge; index.html waits on GitHub Actions and lags behind.
S3_INDEX_URLS=(
  "https://${S3_BUCKET}.s3.amazonaws.com/${BASELINE_COMMIT_SHA}/index-manylinux2014_x86_64.html"
  "https://${S3_BUCKET}.s3.amazonaws.com/${BASELINE_COMMIT_SHA}/index.html"
)
# Build + upload on main takes ~5 minutes, so cap the wait at 6.
BASELINE_S3_WAIT_MAX_SECONDS="${BASELINE_S3_WAIT_MAX_SECONDS:-360}"
BASELINE_S3_WAIT_INTERVAL_SECONDS="${BASELINE_S3_WAIT_INTERVAL_SECONDS:-60}"

poll_s3() {
  local wheel_dir=$1 delay=$2 index_url
  shift 2
  while true; do
    for index_url in "$@"; do
      # Only promote the wheel from a successful probe.
      rm -f -- "${wheel_dir}"/*.whl || return 1
      if python3.12 -m pip download --no-index --no-deps --only-binary=:all: --retries 0 \
        --find-links "${index_url}" --dest "${wheel_dir}" --pre ddtrace; then
        echo "Successfully downloaded wheel from S3 (${index_url})"
        return 0
      fi
    done
    echo "No S3 wheel yet; retrying in ${delay}s..."
    sleep "${delay}" || return 1
  done
}

build_from_source() {
  echo "Building wheel from scratch for ${BASELINE_BRANCH}:${BASELINE_COMMIT_SHA}"
  echo "WARNING: from-scratch baseline builds bias short microbenchmarks by 5-9%"
  ulimit -c unlimited
  # Skip rustup install if Rust is already available (e.g. when using the
  # dd-trace-py build image as PACKAGE_IMAGE, which ships Rust pre-installed).
  if ! command -v cargo &>/dev/null; then
    for i in 1 2 3; do
      curl -sSf --retry 5 --retry-delay 2 --retry-connrefused https://sh.rustup.rs -o /tmp/rustup-init.sh && sh /tmp/rustup-init.sh -y && break
      echo "rustup install attempt $i failed, retrying..."
      sleep 5
      [ "$i" -eq 3 ] && { echo "Failed to install rustup after 3 attempts"; exit 1; }
    done
    export PATH="$HOME/.cargo/bin:$PATH"
  else
    echo "Rust toolchain already available, skipping rustup install"
  fi
  if [[ -n "${BASELINE_TAG}" ]] && ! git cat-file -e "${BASELINE_COMMIT_SHA}^{commit}"; then
    # The release tag may be newer than the checkout mirrored to GitLab.
    git fetch --no-tags https://github.com/DataDog/dd-trace-py.git tag "${BASELINE_TAG}"
  fi
  git checkout "${BASELINE_COMMIT_SHA}"
  mkdir ./tmp
  PYO3_PYTHON=python3.12 CIBW_BUILD=1 python3.12 -m pip wheel --no-deps -w ./tmp/ ./
  for wheel in ./tmp/*.whl; do
    auditwheel repair "$wheel" --plat "manylinux2014_x86_64" -w ./
  done
}

# A tag can exist on GitHub before its wheels are on PyPI, so a failed PyPI
# download also falls back to S3 / building from source.
if [[ -n "${BASELINE_TAG}" ]] && python3.12 -m pip download --only-binary=:all: --no-deps "ddtrace==${BASELINE_TAG:1}"; then
  echo "Successfully downloaded ${BASELINE_TAG} from PyPI"
  echo "pypi" > wheel-source.txt
else
  if [[ -n "${BASELINE_TAG}" ]]; then
    echo "${BASELINE_TAG} is not available on PyPI, falling back to S3"
  fi

  if (( BASELINE_S3_WAIT_MAX_SECONDS > 0 )) && s3_wheel_dir=$(mktemp -d); then
    trap 'rm -rf -- "${s3_wheel_dir}"' EXIT
    export -f poll_s3
    # Apply a single deadline to all probes and sleeps, leaving time for the source build.
    if timeout --signal=KILL "${BASELINE_S3_WAIT_MAX_SECONDS}s" \
      bash -c 'poll_s3 "$@"' -- "${s3_wheel_dir}" "${BASELINE_S3_WAIT_INTERVAL_SECONDS}" "${S3_INDEX_URLS[@]}"; then
      mv "${s3_wheel_dir}"/*.whl ./
      echo "s3" > wheel-source.txt
      exit 0
    fi
  fi
  echo "No S3 wheel for ${BASELINE_COMMIT_SHA} within the ${BASELINE_S3_WAIT_MAX_SECONDS}s wait budget"
  build_from_source
  echo "source" > wheel-source.txt
fi
