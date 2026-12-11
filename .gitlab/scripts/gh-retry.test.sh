#!/usr/bin/env bash
# Hermetic unit tests for gh-retry.sh: stubs gh on PATH (no network) and runs
# every case under sh and bash, because the helper is POSIX sh. Exits non-zero
# if any case fails.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HELPER="${SCRIPT_DIR}/gh-retry.sh"

if [ ! -f "${HELPER}" ]; then
  echo "cannot find script under test: ${HELPER}" >&2
  exit 1
fi

TMPROOT="$(mktemp -d)"
BIN="${TMPROOT}/bin"
mkdir -p "${BIN}"
trap 'rm -rf "${TMPROOT}"' EXIT

# gh stub: the first FAKE_GH_FAILS calls fail like "gh api" on an HTTP error:
# part of a response and the error body on stdout, the error on stderr, exit
# status FAKE_GH_STATUS. Later calls print FAKE_GH_OUT. Counts calls in
# FAKE_GH_CALLS.
cat > "${BIN}/gh" <<'STUB'
#!/usr/bin/env bash
calls=$(($(cat "${FAKE_GH_CALLS}" 2>/dev/null || echo 0) + 1))
echo "${calls}" > "${FAKE_GH_CALLS}"
if [ "${calls}" -le "${FAKE_GH_FAILS:-0}" ]; then
  printf 'partial page\n{"message":"Server Error"}'
  echo "gh: Server Error (HTTP 504)" >&2
  exit "${FAKE_GH_STATUS:-1}"
fi
printf '%s' "${FAKE_GH_OUT:-}"
STUB
chmod +x "${BIN}/gh"

export PATH="${BIN}:${PATH}"
export GH_RETRY_DELAY=0 FAKE_GH_CALLS="${TMPROOT}/calls"
unset GH_RETRY_ATTEMPTS FAKE_GH_FAILS FAKE_GH_STATUS FAKE_GH_OUT 2>/dev/null || true

pass=0
fail=0

check() {
  local got="$1" expected="$2" desc="$3"
  if [ "${got}" = "${expected}" ]; then
    printf 'ok   - %s\n' "${desc}"
    pass=$((pass + 1))
  else
    printf 'FAIL - %s: expected %q, got %q\n' "${desc}" "${expected}" "${got}"
    fail=$((fail + 1))
  fi
}

# run <shell> <command>: sources the helper in <shell> and runs <command>.
# Writes stdout to $TMPROOT/out and stderr to $TMPROOT/err, sets $status and
# $calls (the number of gh calls).
run() {
  rm -f "${FAKE_GH_CALLS}"
  "$1" -c ". \"${HELPER}\"; $2" > "${TMPROOT}/out" 2> "${TMPROOT}/err"
  status=$?
  calls=$(cat "${FAKE_GH_CALLS}" 2>/dev/null || echo 0)
}

# Prints the content of a file with a trailing marker, so that the comparison
# sees trailing newlines.
content() {
  cat "$1"
  printf '|'
}

NL='
'
TAB='	'

for shell in sh bash; do
  echo "# ${shell}"

  FAKE_GH_FAILS=2 FAKE_GH_OUT="abc123${NL}" run "${shell}" 'gh_retry_capture api repos/o/r/compare/main...b'
  check "${status}" 0 "${shell}: capture succeeds after 2 failures"
  check "${calls}" 3 "${shell}: capture makes 3 attempts"
  check "$(content "${TMPROOT}/out")" "abc123${NL}|" "${shell}: capture prints only the output of the attempt that succeeds"
  check "$(grep -c 'HTTP 504' "${TMPROOT}/err")" 2 "${shell}: capture keeps the gh errors on stderr"
  check "$(grep -c '^warning: gh api repos/o/r/compare/main...b failed with status 1' "${TMPROOT}/err")" 2 \
    "${shell}: capture warns on stderr before each retry"

  FAKE_GH_FAILS=1 FAKE_GH_OUT="modified${TAB}a.txt${NL}removed${TAB}b.txt${NL}" \
    run "${shell}" 'gh_retry_capture api --paginate repos/o/r/pulls/1/files'
  check "$(content "${TMPROOT}/out")" "modified${TAB}a.txt${NL}removed${TAB}b.txt${NL}|" \
    "${shell}: capture prints every line once, without the partial page of a failed attempt"

  FAKE_GH_OUT="" run "${shell}" 'gh_retry_capture api x'
  check "${status}" 0 "${shell}: capture succeeds with an empty output"
  check "$(content "${TMPROOT}/out")" "|" "${shell}: capture keeps an empty output empty"

  FAKE_GH_FAILS=99 FAKE_GH_STATUS=4 GH_RETRY_ATTEMPTS=3 run "${shell}" 'gh_retry_capture api x'
  check "${status}" 4 "${shell}: capture returns the exit status of the last attempt"
  check "${calls}" 3 "${shell}: capture stops after GH_RETRY_ATTEMPTS attempts"
  check "$(content "${TMPROOT}/out")" "|" "${shell}: capture prints nothing when every attempt fails"
  check "$(tail -n 1 "${TMPROOT}/err")" "error: gh api x failed after 3 attempts" "${shell}: capture reports the final failure"

  FAKE_GH_FAILS=1 FAKE_GH_OUT="done${NL}" run "${shell}" 'gh_retry run watch 1'
  check "${status}" 0 "${shell}: gh_retry succeeds after 1 failure"
  check "${calls}" 2 "${shell}: gh_retry makes 2 attempts"
  check "$(content "${TMPROOT}/out")" "partial page${NL}{\"message\":\"Server Error\"}done${NL}|" \
    "${shell}: gh_retry streams the output of every attempt"

  FAKE_GH_FAILS=99 FAKE_GH_STATUS=3 GH_RETRY_ATTEMPTS=2 run "${shell}" 'gh_retry run view 1'
  check "${status}" 3 "${shell}: gh_retry returns the exit status of the last attempt"
  check "${calls}" 2 "${shell}: gh_retry stops after GH_RETRY_ATTEMPTS attempts"
done

echo
echo "passed: ${pass}, failed: ${fail}"
[ "${fail}" -eq 0 ]
