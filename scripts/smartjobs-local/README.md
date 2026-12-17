# Smart Jobs on this Mac, for dd-trace-py

This folder runs one dd-trace-py CI job, `contrib::anyio`, as a Smart Job on an Apple silicon Mac. The sandboxes are containers in Colima's Docker. The run is offline: it sends nothing to Datadog. It also shows what local Test Impact Analysis (TIA) skips when a change is tested.

Tracked in [SDCT-1855](https://datadoghq.atlassian.net/browse/SDCT-1855).

## Before you start

- Colima running on aarch64, for example `colima start --cpu 4 --memory 16`.
- `git`, `go`, `xz`, `curl` and Python 3.11 or later (`uv python install 3.12` is enough).
- A checkout of `ddoghq-sandbox/smart-jobs-poc` at `~/p/smart-jobs-poc`, and of `DataDog/ddtest` at `~/p/ddtest`. `SMART_JOBS_POC` and `DDTEST_REPO` name other places. The script builds from fixed commits of each with `git archive`. It never changes their branches or files.

## Run it

```sh
./smartjobs-local.sh check            # says what is missing
./smartjobs-local.sh setup            # once: builds smartjob, ddtest and two images (about 5 min)
./smartjobs-local.sh demo             # the job, then three changes, with the CI's wheel
./smartjobs-local.sh demo editable    # the same, with dd-trace-py built from the checkout
```

`demo` ends with one line per run: its result, its test counts, how many tests TIA skipped, and why the others ran. The single steps are `run [MODE]` and `change NAME [MODE]`. `clean` removes what a crashed run left in Colima.

Everything goes to `~/.cache/smartjobs-local` (`SJL_HOME`): the binaries, the images index, the baselines' state and each run's directory, with its `console.log`, `result.json` and `tia.json`.

## What it runs

| | |
| --- | --- |
| dd-trace-py | `3a02d2ce`, on main; its CI built an aarch64 CPython 3.12 wheel |
| Job | `contrib::anyio`: `tests/contrib/anyio`, with the CI lock `tests/requirements_locks/c329b7cacd37.txt`, on 2 nodes |
| Smart Jobs | `smart-jobs-poc` `3551ac4e` (main, December 17) |
| ddtest | `ad299b96` (`tony/offline-agent-experiment`), which has the flags Smart Jobs' main passes |
| Images | Ubuntu 24.04 with Smart Jobs' `image-base.sh` and `image-python.sh` (CPython 3.12.16, uv). The editable image adds gcc and Rust 1.92 (`image-build-tools.sh`) |
| Tracer | dd-trace-py's own (`run.tracer: project`). `answers/` gives it Test Optimization's settings, with coverage and test skipping on |

`run` tests `3a02d2ce` as main's CI job does: a runner's payload says that the pipeline is main's. So the run writes the default branch's scope, and its coverage feeds the TIA index of `3a02d2ce`. `change NAME` is an on-demand run. It applies `changes/NAME.diff` to `3a02d2ce` and plans with that index. Each change has a scope of its own (user `sjl-NAME`), so that each one is compared with `3a02d2ce` and not with an earlier change.

| Change | What it edits |
| --- | --- |
| `test-file` | a comment in `tests/contrib/anyio/test_anyio.py` |
| `source` | a comment in `ddtrace/contrib/internal/anyio/patch.py` |
| `docs` | a comment in `README.md` |

## The two modes

- **`wheel`** (default) installs the CI's wheel of `3a02d2ce`, as the CI job does. Every change runs every test: Smart Jobs never skips a test for a project tested as an installed wheel. Its reason is "native or unmapped file use cannot be ruled out for this change" (`internal/testskind/tia.go` in smart-jobs-poc).
- **`editable`** builds dd-trace-py from the checkout (`uv pip install -e .`), with `DD_FAST_BUILD=1`. The tracer's coverage then lists the files under `ddtrace/` that each test ran, and the TIA index can use them. The build of the environment takes about 5.5 minutes, once. Each change installs the checkout again with the change applied.

The CI job's `PYTHONPATH="$CI_PROJECT_DIR"` lets the tests' subprocesses import `tests`. Smart Jobs sets `PYTHONPATH` itself and refuses it in `env`. In wheel mode it already holds the checkout. In editable mode it doesn't, so `after_install` puts the checkout on the venv's path with a `.pth` file.

## What it measured (December 17, Colima with 4 CPUs and 16 GB)

| Run | wheel | editable |
| --- | --- | --- |
| `run`, the first time | 29 of 29 passed, 50 s | 29 of 29 passed, 7 min 47 s |
| each `change` | 29 of 29 passed, about 25 s | 29 of 29 passed, about 30 s |
| tests TIA skipped, per change | 0 | 0 |

The index of `3a02d2ce` has 29 tests. In wheel mode it lists 51 files, in editable mode 181, with those under `ddtrace/`. The changes' plans read it (`tia.json`, `from: local`):

| Change | What the index says about the changed file |
| --- | --- |
| `docs` | `README.md` is outside the code |
| `source` | `patch.py` is in 8 tests' coverage |
| `test-file` | `test_anyio.py` is in 6 tests' coverage |

Even so, each change runs all 29 tests, for two rules of Smart Jobs' planner (`ran` in `tia.json`):

- 8 tests cover `ddtrace/internal/ci_visibility/constants.py`, the file that names the unskippable marker. A test that covers a file which names the marker always runs.
- The other 21 are unskippable in the baseline's collection. These are tests that start subprocesses (`python_process` and subprocess cases).

So, in this job, TIA can't skip a test today.

## What differs from the CI job

- **No test agent.** The CI job starts the `testagent` service. Smart Jobs starts services only in memory copies, and Colima has only filesystem copies. So the job leaves out the one test that reports to it, `test_anyio_patch.py::TestAnyIOPatch::test_and_emit_get_version`. It fails with "connection refused" on `localhost:9126` without the service.
- **No detection.** The job is declared by hand (`smartjob.detect: false`, `manual_lock: true`). Detection would read the CI's own images and services from `registry.ddbuild.io`, which needs credentials that this setup doesn't give the sandboxes.
- **Python 3.12.16** from python-build-standalone, not the CI image's Python.
