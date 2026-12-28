#!/usr/bin/env bash
# Update the test lock files of the batch PR (branch upgrade-latest-all-versions).
#
# usage: scripts/update_package_locks.sh lock|drop
#
#   lock  Lock every outdated package, except packages that already have their own open bump PR.
#   drop  Revert the locks of packages whose CI suites failed on the batch PR (see drop_failed_bumps.py).
#
# Environment: GH_TOKEN, GH_REPO.
# Writes to $GITHUB_OUTPUT:
#   run=true   lock files changed, so the registry files need regenerating and the batch PR needs updating
#   dropped=   (drop only) space-separated integration names removed from the batch PR
# Writes nothing when there is nothing to do, including while CI is still running.
set -euo pipefail

# Every gh call goes through gh_retry, or gh_retry_capture when the script reads the output of `gh api`.
# shellcheck source=.gitlab/scripts/gh-retry.sh
source .gitlab/scripts/gh-retry.sh

BATCH_BRANCH=upgrade-latest-all-versions

lock_outdated_packages() {
    local outdated open names=
    # A separate assignment, so that a failed discovery (e.g. a PyPI timeout) stops the script under set -e.
    outdated=$(scripts/freshvenvs.py output)
    for name in $outdated; do
        # A separate assignment, so that a failed lookup stops the script instead of locking a package that has its
        # own bump PR.
        open=$(gh_retry pr list --head "upgrade-latest-$name-version" --state open --json number --jq '.[].number')
        [[ -n "$open" ]] || names="$names $name"
    done
    [[ -n "$names" ]] || return 0
    # shellcheck disable=SC2086 # names are split on purpose
    scripts/test-requirements lock --upgrade $names >/dev/null
    echo "run=true" >> "$GITHUB_OUTPUT"
}

fetch_batch_commits() {
    local attempt output status
    for attempt in 1 2 3; do
        if output=$(LC_ALL=C timeout --kill-after=5s 90s git fetch --depth=1 origin "$@" 2>&1); then
            [[ -z "$output" ]] || printf '%s\n' "$output"
            return 0
        else
            status=$?
        fi
        [[ -z "$output" ]] || printf '%s\n' "$output" >&2
        if [[ "$attempt" -eq 3 ]]; then
            return "$status"
        fi
        # A local timeout or a temporary transport error can clear on the next attempt.
        if [[ "$status" -ne 124 ]]; then
            case "$output" in
                *"SSL connection timeout"*|*"Connection timed out"*|*"Operation timed out"*|\
                *"Failed to connect to"*|*"Connection reset by peer"*|*"Could not resolve host"*|\
                *"The requested URL returned error: 50"[234]*) ;;
                *) return "$status" ;;
            esac
        fi
        local delay=$((attempt * 5))
        printf 'warning: git fetch failed (attempt %s of 3), retrying in %ss\n' "$attempt" "$delay" >&2
        sleep "$delay"
    done
}

drop_failed_bumps() {
    local pr head base
    pr=$(gh_retry pr view "$BATCH_BRANCH" --json number,state,headRefOid,statusCheckRollup) || return 0
    [[ "$(jq -r .state <<<"$pr")" == "OPEN" ]] || return 0
    head=$(jq -r .headRefOid <<<"$pr")

    # One "STATE<TAB>name" line per GitLab check; drop_failed_bumps.py decides which ones matter.
    local checks
    checks=$(jq -r '.statusCheckRollup[]
        | (.name // .context) as $name
        | select($name | startswith("dd-gitlab/"))
        | [(if .context then .state elif .status == "COMPLETED" then .conclusion else "PENDING" end), $name]
        | @tsv' <<<"$pr")
    [[ -n "$checks" ]] || return 0

    # Restore only the batch PR's lock files. Skip a lock that main changed since the PR branched, so main keeps
    # its change; the next nightly batch bumps it again. The registry files are regenerated afterwards.
    base=$(gh_retry_capture api "repos/$GH_REPO/compare/main...$BATCH_BRANCH" --jq .merge_base_commit.sha)
    fetch_batch_commits "$head" "$base"
    gh_retry_capture api --paginate "repos/$GH_REPO/pulls/$(jq .number <<<"$pr")/files" \
        --jq '.[] | select(.filename | test("^tests/requirements_locks/[^/]+\\.txt$")) | [.status, .filename] | @tsv' |
        while IFS=$'\t' read -r status path; do
            [[ "$(git rev-parse -q --verify "$base:$path")" == "$(git rev-parse -q --verify "HEAD:$path")" ]] || continue
            if [[ "$status" == "removed" ]]; then
                git rm -q -- "$path"
            else
                git restore --source="$head" --staged --worktree -- "$path"
            fi
        done

    # Exit status 75 means a suite job is still running: wait for the next scheduled run.
    local rc=0 dropped
    dropped=$(scripts/drop_failed_bumps.py --base HEAD <<<"$checks") || rc=$?
    [[ "$rc" -ne 75 ]] || return 0
    [[ "$rc" -eq 0 ]] || return "$rc"
    [[ -n "$dropped" ]] || return 0

    echo "dropped=$(tr '\n' ' ' <<<"$dropped")" >> "$GITHUB_OUTPUT"
    # With no bumped lock left, skip the registry update: the empty result closes the batch PR.
    git diff --quiet HEAD -- tests/requirements_locks || echo "run=true" >> "$GITHUB_OUTPUT"
}

case "${1:-}" in
    lock) lock_outdated_packages ;;
    drop) drop_failed_bumps ;;
    *) echo "usage: $0 lock|drop" >&2; exit 2 ;;
esac
