# Retry helpers for gh calls in CI scripts. Source this file from sh or bash:
#
#   . .gitlab/scripts/gh-retry.sh
#
# GitHub can return a transient error, such as HTTP 500 or 502, for any API call.
# Without a retry, one such error fails the job. The file is POSIX sh, because
# some jobs run in images that do not have bash.

# Runs gh with the given arguments. If the call fails, tries it again, up to
# GH_RETRY_ATTEMPTS attempts (default 5). The first delay is GH_RETRY_DELAY
# seconds (default 5) and doubles after each failure. Messages go to stderr, so
# the caller can capture stdout.
#
# Run "gh run watch" without --exit-status, so that only an API error makes it
# fail. Then check the run conclusion, so that a failed run is not retried.
gh_retry() {
  _gh_retry gh "$@"
}

# Like gh_retry, but prints the output of an attempt only if that attempt
# succeeds. Use it when the caller reads the output of "gh api": on an HTTP
# error, "gh api" prints the error response body to stdout, even with --jq, and
# "gh api --paginate" has already printed the pages it got. With gh_retry, that
# output would end up in the result of the attempt that succeeds. The output is
# printed only when the call ends, so do not use it for commands that report
# progress, such as "gh run watch".
gh_retry_capture() {
  _gh_retry _gh_retry_capture_once "$@"
}

_gh_retry_capture_once() {
  _gh_retry_output=$(gh "$@") || return
  # The command substitution strips the trailing newline. Print it back, but
  # keep an empty output empty.
  if [ -n "${_gh_retry_output}" ]; then
    printf '%s\n' "${_gh_retry_output}"
  fi
}

# Runs "$1" with the gh arguments that follow, under the retry policy described
# for gh_retry.
_gh_retry() {
  _gh_retry_command=$1
  shift
  _gh_retry_attempt=1
  _gh_retry_delay="${GH_RETRY_DELAY:-5}"
  while :; do
    "${_gh_retry_command}" "$@" && return 0
    _gh_retry_status=$?
    if [ "${_gh_retry_attempt}" -ge "${GH_RETRY_ATTEMPTS:-5}" ]; then
      echo "error: gh $1 $2 failed after ${_gh_retry_attempt} attempts" >&2
      return "${_gh_retry_status}"
    fi
    echo "warning: gh $1 $2 failed with status ${_gh_retry_status} (attempt ${_gh_retry_attempt}), retrying in ${_gh_retry_delay}s" >&2
    sleep "${_gh_retry_delay}"
    _gh_retry_attempt=$((_gh_retry_attempt + 1))
    _gh_retry_delay=$((_gh_retry_delay * 2))
  done
}
