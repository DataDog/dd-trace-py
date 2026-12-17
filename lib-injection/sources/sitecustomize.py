"""
This module when included on the PYTHONPATH will update the PYTHONPATH to point to a directory
containing the ddtrace package compatible with the current Python version and platform.
"""

from collections import namedtuple
import csv
import json
import os
import platform
import re
import subprocess
import sys
import time


Version = namedtuple("Version", ["version", "constraint"])


def parse_version(version):
    try:
        constraint_match = re.search(r"\d", version)
        if not constraint_match:
            return Version((0, 0), "")
        constraint_idx = constraint_match.start()
        numeric = version[constraint_idx:]
        constraint = version[:constraint_idx]

        version_parts = []
        for part in numeric.split("."):
            match = re.match(r"(\d+)", part)
            if match:
                version_parts.append(int(match.group(1)))

        parsed_version = tuple(version_parts)
        return Version(parsed_version, constraint)
    except Exception:
        return Version((0, 0), "")


TELEMETRY_DATA = []
SCRIPT_DIR = os.path.dirname(__file__)
RUNTIMES_ALLOW_LIST = {
    "cpython": {
        "min": Version(version=(3, 9), constraint=""),
        "max": Version(version=(3, 16), constraint=""),
    }
}

FORCE_INJECT = os.environ.get("DD_INJECT_FORCE", "").lower() in ("true", "1", "t")
# When this is set, all ddtrace packages will be preferred over the user installed packages. For example, wrapt,
# bytecode, and others.
OVERRIDE_USER_DDTRACE = os.environ.get("DD_INJECT_EXPERIMENTAL_OVERRIDE_USER_DDTRACE", "").lower() in ("true", "1", "t")
FORWARDER_EXECUTABLE = os.environ.get("DD_TELEMETRY_FORWARDER_PATH", "")
TELEMETRY_ENABLED = "DD_INJECTION_ENABLED" in os.environ
DEBUG_MODE = os.environ.get("DD_TRACE_DEBUG", "").lower() in ("true", "1", "t")
INSTALLED_PACKAGES = {}
DDTRACE_VERSION = "unknown"
PYTHON_VERSION = "unknown"
PYTHON_RUNTIME = "unknown"
DDTRACE_REQUIREMENTS = {}
RESULT = "unknown"
RESULT_REASON = "unknown"
RESULT_CLASS = "unknown"
EXECUTABLES_DENY_LIST = set()
EXECUTABLE_MODULES_DENY_LIST = set()
REQUIREMENTS_FILE_LOCATIONS = (
    os.path.abspath(os.path.join(SCRIPT_DIR, "../datadog-lib/requirements.csv")),
    os.path.abspath(os.path.join(SCRIPT_DIR, "requirements.csv")),
)
EXECUTABLE_DENY_LOCATION = os.path.abspath(os.path.join(SCRIPT_DIR, "denied_executables.txt"))
EXECUTABLE_MODULES_DENY_LOCATION = os.path.abspath(os.path.join(SCRIPT_DIR, "denied_executable_modules.txt"))
SITE_PKGS_MARKER = "site-packages-ddtrace-py"
BOOTSTRAP_MARKER = "bootstrap"
CONTINUATION_ENV = "_DD_PY_SSI_CONTINUATION"
CONTINUATION = os.environ.get(CONTINUATION_ENV)
CONTINUATION_PATHS = set()
INJECTION_FLAGS = (("DD_TRACE_SAFE_INSTRUMENTATION_ENABLED", "true"), ("_DD_PY_SSI_INJECT", "1"))
_original_injection_flags = {}


def get_oci_ddtrace_version():
    version_path = os.path.join(SCRIPT_DIR, "version")
    try:
        with open(version_path) as version_file:
            return version_file.read().strip()
    except Exception:
        _log("Failed to read version file %s" % (version_path,), level="debug")
        return "unknown"


def build_installed_pkgs():
    installed_packages = {}
    try:
        from importlib import metadata as importlib_metadata

        installed_packages = {pkg.metadata["Name"]: pkg.version for pkg in importlib_metadata.distributions()}
    except Exception as e:
        _log("Failed to build installed packages list: %s" % e, level="debug")
    return {key.lower(): value for key, value in installed_packages.items()}


def python_version_is_compatible(marker_str, current_python_version_str):
    if not marker_str:
        return True
    # e.g. python_version>='3.13.0'
    m = re.match(r"python_version\\s*([<>=!~]+)\\s*'([^']*)'", marker_str)
    if not m:
        # Unsupported marker, assume it's compatible
        return True

    op, ver_str = m.groups()
    required_spec = Version(version=parse_version(ver_str).version, constraint=op)
    return requirement_is_compatible(required_spec, current_python_version_str)


def requirement_is_compatible(required_spec, installed_version_str):
    installed_version = parse_version(installed_version_str)
    constraint = required_spec.constraint
    if constraint in ("<", "<="):
        return True  # minimum "less than" means there is no minimum
    return installed_version.version >= required_spec.version


def build_requirements(current_python_version_str):
    requirements = dict()
    try:
        for location in REQUIREMENTS_FILE_LOCATIONS:
            if os.path.exists(location):
                with open(location) as csvfile:
                    csv_reader = csv.reader(csvfile, delimiter=",")
                    next(csv_reader)  # Skip header
                    for row in csv_reader:
                        dep, version_spec, python_version_marker = row
                        if python_version_is_compatible(python_version_marker, current_python_version_str):
                            requirements[dep.lower()] = parse_version(version_spec)
                break
    except Exception as e:
        _log("Failed to build requirements list: %s" % e, level="debug")
    return requirements


def build_denied_executables():
    denied_executables = set()
    _log("Checking denied-executables list", level="debug")
    try:
        if os.path.exists(EXECUTABLE_DENY_LOCATION):
            with open(EXECUTABLE_DENY_LOCATION) as denyfile:
                _log("Found deny-list file", level="debug")
                for line in denyfile.readlines():
                    cleaned = line.strip("\n")
                    denied_executables.add(cleaned)
                    denied_executables.add(os.path.basename(cleaned))
        _log("Built denied-executables list of %s entries" % (len(denied_executables),), level="debug")
    except Exception as e:
        _log("Failed to build denied-executables list: %s" % e, level="debug")
    return denied_executables


def build_denied_executable_modules():
    denied_modules = set()
    _log("Checking denied-executable-modules list", level="debug")
    try:
        if os.path.exists(EXECUTABLE_MODULES_DENY_LOCATION):
            with open(EXECUTABLE_MODULES_DENY_LOCATION) as denyfile:
                _log("Found modules deny-list file", level="debug")
                for line in denyfile.readlines():
                    cleaned = line.strip("\n").strip()
                    # Skip empty lines and comments
                    if cleaned and not cleaned.startswith("#"):
                        denied_modules.add(cleaned)
        _log("Built denied-executable-modules list of %s entries" % (len(denied_modules),), level="debug")
    except Exception as e:
        _log("Failed to build denied-executable-modules list: %s" % e, level="debug")
    return denied_modules


def create_count_metric(metric, tags=None):
    if tags is None:
        tags = []
    return {
        "name": metric,
        "tags": tags,
    }


def gen_telemetry_payload(telemetry_events, ddtrace_version):
    return {
        "metadata": {
            "language_name": "python",
            "language_version": PYTHON_VERSION,
            "runtime_name": PYTHON_RUNTIME,
            "runtime_version": PYTHON_VERSION,
            "tracer_version": ddtrace_version,
            "pid": os.getpid(),
            "result": RESULT,
            "result_reason": RESULT_REASON,
            "result_class": RESULT_CLASS,
        },
        "points": telemetry_events,
    }


def _send_telemetry(event):
    event_json = json.dumps(event)
    _log("maybe sending telemetry to %s" % FORWARDER_EXECUTABLE, level="debug")
    if not FORWARDER_EXECUTABLE or not TELEMETRY_ENABLED:
        _log("not sending telemetry: TELEMETRY_ENABLED=%s" % TELEMETRY_ENABLED, level="debug")
        return
    p = subprocess.Popen(
        [FORWARDER_EXECUTABLE, "library_entrypoint"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        universal_newlines=True,
    )
    # Mimic Popen.__exit__ which was added in Python 3.3
    try:
        if p.stdin:
            p.stdin.write(event_json)
            _log("wrote telemetry to %s" % FORWARDER_EXECUTABLE, level="debug")
        else:
            _log(
                "failed to write telemetry to %s, could not write to telemetry writer stdin" % FORWARDER_EXECUTABLE,
                level="error",
            )
    finally:
        if p.stdin:
            p.stdin.close()

        # backwards compatible `p.wait(1)`
        start = time.time()
        while p.poll() is None:
            if time.time() - start > 1:
                p.kill()
                break
            time.sleep(0.05)


def send_telemetry(event):
    try:
        _send_telemetry(event)
    except Exception as e:
        _log("Failed to send telemetry: %s" % e, level="error")


def _get_clib():
    """Return the C library used by the system.

    If GNU is not detected then returns MUSL.
    """

    libc, _ = platform.libc_ver()
    if libc == "glibc":
        return "gnu"
    return "musl"


def _log(msg, *args, **kwargs):
    """Log a message to stderr.

    This function is provided instead of built-in Python logging since we can't rely on any logger
    being configured.
    """
    level = kwargs.get("level", "info")
    if DEBUG_MODE:
        asctime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        msg = "[%s] [%s] datadog.autoinstrumentation(pid: %d): " % (asctime, level.upper(), os.getpid()) + msg % args
        sys.stderr.write(msg)
        sys.stderr.write("\n")
        sys.stderr.flush()


def runtime_version_is_supported(python_runtime, python_version):
    supported_versions = RUNTIMES_ALLOW_LIST.get(python_runtime, {})
    if not supported_versions:
        return False
    return (
        supported_versions["min"].version <= parse_version(python_version).version < supported_versions["max"].version
    )


def get_first_incompatible_sysarg():
    # bug: sys.argv is not always available in all python versions
    # https://bugs.python.org/issue32573
    if not hasattr(sys, "argv"):
        _log("sys.argv not available, skipping sys.argv check", level="debug")
        return

    _log("Checking sys.args: len(sys.argv): %s" % (len(sys.argv),), level="debug")
    if len(sys.argv) <= 1:
        return

    # Check the main executable first
    argument = sys.argv[0]
    _log("Is argument %s in deny-list?" % (argument,), level="debug")
    if argument in EXECUTABLES_DENY_LIST or os.path.basename(argument) in EXECUTABLES_DENY_LIST:
        _log("argument %s is in deny-list" % (argument,), level="debug")
        return argument

    # Check for "-m module" patterns, but only for Python interpreters
    if len(sys.argv) >= 3:
        executable_basename = os.path.basename(argument)
        if executable_basename.startswith("python"):
            try:
                m_index = sys.argv.index("-m")
                if m_index + 1 < len(sys.argv):
                    module_name = sys.argv[m_index + 1]
                    if module_name in EXECUTABLE_MODULES_DENY_LIST:
                        _log("Module %s is in deny-list" % (module_name,), level="debug")
                        return "-m %s" % module_name
            except ValueError:
                # "-m" not found in sys.argv, continue normally
                pass
    return None


def _inject():
    global DDTRACE_VERSION
    global INSTALLED_PACKAGES
    global PYTHON_VERSION
    global PYTHON_RUNTIME
    global DDTRACE_REQUIREMENTS
    global EXECUTABLES_DENY_LIST
    global EXECUTABLE_MODULES_DENY_LIST
    global TELEMETRY_DATA
    global RESULT
    global RESULT_REASON
    global RESULT_CLASS
    # Try to get the version of the Python runtime first so we have it for telemetry
    PYTHON_VERSION = platform.python_version()
    PYTHON_RUNTIME = platform.python_implementation().lower()
    DDTRACE_VERSION = get_oci_ddtrace_version()
    inherited_bundle = None
    if CONTINUATION is None:
        INSTALLED_PACKAGES = build_installed_pkgs()
        DDTRACE_REQUIREMENTS = build_requirements(PYTHON_VERSION)
        EXECUTABLES_DENY_LIST = build_denied_executables()
        EXECUTABLE_MODULES_DENY_LIST = build_denied_executable_modules()
    else:
        # Descendants historically entered the bundled tracer directly. They
        # still do not scan installed dependencies: the bundle precedes the
        # target interpreter's site-packages, just as under that bootstrap.
        original_flags, inherited_bundle = json.loads(CONTINUATION)
        CONTINUATION_PATHS.add(inherited_bundle)
        # Discard the parent's SSI flags. Keep settings changed by the application.
        for (key, injected_value), original in zip(INJECTION_FLAGS, original_flags):
            if os.environ.get(key) == injected_value:
                if original is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = original
    dependency_incomp = False
    runtime_incomp = False
    spec = None
    try:
        if OVERRIDE_USER_DDTRACE or CONTINUATION is not None:
            # Continuations check after selecting this interpreter's bundle.
            raise ModuleNotFoundError("ddtrace")

        # `find_spec` is only available in Python 3.4+
        # https://docs.python.org/3/library/importlib.html#importlib.util.find_spec
        # DEV: It is ok to fail here on import since it'll only fail on Python versions we don't support / inject into
        import importlib.util

        # None is a valid return value for find_spec (module was not found), so we need to check for it explicitly

        spec = importlib.util.find_spec("ddtrace")
        if not spec:
            raise ModuleNotFoundError("ddtrace")
    except Exception:
        if OVERRIDE_USER_DDTRACE:
            _log("DD_INJECT_EXPERIMENTAL_OVERRIDE_USER_DDTRACE is set, preferring injection site-packages")
        elif CONTINUATION is None:
            _log("user-installed ddtrace not found, configuring application to use injection site-packages")

        current_platform = "manylinux2014" if _get_clib() == "gnu" else "musllinux_1_2"
        # Determine architecture
        current_arch = platform.machine()
        if current_arch == "x86_64":
            current_arch = "x86_64"
        elif current_arch in ["aarch64", "arm64"]:
            current_arch = "aarch64"
        else:
            current_arch = "x86_64"  # Default fallback
        _log("detected platform %s, architecture %s" % (current_platform, current_arch), level="debug")

        pkgs_path = os.path.join(SCRIPT_DIR, "ddtrace_pkgs")
        _log("ddtrace_pkgs path is %r" % pkgs_path, level="debug")
        if DEBUG_MODE and os.path.isdir(pkgs_path):
            _log("ddtrace_pkgs contents: %r" % os.listdir(pkgs_path), level="debug")

        abort = False
        incompatible_sysarg = get_first_incompatible_sysarg() if CONTINUATION is None else None
        if incompatible_sysarg is not None:
            _log("Found incompatible executable: %s." % incompatible_sysarg, level="debug")
            if not FORCE_INJECT:
                _log("Aborting dd-trace-py instrumentation.", level="debug")
                abort = True
                TELEMETRY_DATA.append(
                    create_count_metric(
                        "library_entrypoint.abort",
                        [
                            "reason:incompatible_executable",
                            "runtime_name:" + PYTHON_RUNTIME,
                            "runtime_version:" + PYTHON_VERSION,
                        ],
                    )
                )
                RESULT = "abort"
                RESULT_REASON = "Found incompatible executable: %s." % incompatible_sysarg
                RESULT_CLASS = "incompatible_runtime"
            else:
                _log(
                    "DD_INJECT_FORCE set to True, allowing unsupported executables and continuing.",
                    level="debug",
                )

        # check installed packages against allow list
        incompatible_packages = {}
        for package_name, package_version in INSTALLED_PACKAGES.items():
            # Only the bundled native package is usable, regardless of the installed distribution version.
            if package_name == "ddtrace-native":
                continue
            supported_version_spec = DDTRACE_REQUIREMENTS.get(package_name.lower(), Version((0,), ""))
            if not requirement_is_compatible(supported_version_spec, package_version):
                incompatible_packages[package_name] = package_version

        if incompatible_packages:
            _log("Found incompatible ddtrace dependencies: %s." % incompatible_packages, level="debug")
            dependency_incomp = True
            if not FORCE_INJECT:
                _log("Aborting dd-trace-py installation.", level="debug")
                abort = True

                for key, value in incompatible_packages.items():
                    TELEMETRY_DATA.append(
                        create_count_metric(
                            "library_entrypoint.abort",
                            [
                                "reason:incompatible_dependency",
                                "dependency:" + key,
                                "dependency_version:" + value,
                                "runtime_name:" + PYTHON_RUNTIME,
                                "runtime_version:" + PYTHON_VERSION,
                            ],
                        )
                    )

                RESULT = "abort"
                RESULT_REASON = "Found incompatible packages: %s." % incompatible_packages
                RESULT_CLASS = "incompatible_runtime"
            else:
                _log(
                    "DD_INJECT_FORCE set to True, allowing unsupported dependencies and continuing.",
                    level="debug",
                )
        if not runtime_version_is_supported(PYTHON_RUNTIME, PYTHON_VERSION):
            _log(
                "Found incompatible runtime: %s %s. Supported runtimes: %s"
                % (PYTHON_RUNTIME, PYTHON_VERSION, RUNTIMES_ALLOW_LIST),
                level="debug",
            )
            runtime_incomp = True
            if not FORCE_INJECT:
                _log("Aborting dd-trace-py instrumentation.", level="debug")
                abort = True

                TELEMETRY_DATA.append(
                    create_count_metric(
                        "library_entrypoint.abort.runtime",
                        [
                            "reason:incompatible_runtime",
                            "runtime_name:" + PYTHON_RUNTIME,
                            "runtime_version:" + PYTHON_VERSION,
                        ],
                    )
                )
                RESULT = "abort"
                RESULT_REASON = "Found incompatible runtime: %s %s. Supported runtimes: %s" % (
                    PYTHON_RUNTIME,
                    PYTHON_VERSION,
                    RUNTIMES_ALLOW_LIST,
                )
                RESULT_CLASS = "incompatible_runtime"
            else:
                _log(
                    "DD_INJECT_FORCE set to True, allowing unsupported runtimes and continuing.",
                    level="debug",
                )
        if abort:
            TELEMETRY_DATA.append(
                create_count_metric(
                    "library_entrypoint.abort",
                    [
                        "reason:" + RESULT_CLASS,
                        "runtime_name:" + PYTHON_RUNTIME,
                        "runtime_version:" + PYTHON_VERSION,
                    ],
                )
            )
            return

        # Try architecture-specific directory first (new format), fall back to platform-only (legacy)
        arch_site_pkgs_path = os.path.join(
            pkgs_path,
            "%s%s-%s-%s" % (SITE_PKGS_MARKER, ".".join(PYTHON_VERSION.split(".")[:2]), current_platform, current_arch),
        )
        legacy_site_pkgs_path = os.path.join(
            pkgs_path, "%s%s-%s" % (SITE_PKGS_MARKER, ".".join(PYTHON_VERSION.split(".")[:2]), current_platform)
        )

        if os.path.exists(arch_site_pkgs_path):
            site_pkgs_path = arch_site_pkgs_path
            _log("using architecture-specific site-packages path: %r" % site_pkgs_path, level="debug")
        elif os.path.exists(legacy_site_pkgs_path):
            site_pkgs_path = legacy_site_pkgs_path
            _log("using legacy site-packages path: %r" % site_pkgs_path, level="debug")
        else:
            site_pkgs_path = arch_site_pkgs_path  # Use new format for error reporting
        _log("site-packages path is %r" % site_pkgs_path, level="debug")
        path_error = None
        native_finder = None
        if not os.path.exists(site_pkgs_path):
            path_error = (
                "missing_" + site_pkgs_path,
                "ddtrace site-packages not found in %r, aborting" % site_pkgs_path,
                "error",
                "incorrect_installation",
            )
        else:
            # Load the helper only here so this entrypoint still parses on old runtimes.
            from _ddtrace_injection_native import check_native_dependency

            original_path = sys.path[:]
            if inherited_bundle is not None:
                CONTINUATION_PATHS.add(site_pkgs_path)
            if OVERRIDE_USER_DDTRACE:
                if inherited_bundle in sys.path:
                    sys.path.remove(inherited_bundle)
                sys.path.insert(0, site_pkgs_path)
            elif inherited_bundle in sys.path:
                # Keep the inherited slot before the target's site-packages, even
                # when the new interpreter needs a different bundle tree.
                sys.path[sys.path.index(inherited_bundle)] = site_pkgs_path
            elif inherited_bundle is not None:
                python_path_entries = {
                    os.path.abspath(entry) for entry in os.getenv("PYTHONPATH", "").split(os.pathsep)
                }
                index = max([i + 1 for i, entry in enumerate(sys.path) if entry in python_path_entries] or [0])
                sys.path.insert(index, site_pkgs_path)
            else:
                sys.path.append(site_pkgs_path)

            try:
                if inherited_bundle is not None and not OVERRIDE_USER_DDTRACE:
                    import importlib.util

                    spec = importlib.util.find_spec("ddtrace")
                    if spec and spec.origin != os.path.join(site_pkgs_path, "ddtrace", "__init__.py"):
                        path_error = (
                            "ddtrace_already_present",
                            "User-installed ddtrace found: %s, aborting site-packages injection" % spec.origin,
                            "abort",
                            "already_instrumented",
                        )
                if path_error is None:
                    native_finder, native_error = check_native_dependency(SCRIPT_DIR, site_pkgs_path)
                    if native_error is not None:
                        reason, message = native_error
                        if reason == "missing_native_dependency":
                            path_error = (reason, message, "error", "incorrect_installation")
                        else:
                            path_error = (reason, message, "abort", "incompatible_runtime")
            finally:
                if native_finder is None:
                    sys.path[:] = original_path

        if path_error is not None:
            reason, RESULT_REASON, RESULT, RESULT_CLASS = path_error
            _log("%s", RESULT_REASON, level="error")
            TELEMETRY_DATA.append(
                create_count_metric(
                    "library_entrypoint.abort",
                    ["reason:" + reason, "runtime_name:" + PYTHON_RUNTIME, "runtime_version:" + PYTHON_VERSION],
                )
            )
            return

        assert native_finder is not None
        _log("sys.path %s" % sys.path, level="debug")
        # Enable safe instrumentation and identify the instrumentation source before importing ddtrace.
        original_flags = [os.environ.get(key) for key, _ in INJECTION_FLAGS]
        _original_injection_flags.update(zip((key for key, _ in INJECTION_FLAGS), original_flags))
        for key, injected_value in INJECTION_FLAGS:
            os.environ[key] = injected_value
        try:
            # Keep the validated loaders through the actual import, when the
            # native parent package is present and finders could answer differently.
            sys.meta_path.insert(0, native_finder)
            try:
                import ddtrace  # noqa: F401
            finally:
                sys.meta_path.remove(native_finder)

        except BaseException as e:
            if CONTINUATION is None:
                os.environ["_DD_PY_SSI_INJECT"] = "0"
            _log("failed to load ddtrace module: %s" % e, level="error")
            TELEMETRY_DATA.append(
                create_count_metric(
                    "library_entrypoint.error", ["error_type:import_ddtrace_" + type(e).__name__.lower()]
                ),
            )
            RESULT = "error"
            RESULT_REASON = "Failed to load ddtrace module: %s" % e
            RESULT_CLASS = "internal_error"
            return
        else:
            try:
                # Make sure to remove this script's directory, and to add the ddtrace bootstrap directory to the path
                # DEV: We need to add the bootstrap directory to the path to ensure the logic to load any user custom
                # sitecustomize is preserved.
                if SCRIPT_DIR in sys.path:
                    sys.path.remove(SCRIPT_DIR)
                bootstrap_dir = os.path.join(os.path.abspath(os.path.dirname(ddtrace.__file__)), BOOTSTRAP_MARKER)
                if bootstrap_dir not in sys.path:
                    sys.path.insert(0, bootstrap_dir)
                    if CONTINUATION is not None:
                        CONTINUATION_PATHS.add(bootstrap_dir)

                import ddtrace.bootstrap.sitecustomize

                python_path = os.getenv("PYTHONPATH", "").split(os.pathsep)
                if inherited_bundle is None:
                    path_segments_indicating_removal = (
                        SCRIPT_DIR,
                        SITE_PKGS_MARKER,
                        os.path.join("ddtrace", BOOTSTRAP_MARKER),
                    )
                    python_path = [
                        entry
                        for entry in python_path
                        if not any(path in entry for path in path_segments_indicating_removal)
                    ]
                else:
                    python_path = [
                        entry for entry in python_path if entry != SCRIPT_DIR and entry not in CONTINUATION_PATHS
                    ]
                # SSI remains the first entrypoint so it can check the child
                # after .pth processing. Preserve the bundle's old precedence.
                if OVERRIDE_USER_DDTRACE:
                    python_path.insert(0, site_pkgs_path)
                else:
                    python_path.append(site_pkgs_path)
                os.environ["PYTHONPATH"] = os.pathsep.join([SCRIPT_DIR] + python_path)
                os.environ[CONTINUATION_ENV] = json.dumps((original_flags, site_pkgs_path))

                _log("successfully configured ddtrace package, python path is %r" % os.environ["PYTHONPATH"])
                if CONTINUATION is None:
                    TELEMETRY_DATA.append(
                        create_count_metric(
                            "library_entrypoint.complete",
                            [
                                "injection_forced:" + str(runtime_incomp or dependency_incomp).lower(),
                            ],
                        ),
                    )
                RESULT = "success"
                RESULT_REASON = "Successfully configured ddtrace package"
                RESULT_CLASS = "success" if not (runtime_incomp or dependency_incomp) else "success_forced"
            except Exception as e:
                TELEMETRY_DATA.append(
                    create_count_metric(
                        "library_entrypoint.error", ["error_type:init_ddtrace_" + type(e).__name__.lower()]
                    ),
                )
                RESULT = "error"
                RESULT_REASON = "Failed to load ddtrace.bootstrap.sitecustomize: %s" % e
                RESULT_CLASS = "internal_error"
                _log("failed to load ddtrace.bootstrap.sitecustomize: %s" % e, level="error")
                return
    else:
        module_origin = spec.origin if spec else None
        _log("user-installed ddtrace found: %s, aborting site-packages injection" % module_origin, level="warning")
        TELEMETRY_DATA.append(
            create_count_metric(
                "library_entrypoint.abort",
                [
                    "reason:ddtrace_already_present",
                    "runtime_name:" + PYTHON_RUNTIME,
                    "runtime_version:" + PYTHON_VERSION,
                ],
            )
        )
        RESULT = "abort"
        RESULT_REASON = "User-installed ddtrace found: %s, aborting site-packages injection" % module_origin
        RESULT_CLASS = "already_instrumented"


try:
    try:
        _inject()
    except Exception as e:
        TELEMETRY_DATA.append(
            create_count_metric("library_entrypoint.error", ["error_type:main_" + type(e).__name__.lower()])
        )
    finally:
        if CONTINUATION_PATHS and RESULT != "success":
            for key, injected_value in INJECTION_FLAGS:
                if key in _original_injection_flags and os.environ.get(key) == injected_value:
                    original = _original_injection_flags[key]
                    if original is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = original
            sys.path[:] = [entry for entry in sys.path if entry not in CONTINUATION_PATHS]
            if os.environ.get("PYTHONPATH"):
                python_path = [
                    entry
                    for entry in os.environ["PYTHONPATH"].split(os.pathsep)
                    if entry != SCRIPT_DIR and entry not in CONTINUATION_PATHS
                ]
                # CPython treats an empty PYTHONPATH as unset, not as the current directory.
                os.environ["PYTHONPATH"] = os.curdir if python_path == [""] else os.pathsep.join(python_path)
            os.environ.pop(CONTINUATION_ENV, None)
        if TELEMETRY_DATA:
            payload = gen_telemetry_payload(TELEMETRY_DATA, DDTRACE_VERSION)
            send_telemetry(payload)
except Exception:
    pass  # absolutely never allow exceptions to propagate to the app


# A descendant used to enter through ddtrace's bootstrap, which chains to the
# user's sitecustomize. Preserve that handoff when SSI rejects its own bootstrap.
if CONTINUATION is not None and RESULT != "success":
    if SCRIPT_DIR in sys.path:
        sys.path.remove(SCRIPT_DIR)
    injection_sitecustomize = sys.modules.pop("sitecustomize", None)
    try:
        __import__("sitecustomize")
    except ImportError:
        if injection_sitecustomize is not None:
            sys.modules["sitecustomize"] = injection_sitecustomize
