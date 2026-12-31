#!/usr/bin/env scripts/uv-run-script
# -*- mode: python -*-
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "lxml==5.3.0",
#   "packaging==23.1",
#   "ruamel.yaml==0.18.6",
#   "vcrpy==6.0.2",
# ]
# ///
"""Run doctests for helper scripts and test specifications."""

import doctest
import importlib.util
import os
import sys


# The doctests replay recorded HTTP cassettes offline. A proxy in the environment (CI runners route
# egress through one) makes the HTTP client send requests to the proxy, and the replay then fails
# to match the recorded host and port.
for _var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
    os.environ.pop(_var, None)

_FILES = [
    "scripts/check_dependency_versions.py",
    "scripts/check_libdatadog_pins.py",
    "scripts/get-target-milestone.py",
    "scripts/needs_testrun.py",
    "scripts/resolve_previous_version.py",
    "scripts/check_type_comments.py",
    "tests/suitespec.py",
]

failures = 0
for path in _FILES:
    spec = importlib.util.spec_from_file_location("_doctest_module", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    result = doctest.testmod(module, verbose=False)
    failures += result.failed

sys.exit(failures)
