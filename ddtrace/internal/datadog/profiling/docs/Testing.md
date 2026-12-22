Building and Testing the Profiler
=================================

This guide lists every way to build and check a change to the Python profiler.
For each check it gives the command, what the check covers, and the CI job that runs it.
The profiler code lives in `ddtrace/profiling/`, `ddtrace/internal/profiling/`, and `ddtrace/internal/datadog/profiling/`.
The platform-specific native profiler and its Rust FFI are built and shipped by `ddtrace-native`.


Building
--------

### In-tree build

`pip install -e .` builds the retained ddtrace extensions and installs the pinned `ddtrace-native` wheel.
See [docs/build_system.rst](../../../../../docs/build_system.rst) for `DD_COMPILE_MODE`, `DD_FAST_BUILD`, and caching.
You do not need to run it for Python tests: `scripts/run-tests` builds ddtrace in each test environment.

If the required version is not published yet, put wheels built from the matching producer revision in a
local wheelhouse and set `PIP_FIND_LINKS` for pip or `UV_FIND_LINKS` for uv. Do not change the dependency pin
or commit a local wheel path. The `ddtrace-serverless` wheel uses `ddtrace-native-serverless` instead.

In CI, datadog-apm-python runs the profiling suites against its unreleased wheels with
`.gitlab/downstream/profiling.yml`. Test jobs that get `DATADOG_APM_PYTHON_FIND_LINKS` and
`DATADOG_APM_PYTHON_OVERRIDES` install those wheels over the pins
(`.gitlab/scripts/datadog-apm-python-wheels.sh`).

Checks
------

### Python test suites

```sh
scripts/run-tests --list <changed files>
scripts/run-tests --venv <hash> -- -k <test name>
scripts/run-tests -r --venv <hash>   # after native changes
```

The suites are defined in [tests/profiling/suitespec.yml](../../../../../tests/profiling/suitespec.yml).
Each runs in GitLab as a job named `profiling/<suite>`.
On a pull request, a suite runs when the changed files match its paths. On `main`, every suite runs.
The tests run in the Docker testrunner container and set `DD_PROFILING_ENABLE_ASSERTS=1`.
The `run-tests` skill (`.agents/skills/run-tests/`) explains environment selection.

| Suite | Covers | Python |
|-------|--------|--------|
| `profile` | All of `tests/profiling/` except memalloc, `collector/stack/`, `collector/lock/` and `wsgi/`. Includes subprocess and fork tests. | 3.9 to 3.15 |
| `profile` gevent variant | The same tests with `DD_PROFILE_TEST_GEVENT=1`, which enables `test_gevent.py`. Pick a hash whose packages include `gevent`. | 3.9 to 3.15 |
| `profile-stack` | Stack sampler tests in `collector/stack/`, including asyncio and uvloop. Has default, gevent (`DD_PROFILE_TEST_GEVENT=1`) and uvloop (`USE_UVLOOP=1`) variants. | 3.9 to 3.15 |
| `profile-lock` | Lock collector tests in `collector/lock/`. Has the same three variants as `profile-stack`. | 3.9 to 3.15 |
| `profile-wsgi` | gunicorn and uWSGI tests in `wsgi/`. The gevent variant (`DD_PROFILE_TEST_GEVENT=1`) adds gevent workers. | 3.9 to 3.15 |
| `profile-uwsgi` | `wsgi/test_uwsgi.py` with `uwsgi<2.0.30`. | 3.9 to 3.13 |
| `profile-memalloc` | `collector/test_memalloc.py` and `test_memalloc_fork.py`, run once per `PYTHONMALLOC` mode (`malloc`, `pymalloc`, `malloc_debug`, `pymalloc_debug`). | 3.9 to 3.15 |

Many tests use `@pytest.mark.subprocess` and run in a fresh interpreter.
The `crashtracker` suite (`tests/crashtracker/`) also runs on profiler changes, as the GitLab job `core/crashtracker`.

### Native unit tests and analysis

GoogleTest, sanitizer, Valgrind, clang-tidy, and echion fuzz checks belong with the native producer sources.
Run those checks in the producer repository. This repository still tests the standalone heap-gotter with
Cargo and tests the profiler end to end against the installed wheel.

### Wheels

`build linux` (manylinux2014 and musllinux, x86_64 and aarch64), `build macos amd64`, and `build macos arm64` in [.gitlab/package.yml](../../../../../.gitlab/package.yml) build the wheels for every supported Python version, on every pipeline.
Linux wheels go through `auditwheel repair`, so a library feature that manylinux2014 does not allow builds in-tree but fails here.
See the manylinux2014 decision in [Architecture.md](Architecture.md#design-decisions).

The ddtrace wheel validator requires an exact native dependency pin and rejects copies of the extracted
extensions. The profiling suite tests that supported wheels make all native bridges available.

### CPython versions

echion reads CPython internal structures directly from memory.
Their layout changes between minor versions, and the code has `PY_VERSION_HEX` branches for each version from 3.9 to 3.15.
Run the native and Python tests on every version whose branch your change touches, and on the oldest and newest supported versions.
CI runs every supported version (3.9 to 3.15).
To find the CPython internals the profiler uses, or what changed between two versions, use the `find-cpython-usage` and `compare-cpython-versions` skills in `.agents/skills/`.

### End-to-end correctness

The `DataDog/prof-correctness` repository runs sample applications under the profiler and checks the profiles they produce.
Two jobs trigger its `downstream-python.yml` workflow against the wheels CI built for the commit.
Both run the default scenarios `python_(mem_domain|exceptions|async_gen|lock)_3\.(14|15)` and do not block merges.

- GitHub Actions: [.github/workflows/prof-correctness.yml](../../../../../.github/workflows/prof-correctness.yml).
  It runs on pull requests that change profiler paths or `pyproject.toml`.
  It waits up to 90 minutes for the wheels to appear in S3, then triggers the downstream run and waits for it.
  It skips fork pull requests.
  `workflow_dispatch` accepts `commit_sha` and `test_scenarios` to run other scenarios or commits.
- GitLab: the `prof-correctness` job in [.gitlab-ci.yml](../../../../../.gitlab-ci.yml).
  It runs after `upload all`, on `main`, on schedules, and on pushes that change profiler paths.
  A `pyproject.toml`-only change requires manually starting this GitLab job.
  Otherwise it is manual.

### GPU

[.github/workflows/pytorch_gpu_tests.yml](../../../../../.github/workflows/pytorch_gpu_tests.yml) runs `tests/profiling/test_pytorch.py` on a GPU runner.
It installs the CI-built Python 3.12 x86_64 wheel and sets `DD_PROFILING_PYTORCH_ENABLED=true`.
It runs on pull requests and `main` pushes that change `ddtrace/profiling/` or `ddtrace/internal/datadog/profiling/`.
It is not a required check. It cannot run locally without an NVIDIA GPU.

### Performance

```sh
scripts/run-benchmarks --list <changed files>
scripts/run-benchmarks --scenario <scenario> --artifacts ./benchmark-artifacts/
```

The `run-benchmarks` skill (`.agents/skills/run-benchmarks/`) explains baselines and analysis.
Three microbenchmarks target profiler code: `exception_profiler_monitoring` (the exception collector), `code_provenance`, and `gc_pause_callback` (native GC pause tracker off / aggregate / events).
Four other scenarios have one config with the profiler enabled: `django_simple` (`profiler`), `flask_simple` (`profiler`), `recursive_computation` (`deep-profiled`), and `startup` (`ddtrace_run_profiling`).
No microbenchmark isolates the stack sampler, the memory collector, or the lock collector.
Datadog maintainers also run internal benchmark suites.

CI job: `microbenchmarks`, for the scenarios that `scripts/run-benchmarks --list` reports for the change.
The `check-slo-breaches` gate blocks merges on the thresholds in [.gitlab/benchmarks/slos/profiling-python.yml](../../../../../.gitlab/benchmarks/slos/profiling-python.yml).
The `macrobenchmarks` job has profiling-enabled configs. It runs on nightly pipelines and release branches, and manually otherwise.


CI jobs
-------

| Check | CI job | Runs on | Blocks merge |
|-------|--------|---------|--------------|
| Python suites | GitLab `profiling/profile`, `profiling/profile-stack`, `profiling/profile-lock`, `profiling/profile-wsgi`, `profiling/profile-uwsgi`, `profiling/profile-memalloc`, `core/crashtracker` | Matching path changes, `main` | Yes |
| Native heap-gotter Rust checks | GitLab `rust ci` | Every pipeline | Yes |
| Wheels | GitLab `build linux`, `build macos amd64`, `build macos arm64` | Every pipeline | Yes |
| End-to-end correctness | GitHub `Profiling correctness`, GitLab `prof-correctness` | Profiler path changes | No |
| GPU | GitHub `Pytorch Unit Tests (with GPU)` | Profiler path changes | No |
| Microbenchmarks | GitLab `microbenchmarks`, `check-slo-breaches` | Matching path changes | Yes, on SLO breach |
| Macrobenchmarks | GitLab `macrobenchmarks` | Nightly, release branches, manual | No, on pull requests |
