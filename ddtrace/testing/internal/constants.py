from enum import Enum


class ITRSkippingLevel(Enum):
    SUITE = "suite"
    TEST = "test"


DEFAULT_SERVICE_NAME = "test"
DEFAULT_ENV_NAME = "none"
DEFAULT_SITE = "datadoghq.com"

DEFAULT_AGENT_HOSTNAME = "localhost"
DEFAULT_AGENT_PORT = 8126
DEFAULT_AGENT_SOCKET_FILE = "/var/run/datadog/apm.socket"

TAG_TRUE = "true"
TAG_FALSE = "false"

EMPTY_NAME = "."

# Asks the skippable-tests endpoint not to compute meta.coverage (line coverage of skipped tests). With file-level
# coverage there are no line bitmaps to merge it into, so the backfill is wasted work on the backend.
SKIPPABLE_ITR_CODE_COVERAGE_HEADER = {"X-Datadog-ITR-Code-Coverage": "false"}

# Git metadata environment variables
DD_GIT_PULL_REQUEST_BASE_BRANCH_SHA = "DD_GIT_PULL_REQUEST_BASE_BRANCH_SHA"

# CI Visibility git metadata upload / unshallow kill switches. These match the
# dd-trace-js and dd-trace-go configuration names.
DD_CIVISIBILITY_GIT_UPLOAD_ENABLED = "DD_CIVISIBILITY_GIT_UPLOAD_ENABLED"
DD_CIVISIBILITY_GIT_UNSHALLOW_ENABLED = "DD_CIVISIBILITY_GIT_UNSHALLOW_ENABLED"

# JSON object that overrides the detected OS and runtime tags. Shared with ddtest.
DD_TEST_OPTIMIZATION_RUNTIME_TAGS = "DD_TEST_OPTIMIZATION_RUNTIME_TAGS"

# Bazel / offline mode environment variables
DD_TEST_OPTIMIZATION_MANIFEST_FILE = "DD_TEST_OPTIMIZATION_MANIFEST_FILE"
DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES = "DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES"
DD_TEST_OPTIMIZATION_ENV_DATA_FILE = "DD_TEST_OPTIMIZATION_ENV_DATA_FILE"
TEST_UNDECLARED_OUTPUTS_DIR = "TEST_UNDECLARED_OUTPUTS_DIR"

# Test discovery environment variables
DD_TEST_OPTIMIZATION_DISCOVERY_ENABLED = "DD_TEST_OPTIMIZATION_DISCOVERY_ENABLED"
DD_TEST_OPTIMIZATION_DISCOVERY_FILE = "DD_TEST_OPTIMIZATION_DISCOVERY_FILE"

# The only supported .testoptimization manifest version
SUPPORTED_MANIFEST_VERSION = 1
TEST_OPTIMIZATION_MANIFEST_FILENAME = "manifest.txt"

# Root directory for Test Optimization state at the workspace root. Shared
# with the manifest/HTTP cache layout produced by Bazel/ddtest tooling and
# with the equivalent layout used by other CI Visibility tracers (e.g. the
# Ruby TestOptimizationCache).
TEST_OPTIMIZATION_DIR = ".testoptimization"
# Subdirectory for tracer-generated git state, parallel to cache/http.
TEST_OPTIMIZATION_GIT_DIR = "git"

TEST_OPTIMIZATION_CACHE_DIR = "cache"
TEST_OPTIMIZATION_HTTP_CACHE_DIR = TEST_OPTIMIZATION_CACHE_DIR + "/http"
TEST_OPTIMIZATION_SETTINGS_FILE = "settings.json"
TEST_OPTIMIZATION_KNOWN_TESTS_FILE = "known_tests.json"
TEST_OPTIMIZATION_TEST_MANAGEMENT_FILE = "test_management.json"
TEST_OPTIMIZATION_SKIPPABLE_TESTS_FILE = "skippable_tests.json"

# Prefix of the temp directory holding a manifest cache we generated ourselves for pytest-xdist workers, as opposed to
# one provided by an external tool such as the Bazel rule. The controller pid follows the prefix.
XDIST_MANIFEST_DIR_PREFIX = "dd_xdist_manifest_"
# The controller PID identifies a failed lookup inherited by its own workers.
XDIST_SKIPPABLE_TESTS_FALLBACK = "PYTEST_XDIST_DDTRACE_SKIPPABLE_TESTS_FALLBACK"
