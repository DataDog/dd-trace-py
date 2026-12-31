#!/usr/bin/env bash
# Downloads the wheels of the dependencies that requirements.csv pins to a dev version (for
# example a datadog-apm-python dev build of ddtrace-native) from the prerelease index.
#
# Consumers that cannot use the prerelease index (weblog image builds in system-tests, GitHub
# runners) find these wheels next to the ddtrace wheels. With release pins only, it does nothing.
# Uses only curl, so that it also runs in the aws-cli image.
#
# Usage: download-dev-dependency-wheels.sh <output_dir> <platform>
# Example: download-dev-dependency-wheels.sh pywheels manylinux2014_x86_64

set -euo pipefail

OUTPUT_DIR="${1:-}"
PLATFORM="${2:-}"

if [ -z "$OUTPUT_DIR" ] || [ -z "$PLATFORM" ]; then
  echo "Usage: $0 <output_dir> <platform>" >&2
  exit 1
fi

INDEX_URL="https://depot-read-api-python.us1.ddbuild.io/datadog/pypi-private-prereleases/@current/simple"
REQUIREMENTS="$(dirname "$0")/../../requirements.csv"

mkdir -p "$OUTPUT_DIR"

# Quoted specifiers (e.g. ">=1,<2") contain commas, but they never start with "==".
awk -F, '$2 ~ /^==.*\.dev/ {print $1, substr($2, 3)}' "$REQUIREMENTS" | while read -r name version; do
  project=$(echo "$name" | tr '[:upper:]_.' '[:lower:]--')
  prefix="$(echo "$project" | tr '-' '_')-${version}-"
  echo "Downloading ${name}==${version} (${PLATFORM} and pure Python wheels)"
  index=$(curl -fsS --retry 5 --retry-delay 2 --retry-connrefused "${INDEX_URL}/${project}/")
  found=0
  # Each link of the simple index is <a href="URL#sha256=HASH">FILENAME</a> (PEP 503).
  while read -r url sha256 filename; do
    case "$filename" in
      "$prefix"*"$PLATFORM"*.whl | "$prefix"*-none-any.whl) ;;
      *) continue ;;
    esac
    # The file URL redirects to the storage of the index.
    curl -fsSL --retry 5 --retry-delay 2 --retry-connrefused -o "${OUTPUT_DIR}/${filename}" "$url"
    echo "${sha256}  ${OUTPUT_DIR}/${filename}" | sha256sum -c --quiet
    echo "  ${filename}"
    found=$((found + 1))
  done < <(sed -nE 's|.*<a href="([^"#]+)#sha256=([0-9a-f]+)"[^>]*>([^<]+)</a>.*|\1 \2 \3|p' <<<"$index")
  if [ "$found" -eq 0 ]; then
    echo "ERROR: no ${PLATFORM} or pure Python wheel of ${name}==${version} in ${INDEX_URL}/${project}/" >&2
    exit 1
  fi
done
