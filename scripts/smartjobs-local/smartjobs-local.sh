#!/usr/bin/env bash
# Runs dd-trace-py's contrib::anyio CI job as a Smart Job on this Mac, in Colima's Docker, offline, and
# shows what local Test Impact Analysis (TIA) skips for a few changes. See README.md next to this file.
#
#   ./smartjobs-local.sh check               what's missing, and how to get it
#   ./smartjobs-local.sh setup               build smartjob and ddtest, and the two Colima images (once)
#   ./smartjobs-local.sh run [MODE]          the job at DDTP_COMMIT, as main's CI runs it; it feeds TIA's index
#   ./smartjobs-local.sh change NAME [MODE]  the job with changes/NAME.diff on DDTP_COMMIT, an on-demand run
#   ./smartjobs-local.sh demo [MODE]         run, then every change, then a table of what TIA skipped
#   ./smartjobs-local.sh clean               remove what a crashed run left in Colima (smartjob sweep)
#
# MODE is how the job installs dd-trace-py: wheel (default), the CI's own wheel of DDTP_COMMIT, as the
# CI job does; or editable, built from the checkout, which takes minutes once but lets TIA skip tests.
# Everything this script writes is under SJL_HOME (~/.cache/smartjobs-local); it deletes nothing else.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
: "${SJL_HOME:=$HOME/.cache/smartjobs-local}"
: "${SMART_JOBS_POC:=$HOME/p/smart-jobs-poc}"
: "${DDTEST_REPO:=$HOME/p/ddtest}"
: "${COLIMA_PROFILE:=default}"

# The pins. Smart Jobs and ddtest are built from these commits of their checkouts, with git archive,
# so the checkouts' own branches and files are never touched.
SMARTJOB_COMMIT=3551ac4e814a2130dc10f0405e8afcc6d44a4a6c # ddoghq-sandbox/smart-jobs-poc main, Dec 17
DDTEST_COMMIT=ad299b966c95b1a3d47e748b2a3503fe5b95612c   # DataDog/ddtest tony/offline-agent-experiment
DDTP_COMMIT=3a02d2ce43af104c7cc86739ef1e618d08206117     # DataDog/dd-trace-py main, with a CI aarch64 wheel
JOB=anyio
REPO_URL=https://github.com/DataDog/dd-trace-py
IMAGE_WHEEL=ddtp-local-py312
IMAGE_EDITABLE=ddtp-local-py312-build

BIN=$SJL_HOME/bin
SMARTJOB=$BIN/smartjob-${SMARTJOB_COMMIT:0:12}
DDTEST_MAC=$BIN/ddtest-${DDTEST_COMMIT:0:12}-darwin-arm64
DDTEST_LINUX=$BIN/ddtest-${DDTEST_COMMIT:0:12}-linux-arm64.xz
STATE=$SJL_HOME/state
LOGS=$SJL_HOME/logs

say() { printf 'smartjobs-local: %s\n' "$*" >&2; }
die() { say "$*"; exit 1; }

# A Python of 3.11 or later for smartjob's host-side helpers, which read TOML: python3 if it is one,
# else the newest uv knows. It is linked as $BIN/python3, which every smartjob command finds first.
find_python() {
	local p
	for p in "$(command -v python3 || true)" "$(uv python find '>=3.11' 2> /dev/null || true)"; do
		[ -n "$p" ] && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2> /dev/null && { echo "$p"; return; }
	done
	return 1
}

cmd_check() {
	local ok=1
	for t in git go xz colima docker curl; do
		command -v "$t" > /dev/null || { say "missing $t: brew install $t"; ok=0; }
	done
	if ! find_python > /dev/null; then say "missing python3 3.11 or later: uv python install 3.12"; ok=0; fi
	if ! docker --context "$(docker_context)" info > /dev/null 2>&1; then
		say "Colima's Docker ($(docker_context)) doesn't answer: colima start --cpu 4 --memory 16"
		ok=0
	elif [ "$(docker --context "$(docker_context)" info --format '{{.Architecture}}')" != aarch64 ]; then
		say "Colima's VM isn't aarch64; the job uses dd-trace-py's aarch64 wheel"
		ok=0
	fi
	git -C "$SMART_JOBS_POC" cat-file -e "$SMARTJOB_COMMIT^{commit}" 2> /dev/null ||
		{ say "no commit $SMARTJOB_COMMIT in $SMART_JOBS_POC (SMART_JOBS_POC): git -C $SMART_JOBS_POC fetch origin main"; ok=0; }
	git -C "$DDTEST_REPO" cat-file -e "$DDTEST_COMMIT^{commit}" 2> /dev/null ||
		{ say "no commit $DDTEST_COMMIT in $DDTEST_REPO (DDTEST_REPO): git -C $DDTEST_REPO fetch origin tony/offline-agent-experiment"; ok=0; }
	[ "$ok" = 1 ] || exit 1
	say "ready"
}

docker_context() { if [ "$COLIMA_PROFILE" = default ]; then echo colima; else echo "colima-$COLIMA_PROFILE"; fi; }

# build REPO COMMIT OUT GOOS: go build of COMMIT's tree, archived out of REPO into SJL_HOME/src.
build() {
	local repo=$1 commit=$2 out=$3 goos=$4 pkg=$5 src=$SJL_HOME/src/$2
	if [ ! -d "$src" ]; then
		mkdir -p "$src.tmp"
		git -C "$repo" archive "$commit" | tar -x -C "$src.tmp"
		mv "$src.tmp" "$src"
	fi
	(cd "$src" && CGO_ENABLED=0 GOOS=$goos GOARCH=arm64 go build -buildvcs=false -o "$out" "$pkg")
}

# image ALIAS SETUP...: smartjob image build on Colima, unless the images index has ALIAS already.
image() {
	local alias=$1 scripts=$SJL_HOME/src/$SMARTJOB_COMMIT/results/scripts
	shift
	if grep -q "\"$alias\"" "$STATE/images.json" 2> /dev/null; then
		say "image alias:$alias is built"
		return
	fi
	local args=() s
	for s in "$scripts/image-base.sh" "$scripts/image-python.sh" "$@"; do args+=(--setup "$(cat "$s")"); done
	say "building image alias:$alias in Colima (a few minutes); log $LOGS/image-$alias.log"
	SMARTJOB_PROVIDER=colima SMARTJOB_STATE_DIR=$STATE "$SMARTJOB" image build --image ubuntu:24.04 \
		--cpus 2 --memory-mb 4096 --alias "$alias" \
		--upload "$DDTEST_LINUX=/var/tmp/smartjob/ddtest.xz" "${args[@]}" > "$LOGS/image-$alias.log" 2>&1 ||
		{ tail -15 "$LOGS/image-$alias.log"; die "the image build failed"; }
}

cmd_setup() {
	cmd_check
	mkdir -p "$BIN" "$STATE" "$LOGS"
	ln -sfn "$(find_python)" "$BIN/python3"
	[ -x "$SMARTJOB" ] || { say "building smartjob ${SMARTJOB_COMMIT:0:12}"; build "$SMART_JOBS_POC" "$SMARTJOB_COMMIT" "$SMARTJOB" darwin ./cmd/smartjob; }
	[ -x "$DDTEST_MAC" ] || { say "building ddtest ${DDTEST_COMMIT:0:12}"; build "$DDTEST_REPO" "$DDTEST_COMMIT" "$DDTEST_MAC" darwin .; }
	if [ ! -f "$DDTEST_LINUX" ]; then
		build "$DDTEST_REPO" "$DDTEST_COMMIT" "${DDTEST_LINUX%.xz}" linux .
		xz -f -T0 "${DDTEST_LINUX%.xz}"
	fi
	image "$IMAGE_WHEEL"
	image "$IMAGE_EDITABLE" "$HERE/image-build-tools.sh"
	say "set up; next: $0 demo"
}

# work MODE: the mode's directory, with its platform file (defaults.json) and the files it names.
work() {
	local mode=$1 dir=$SJL_HOME/work/$1 image cpus memory
	case $mode in
	wheel) image=$IMAGE_WHEEL cpus=1 memory=2048 ;;
	editable) image=$IMAGE_EDITABLE cpus=2 memory=4096 ;;
	*) die "MODE is wheel or editable, not $mode" ;;
	esac
	[ -x "$SMARTJOB" ] || die "run '$0 setup' first"
	mkdir -p "$dir/answers"
	cp "$HERE"/answers/*.json "$dir/answers/"
	# The planner's placeholder key: with DD_SITE an .invalid name, no request reaches Datadog.
	[ -f "$dir/offline-key" ] || { printf '%032d\n' 0 > "$dir/offline-key"; chmod 600 "$dir/offline-key"; }
	# The environment file's bytes pick its TIA index, so it is copied only when it changed.
	cmp -s "$HERE/$mode/smart-jobs.yaml" "$dir/smart-jobs.yaml" 2> /dev/null || cp "$HERE/$mode/smart-jobs.yaml" "$dir/"
	cat > "$dir/defaults.json" << EOF
{
  "tests": {
    "project": {"python_version": "3.12.16"},
    "run": {
      "image": "alias:$image", "arch": "aarch64", "os_version": "linux",
      "mode": "filesystem", "zygote": false, "workers": "xdist",
      "cpus": $cpus, "memory_mb": $memory, "disk_mb": 0,
      "tracer": "project", "session": "node", "results": "local", "metrics": "local",
      "ddtest": "$DDTEST_LINUX",
      "plan": {"ddtest": "$DDTEST_MAC", "http_cache": "answers", "key_file": "offline-key"}
    },
    "policy": {
      "observability": {"logs": "file", "traces": "file"},
      "planner": {"tia_feed": "auto"}
    }
  }
}
EOF
	echo "$dir"
}

# smartjob DIR ARGS...: smartjob run with the mode's files, offline: no Datadog key, an .invalid site.
smartjob() {
	local dir=$1
	shift
	env -u DD_API_KEY -u DD_APP_KEY -u DD_TRACE_AGENT_URL PATH="$BIN:$PATH" \
		SMARTJOB_PROVIDER=colima COLIMA_PROFILE="$COLIMA_PROFILE" DD_SITE=smartjobs-local.invalid \
		SMARTJOB_STATE_DIR="$STATE" SMARTJOB_GIT_CACHE="$SJL_HOME/git" SMARTJOB_DEFAULTS="$dir/defaults.json" \
		"$SMARTJOB" run --smart-jobs "$dir/smart-jobs.yaml" --out "$dir/out" "$@"
}

# report DIR TAG: one line from the run's output (DIR/TAG.log), its result and counts, and its tia.json.
report() {
	"$BIN/python3" - "$1/out/$2" "$2" "$1/$2.log" << 'EOF'
import json, pathlib, re, sys
run, tag, out = pathlib.Path(sys.argv[1]), sys.argv[2], pathlib.Path(sys.argv[3])
try:
    log = out.read_text(errors="replace")
except OSError:
    log = ""
result = re.findall(r"^Result: (.*)$", log, re.M)
counts = re.findall(r"^(\d+ tests: .*)$", log, re.M)
try:
    tia = json.loads((run / "tia.json").read_text())
except (OSError, ValueError):
    tia = {}
why = tia.get("everything") or ""
ran = ", ".join(f"{r.get('count', 0)} {r.get('rule', '?')}" + (f" ({r['file']})" if r.get("file") else "")
                for r in tia.get("ran") or [])
print(f"{tag}: {result[-1] if result else 'no result'}; {counts[-1] if counts else 'no tests ran'}; "
      f"TIA skipped {tia.get('skippable', 0)} (index: {tia.get('from', 'none')})" + (f"; every test runs: {why}" if why else "")
      + (f"; ran: {ran}" if ran else ""))
EOF
}

# The job at DDTP_COMMIT as main's CI job runs it: the runner's payload says the pipeline is main's, so
# the run writes the default branch's scope, and its coverage feeds the index the changes read.
cmd_run() {
	local mode=${1:-wheel} dir tag
	dir=$(work "$mode")
	tag=main-$(date +%m%d-%H%M%S)
	(umask 077 && printf '{"version":2,"ref":"main","ref_type":"branch","sha":"%s","repo_url":"%s.git"}' \
		"$DDTP_COMMIT" "$REPO_URL" > "$dir/runner-payload.json")
	say "$mode: $JOB at ${DDTP_COMMIT:0:12}, as main's CI job; log $dir/$tag.log"
	smartjob "$dir" --tag "$tag" --runner-payload "$dir/runner-payload.json" "$REPO_URL/commit/$DDTP_COMMIT" "$JOB" \
		2>&1 | tee "$dir/$tag.log" || true
	report "$dir" "$tag" | tee -a "$dir/summary.txt"
}

# An on-demand run of changes/NAME.diff on DDTP_COMMIT, in a scope of its own (user sjl-NAME), so that
# each change is compared with DDTP_COMMIT's index, never with another change's.
cmd_change() {
	local name=${1:?NAME, one of: $(cd "$HERE/changes" && ls | sed 's/\.diff$//' | tr '\n' ' ')} mode=${2:-wheel} dir tag
	[ -f "$HERE/changes/$name.diff" ] || die "no changes/$name.diff"
	dir=$(work "$mode")
	tag=$name-$(date +%m%d-%H%M%S)
	say "$mode: $JOB with changes/$name.diff on ${DDTP_COMMIT:0:12}; log $dir/$tag.log"
	smartjob "$dir" --tag "$tag" --base "$DDTP_COMMIT" --worktree "$HERE" --user "sjl-$name" \
		--diff "$HERE/changes/$name.diff" "$REPO_URL/commit/$DDTP_COMMIT" "$JOB" 2>&1 | tee "$dir/$tag.log" || true
	report "$dir" "$tag" | tee -a "$dir/summary.txt"
}

cmd_demo() {
	local mode=${1:-wheel} dir c start
	dir=$(work "$mode")
	start=$(wc -l < "$dir/summary.txt" 2> /dev/null || echo 0)
	cmd_run "$mode"
	for c in "$HERE"/changes/*.diff; do cmd_change "$(basename "$c" .diff)" "$mode"; done
	echo
	echo "$mode mode, $JOB at ${DDTP_COMMIT:0:12}:"
	tail -n +"$((start + 1))" "$dir/summary.txt"
}

cmd_clean() {
	[ -x "$SMARTJOB" ] || die "nothing to clean: smartjob isn't built"
	SMARTJOB_PROVIDER=colima COLIMA_PROFILE="$COLIMA_PROFILE" "$SMARTJOB" sweep --state "$STATE"
}

case ${1:-} in
check | setup | run | change | demo | clean)
	c=$1
	shift
	"cmd_$c" "$@"
	;;
*) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2 ;;
esac
