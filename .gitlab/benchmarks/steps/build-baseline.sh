#!/usr/bin/env bash
set -e -o pipefail

# Obtains the baseline wheel, in order of preference:
#   1. PyPI, when the baseline is a tag (e.g. v2.21.1).
#   2. The dd-trace-py-builds S3 bucket, by commit SHA. A fresh merge-base's
#      wheel may still be building, so retry for up to
#      BASELINE_S3_WAIT_MAX_SECONDS before giving up.
#   3. A from-scratch source build. This is a last resort: it produces
#      unstripped wheels built with different flags than the release ones,
#      which biases short microbenchmarks by 5-9%.
#
# Writes the provenance of the wheel (pypi|s3|source) to wheel-source.txt so
# the caller can avoid caching biased from-scratch wheels.

S3_BUCKET="dd-trace-py-builds"
# The suffixed index is uploaded by the pipeline's own "build linux" jobs and
# shows up within minutes of a main merge; the plain index.html additionally
# waits on the GitHub Actions build and lags further behind.
S3_INDEX_URLS=(
  "https://${S3_BUCKET}.s3.amazonaws.com/${BASELINE_COMMIT_SHA}/index-manylinux2014_x86_64.html"
  "https://${S3_BUCKET}.s3.amazonaws.com/${BASELINE_COMMIT_SHA}/index.html"
)
# pc95 of build + upload on main is ~6 minutes; 30 minutes covers queueing
# delays without stalling the benchmark stage for too long when the wheel
# never comes (e.g. the baseline commit's pipeline failed).
BASELINE_S3_WAIT_MAX_SECONDS="${BASELINE_S3_WAIT_MAX_SECONDS:-1800}"
BASELINE_S3_WAIT_INTERVAL_SECONDS="${BASELINE_S3_WAIT_INTERVAL_SECONDS:-60}"

download_from_s3() {
  local index_url err
  for index_url in "${S3_INDEX_URLS[@]}"; do
    if err=$(python3.12 -m pip download --no-index --no-deps --find-links "${index_url}" --pre ddtrace 2>&1 >/dev/null); then
      echo "Successfully downloaded wheel from S3 (${index_url})"
      return 0
    fi
    LAST_S3_ERROR="${err}"
  done
  return 1
}

build_from_source() {
  echo "Building wheel from scratch for ${BASELINE_BRANCH}:${BASELINE_COMMIT_SHA}"
  echo "WARNING: from-scratch baseline builds are biased (5-9% slower on short scenarios) and skew benchmark results"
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
  git checkout "${BASELINE_COMMIT_SHA}"
  mkdir ./tmp
  PYO3_PYTHON=python3.12 CIBW_BUILD=1 python3.12 -m pip wheel --no-deps -w ./tmp/ ./
  for wheel in ./tmp/*.whl; do
    auditwheel repair "$wheel" --plat "manylinux2014_x86_64" -w ./
  done
}

# A tag can exist on GitHub before its wheels are on PyPI, so a failed PyPI
# download also falls back to S3 / building from source.
if [[ -n "${BASELINE_TAG}" ]] && python3.12 -m pip download --no-deps "ddtrace==${BASELINE_TAG:1}"; then
  echo "Successfully downloaded ${BASELINE_TAG} from PyPI"
  echo "pypi" > wheel-source.txt
else
  if [[ -n "${BASELINE_TAG}" ]]; then
    echo "${BASELINE_TAG} is not available on PyPI, falling back to S3"
  fi

  downloaded=""
  deadline=$(( $(date +%s) + BASELINE_S3_WAIT_MAX_SECONDS ))
  until [[ -n "${downloaded}" ]]; do
    if download_from_s3; then
      downloaded=1
      echo "s3" > wheel-source.txt
    elif (( $(date +%s) >= deadline )); then
      echo "No S3 wheel for ${BASELINE_COMMIT_SHA} after waiting ${BASELINE_S3_WAIT_MAX_SECONDS}s"
      echo "Last pip download error:"
      echo "${LAST_S3_ERROR:-<none recorded>}" | tail -n 5
      build_from_source
      echo "source" > wheel-source.txt
      break
    else
      echo "No S3 wheel for ${BASELINE_COMMIT_SHA} yet; retrying in ${BASELINE_S3_WAIT_INTERVAL_SECONDS}s..."
      sleep "${BASELINE_S3_WAIT_INTERVAL_SECONDS}"
    fi
  done
fi
