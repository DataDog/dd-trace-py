#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# ///

import re
import subprocess  # nosec B404


system_tests_repo = "https://github.com/DataDog/system-tests.git"
system_tests_workflows_path = ".github/workflows/system-tests.yml"
gitlab_ci_path = ".gitlab-ci.yml"


def get_latest_system_tests_version() -> str:
    result = subprocess.check_output(  # nosec B603 B607
        ["git", "ls-remote", system_tests_repo, "refs/heads/main"]
    )
    commit_hash, _, _ = result.decode("utf-8").partition("\t")
    return commit_hash


def get_system_tests_ci_image(version: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{40}", version):
        raise ValueError(f"Invalid system-tests commit SHA: {version!r}")

    url = f"https://raw.githubusercontent.com/DataDog/system-tests/{version}/utils/ci/gitlab/main.yml"
    content = subprocess.check_output(  # nosec B603 B607
        ["curl", "-fsS", "--retry", "5", "--retry-delay", "2", "--retry-connrefused", url],
        text=True,
    )
    match = re.search(
        r'^  CI_IMAGE: "(registry\.ddbuild\.io/system-tests/ci-runner:[a-f0-9]{12})"[ \t]*$',
        content,
        re.MULTILINE,
    )
    if match is None:
        raise ValueError(f"Could not find a system-tests CI runner image at {version}.")
    return match.group(1)


def get_current_system_tests_version() -> str:
    with open(system_tests_workflows_path) as file:
        content = file.read()

    lines = content.splitlines()
    for line in lines:
        if "uses: DataDog/system-tests/.github/workflows/system-tests.yml@" in line:
            _, ref_value = line.split("@")
            return ref_value.strip().strip("'\r\n")
    raise ValueError(f"Could not find the current system-tests version in {system_tests_workflows_path}.")


def update_system_tests_version(latest_version: str, ci_image: str) -> None:
    # Update GitHub workflow file
    with open(system_tests_workflows_path) as file:
        content = file.read()

    lines = content.splitlines()
    update_ref = False
    for i in range(len(lines)):
        # Only update the ref if the repository is DataDog/system-tests
        if "uses: DataDog/system-tests/.github/workflows/system-tests.yml" in lines[i]:
            update_ref = True
        if update_ref and lines[i].strip().startswith("ref:"):
            pre, _, _ = lines[i].partition(":")
            lines[i] = f"{pre}: '{latest_version}'"
            update_ref = False

        if lines[i] == f"    uses: DataDog/system-tests/.github/workflows/system-tests.yml@{current_version}":
            lines[i] = f"    uses: DataDog/system-tests/.github/workflows/system-tests.yml@{latest_version}"

    workflow_content = "\n".join(lines)

    with open(gitlab_ci_path) as file:
        gitlab_content = file.read()

    for name, value in {"SYSTEM_TESTS_REF": latest_version, "SYSTEM_TESTS_CI_IMAGE": ci_image}.items():
        gitlab_content, matches = re.subn(rf"(^  {name}:)[^\n]*", rf'\1 "{value}"', gitlab_content, flags=re.MULTILINE)
        if matches != 1:
            raise ValueError(f"Expected one {name} assignment in {gitlab_ci_path}, found {matches}.")

    with open(system_tests_workflows_path, "w") as file:
        file.write(workflow_content)
    with open(gitlab_ci_path, "w") as file:
        file.write(gitlab_content)


if __name__ == "__main__":
    current_version = get_current_system_tests_version()
    print(f"Current system-tests version: {current_version}")
    latest_version = get_latest_system_tests_version()
    print(f"Latest system-tests version: {latest_version}")
    ci_image = get_system_tests_ci_image(latest_version)
    print(f"System-tests CI runner image: {ci_image}")
    update_system_tests_version(latest_version, ci_image)
    print(f"Updated {system_tests_workflows_path} and {gitlab_ci_path} with the latest version.")
