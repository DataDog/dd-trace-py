#!/usr/bin/env bash
# Stage pinned dependency wheels from find-links indexes for downstream CI.
# Development pins fall back to the private prerelease index. Uses curl and coreutils
# for the aws-cli image; release pins without overrides need no staging.
#
# Usage: download-dev-dependency-wheels.sh <output_dir> <platform>

set -euo pipefail

OUTPUT_DIR="${1:-}"
PLATFORM="${2:-}"

if [ -z "$OUTPUT_DIR" ] || [ -z "$PLATFORM" ]; then
  echo "Usage: $0 <output_dir> <platform>" >&2
  exit 1
fi

INDEX_URL="https://depot-read-api-python.us1.ddbuild.io/datadog/pypi-private-prereleases/@current/simple"
FIND_LINKS="${PIP_FIND_LINKS:-${UV_FIND_LINKS:-}}"
REQUIREMENTS="$(dirname "$0")/../../requirements.csv"

mkdir -p "$OUTPUT_DIR"

# Quoted specifiers (e.g. ">=1,<2") contain commas, but they never start with "==".
awk -F, '$2 ~ /^==/ {print $1, substr($2, 3)}' "$REQUIREMENTS" | while read -r name version; do
  project=$(echo "$name" | tr '[:upper:]_.' '[:lower:]--')
  prefix="$(echo "$project" | tr '-' '_')-${version}-"
  indexes="$FIND_LINKS"
  case "$version" in
    *.dev*) indexes="$indexes ${INDEX_URL}/${project}/" ;;
  esac
  [ -n "$indexes" ] || continue

  found=0
  for index_url in $indexes; do
    index=$(curl -fsS --retry 5 --retry-delay 2 --retry-connrefused "$index_url")
    while read -r href filename; do
      case "$filename" in
        "$prefix"*"$PLATFORM"*.whl | "$prefix"*-none-any.whl) ;;
        *) continue ;;
      esac
      case "$filename" in
        */* | *\\*) echo "ERROR: invalid wheel filename: ${filename}" >&2; exit 1 ;;
      esac
      sha256=""
      case "$href" in
        *'#sha256='*) sha256="${href##*#sha256=}" ;;
      esac
      url="${href%%#*}"
      case "$url" in
        http://* | https://*) ;;
        //*) url="${index_url%%:*}:${url}" ;;
        /*)
          authority="${index_url#*://}"
          url="${index_url%%:*}://${authority%%/*}${url}"
          ;;
        *) url="${index_url%/*}/${url}" ;;
      esac
      curl -fsSL --retry 5 --retry-delay 2 --retry-connrefused -o "${OUTPUT_DIR}/${filename}" "$url"
      if [ -n "$sha256" ]; then
        echo "${sha256}  ${OUTPUT_DIR}/${filename}" | sha256sum -c --quiet
      fi
      echo "Staged ${filename}"
      found=$((found + 1))
    done < <(sed -nE 's|.*<a href="([^"]+)"[^>]*>([^<]+)</a>.*|\1 \2|p' <<<"$index")
    [ "$found" -eq 0 ] || break
  done
  if [[ "$version" == *.dev* ]] && [ "$found" -eq 0 ]; then
    echo "ERROR: no ${PLATFORM} or pure Python wheel of ${name}==${version} in the configured indexes" >&2
    exit 1
  fi
done
