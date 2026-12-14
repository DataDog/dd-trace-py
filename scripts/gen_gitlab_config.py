#!/usr/bin/env scripts/uv-run-script
# -*- mode: python -*-
# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "lxml>=4.9.0",
#     "ruamel.yaml>=0.17.21",
# ]
# ///
"""
This script is used to generate the GitLab dynamic config file in
.gitlab/tests.yml.

To add new configuration manipulations that are based on top of the template
file in .gitlab/tests.yml, add a function named gen_<name> to this
file. The function will be called automatically when this script is run.
"""

from collections import defaultdict
from dataclasses import dataclass
from fnmatch import fnmatchcase
import importlib
import json
import os
import re
import shlex
import typing as t


MAX_BENCHMARKS_PER_GROUP = 2
# DEV: Do not edit this without first attempting to find ways to reduce current job count
MAX_TOTAL_TEST_JOBS = 450
# Keep VCR-backed and network-behavior tests off the proxy so their behavior stays deterministic.
NO_PROXY_ADDITIONS = (
    "icanhazdadjoke.com",
    "doesnotexist.google.com",
    "api.stripe.com",
    "us-central1-aiplatform.googleapis.com",
    "github.com",
    "api.github.com",
    ".amazonaws.com",
)


def _ddtest_module():
    """Load the optional ddtest job emitter after scripts/ is on sys.path."""
    return importlib.import_module("ddtest_jobs")


def _get_bool_env(name: str) -> str:
    """Return "true"/"false" for a boolean environment variable.

    The result is interpolated verbatim into generated shell snippets, so it must never carry
    anything the shell could expand. Only a case-insensitive "true" enables the flag; anything else
    is treated as false.
    """
    value = os.getenv(name, "").lower()
    if value not in ("", "true", "false"):
        LOGGER.warning("Ignoring unexpected value for %s, treating it as false", name)
    return "true" if value == "true" else "false"


def _wait_lockfile() -> str:
    from tests.suitespec import get_test_environments

    environments = get_test_environments(nightly=False)["wait"]
    return str(next(environment.lockfile for environment in environments if environment.python == "3.9"))


# tests/wait-for-services.py needs a client library from the wait lockfile to check these services. The script
# checks the other services over HTTP with the standard library, or skips them if it does not know them.
_WAIT_CLIENT_LIBRARY_SERVICES = frozenset(
    ("azuresqledge", "azurite", "cassandra", "mysql", "postgres", "rabbitmq", "redis", "vertica")
)


def _wait_python(services: t.Iterable[str]) -> str:
    """Return the interpreter command that runs tests/wait-for-services.py for these services."""
    if _WAIT_CLIENT_LIBRARY_SERVICES.isdisjoint(services):
        # The environment from the wait lockfile takes seconds to build, and the standard library is enough here.
        return "python"
    return (
        f"uv run --no-project --python 3.9 --no-python-downloads --with-requirements {_wait_lockfile()} "
        "--no-progress python"
    )


@dataclass
class BenchmarkSpec:
    name: str
    cpus_per_run: t.Optional[int] = 1
    pattern: t.Optional[str] = None
    paths: t.Optional[set[str]] = None  # ignored
    skip: bool = False
    type: str = "benchmark"  # ignored


@dataclass
class JobSpec:
    name: str
    stage: str
    pattern: t.Optional[str] = None
    snapshot: bool = False
    services: t.Optional[list[str]] = None
    env: t.Optional[dict[str, str]] = None
    parallelism: t.Optional[int] = None
    venvs_per_job: t.Optional[int] = None
    retry: t.Optional[int] = None
    retry_policy: t.Optional[str] = None
    timeout: t.Optional[int] = None
    skip: bool = False
    allow_failure: bool = False
    paths: t.Optional[set[str]] = None  # ignored
    only: t.Optional[set[str]] = None  # ignored
    gpu: bool = False
    type: str = "test"  # ignored
    skip_pip_cache: bool = False  # ignored
    no_proxy: bool = False
    suite: t.Optional[str] = None

    environment_hashes: t.Optional[tuple[str, ...]] = None

    def __str__(self) -> str:
        lines = []
        base = ".test_base"
        if self.gpu:
            base += "_gpu"
        if self.snapshot:
            base += "_snapshot"

        lines.append(f"{self.stage}/{self.name.replace('::', '/')}:")
        extends = f"[{base}, {self.retry_policy}]" if self.retry_policy else base
        lines.append(f"  extends: {extends}")

        # Set stage
        lines.append(f"  stage: {self.stage}")

        lines.append("  needs:")
        lines.append("    - prechecks")
        lines.append("    - job: extract_test_artifacts")
        lines.append("      artifacts: true")

        # Preserve declared order (dedup via dict.fromkeys) rather than using a set:
        # some services depend on others being ready first (e.g. azureeventhubsemulator
        # depends on azurite), and the wait script checks readiness in argument order.
        services = list(dict.fromkeys(self.services or []))
        if services:
            lines.append("  services:")

            _services = [f"!reference [.services, {_}]" for _ in services]
            if self.snapshot:
                _services.insert(0, f"!reference [{base}, services]")

            for service in _services:
                lines.append(f"    - {service}")

        wait_for = list(services)
        if self.snapshot:
            wait_for.append("testagent")

        # Bake NIGHTLY_BUILD into the generated script so child jobs inherit it.
        _nightly_build = _get_bool_env("NIGHTLY_BUILD")
        lines.append("  before_script:")
        lines.append(f"    - !reference [{base}, before_script]")
        if self.no_proxy:
            no_proxy_additions = ",".join(NO_PROXY_ADDITIONS)
            lines.append("    - |")
            lines.append(f'      no_proxy_additions="{no_proxy_additions}"')
            lines.append('      no_proxy_existing="${NO_PROXY:-${no_proxy:-}}"')
            lines.append('      export NO_PROXY="${no_proxy_existing:+${no_proxy_existing},}${no_proxy_additions}"')
            lines.append('      export no_proxy="${no_proxy_existing:+${no_proxy_existing},}${no_proxy_additions}"')
            lines.append('      echo "NO_PROXY=${NO_PROXY}"')
        lines.append(f'    - export NIGHTLY_BUILD="{_nightly_build}"')
        if wait_for:
            wait_environment = ""
            if "testagent" in wait_for:
                wait_environment = 'DD_TRACE_AGENT_URL="http://testagent:9126" AGENT_VERSION="testagent" '
            lines.append(
                f"    - {wait_environment}{_wait_python(wait_for)} tests/wait-for-services.py {' '.join(wait_for)}"
            )

        env = dict(self.env or {})
        if not env or "SUITE_NAME" not in env:
            env["SUITE_NAME"] = self.pattern or self.name
        env["TEST_SUITE"] = self.suite or self.name
        if _get_bool_env("UNPIN_DEPENDENCIES") == "true":
            env["UV_PRERELEASE"] = "allow"

        lines.append("  variables:")
        for key, value in env.items():
            lines.append(f"    {key}: {value}")
        if self.environment_hashes:
            shard_count = self.parallelism or 1
            for index in range(shard_count):
                shard = " ".join(self.environment_hashes[index::shard_count])
                lines.append(f'    TEST_ENVIRONMENTS_{index + 1}: "{shard}"')

        if self.only:
            lines.append("  only:")
            for value in self.only:
                lines.append(f"    - {value}")

        if self.parallelism is not None:
            lines.append(f"  parallel: {self.parallelism}")

        if self.retry is not None:
            lines.append(f"  retry: {self.retry}")

        if self.timeout is not None:
            lines.append(f"  timeout: {self.timeout}")

        if self.allow_failure:
            lines.append("  allow_failure: true")

        return "\n".join(lines)


@dataclass
class SuiteVenvInfo:
    environment_hashes: tuple[str, ...]
    environments: tuple[tuple[str, str], ...]
    ddtest_metadata: dict[str, tuple[str, str, str, str]]

    @property
    def venv_count(self) -> int:
        return len(self.environment_hashes)


def _shell_environment(environment: dict[str, str]) -> str:
    return shlex.join(f"{name}={value}" for name, value in environment.items())


def collect_all_suite_venv_info(suite_configs: dict[str, dict]) -> dict[str, SuiteVenvInfo]:
    """Collect environment count and Python versions for multiple suites in a single pass.

    Args:
        suite_configs: mapping of suite name -> suite configuration

    Returns:
        mapping of suite name -> SuiteVenvInfo for suites that have matching venvs
    """
    from tests.suitespec import get_test_environments

    all_environments = get_test_environments(nightly=os.environ.get("NIGHTLY_BUILD", "").lower() == "true")

    result: dict[str, SuiteVenvInfo] = {}
    for suite in suite_configs:
        environments = all_environments.get(suite, ())
        if environments:
            ddtest_metadata = {}
            if suite_configs[suite].get("ddtest"):
                suite_environment = suite_configs[suite].get("env", {})
                for environment in environments:
                    if len(environment.runs) != 1:
                        raise ValueError(f"ddtest suite {suite} must have one command per environment")
                    run = environment.runs[0]
                    command = run.command.replace("{cmdargs}", "--ddtrace")
                    for name, value in run.environment.items():
                        command = command.replace(f"${{{{{name}}}}}", value)
                    test_location = run.environment.get("DDTEST_TESTS_LOCATION") or suite_environment.get(
                        "DDTEST_TESTS_LOCATION", ""
                    )
                    ddtest_metadata[environment.hash] = (
                        str(environment.lockfile),
                        test_location,
                        command,
                        _shell_environment(run.environment),
                    )
            result[suite] = SuiteVenvInfo(
                environment_hashes=tuple(environment.hash for environment in environments),
                environments=tuple((environment.hash, environment.python) for environment in environments),
                ddtest_metadata=ddtest_metadata,
            )
        else:
            LOGGER.warning(
                "No test environments found for suite %s with pattern %s",
                suite,
                suite_configs[suite].get("pattern", suite),
            )
    return result


def calculate_parallelism_from_venvs(
    venv_count: int, venvs_per_job: t.Optional[int] = None, max_parallelism: int = 30
) -> int:
    """Calculate parallelism given a venv count and venvs_per_job packing density.

    A suite that needs more than max_parallelism jobs is an error. Capping it silently would pack the
    extra venvs onto some shards and make those shards run much longer than the rest.
    """
    import math

    # AIDEV-NOTE: Suitespec owns shard density. Avoid a global minimum job count,
    # which makes small CI runs allocate runners unrelated to their suite timings.
    if venvs_per_job is None:
        return 1
    jobs = math.ceil(venv_count / venvs_per_job)
    if jobs > max_parallelism:
        raise ValueError(
            f"{venv_count} venvs at {venvs_per_job} per job need {jobs} jobs, more than the limit of "
            f"{max_parallelism} jobs per suite. Increase venvs_per_job."
        )
    return jobs


def gen_required_suites() -> None:
    """Generate the list of test and benchmark suites that need to be run."""
    from tests import suitespec

    suites = suitespec.get_suites()

    required_suites: list[str] = []
    git_selections: set[str] = set()
    commit_message = os.getenv("CI_COMMIT_MESSAGE", "")

    if args.suites:
        # --suite: explicit suite selection, bypass PR/file detection entirely
        unknown = [s for s in args.suites if s not in suites]
        if unknown:
            LOGGER.warning("Unknown suite(s) specified via --suite: %s", unknown)
        required_suites = [s for s in args.suites if s in suites]
        LOGGER.info("Using explicit suite selection: %s", required_suites)
    elif args.files:
        # --file: match supplied files against suite patterns (same logic as needs_testrun
        # but without any GitHub API calls)
        import fnmatch

        changed_files = set(args.files)
        for suite in sorted(suites.keys()):
            patterns = suitespec.get_patterns(suite)
            if not patterns:
                required_suites.append(suite)
                continue
            if any(fnmatch.filter(changed_files, p) for p in patterns):
                required_suites.append(suite)
        LOGGER.info("File-based suite selection found %d suite(s)", len(required_suites))
    else:
        from needs_testrun import extract_git_commit_selections
        from needs_testrun import for_each_testrun_needed

        git_selections = extract_git_commit_selections(commit_message)
        for_each_testrun_needed(
            suites=sorted(suites.keys()),
            action=lambda suite: required_suites.append(suite),
            git_selections=git_selections,
        )

    # If the ci_visibility suite is in the list of required suites, we need to run all suites
    ci_visibility_suites = {"ci_visibility", "pytest"}
    if any(suite in required_suites for suite in ci_visibility_suites):
        required_suites = sorted(suites.keys())

    if not args.suites:
        required_suites = _apply_pr_paths(suites, required_suites, git_selections, commit_message)

    _gen_tests(suites, required_suites)
    _gen_benchmarks(suites, required_suites)


def _apply_pr_paths(
    suites: dict, required_suites: list[str], git_selections: set[str], commit_message: str
) -> list[str]:
    from needs_testrun import pr_matches_patterns

    from tests.suitespec import get_test_environments

    # Apply the narrower PR selection after broad dependency and CI Visibility expansion.
    # Explicit full runs keep their existing coverage. A failed PR diff lookup also runs the suite.
    full_run = not args.files and (
        os.getenv("CI_COMMIT_REF_NAME") == "main"
        or bool(os.getenv("CI_COMMIT_TAG"))
        or _get_bool_env("NIGHTLY_BUILD") == "true"
        or "all" in git_selections
        or "itr:noskip" in commit_message.lower()
    )
    selected = set(required_suites)
    for suite, config in suites.items():
        pr_paths = config.get("pr_paths")
        if pr_paths is None:
            continue
        if full_run or suite in git_selections or not pr_paths:
            selected.add(suite)
            continue
        lock_paths = {env.lockfile.as_posix() for env in get_test_environments(nightly=False).get(suite, ())}
        if pr_matches_patterns(set(pr_paths) | lock_paths, merge_queue_suite=suite):
            selected.add(suite)
        else:
            selected.discard(suite)
    return sorted(selected)


def _is_enabled_benchmark(config: dict) -> bool:
    return "benchmark" in config.get("type", "test") and not config.get("skip")


def _gen_benchmarks(suites: dict, required_suites: list[str]) -> None:
    suites = {name: config for name, config in suites.items() if _is_enabled_benchmark(config)}
    required_suites = [suite for suite in required_suites if suite in suites]
    smoke_scenarios = _release_baseline_smoke_scenarios(suites)
    _gen_release_baseline_smoke(smoke_scenarios)

    if required_suites:
        _gen_benchmark_matrix(suites, required_suites)
    else:
        MICROBENCHMARKS_GEN.write_text(
            """
microbenchmark-noop:
  tags: [ "arch:amd64" ]
  script: |
    echo "noop"
"""
        )


def _gen_release_baseline_smoke(scenarios: list[str]) -> None:
    if scenarios:
        RELEASE_BASELINE_SMOKE_GEN.write_text(
            'include:\n  - local: ".gitlab/benchmarks/release-baseline-smoke.yml"\n\n'
            "release-baseline-smoke:\n"
            "  extends: .release-baseline-smoke\n"
            "  variables:\n"
            f"    SCENARIOS: {json.dumps(' '.join(scenarios))}\n"
        )
    else:
        # An optional manual job keeps the child config valid without requesting a runner.
        RELEASE_BASELINE_SMOKE_GEN.write_text(
            """
release-baseline-smoke-noop:
  tags: [ "arch:amd64" ]
  when: manual
  allow_failure: true
  interruptible: true
  variables:
    GIT_STRATEGY: none
  script: echo "No affected benchmark scenarios"
"""
        )


def _gen_benchmark_matrix(suites: dict, required_suites: list[str]) -> None:
    MICROBENCHMARKS_GEN.write_text((GITLAB / "benchmarks/microbenchmarks.yml").read_text())

    groups = defaultdict(list)

    benchmark_classnames = []

    for suite in required_suites:
        clean_name = suite.split("::")[-1]
        benchmark_classnames.append(_get_benchmark_class_name(clean_name))

        jobspec = BenchmarkSpec(clean_name, **suites[suite])
        groups[jobspec.cpus_per_run].append(jobspec)

    with MICROBENCHMARKS_GEN.open("a") as f:
        for cpus_per_run, jobspecs in groups.items():
            print(f'      - CPUS_PER_RUN: "{cpus_per_run}"\n        SCENARIOS:', file=f)
            jobspecs = sorted(jobspecs, key=lambda s: s.name)
            # DEV: The organization into these groups is mostly arbitrary, based on observed runtimes and
            #      trying to keep total runtime per job <10 minutes
            for subgroup in [
                jobspecs[i : i + MAX_BENCHMARKS_PER_GROUP] for i in range(0, len(jobspecs), MAX_BENCHMARKS_PER_GROUP)
            ]:
                names = [i.name for i in subgroup]
                group_spec = f'        - "{" ".join(names)}"'
                print(group_spec, file=f)

    _filter_benchmarks_slos_file(benchmark_classnames)


def _release_baseline_smoke_scenarios(suites: dict) -> list[str]:
    from needs_testrun import get_checkout_changes

    # The smoke trigger in .gitlab-ci.yml must cover every ref where CI can select scenarios.
    ref = os.getenv("CI_COMMIT_REF_NAME", "")
    if args.suites or (
        not args.files
        and (
            ref in ("", "main", "staging")
            or os.getenv("CI_COMMIT_TAG")
            or _get_bool_env("NIGHTLY_BUILD") == "true"
            or re.fullmatch(r"[0-9]+\.[0-9]+", ref)
            or ref.startswith(("mq-working-branch-", "gh-readonly-queue/"))
        )
    ):
        return []

    target_branch = os.getenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME") or os.getenv("GITHUB_BASE_REF")
    if target_branch and target_branch != "main" and not args.files:
        return []
    default_branch = os.getenv("CI_DEFAULT_BRANCH")
    try:
        changed_files, base, target = get_checkout_changes(branch_base=default_branch, target_branch=target_branch)
    except Exception:
        LOGGER.warning("Skipping release-baseline-smoke because the changed files are unavailable.")
        return []

    # Release branches use their own release-series baseline.
    if target != "main" and not args.files:
        return []

    newly_enabled = set()
    if "benchmarks/suitespec.yml" in changed_files:
        newly_enabled = _newly_enabled_benchmark_suites(suites, base)

    changed_helpers = {path for path in changed_files if path.startswith("benchmarks/bm/")}
    fallback_requirements_changed = "benchmarks/base/requirements_scenario.txt" in changed_files
    scenarios = []
    for suite, config in suites.items():
        name = suite.split("::")[-1]
        if (
            suite in newly_enabled
            or "benchmarks/base/requirements.txt" in changed_files
            or (fallback_requirements_changed and not (BENCHMARKS / name / "requirements_scenario.txt").is_file())
            or any(path.startswith(f"benchmarks/{name}/") for path in changed_files)
            or any(fnmatchcase(path, pattern) for path in changed_helpers for pattern in config.get("paths", ()))
        ):
            scenarios.append(name)
    return sorted(scenarios)


def _newly_enabled_benchmark_suites(suites: dict, base: str) -> set[str]:
    from needs_testrun import get_file_at_commit
    from ruamel.yaml import YAML

    try:
        base_spec = get_file_at_commit("benchmarks/suitespec.yml", base)
        with YAML(typ="safe") as yaml:
            old_suites = yaml.load(base_spec)["suites"] if base_spec is not None else {}
        previously_enabled = {
            f"benchmarks::{name}" for name, config in old_suites.items() if _is_enabled_benchmark(config)
        }
    except Exception:
        LOGGER.warning("Cannot compare benchmark suite registrations against the merge base.")
        return set()
    return {suite for suite in suites if suite.rpartition("::")[0] == "benchmarks"} - previously_enabled


def _filter_benchmarks_slos_file(classnames: list) -> None:
    # Merge the per-team SLO source files under slos/ (each owned by a team via
    # CODEOWNERS) into the single generated file consumed by check-slo-breaches,
    # keeping only scenarios whose benchmark class is in this pipeline.
    kept_blocks: list[list[str]] = []
    for src in sorted(MICROBENCHMARKS_SLOS_DIR.glob("*.yml")):
        for class_prefix, block in iter_slo_scenarios(src.read_text()):
            if class_prefix in classnames:
                kept_blocks.append(block)

    header = [
        "experiments:",
        "  - name: SLO Check",
        "    steps:",
        "      - name: SLO Check",
        "        run: fail_on_breach",
        "        scenarios: []" if not kept_blocks else "        scenarios:",
    ]
    out = header
    for block in kept_blocks:
        out.extend(block)
    MICROBENCHMARKS_SLOS.write_text("\n".join(out) + "\n")


def gen_validate_slos() -> None:
    """Validate microbenchmark SLO structural integrity (no orphans/duplicates).

    Delegates to scripts/check_slo_ownership.py so the same checks run both in
    the tests-gen CI job (via this generator) and locally via
    `scripts/lint slo-ownership`.
    """
    from check_slo_ownership import validate as _validate_slos

    _validate_slos()


def _gen_tests(suites: dict, required_suites: list[str]) -> None:
    suites = {k: v for k, v in suites.items() if v.get("type", "test") == "test"}
    explicit_parallelism = sorted(name for name, config in suites.items() if "parallelism" in config)
    if explicit_parallelism:
        raise ValueError(
            "test suites must use venvs_per_job instead of parallelism: " + ", ".join(explicit_parallelism)
        )

    ignored_ddtest_packing = sorted(
        name for name, config in suites.items() if config.get("ddtest") and "venvs_per_job" in config
    )
    if ignored_ddtest_packing:
        raise ValueError(
            "ddtest suites shard with ddtest_nodes and cannot use venvs_per_job: " + ", ".join(ignored_ddtest_packing)
        )

    required_suites = [a for a in required_suites if a in list(suites.keys())]

    from tests.suitespec import suite_job

    # Copy the template file
    TESTS_GEN.write_text((GITLAB / "tests.yml").read_text())
    # Collect stages from suite configurations
    stages = {"setup"}  # setup is always needed
    for suite_name, suite_config in suites.items():
        # Extract stage from suite name prefix if present
        stage, clean_name = suite_job(suite_name)

        stages.add(stage)
        # Store the stage in the suite config for later use
        suite_config["_stage"] = stage
        suite_config["_clean_name"] = clean_name

    # Sort stages: setup first, then alphabetically
    sorted_stages = ["setup"] + sorted(stages - {"setup"})

    # Update the stages in the generated file
    content = TESTS_GEN.read_text()

    stages_yaml = "stages:\n" + "\n".join(f"  - {stage}" for stage in sorted_stages)
    content = re.sub(r"stages:.*?(?=\n\w|\n\n|\Z)", stages_yaml, content, flags=re.DOTALL)
    TESTS_GEN.write_text(content)

    # === PASS 1: Collect venv info for all non-skipped required suites ===
    non_skipped = [s for s in required_suites if not suites[s].get("skip", False)]
    suite_configs = {s: suites[s] for s in non_skipped}
    suite_venv_info = collect_all_suite_venv_info(suite_configs)
    for suite in non_skipped:
        if not suites[suite].get("ddtest") or suite not in suite_venv_info:
            continue
        info = suite_venv_info[suite]
        _ddtest_module().validate_ddtest_venv_test_locations(
            suite,
            info.environments,
            {environment_hash: metadata[1] for environment_hash, metadata in info.ddtest_metadata.items()},
        )

    final_jobs: dict[str, int] = {}
    for suite in non_skipped:
        config = suites[suite]
        venvs_per_job = config.get("venvs_per_job")
        if suite in suite_venv_info:
            try:
                final_jobs[suite] = calculate_parallelism_from_venvs(suite_venv_info[suite].venv_count, venvs_per_job)
            except ValueError as e:
                raise ValueError(f"{suite}: {e}") from None
        else:
            final_jobs[suite] = 1

    total_test_jobs = 0
    for suite in non_skipped:
        config = suites[suite]
        if config.get("ddtest"):
            info = suite_venv_info.get(suite)
            if info is None:
                continue
            k = _ddtest_module().ddtest_k(config)
            total_test_jobs += 1 + len(info.environments) * k  # plan job + K run instances per venv
        else:
            total_test_jobs += final_jobs.get(suite, 1)
    if total_test_jobs >= MAX_TOTAL_TEST_JOBS:
        raise ValueError(
            f"Generated pipeline would produce {total_test_jobs} test job instances, "
            f">= the {MAX_TOTAL_TEST_JOBS} limit. Reduce suite count or increase venvs_per_job packing."
        )

    # === PASS 2: Emit YAML ===
    with TESTS_GEN.open("a") as f:
        for suite in required_suites:
            suite_config = suites[suite].copy()
            stage = suite_config.pop("_stage", "core")
            clean_name = suite_config.pop("_clean_name", suite)
            suite_config.pop("matrix", None)
            suite_config.pop("integration", None)
            suite_config.pop("pr_paths", None)
            suite_config["suite"] = suite

            if suite_config.get("ddtest"):
                info = suite_venv_info.get(suite)
                if info is None:
                    LOGGER.warning("Suite %s opted into ddtest but has no environments; skipping", suite)
                    continue
                _ddtest_module().emit_ddtest_jobs(
                    f,
                    suite,
                    stage,
                    clean_name,
                    suite_config,
                    list(info.environments),
                    _ddtest_module().ddtest_k(suite_config),
                    info.ddtest_metadata,
                    _wait_lockfile(),
                )
                continue

            environment_hashes = suite_venv_info[suite].environment_hashes if suite in suite_venv_info else None
            jobspec = JobSpec(
                clean_name,
                stage=stage,
                environment_hashes=environment_hashes,
                **suite_config,
            )
            if jobspec.skip:
                LOGGER.debug("Skipping suite %s", suite)
                continue

            # Apply final parallelism (may be higher than baseline if scaling was applied)
            final_parallelism = final_jobs.get(suite)
            if final_parallelism is not None and final_parallelism > 1:
                if jobspec.parallelism != final_parallelism:
                    LOGGER.info("Suite %s: parallelism=%d", suite, final_parallelism)
                jobspec.parallelism = final_parallelism
            elif jobspec.parallelism is None and (final_parallelism is None or final_parallelism <= 1):
                pass  # leave as None (GitLab default: single job)

            print(str(jobspec), file=f)


def gen_build_docs() -> None:
    """Include the docs build step if the docs have changed."""
    from needs_testrun import pr_matches_patterns

    if pr_matches_patterns(
        {
            "docs/*",
            "ddtrace/*",
            "scripts/docs/*",
            "scripts/gen_gitlab_config.py",
            ".uv/build-docs--py310--*.txt",
            "benchmarks/README.rst",
            ".readthedocs.yml",
        }
    ):
        with TESTS_GEN.open("a") as f:
            print("build_docs:", file=f)
            print("  extends: .testrunner", file=f)
            print("  stage: core", file=f)
            print("  needs:", file=f)
            print("    - prechecks", file=f)
            print("    - job: extract_test_artifacts", file=f)
            print("      artifacts: true", file=f)
            print("  script:", file=f)
            print("    - |", file=f)
            print("      git config --global --add safe.directory $CI_PROJECT_DIR", file=f)
            print(
                "      uv run --no-project --python 3.10 --no-python-downloads "
                "--with-requirements .uv/build-docs--py310--*.txt scripts/docs/build.sh",
                file=f,
            )
            print("      mkdir -p /tmp/docs", file=f)
            print("  artifacts:", file=f)
            print("    paths:", file=f)
            print("      - 'docs/'", file=f)


def gen_pre_checks() -> None:
    """Generate the list of pre-checks that need to be run."""
    from needs_testrun import pr_matches_patterns

    checks: list[tuple[str, str]] = []

    def check(name: str, command: str, paths: set[str]) -> None:
        if pr_matches_patterns(paths):
            checks.append((name, command))

    check(
        name="Style",
        command="scripts/lint style",
        paths={"docker*", "*.py", "*.pyi", "pyproject.toml", "*.cpp", "*.h", "scripts/lint"},
    )
    check(
        name="Typing",
        command="scripts/lint typing",
        paths={"docker*", "*.py", "*.pyi", "pyproject.toml", "mypy.ini", "scripts/lint"},
    )
    check(
        name="Spelling",
        command="scripts/lint spelling",
        paths={"*"},
    )
    check(
        name="Security",
        command="scripts/lint security",
        paths={"docker*", "ddtrace/*", "pyproject.toml", "scripts/lint"},
    )
    check(
        name="Style: Test snapshots",
        command="scripts/lint fmt-snapshots && git diff --exit-code tests/snapshots",
        paths={"docker*", "tests/snapshots/*", "scripts/lint"},
    )
    check(
        name="Run scripts/*.py tests",
        command="scripts/run-script-doctests.py",
        paths={"docker*", "scripts/*.py", "scripts/run-test-suite", "**suitespec.yml"},
    )
    check(
        name="Check suitespec coverage",
        command="scripts/lint suitespec-check",
        paths={"*"},
    )
    check(
        name="Check test locks",
        command="scripts/test-requirements check",
        paths={"**/suitespec.yml", "tests/requirements_locks/*", "scripts/test-requirements", "tests/suitespec.py"},
    )
    check(
        name="Check microbenchmark SLO ownership",
        command="scripts/lint slo-ownership",
        paths={
            ".gitlab/benchmarks/slos/*",
            "benchmarks/*",
            "scripts/check_slo_ownership.py",
            "scripts/lint",
        },
    )
    check(
        name="Check suitespec duplicates",
        command="scripts/lint suitespec-duplicates",
        paths={"*"},
    )
    check(
        name="Check ddtrace error logs",
        command="scripts/lint error-log-check",
        paths={"ddtrace/*", "scripts/check_constant_log_message.py", "scripts/lint"},
    )
    check(
        name="Check regex linearity",
        command="scripts/lint regex-linearity",
        paths={"ddtrace/*", "scripts/check_regex_linearity.py", "scripts/lint"},
    )
    check(
        name="Check profiling native coverage",
        command="scripts/lint profiling-native-check",
        paths={
            ".gitlab-ci.yml",
            "ddtrace/internal/datadog/profiling/*",
            "ddtrace/profiling/*",
            "scripts/check_profiling_native_coverage.py",
            "scripts/gen_gitlab_config.py",
            "scripts/lint",
            "src/native/*",
        },
    )
    check(
        name="Check project dependencies",
        command=(
            "scripts/check-dependency-bounds && scripts/check-dependency-ci-coverage.py"
            " && scripts/test_check_dependency_ci_coverage.py"
        ),
        paths={
            "pyproject.toml",
            "tests/suitespec.py",
            "tests/suitespec.yml",
            "tests/**/suitespec.yml",
            "benchmarks/suitespec.yml",
            ".gitlab-ci.yml",
            ".gitlab/**/*.yml",
            ".github/workflows/*.yml",
            "scripts/check-dependency-ci-coverage.py",
            "scripts/test_check_dependency_ci_coverage.py",
        },
    )
    check(
        name="Check package version",
        command="scripts/verify-package-version",
        paths={"pyproject.toml"},
    )
    check(
        name="Check for namespace packages",
        command="scripts/check-for-namespace-packages.sh",
        paths={"*"},
    )
    check(
        name="Hook tests",
        command="scripts/lint hook-tests",
        paths={"hooks/scripts/*.sh", "hooks/pre-commit/*", "hooks/tests/*", "scripts/lint"},
    )
    if not checks:
        return

    no_proxy_additions = ",".join(NO_PROXY_ADDITIONS)
    with TESTS_GEN.open("a") as f:
        f.write(
            """
prechecks:
  extends: .testrunner
  stage: setup
  needs: []
  before_script:
    - !reference [.testrunner, before_script]
    - |
      no_proxy_additions="""
            + no_proxy_additions
            + """
      no_proxy_existing="${NO_PROXY:-${no_proxy:-}}"
      export NO_PROXY="${no_proxy_existing:+${no_proxy_existing},}${no_proxy_additions}"
      export no_proxy="${no_proxy_existing:+${no_proxy_existing},}${no_proxy_additions}"
  variables:
    PIP_CACHE_DIR: '${CI_PROJECT_DIR}/.cache/pip'
  script:
    - |
      echo -e "\\e[0Ksection_start:`date +%s`:pip_cache_info[collapsed=true]\\r\\e[0KPip cache info"
      pip cache info
      echo -e "\\e[0Ksection_end:`date +%s`:pip_cache_info\\r\\e[0K"
        """
        )
        f.write(
            """
    - |
      # Build the shared lint environment once up front: the checks below run
      # in parallel and would otherwise all queue behind the uv environment
      # lock while the first one creates .venv-lint.
      scripts/lint prepare
    - |
      # Run the selected checks in parallel. The runner buffers each check's
      # output and prints it as a collapsible section (failed checks stay
      # expanded), followed by a summary; it exits non-zero if any check fails.
      scripts/run-parallel-prechecks.py - <<'EOF'
"""
        )
        # The check list is passed to the runner on stdin, one JSON
        # object per line: {"name": ..., "command": ...}. The six-space
        # indent matches the YAML block above so the heredoc body starts
        # at column zero; the runner strips each line before parsing as
        # defense against indentation drift.
        for name, command in checks:
            f.write("      " + json.dumps({"name": name, "command": command}) + "\n")
        f.write(
            """      EOF
"""
        )
        f.write(
            """
  cache:
    key: v2-precheck-pip-cache
    paths:
      - .cache
"""
        )


# -----------------------------------------------------------------------------

# The code below is the boilerplate that makes the script work. There is
# generally no reason to modify it.

import logging  # noqa
import sys  # noqa
from argparse import ArgumentParser  # noqa
from pathlib import Path  # noqa
from time import monotonic_ns as time  # noqa


logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
LOGGER = logging.getLogger(__name__)

argp = ArgumentParser()
argp.add_argument("--verbose", "-v", action="store_true", help="Verbose output")
argp.add_argument("--debug", "-d", action="store_true", help="Debug output")
argp.add_argument(
    "--suite",
    action="append",
    dest="suites",
    default=[],
    metavar="SUITE",
    help="Only generate jobs for this suite (can be repeated). Bypasses PR/file detection.",
)
argp.add_argument(
    "--file",
    action="append",
    dest="files",
    default=[],
    metavar="FILE",
    help="Treat this file as changed for suite/precheck detection (can be repeated). Bypasses PR detection.",
)
args = argp.parse_args()
if args.debug:
    LOGGER.setLevel(logging.DEBUG)
elif args.verbose:
    LOGGER.setLevel(logging.INFO)

# If --file args are provided, inject them into needs_testrun so gen_build_docs and
# gen_pre_checks also use the supplied files instead of querying GitHub.
if args.files:
    import needs_testrun as _needs_testrun

    _needs_testrun._changed_files_override = set(args.files)

ROOT = Path(__file__).parents[1]
BENCHMARKS = ROOT / "benchmarks"
GITLAB = ROOT / ".gitlab"
TESTS = ROOT / "tests"
TESTS_GEN = GITLAB / "tests-gen.yml"
MICROBENCHMARKS_GEN = GITLAB / "benchmarks/microbenchmarks-gen.yml"
RELEASE_BASELINE_SMOKE_GEN = GITLAB / "benchmarks/release-baseline-smoke-gen.yml"
MICROBENCHMARKS_SLOS = GITLAB / "benchmarks/bp-runner.microbenchmarks.fail-on-breach.yml"
# Source-of-truth SLO thresholds live in one per-team file under slos/, each
# owned by its team via .github/CODEOWNERS. gen_gitlab_config merges these into
# the single generated MICROBENCHMARKS_SLOS file consumed by check-slo-breaches.
MICROBENCHMARKS_SLOS_DIR = GITLAB / "benchmarks" / "slos"

# Make the project root and scripts folders available for importing.
sys.path.append(str(ROOT))
sys.path.append(str(ROOT / "scripts"))

# Single source of truth for the benchmark SLO naming regexes lives in
# check_slo_ownership.py; import them here so both this generator and the
# linter stay in sync.
from check_slo_ownership import _get_benchmark_class_name  # noqa: E402
from check_slo_ownership import iter_slo_scenarios  # noqa: E402


def template(name: str, **params):
    """Render a template file with the given parameters."""
    if not (template_path := (GITLAB / "templates" / name).with_suffix(".yml")).exists():
        raise FileNotFoundError(f"Template file {template_path} does not exist")
    return "\n" + template_path.read_text().format(**params).strip() + "\n"


if __name__ == "__main__":
    has_error = False

    LOGGER.info("Configuration generation steps:")
    for name, func in dict(globals()).items():
        if name.startswith("gen_"):
            desc = func.__doc__.splitlines()[0]
            try:
                start = time()
                func()
                LOGGER.info("- %s: %s [took %dms]", name, desc, int((time() - start) / 1e6))
            except Exception as e:
                LOGGER.error("- %s: %s [reason: %s]", name, desc, str(e), exc_info=True)
                has_error = True

    sys.exit(has_error)
