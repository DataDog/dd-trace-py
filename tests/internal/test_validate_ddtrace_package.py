from argparse import Namespace
from pathlib import Path
import runpy


VALIDATOR = Path(__file__).parents[2] / ".gitlab" / "validate-ddtrace-package.py"


def test_macos_amd64_smoke_requires_only_one_intel_wheel():
    validator = runpy.run_path(str(VALIDATOR))
    expected_wheels = validator["build_expected_set"]
    version = "4.18.0"
    full = expected_wheels(version, Namespace(mode="main"))
    smoke = expected_wheels(version, Namespace(mode="macos-amd64-smoke"))

    intel = validator["MACOS_AMD64_PLATFORM"]
    assert {tag for _, tag, platform, _ in full if platform == intel} == set(validator["PYTHON_TAGS"])
    assert (version, "cp312", intel, "") in smoke
    assert smoke == {wheel for wheel in full if wheel[2] != intel or wheel[1] == "cp312"}
