import atexit
import contextlib
from dataclasses import dataclass
import hashlib
import io
from itertools import chain
import json
import os
import platform
import random
import re
import shlex
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import time
import typing as t
import warnings

from setuptools_rust import Binding
from setuptools_rust import RustExtension
from setuptools_rust import build_rust

import cmake


from setuptools import Distribution, Extension, find_packages, setup  # isort: skip
from setuptools.command.build_ext import build_ext  # isort: skip
from setuptools.command.build_py import build_py as BuildPyCommand  # isort: skip
from pathlib import Path  # isort: skip
from distutils.command.clean import clean as CleanCommand  # isort: skip
from distutils.dep_util import newer_group  # isort: skip
from distutils.util import get_platform  # isort: skip


try:
    # ORDER MATTERS
    # Import this after setuptools or it will fail
    # NB: Cython ships py.typed but unannotated defs, so calls to cythonize and
    # CythonExtension below carry type: ignore[no-untyped-call].
    from Cython.Build import cythonize
    from Cython.Distutils.extension import Extension as CythonExtension
except ImportError:
    raise ImportError(
        "Failed to import Cython modules. This can happen under versions of pip older than 18 that don't "
        "support installing build requirements during setup. If you're using pip, make sure it's a "
        "version >=18.\nSee the quickstart documentation for more information:\n"
        "https://ddtrace.readthedocs.io/en/stable/installation_quickstart.html"
    )

from functools import wraps
from urllib.error import HTTPError
from urllib.error import URLError
from urllib.request import urlretrieve


HERE = Path(__file__).resolve().parent

CURRENT_OS = platform.system()

# What's meant by each build mode is similar to that from CMake, except that
# non-CMake extensions are by default built with debug symbols. And we build
# with Release by default for Windows.
# Released wheels on Linux and macOS are stripped of debug symbols. We use
# scripts/extract_debug_symbols.py to extract the debug symbols from the wheels.
# C/C++ and Cython extensions built with setuptools.Extension, and
# Cython.Distutils.Extension by default inherits CFLAGS from the Python
# interpreter, and it usually has -O3 -g. So they're built with debug symbols
# by default.
# RustExtension src/native has two build profiles, release and debug, and only
# DD_COMPILE_MODE=Debug will build with debug profile, and rest will build with
# release profile, which also has debug symbols by default.
# And when MinSizeRel or Release is used, we strip the debug symbols from the
# wheels, see try_strip_symbols() below.
COMPILE_MODE = "Release" if CURRENT_OS == "Windows" else "RelWithDebInfo"
if "DD_COMPILE_DEBUG" in os.environ:
    warnings.warn(
        "The DD_COMPILE_DEBUG environment variable is deprecated and will be deleted, "
        "use DD_COMPILE_MODE=Debug|Release|RelWithDebInfo|MinSizeRel.",
    )
    COMPILE_MODE = "Debug"
else:
    COMPILE_MODE = os.environ.get("DD_COMPILE_MODE", COMPILE_MODE)

FAST_BUILD = os.getenv("DD_FAST_BUILD", "false").lower() in ("1", "yes", "on", "true")
if FAST_BUILD:
    print("WARNING: DD_FAST_BUILD is enabled, some optimizations will be disabled")
else:
    print("INFO: DD_FAST_BUILD not enabled")

if FAST_BUILD:
    os.environ["DD_COMPILE_ABSEIL"] = "0"
    # Trade binary size for compilation speed in dev environments by disabling
    # LTO and increasing codegen parallelism. Never used for release wheels.
    os.environ.setdefault("CARGO_PROFILE_RELEASE_LTO", "off")
    os.environ.setdefault("CARGO_PROFILE_RELEASE_CODEGEN_UNITS", "16")
    os.environ.setdefault("CARGO_PROFILE_RELEASE_OPT_LEVEL", "2")

SCCACHE_COMPILE = os.getenv("DD_USE_SCCACHE", "0").lower() in ("1", "yes", "on", "true")

# Default CMAKE_BUILD_PARALLEL_LEVEL to the number of CPUs so that cmake
# builds use all available cores instead of a single thread.
# process_cpu_count (3.13+) respects cgroup limits in containers;
# fall back to cpu_count on older Pythons.
_cpu_count = getattr(os, "process_cpu_count", os.cpu_count)() or 1
if "CMAKE_BUILD_PARALLEL_LEVEL" not in os.environ:
    os.environ["CMAKE_BUILD_PARALLEL_LEVEL"] = str(_cpu_count)

# Retry configuration for downloads (handles GitHub failures like 429 and 5xx)
DOWNLOAD_MAX_RETRIES = int(os.getenv("DD_DOWNLOAD_MAX_RETRIES", "10"))
DOWNLOAD_INITIAL_DELAY = float(os.getenv("DD_DOWNLOAD_INITIAL_DELAY", "1.0"))
DOWNLOAD_MAX_DELAY = float(os.getenv("DD_DOWNLOAD_MAX_DELAY", "120"))

IS_PYSTON = hasattr(sys, "pyston_version_info")
IS_EDITABLE = False  # Set to True if the package is being installed in editable mode

NATIVE_CRATE = HERE / "src" / "native"
# Standalone cdylib wrapper around libdatadog's published `libdd-profiling-heap-gotter`
# crate (crates.io). Built out-of-band (opt-in) from the tagged `src/native` build.
# TODO: Integrate into the `src/native` workspace as a Cargo feature flag (e.g.
# `[features] heap-gotter = [...]`) rather than maintaining a standalone crate and
# separate build step. This would let the heap-gotter follow the same compile, link,
# strip, and packaging path as the other profiling native artifacts.
NATIVE_HEAP_GOTTER_CRATE: Path = HERE / "src" / "native_heap_gotter"
DDTRACE_DIR = HERE / "ddtrace"
LIBDDWAF_DOWNLOAD_DIR = DDTRACE_DIR / "appsec" / "_ddwaf" / "libddwaf"
IAST_DIR = DDTRACE_DIR / "appsec" / "_iast" / "_taint_tracking"
DDUP_DIR = DDTRACE_DIR / "internal" / "datadog" / "profiling" / "ddup"
STACK_DIR = DDTRACE_DIR / "internal" / "datadog" / "profiling" / "stack"
VENDOR_DIR = DDTRACE_DIR / "vendor"
# Windows CI overrides this to keep lock-prone Rust DLLs out of the
# Git checkout.
CARGO_TARGET_DIR = Path(
    os.getenv(
        "_DD_NATIVE_CARGO_TARGET_DIR",
        NATIVE_CRATE.absolute() / f"target{sys.version_info.major}.{sys.version_info.minor}",
    )
).absolute()
DD_CARGO_ARGS = shlex.split(os.getenv("DD_CARGO_ARGS", ""))

if sys.platform == "win32":
    # The native module uses CPython APIs which PyO3's raw-dylib mode does not declare.
    os.environ.setdefault("PYO3_USE_RAW_DYLIB", "0")


def _env_truthy(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).lower() in ("1", "yes", "on", "true")


def is_musl_libc() -> bool:
    """Whether the current interpreter is a musl (Alpine / musllinux) build."""
    return any(
        "musl" in (sysconfig.get_config_var(k) or "")
        for k in ("SOABI", "EXT_SUFFIX", "BUILD_GNU_TYPE", "HOST_GNU_TYPE", "MULTIARCH")
    )


# Opt-in build of the native heap-gotter cdylib.
# Off by default so normal builds don't pay the extra cargo fetch/compile and
# mainline wheels don't ship the artifact until it GA's.
# Same env var as runtime arming (ProfilingConfigNativeHeap.enabled); setup.py
# reads it via os.getenv during the package build, independent of DDConfig.
# Musl is always a no-op even when the env is set (see is_musl_libc).
if _env_truthy("DD_PROFILING_NATIVE_HEAP_ENABLED") and is_musl_libc():
    print(
        "WARNING: DD_PROFILING_NATIVE_HEAP_ENABLED is set but the native heap-gotter "
        "cdylib is only built on manylinux (glibc); skipping on musllinux."
    )
BUILD_NATIVE_HEAP_GOTTER: bool = _env_truthy("DD_PROFILING_NATIVE_HEAP_ENABLED") and not is_musl_libc()
BUILD_PROFILING_NATIVE_TESTS: bool = _env_truthy("DD_PROFILING_NATIVE_TESTS")
# Keep the staged cdylib unstripped when building with the upstream test-support
# feature (hook-hit counter for e2e / integration tests).
BUILD_NATIVE_HEAP_GOTTER_TEST_SUPPORT = _env_truthy("DD_PROFILING_NATIVE_HEAP_TEST_SUPPORT")

CURRENT_OS = platform.system()
SERVERLESS_BUILD = os.getenv("DD_SERVERLESS_BUILD", "0").lower() in ("1", "yes", "on", "true")
WHEEL_FLAVOR = "-serverless" if SERVERLESS_BUILD else ""

LIBDDWAF_VERSION = "2.2.1"
LIBDDWAF_CHECKSUMS = {
    "libddwaf-2.2.1-aarch64-linux-musl.tar.gz": "57bacbb8d8d7b8c6c71f33b79251f6ec7086c06bd9cce2b6b9fb533fb49a067e",
    "libddwaf-2.2.1-x86_64-linux-musl.tar.gz": "d3de83f3f0f4e5d3b87af1902626325ae4e60b585e6783bd41812e8194121f79",
    "libddwaf-2.2.1-darwin-arm64.tar.gz": "39cee2e4336bd0a527e985e480cb2951ead7a68ede492a99cfd5f14bd891a1dc",
    "libddwaf-2.2.1-darwin-x86_64.tar.gz": "992bed71f2b4405f09eeb8d96b30d5e9a9b864857fb621ae0ed30d8c0c9201f4",
    "libddwaf-2.2.1-windows-arm64.tar.gz": "ea50eca8a3370126b67030593d1f05bbe4fe0d9c3da26083a386b24682ed7ead",
    "libddwaf-2.2.1-windows-win32.tar.gz": "b2042c3d5fd519eec20ff589827ca44c10632ad241025c6b7169ace7d02210de",
    "libddwaf-2.2.1-windows-x64.tar.gz": "f7514387c2a3561a056bfd95c8ae40ff6633ee1f4b572adfc1748f298716fd18",
}

# DEV: update this accordingly when src/native upgrades libdatadog dependency.
# libdatadog requires rust 1.91.1.
RUST_MINIMUM_VERSION = "1.91.1"


SCCACHE_START_MAX_ATTEMPTS = 3
SCCACHE_START_TIMEOUT = 60


def start_sccache_server(sccache_path: Path) -> bool:
    """
    Start the sccache server up front and report whether it is usable.

    The server health-checks the storage backend (S3 in CI) when it starts, and SCCACHE_IGNORE_SERVER_IO_ERROR does
    not cover that check. Without this, a transient backend error fails the first compile instead of just the cache.

    --dist-status rather than --start-server or --show-stats: it connects to a running server or starts one, and exits
    nonzero if the storage check fails, as the first compile would. --start-server exits nonzero with "Address in use"
    when a server is already running, and --show-stats exits 0 with default stats even when no server can start.
    """
    for attempt in range(1, SCCACHE_START_MAX_ATTEMPTS + 1):
        started = time.monotonic()
        print(
            "INFO: sccache server check (attempt %d/%d)" % (attempt, SCCACHE_START_MAX_ATTEMPTS),
            file=sys.stderr,
            flush=True,
        )
        try:
            subprocess.run(
                [str(sccache_path), "--dist-status"],
                check=True,
                capture_output=True,
                text=True,
                timeout=SCCACHE_START_TIMEOUT,
            )
            print("INFO: sccache server ready after %.1fs" % (time.monotonic() - started), file=sys.stderr, flush=True)
            return True
        except (subprocess.SubprocessError, OSError) as e:
            # sccache reports why it failed on stderr, not in the exception text
            reason = (getattr(e, "stderr", None) or "").strip() or e
            if isinstance(reason, bytes):
                reason = reason.decode(errors="replace")
            print(
                "WARNING: sccache server unavailable (attempt %d/%d) after %.1fs: %s"
                % (attempt, SCCACHE_START_MAX_ATTEMPTS, time.monotonic() - started, reason),
                file=sys.stderr,
                flush=True,
            )
            if attempt < SCCACHE_START_MAX_ATTEMPTS:
                time.sleep(2**attempt)
    return False


def interpose_sccache() -> None:
    """
    Injects sccache into the relevant build commands if it's allowed and we think it'll work
    """
    # Hashing extensions never invokes a compiler and must not wait for the cache server.
    if not SCCACHE_COMPILE or "ext_hashes" in sys.argv[1:]:
        return

    # Check for sccache.  We don't do multi-step failover (e.g., if the path is set, but the binary is invalid)
    # Honor both SCCACHE_PATH and SCCACHE env vars for compatibility with docs
    _sccache_path = os.getenv("SCCACHE_PATH") or os.getenv("SCCACHE") or shutil.which("sccache")
    if _sccache_path is None:
        print("WARNING: sccache not found in SCCACHE_PATH, SCCACHE, or PATH, skipping sccache interposition")
        return
    sccache_path = Path(_sccache_path)
    if sccache_path.is_file() and os.access(sccache_path, os.X_OK):
        if not start_sccache_server(sccache_path):
            print("WARNING: sccache server did not start, building without sccache", file=sys.stderr, flush=True)
            return
        # Both the cmake and rust toolchains allow the caller to interpose sccache into the compiler commands, but this
        # misses calls from native extension builds.  So we do the normal Rust thing, but modify CC and CXX to point to
        # a wrapper
        os.environ["DD_SCCACHE_PATH"] = str(sccache_path.resolve())
        os.environ["RUSTC_WRAPPER"] = str(sccache_path.resolve())
        cc_path = next(
            (shutil.which(cmd) for cmd in [os.getenv("CC", ""), "cc", "gcc", "clang"] if shutil.which(cmd)), None
        )
        if cc_path:
            os.environ["DD_CC_OLD"] = cc_path
            os.environ["CC"] = str(sccache_path) + " " + str(cc_path)

        cxx_path = next(
            (shutil.which(cmd) for cmd in [os.getenv("CXX", ""), "c++", "g++", "clang++"] if shutil.which(cmd)), None
        )
        if cxx_path:
            os.environ["DD_CXX_OLD"] = cxx_path
            os.environ["CXX"] = str(sccache_path) + " " + str(cxx_path)


def retry_download(
    max_attempts: int = DOWNLOAD_MAX_RETRIES,
    initial_delay: float = DOWNLOAD_INITIAL_DELAY,
    max_delay: float = DOWNLOAD_MAX_DELAY,
    backoff_factor: float = 1.618,
) -> t.Callable[[t.Callable[..., t.Any]], t.Callable[..., t.Any]]:
    """
    Decorator to retry downloads with exponential backoff.
    Handles HTTP 429 and server errors, network errors from GitHub, and cargo install failures.
    Retriable errors: HTTP 429, 500, 502, 503, 504, network timeouts, and subprocess errors.
    """

    def decorator(func: t.Callable[..., t.Any]) -> t.Callable[..., t.Any]:
        @wraps(func)
        def wrapper(*args: t.Any, **kwargs: t.Any) -> t.Any:
            for attempt in range(max_attempts):
                try:
                    return func(*args, **kwargs)
                except (HTTPError, URLError, TimeoutError, OSError, subprocess.CalledProcessError) as e:
                    # Check if it's a retriable error
                    is_retriable = False
                    error_code: t.Optional[str] = None
                    if isinstance(e, HTTPError):
                        # Retry on 429 (rate limit) and transient server errors
                        is_retriable = e.code in (429, 500, 502, 503, 504)
                        error_code = f"HTTP {e.code}"
                    elif isinstance(e, (URLError, TimeoutError)):
                        # Retry on network errors and timeouts
                        is_retriable = True
                        error_code = type(e).__name__
                    elif isinstance(e, OSError):
                        # Retry on connection errors
                        is_retriable = True
                        error_code = type(e).__name__
                    elif isinstance(e, subprocess.CalledProcessError):
                        # Retry on subprocess errors (e.g., cargo install network failures)
                        # These often indicate temporary network issues
                        is_retriable = True
                        error_code = f"subprocess exit code {e.returncode}"

                    if not is_retriable:
                        print(f"ERROR: Operation failed (non-retriable {error_code}): {e}")
                        raise

                    if attempt == max_attempts - 1:
                        print(f"ERROR: Operation failed after {max_attempts} attempts (last error: {error_code})")
                        raise

                    # Calculate delay with jitter
                    delay = min(initial_delay * (backoff_factor**attempt), max_delay)
                    jitter = random.uniform(0, delay * 0.1)
                    total_delay = delay + jitter

                    print(f"WARNING: Operation failed (attempt {attempt + 1}/{max_attempts}): {error_code} - {e}")
                    print(f"  Retrying in {total_delay:.1f} seconds...")
                    time.sleep(total_delay)

            return func(*args, **kwargs)

        return wrapper

    return decorator


def checksum_mismatch(data: bytes, expected_checksum: str, source: t.Union[Path, str]) -> t.Optional[str]:
    actual_checksum = hashlib.sha256(data).hexdigest()
    if actual_checksum == expected_checksum:
        return None
    return "Checksum mismatch for %s: expected %s, got %s" % (source, expected_checksum, actual_checksum)


def is_64_bit_python() -> bool:
    return sys.maxsize > (1 << 32)


rust_features = ["stats"]
if CURRENT_OS in ("Linux", "Darwin") and is_64_bit_python() and sys.version_info < (3, 16):
    rust_features.append("profiling")
    if not SERVERLESS_BUILD:
        rust_features.append("crashtracker")
if not SERVERLESS_BUILD:
    rust_features.append("ffe")


class PatchedDistribution(Distribution):
    def __init__(self, attrs: t.Optional[dict[str, t.Any]] = None) -> None:
        super().__init__(attrs)
        # Tell ext_hashes about your manually-built Rust artifact

        rust_env = os.environ.copy()
        rust_env["CARGO_TARGET_DIR"] = str(CARGO_TARGET_DIR)
        self.rust_extensions = [
            RustExtension(
                # The Python import path of your extension:
                "ddtrace.internal.native._native",
                # Path to your Cargo.toml so setuptools-rust can infer names
                path=str(Path(__file__).parent / "src" / "native" / "Cargo.toml"),
                py_limited_api="auto",
                binding=Binding.PyO3,
                debug=COMPILE_MODE.lower() == "debug",
                features=rust_features,
                env=rust_env,
                args=DD_CARGO_ARGS,
            )
        ]


class ExtensionHashes(build_ext):
    def run(self) -> None:
        try:
            dist = self.distribution
            for ext in chain(dist.ext_modules, getattr(dist, "rust_extensions", [])):
                if isinstance(ext, CMakeExtension):
                    sources = ext.get_sources()
                elif isinstance(ext, RustExtension):
                    source_path = Path(ext.path).parent
                    sources = [
                        _
                        for _ in source_path.glob("**/*")
                        if _.is_file()
                        and _.relative_to(source_path).parts[0]
                        != f"target{sys.version_info.major}.{sys.version_info.minor}"
                    ]
                else:
                    # Hash the explicit .pyx sources plus all .pxd files found
                    # under ddtrace/.  .pxd files act like C headers — a change
                    # in any of them can affect compiled output for any Cython
                    # extension that imports it.
                    sources = [Path(_) for _ in ext.sources]
                    # cythonize() lists the C headers a .pyx includes in ext.depends. Their
                    # contents never reach the generated .c, so hash them directly.
                    sources.extend(Path(_) for _ in ext.depends)
                    sources.extend(p for p in (HERE / "ddtrace").glob("**/*.pxd") if p.is_file())

                sources_hash = hashlib.sha256()
                # DEV: Make sure to include the rust features since changing them changes what gets built
                for feature in rust_features:
                    sources_hash.update(feature.encode())
                for source in sorted(sources):
                    sources_hash.update(source.read_bytes())
                hash_digest = sources_hash.hexdigest()

                entries: list[tuple[str, str, str]] = []
                entries.append((ext.name, hash_digest, str(Path(self.get_ext_fullpath(ext.name)))))

                # For profiling, these CXX bridge artifacts are generated by the Rust extension
                # and they are used to build dd_wrapper shared library. We need
                # to persist in the extension hash cache so that we can handle
                # the case where Rust extension is not rebuilt but the dd_wrapper
                # needs to be rebuilt when its sources changed.
                if isinstance(ext, RustExtension) and "profiling" in ext.features:
                    for generated in [
                        CARGO_TARGET_DIR / "include" / "datadog" / "profiling.hpp",
                        CARGO_TARGET_DIR / "include" / "libdd-profiling" / "src" / "cxx.rs.h",
                        CARGO_TARGET_DIR / "include" / "rust" / "cxx.h",
                        CARGO_TARGET_DIR / "cxxbridge" / "sources" / "libdd-profiling" / "src" / "cxx.rs.cc",
                        CARGO_TARGET_DIR / "cxxbridge" / "lib" / "libcxxbridge1.a",
                    ]:
                        entries.append((ext.name, hash_digest, str(generated)))

                # Include any dependencies that might have been built alongside
                # the extension.
                if isinstance(ext, CMakeExtension):
                    entries.extend(
                        (f"{ext.name}-{dependency.name}", hash_digest, str(dependency) + "*")
                        for dependency in ext.dependencies
                    )

                for entry in entries:
                    print("#EXTHASH:", entry)

            # Emit shared dependency metadata so ext_cache.py can cache and
            # restore install trees without any per-dependency special-casing.
            for dep in SHARED_DEPS:
                print("#SHAREDEPINFO:", (dep.name, dep.config_hash(), str(dep.install_dir)))

        except Exception as e:
            print("WARNING: Failed to compute extension hashes: %s" % e)
            raise e


class CustomBuildRust(build_rust):  # type: ignore[misc]  # setuptools_rust has no stubs
    """Custom build_rust command that copies generated CXX bridge artifacts."""

    def initialize_options(self) -> None:
        super().initialize_options()

    def copy_profiling_cxx_bridge(self) -> None:
        """Copy libdd-profiling CXX bridge artifacts to stable paths for CMake."""

        def newest_build_outputs(package: str, out_path: str) -> list[Path]:
            # Cargo puts build script output in build/<package>-<hash>/out, or in
            # build/<package>/<hash>/out with the newer build-dir layout.
            matches = [
                *CARGO_TARGET_DIR.glob(f"*/build/{package}-*/out/{out_path}"),
                *CARGO_TARGET_DIR.glob(f"*/build/{package}/*/out/{out_path}"),
            ]
            return sorted(matches, key=lambda path: path.stat().st_mtime, reverse=True)

        source_headers = newest_build_outputs("libdd-profiling", "cxxbridge/include/libdd-profiling/src/cxx.rs.h")
        source_files = newest_build_outputs("libdd-profiling", "cxxbridge/sources/libdd-profiling/src/cxx.rs.cc")
        support_libraries = newest_build_outputs("cxx", "libcxxbridge1.a")

        if not source_headers:
            raise RuntimeError("Unable to find generated libdd-profiling CXX bridge header")
        if not source_files:
            raise RuntimeError("Unable to find generated libdd-profiling CXX bridge source")
        if not support_libraries:
            raise RuntimeError("Unable to find generated CXX bridge support library")

        cxxbridge_out = source_headers[0].parents[3]
        include_src = cxxbridge_out / "include"
        include_dst = CARGO_TARGET_DIR / "include"
        include_dst.mkdir(parents=True, exist_ok=True)
        for item in include_src.iterdir():
            destination = include_dst / item.name
            if item.is_dir():
                shutil.copytree(item, destination, dirs_exist_ok=True)
            else:
                shutil.copy2(item, destination)

        source_src = source_files[0]
        source_dst = CARGO_TARGET_DIR / "cxxbridge" / "sources" / "libdd-profiling" / "src" / "cxx.rs.cc"
        source_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_src, source_dst)

        support_library_dst = CARGO_TARGET_DIR / "cxxbridge" / "lib" / "libcxxbridge1.a"
        support_library_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(support_libraries[0], support_library_dst)

    def run(self) -> None:
        """Run the build process with additional post-processing."""

        has_profiling_feature = False
        for ext in self.distribution.rust_extensions:
            if ext.features and "profiling" in ext.features:
                has_profiling_feature = True
                break

        if IS_EDITABLE or getattr(self, "inplace", False):
            self.inplace = True

        super().run()

        # Check if profiling is enabled and copy generated CXX bridge artifacts.
        if has_profiling_feature:
            self.copy_profiling_cxx_bridge()


class LibraryDownload:
    CACHE_DIR = Path(os.getenv("DD_SETUP_CACHE_DIR", HERE / ".download_cache"))
    USE_CACHE = os.getenv("DD_SETUP_CACHE_DOWNLOADS", "1").lower() in ("1", "yes", "on", "true")

    name: t.Optional[str] = None
    download_dir: Path = Path.cwd()
    version: t.Optional[str] = None
    url_root: t.Optional[str] = None
    available_releases: dict[str, list[str]] = {}
    expected_checksums: dict[str, str] = {}
    translate_suffix: dict[str, tuple[str, ...]] = {}

    @classmethod
    def download_artifacts(cls) -> None:
        suffixes = cls.translate_suffix[CURRENT_OS]
        download_dir = Path(cls.download_dir)
        download_dir.mkdir(parents=True, exist_ok=True)  # No need to check if it exists

        # If the version has changed since the last download, wipe and re-fetch.
        # This ensures version bumps are picked up even in incremental builds where
        # CleanLibraries.remove_artifacts() is skipped.
        version_sentinel = download_dir / ".version"
        if cls.version and version_sentinel.exists() and version_sentinel.read_text().strip() != cls.version:
            shutil.rmtree(download_dir)
            download_dir.mkdir(parents=True, exist_ok=True)

        for arch in cls.available_releases[CURRENT_OS]:
            if CURRENT_OS == "Linux" and not get_platform().endswith(arch):
                # We cannot include the dynamic libraries for other architectures here.
                continue
            elif CURRENT_OS == "Darwin":
                # Detect build type for macos:
                # https://github.com/pypa/cibuildwheel/blob/main/cibuildwheel/macos.py#L250
                target_platform = os.getenv("PLAT")
                # Darwin Universal2 should bundle both architectures
                if target_platform and not target_platform.endswith(("universal2", arch)):
                    continue
            elif CURRENT_OS == "Windows":
                if arch == "win32" and is_64_bit_python():
                    continue  # Skip 32-bit builds on 64-bit Python
                elif arch in ["x64", "arm64"] and not is_64_bit_python():
                    continue  # Skip 64-bit builds on 32-bit Python
                elif arch == "arm64" and platform.machine().lower() not in ["arm64", "aarch64"]:
                    continue  # Skip ARM64 builds on non-ARM64 machines
                elif arch == "x64" and platform.machine().lower() not in ["amd64", "x86_64"]:
                    continue  # Skip x64 builds on non-x64 machines

            arch_dir = download_dir / arch

            archive_dir = cls.get_package_name(arch, CURRENT_OS)
            archive_name = cls.get_archive_name(arch, CURRENT_OS)
            expected_checksum = cls.expected_checksums.get(archive_name)
            if expected_checksum is None:
                raise RuntimeError("No pinned checksum for %s, see docs/build_system.rst" % archive_name)

            # A source checkout can be shared between host and container builds.
            # Only the library for this OS/architecture makes an existing directory complete.
            lib_dir = arch_dir / "lib"
            extracted_from = arch_dir / f"{archive_name}.sha256"
            if (
                extracted_from.is_file()
                and extracted_from.read_text() == expected_checksum
                and all((lib_dir / f"lib{cls.name}{suffix}").is_file() for suffix in suffixes)
            ):
                continue

            download_address = "%s/%s/%s" % (
                cls.url_root,
                cls.version,
                archive_name,
            )

            download_dest = cls.CACHE_DIR / archive_name if cls.USE_CACHE else Path(archive_name)
            if cls.USE_CACHE and not cls.CACHE_DIR.exists():
                cls.CACHE_DIR.mkdir(parents=True)

            archive = None
            if cls.USE_CACHE and download_dest.exists():
                archive = download_dest.read_bytes()
                mismatch = checksum_mismatch(archive, expected_checksum, download_dest)
                if mismatch:
                    print(f"WARNING: Discarding the cached archive. {mismatch}")
                    archive = None
                else:
                    print(f"Using cached {download_dest}")

            if archive is None:
                print(f"Downloading {archive_name} to {download_dest}")
                start_ns = time.time_ns()

                # Create retry-wrapped download function
                @retry_download()
                def download_file(url: str, dest: str) -> t.Any:
                    """Download file with automatic retry on transient errors."""
                    return urlretrieve(url, str(dest))

                fd, partial_dest = tempfile.mkstemp(prefix=f"{archive_name}.", suffix=".part", dir=download_dest.parent)
                os.close(fd)
                try:
                    download_file(download_address, partial_dest)
                    archive = Path(partial_dest).read_bytes()
                    mismatch = checksum_mismatch(archive, expected_checksum, download_address)
                    if mismatch:
                        raise RuntimeError(mismatch)
                    if cls.USE_CACHE:
                        os.replace(partial_dest, download_dest)
                finally:
                    with contextlib.suppress(OSError):
                        os.unlink(partial_dest)

                DebugMetadata.download_times[archive_name] = time.time_ns() - start_ns

            # Open the tarfile first to get the files needed.
            # This could be solved with "r:gz" mode, that allows random access
            # but that approach does not work on Windows
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r|gz", errorlevel=2) as tar:
                dynfiles = [c for c in tar.getmembers() if c.name.endswith(suffixes)]

            with tarfile.open(fileobj=io.BytesIO(archive), mode="r|gz", errorlevel=2) as tar:
                tar.extractall(members=dynfiles, path=HERE)

            extracted_dir = Path(HERE / archive_dir)
            if arch_dir.exists():
                # A host and container can use the same architecture name with different library suffixes.
                shutil.copytree(extracted_dir, arch_dir, dirs_exist_ok=True)
                shutil.rmtree(extracted_dir)
            else:
                extracted_dir.rename(arch_dir)

            # Rename <name>.xxx to lib<name>.xxx so the filename is the same for every OS
            lib_dir = arch_dir / "lib"
            for suffix in suffixes:
                original_file = lib_dir / f"{cls.name}{suffix}"
                if original_file.exists():
                    renamed_file = lib_dir / f"lib{cls.name}{suffix}"
                    original_file.replace(renamed_file)

            extracted_from.write_text(expected_checksum)

        # Record the version so future incremental runs can detect bumps.
        if cls.version:
            (download_dir / ".version").write_text(cls.version)

    @classmethod
    def run(cls) -> None:
        cls.download_artifacts()

    @classmethod
    def get_package_name(cls, arch: str, os: str) -> str:
        raise NotImplementedError()

    @classmethod
    def get_archive_name(cls, arch: str, os: str) -> str:
        return cls.get_package_name(arch, os) + ".tar.gz"


class LibDDWafDownload(LibraryDownload):
    name = "ddwaf"
    download_dir = LIBDDWAF_DOWNLOAD_DIR
    version = LIBDDWAF_VERSION
    url_root = "https://github.com/DataDog/libddwaf/releases/download"
    expected_checksums = LIBDDWAF_CHECKSUMS
    available_releases = {
        "Windows": ["arm64", "win32", "x64"],
        "Darwin": ["arm64", "x86_64"],
        "Linux": ["aarch64", "x86_64"],
    }
    translate_suffix = {"Windows": (".dll",), "Darwin": (".dylib",), "Linux": (".so",)}

    @classmethod
    def get_package_name(cls, arch: str, os: str) -> str:
        archive_dir = "lib%s-%s-%s-%s" % (cls.name, cls.version, os.lower(), arch)
        return archive_dir

    @classmethod
    def get_archive_name(cls, arch: str, os: str) -> str:
        os_name = os.lower()
        if os_name == "linux":
            archive_dir = "lib%s-%s-%s-linux-musl.tar.gz" % (cls.name, cls.version, arch)
        else:
            archive_dir = "lib%s-%s-%s-%s.tar.gz" % (cls.name, cls.version, os_name, arch)
        return archive_dir


# Source/build file extensions that should never appear in a binary wheel.
# These live alongside .py files in package dirs but are only needed for compiling.
_WHEEL_EXCLUDED_EXTENSIONS = frozenset(
    [
        # C/C++ source and headers (compiled into .so extensions)
        ".c",
        ".h",
        ".cpp",
        ".cc",
        ".hpp",
        # Cython source (compiled into .so extensions; .pxd kept for sdist only)
        ".pyx",
        ".pxd",
        # Build system files
        ".cmake",
        ".sh",
        # Developer tooling
        ".plantuml",
        ".supp",
        # ELF debug symbol sidecars (extracted by setup.py / extract_debug_symbols.py)
        ".debug",
    ]
)


class LibraryDownloader(BuildPyCommand):
    # Opt out of bundling libddwaf, for distribution packagers that must build
    # from source and package libddwaf separately. See docs/build_system.rst.
    user_options = BuildPyCommand.user_options + [
        ("no-bundle-libddwaf", None, "do not download libddwaf; load the system library at runtime"),
    ]
    boolean_options = BuildPyCommand.boolean_options + ["no-bundle-libddwaf"]

    def initialize_options(self) -> None:
        BuildPyCommand.initialize_options(self)
        self.no_bundle_libddwaf = 0

    def run(self) -> None:
        # The setuptools docs indicate the `editable_mode` attribute of the build_py command class
        # is set to True when the package is being installed in editable mode, which we need to know
        # for some extensions
        global IS_EDITABLE
        if self.editable_mode:
            IS_EDITABLE = True

        # Skip wiping native extensions when incremental builds are enabled.
        # The skip checks in build_extension / build_extension_cmake rely on the
        # existing .so files (restored from ext_cache or left from the previous
        # build) to determine whether recompilation is needed.  Deleting them
        # here defeats those checks and forces a full rebuild every time.
        # LibraryDownload.download_artifacts() handles version bumps internally
        # via a .version sentinel, so libddwaf is always re-fetched when its
        # version changes even when CleanLibraries.remove_artifacts() is skipped.
        if not CustomBuildExt.INCREMENTAL:
            CleanLibraries.remove_artifacts()
        if self.no_bundle_libddwaf:
            if CURRENT_OS not in ("Linux", "FreeBSD"):
                raise RuntimeError(
                    "--no-bundle-libddwaf is only supported on Linux and FreeBSD, not on %s: the runtime has no system "
                    "library to load there (ddtrace.internal._libddwaf_platform.system_library_names), "
                    "so libddwaf must be bundled" % CURRENT_OS
                )
            print("Not bundling libddwaf: the runtime will load the system library")
            shutil.rmtree(LIBDDWAF_DOWNLOAD_DIR, ignore_errors=True)
        else:
            LibDDWafDownload.run()
        self._clean_staged_libddwaf()
        BuildPyCommand.run(self)
        self._strip_build_artifacts()

    def _clean_staged_libddwaf(self) -> None:
        """Drop a previously staged libddwaf so the wheel mirrors the source tree.

        Setuptools copies new and updated files into build_lib but never removes
        files that disappeared from the source tree, so a library staged by an
        earlier build would still reach the wheel of a --no-bundle-libddwaf
        build and shadow the system one at load time.
        """
        if not self.build_lib:
            return
        shutil.rmtree(Path(self.build_lib) / LIBDDWAF_DOWNLOAD_DIR.relative_to(HERE), ignore_errors=True)

    def find_data_files(self, package: str, src_dir: str) -> list[str]:
        """Strip build/source artifacts from wheel data files."""
        files = BuildPyCommand.find_data_files(self, package, src_dir)  # type: ignore[no-untyped-call]
        return [f for f in files if os.path.splitext(f)[1].lower() not in _WHEEL_EXCLUDED_EXTENSIONS]

    def _strip_build_artifacts(self) -> None:
        """Remove source/build artifacts from the build_lib directory after copying.

        find_data_files() handles most setuptools code paths, but the PEP 517
        build backend may populate build_lib via a different route. This post-
        processing pass guarantees the artifacts are absent from the final wheel.
        """
        if not self.build_lib:
            return
        build_lib = Path(self.build_lib)
        removed = 0
        for path in build_lib.rglob("*"):
            if path.is_file() and path.suffix.lower() in _WHEEL_EXCLUDED_EXTENSIONS:
                path.unlink()
                removed += 1
        if removed:
            print(f"Stripped {removed} build artifact(s) from wheel", flush=True)


class CleanLibraries(CleanCommand):
    @staticmethod
    def remove_native_extensions() -> None:
        """Remove native extensions and shared libraries installed by setup.py."""
        for pattern in ("*.so", "*.pyd", "*.dylib", "*.dll"):
            for path in DDTRACE_DIR.rglob(pattern):
                # Avoid modifying vendored directories
                if path.is_file() and not path.is_relative_to(VENDOR_DIR):
                    try:
                        path.unlink()
                    except OSError as e:
                        print(f"WARNING: could not remove {path}: {e}")

    @staticmethod
    def remove_artifacts() -> None:
        shutil.rmtree(LIBDDWAF_DOWNLOAD_DIR, True)
        CleanLibraries.remove_native_extensions()

    @staticmethod
    def remove_rust_targets() -> None:
        """Remove all Rust target dirs (target, target3.9, target3.10, etc.)."""
        # rmtree is a superset of `cargo clean`; target* catches plain target and versioned
        for target_dir in NATIVE_CRATE.glob("target*"):
            if target_dir.is_dir():
                shutil.rmtree(target_dir, True)

    @staticmethod
    def remove_build_artifacts() -> None:
        """Remove egg-info, dist, .eggs, *.egg, and CMake FetchContent cache.

        The base distutils clean command does not remove these. They can cause
        stale metadata and odd behavior on reinstall. Invoked only for
        ``clean --all`` to give a full reset before a fresh build.
        """
        for path in (HERE / "ddtrace.egg-info", HERE / "dist", HERE / ".eggs"):
            if path.exists():
                shutil.rmtree(path, True)
        for egg in HERE.glob("*.egg"):
            if egg.is_file():
                egg.unlink(missing_ok=True)
            elif egg.is_dir():
                shutil.rmtree(egg, True)
        cmake_deps = LibraryDownload.CACHE_DIR / "_cmake_deps"
        if cmake_deps.exists():
            shutil.rmtree(cmake_deps, True)

    @staticmethod
    def remove_build_dir() -> None:
        """Remove the entire build/ tree for a clean slate.

        The base CleanCommand only removes specific subdirs (build_temp, build_lib, etc.)
        per runtime. We remove build/ wholesale so all build output is cleared.
        """
        build_dir = HERE / "build"
        if build_dir.exists():
            shutil.rmtree(build_dir, True)

    def run(self) -> None:
        CleanLibraries.remove_rust_targets()
        CleanLibraries.remove_artifacts()
        CleanLibraries.remove_build_dir()
        if self.all:
            CleanLibraries.remove_build_artifacts()


@dataclass
class SharedDep:
    """Declarative description of a C++ library built once and shared across extensions.

    Adding a new shared dependency requires:
      1. A standalone ``cmake/<name>/CMakeLists.txt`` that fetches and installs the library.
      2. An entry in ``SHARED_DEPS`` below.
      3. An ``elseif(DEFINED <cmake_var>)`` branch using ``find_package()`` in each
         consuming extension's CMakeLists.txt.

    ``ext_cache.py`` discovers all entries via the ``#SHAREDEPINFO:`` lines emitted by
    ``setup.py ext_hashes`` and caches or restores each install tree without any
    per-dependency special-casing.
    """

    name: str  # short identifier used for cache paths and log messages
    cmake_dir: Path  # directory containing the standalone CMakeLists.txt
    version: str  # version string included in the configuration hash
    cmake_var: str  # cmake variable forwarded to consuming extensions (-D<cmake_var>=<install_dir>)
    install_dir: Path  # CMAKE_INSTALL_PREFIX for this dependency
    # Platforms where this dep is needed; build_shared_deps() skips all others.
    platforms: tuple[str, ...] = ("Linux", "Darwin")
    # Optional callable: if it returns True the build is skipped (after the platform
    # check). Encode environment-specific conditions here (e.g. debug mode, env flags).
    should_skip: t.Optional[t.Callable[[], bool]] = None

    def config_hash(self) -> str:
        """Stable hash of the build configuration, used as the cache key.

        Covers dependency version, compile mode, platform, machine arch, and any
        macOS ``ARCHFLAGS`` targets.  Any change that would produce a different
        binary invalidates the hash and triggers a rebuild.
        """
        archs = re.findall(r"-arch (\S+)", os.environ.get("ARCHFLAGS", ""))
        parts = [self.version, COMPILE_MODE, sys.platform, platform.machine()] + archs
        return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]

    def is_built(self) -> bool:
        """True if the install directory contains an up-to-date build."""
        sentinel = self.install_dir / ".dep_build_info"
        return sentinel.exists() and sentinel.read_text().strip() == self.config_hash()

    def mark_built(self) -> None:
        """Write the sentinel file after a successful build."""
        (self.install_dir / ".dep_build_info").write_text(self.config_hash())


# ---------------------------------------------------------------------------
# Shared C++ dependency declarations
# ---------------------------------------------------------------------------


def _absl_should_skip() -> bool:
    """Skip abseil in fast builds (DD_COMPILE_ABSEIL=0) and Debug mode."""
    if os.environ.get("DD_COMPILE_ABSEIL", "1") in ("0", "false"):
        return True
    return COMPILE_MODE.lower() == "debug"


SHARED_DEPS: list[SharedDep] = [
    SharedDep(
        name="absl",
        cmake_dir=HERE / "cmake" / "abseil",
        version="20250127.1",
        cmake_var="ABSL_INSTALL_DIR",
        install_dir=LibraryDownload.CACHE_DIR / "_cmake_deps" / f"absl_install_{platform.machine()}",
        platforms=("Linux", "Darwin"),
        should_skip=_absl_should_skip,
    ),
]


def _first_up_to_date(candidates: list[Path], sources: list[str]) -> t.Optional[Path]:
    """Return the first candidate artifact that is newer than every source, else None.

    ext_cache restores a .so into the source tree for an editable build and into build/lib
    for a wheel build, so both are candidates.
    """
    for candidate in candidates:
        if not newer_group(sources, str(candidate), "newer"):
            return candidate
    return None


class CustomBuildExt(build_ext):
    INCREMENTAL = os.getenv("DD_CMAKE_INCREMENTAL_BUILD", "1").lower() in ("1", "yes", "on", "true")

    def run(self) -> None:
        with _time_phase("build_rust"):
            self.build_rust()

        # Build libdd_wrapper before building other extensions that depend on it
        if CURRENT_OS in ("Linux", "Darwin") and is_64_bit_python() and sys.version_info < (3, 16):
            with _time_phase("build_libdd_wrapper"):
                self.build_libdd_wrapper()

        if BUILD_NATIVE_HEAP_GOTTER and CURRENT_OS == "Linux" and is_64_bit_python():
            with _time_phase("build_heap_gotter"):
                self.build_heap_gotter()
        else:
            self._clean_stale_heap_gotter()

        # Build all declared shared C++ dependencies before extension builds.
        with _time_phase("build_shared_deps"):
            self.build_shared_deps()

        # super().run() iterates self.extensions and calls self.build_extension()
        # for each one — that is sufficient; no second loop needed.
        with _time_phase("build_extensions"):
            super().run()

    def build_extensions(self) -> None:
        # Enable parallel extension builds by default.  All extensions are
        # independent at this point (Rust and libdd_wrapper are already built
        # in run()), so they can safely compile concurrently.  The user can
        # override via ``--parallel N`` / ``-j N`` on the command line, or
        # set DD_BUILD_PARALLEL=0 to disable.
        dd_build_parallel = os.getenv("DD_BUILD_PARALLEL")
        if dd_build_parallel is not None:
            try:
                requested = int(dd_build_parallel)
            except ValueError:
                print(f"WARNING: DD_BUILD_PARALLEL={dd_build_parallel!r} is not a valid integer, ignoring")
                requested = 0
            self.parallel = requested if requested > 0 else False
        elif not self.parallel:
            self.parallel = _cpu_count
        super().build_extensions()

    def build_rust(self) -> None:
        """Build the Rust component using CustomBuildRust command."""
        self.suffix = sysconfig.get_config_var("EXT_SUFFIX")
        native_name = f"_native{self.suffix}"

        if IS_EDITABLE or getattr(self, "inplace", False):
            self.output_dir = Path(__file__).parent / "ddtrace" / "internal" / "native"
        else:
            self.output_dir = Path(__file__).parent / Path(self.build_lib) / "ddtrace" / "internal" / "native"

        library = self.output_dir / native_name

        # Determine the Rust source binary path - need to handle different architectures
        rust_source = NATIVE_CRATE / "target" / "release" / f"lib_native{self.suffix}"
        if not rust_source.exists():
            # Fallback to generic .so extension for cross-platform compatibility
            rust_source = NATIVE_CRATE / "target" / "release" / "lib_native.so"

        # Check if we need to run the Rust build by checking if sources are newer than the destination
        should_build = True
        if library.exists():
            library_mtime = library.stat().st_mtime

            # Check if any Rust source files are newer than the destination library
            cargo_files = [NATIVE_CRATE / "Cargo.toml", NATIVE_CRATE / "Cargo.lock"]

            # Get all source files (including subdirectories)
            source_files: list[Path] = []
            # Find all .rs files in the crate (including subdirectories)
            source_files.extend(NATIVE_CRATE.glob("**/*.rs"))
            # Add cargo files
            source_files.extend([f for f in cargo_files if f.exists()])

            # Check if any source file is newer than the library
            newest_source_time: float = 0.0
            for src_file in source_files:
                if src_file.exists():
                    newest_source_time = max(newest_source_time, src_file.stat().st_mtime)

            required_generated_files: list[Path] = []
            if "profiling" in rust_features:
                required_generated_files.extend(
                    [
                        CARGO_TARGET_DIR / "include" / "datadog" / "profiling.hpp",
                        CARGO_TARGET_DIR / "include" / "libdd-profiling" / "src" / "cxx.rs.h",
                        CARGO_TARGET_DIR / "include" / "rust" / "cxx.h",
                        CARGO_TARGET_DIR / "cxxbridge" / "sources" / "libdd-profiling" / "src" / "cxx.rs.cc",
                        CARGO_TARGET_DIR / "cxxbridge" / "lib" / "libcxxbridge1.a",
                    ]
                )

            generated_files_exist = all(path.exists() for path in required_generated_files)

            # Only rebuild if source files are newer than the destination OR if any required generated file is missing
            should_build = newest_source_time > library_mtime or not generated_files_exist

        if should_build:
            # Create and run the CustomBuildRust command
            build_rust_cmd = CustomBuildRust(self.distribution)
            build_rust_cmd.initialize_options()
            build_rust_cmd.finalize_options()
            # Propagate the inplace flag to the rust build command
            build_rust_cmd.inplace = getattr(self, "inplace", False)
            build_rust_cmd.run()

            if not library.exists():
                raise RuntimeError("Not able to find native library")

            print(f"Built and copied Rust extension: {native_name}")
            self.built_native = True
        else:
            print(f"Skipping Rust extension build (no changes): {native_name}")
            self.built_native = False

        # Set SONAME (always do this as it's idempotent)
        if CURRENT_OS == "Linux":
            subprocess.run(["patchelf", "--set-soname", native_name, library], check=True)
        elif CURRENT_OS == "Darwin":
            subprocess.run(["install_name_tool", "-id", native_name, library], check=True)

    def build_libdd_wrapper(self) -> None:
        """Build libdd_wrapper shared library as a dependency for profiling extensions."""
        dd_wrapper_dir = DDUP_DIR.parent / "dd_wrapper"

        # Determine output directory (profiling directory).
        # Store as self.wrapper_output_dir so _get_common_cmake_args can pass
        # DD_WRAPPER_DIR to downstream extensions (ddup, stack, memalloc).
        if IS_EDITABLE or getattr(self, "inplace", False):
            wrapper_output_dir = Path(__file__).parent / "ddtrace" / "internal" / "datadog" / "profiling"
        else:
            wrapper_output_dir = (
                Path(__file__).parent / Path(self.build_lib) / "ddtrace" / "internal" / "datadog" / "profiling"
            )
        self.wrapper_output_dir = wrapper_output_dir

        wrapper_name = f"libdd_wrapper{self.suffix}"
        wrapper_library = wrapper_output_dir / wrapper_name

        # Check if we need to build libdd_wrapper by checking if sources are newer
        should_build = True
        if self.force:
            should_build = True
        elif wrapper_library.exists():
            wrapper_mtime = wrapper_library.stat().st_mtime

            # Check dd_wrapper source files
            source_files: list[Path] = []
            source_files.extend(dd_wrapper_dir.glob("**/*.cpp"))
            source_files.extend(dd_wrapper_dir.glob("**/*.hpp"))
            source_files.extend([dd_wrapper_dir / "CMakeLists.txt"])

            # Check if any source file is newer than the wrapper library
            newest_source_time: float = 0.0
            for src_file in source_files:
                if src_file.exists():
                    newest_source_time = max(newest_source_time, src_file.stat().st_mtime)

            # Rebuild if source files changed OR if _native.so was rebuilt (our dependency)
            source_files_changed = newest_source_time > wrapper_mtime
            should_build = source_files_changed or getattr(self, "built_native", False)

        if should_build:
            # Build libdd_wrapper using CMake
            cmake_build_dir = Path(self.build_lib.replace("lib.", "cmake."), "libdd_wrapper_build").resolve()
            cmake_build_dir.mkdir(parents=True, exist_ok=True)

            cmake_args = self._get_common_cmake_args(dd_wrapper_dir, cmake_build_dir, wrapper_output_dir, wrapper_name)
            if BUILD_PROFILING_NATIVE_TESTS:
                cmake_args += ["-DBUILD_TESTING=ON"]
            else:
                cmake_args += ["-DBUILD_TESTING=OFF"]

            build_args = [f"--config {COMPILE_MODE}"]
            if "CMAKE_BUILD_PARALLEL_LEVEL" not in os.environ:
                if hasattr(self, "parallel") and self.parallel:
                    build_args += [f"-j{self.parallel}"]

            install_args = [f"--config {COMPILE_MODE}"]

            cmake_command = (Path(cmake.CMAKE_BIN_DIR) / "cmake").resolve()  # type: ignore[attr-defined]
            subprocess.run([cmake_command, *cmake_args], cwd=cmake_build_dir, check=True)
            subprocess.run([cmake_command, "--build", ".", *build_args], cwd=cmake_build_dir, check=True)
            subprocess.run([cmake_command, "--install", ".", *install_args], cwd=cmake_build_dir, check=True)

            print(f"Built libdd_wrapper shared library: {wrapper_name}")
        else:
            print(f"Skipping libdd_wrapper build (no changes): {wrapper_name}")

    def build_heap_gotter(self) -> None:
        """Build the native heap-gotter cdylib via cargo and stage it for packaging.

        Produces ``libdd_heap_gotter<EXT_SUFFIX>.so`` under
        ``ddtrace/internal/datadog/profiling/`` (mirroring the ``_native`` /
        ``libdd_wrapper`` naming so the ctypes activator can resolve it with the
        same EXT_SUFFIX logic). The wrapper crate has no Python linkage, so a
        single ``target/`` dir is shared across interpreter versions.
        """
        suffix: str = getattr(self, "suffix", None) or sysconfig.get_config_var("EXT_SUFFIX")
        gotter_name: str = f"libdd_heap_gotter{suffix}"

        output_dir: Path
        if IS_EDITABLE or getattr(self, "inplace", False):
            output_dir = Path(__file__).parent / "ddtrace" / "internal" / "datadog" / "profiling"
        else:
            output_dir = Path(__file__).parent / Path(self.build_lib) / "ddtrace" / "internal" / "datadog" / "profiling"
        output_dir.mkdir(parents=True, exist_ok=True)
        gotter_library: Path = output_dir / gotter_name

        cargo_cmd: list[str] = [
            "cargo",
            "build",
            "--release",
            "--locked",
            "--manifest-path",
            str(NATIVE_HEAP_GOTTER_CRATE / "Cargo.toml"),
            # Emit machine-readable artifact records so we can locate the built
            # cdylib no matter where cargo actually wrote it. Diagnostics still
            # render to stderr in human form.
            "--message-format=json-render-diagnostics",
        ]
        if BUILD_NATIVE_HEAP_GOTTER_TEST_SUPPORT:
            cargo_cmd.extend(["--features", "test-support"])
        cargo_cmd.extend(DD_CARGO_ARGS)
        proc: subprocess.CompletedProcess[str] = subprocess.run(
            cargo_cmd, check=True, stdout=subprocess.PIPE, text=True
        )

        # Locate the produced cdylib from cargo's own artifact output rather than
        # assuming a fixed `target/release` path: cargo honors CARGO_TARGET_DIR
        # (common in CI) and DD_CARGO_ARGS may pass --target-dir / --target,
        # either of which moves the artifact out from under a hard-coded lookup.
        # Each "compiler-artifact" message lists the absolute output paths in
        # "filenames"; we take the crate's cdylib (.so/.dylib).
        built: t.Optional[Path] = None
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            msg: dict[str, t.Any]
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("reason") != "compiler-artifact":
                continue
            if (msg.get("target") or {}).get("name") != "dd_heap_gotter":
                continue
            for filename in msg.get("filenames") or []:
                if filename.endswith((".so", ".dylib")):
                    built = Path(filename)
                    break
        if built is None or not built.exists():
            raise RuntimeError("Not able to find heap-gotter cdylib in cargo build output")

        shutil.copy2(built, gotter_library)
        print(f"Built and copied heap-gotter cdylib: {gotter_name}")

        # Set SONAME so the loader records the staged name, matching build_rust.
        if CURRENT_OS == "Linux":
            subprocess.run(["patchelf", "--set-soname", gotter_name, gotter_library], check=True)
        elif CURRENT_OS == "Darwin":
            subprocess.run(["install_name_tool", "-id", gotter_name, gotter_library], check=True)

        if self._should_strip_heap_gotter():
            debug_sidecar: t.Optional[Path] = self._extract_and_strip_staged_debug_symbols(gotter_library)
            if debug_sidecar:
                unstripped_size: int = built.stat().st_size
                stripped_size: int = gotter_library.stat().st_size
                print(
                    f"Stripped heap-gotter cdylib for wheel packaging: "
                    f"{unstripped_size} -> {stripped_size} bytes "
                    f"(debug symbols: {debug_sidecar.name})"
                )
            else:
                print(
                    "WARNING: heap-gotter cdylib was not stripped (debug symbol extraction failed); "
                    "wheel will ship the unstripped artifact",
                    flush=True,
                )

    def _clean_stale_heap_gotter(self) -> None:
        """Remove any previously staged heap-gotter artifacts so a default wheel
        does not accidentally ship the opt-in cdylib.
        """
        candidates: list[Path] = [Path(__file__).parent / "ddtrace" / "internal" / "datadog" / "profiling"]
        if hasattr(self, "build_lib") and self.build_lib:
            candidates.append(
                Path(__file__).parent / Path(self.build_lib) / "ddtrace" / "internal" / "datadog" / "profiling"
            )
        for base in candidates:
            if not base.is_dir():
                continue
            for stale in base.glob("libdd_heap_gotter*"):
                stale.unlink()
                print(f"Removed stale heap-gotter artifact: {stale}")

    def build_shared_deps(self) -> None:
        """Build all shared C++ dependencies declared in SHARED_DEPS.

        Each dep that passes its platform and ``should_skip`` checks is built
        exactly once.  Successfully built deps are recorded in
        ``self._built_shared_deps`` so that ``_get_common_cmake_args`` can
        forward the install path to every consuming extension.
        """
        self._built_shared_deps: set[str] = set()
        for dep in SHARED_DEPS:
            if CURRENT_OS not in dep.platforms:
                continue
            if dep.should_skip is not None and dep.should_skip():
                print(f"Skipping {dep.name} build (should_skip returned True)")
                continue
            self._build_shared_dep(dep)

    def _build_shared_dep(self, dep: SharedDep) -> None:
        """Build *dep* and install it to ``dep.install_dir``."""
        if dep.is_built():
            print(f"{dep.name} already built at {dep.install_dir}, skipping")
            self._built_shared_deps.add(dep.name)
            return

        print(f"Building {dep.name} {dep.version} → {dep.install_dir}")
        dep.install_dir.mkdir(parents=True, exist_ok=True)

        cmake_build_dir = Path(self.build_lib.replace("lib.", "cmake."), f"{dep.name}_build").resolve()
        cmake_build_dir.mkdir(parents=True, exist_ok=True)

        cmake_command = (Path(cmake.CMAKE_BIN_DIR) / "cmake").resolve()  # type: ignore[attr-defined]

        cmake_args = self._base_cmake_args() + [
            f"-S{dep.cmake_dir}",
            f"-B{cmake_build_dir}",
            f"-DCMAKE_INSTALL_PREFIX={dep.install_dir}",
            "-DCMAKE_POSITION_INDEPENDENT_CODE=ON",
        ]

        if CURRENT_OS == "Darwin":
            archs = re.findall(r"-arch (\S+)", os.environ.get("ARCHFLAGS", ""))
            if archs:
                cmake_args += [
                    f"-DCMAKE_OSX_ARCHITECTURES={';'.join(archs)}",
                    "-DCMAKE_OSX_DEPLOYMENT_TARGET=10.14",
                ]

        subprocess.run([cmake_command, *cmake_args], cwd=cmake_build_dir, check=True)
        subprocess.run([cmake_command, "--build", ".", "--config", COMPILE_MODE], cwd=cmake_build_dir, check=True)
        subprocess.run([cmake_command, "--install", ".", "--config", COMPILE_MODE], cwd=cmake_build_dir, check=True)

        dep.mark_built()
        self._built_shared_deps.add(dep.name)
        print(f"{dep.name} built and installed to {dep.install_dir}")

    @staticmethod
    def try_strip_symbols(so_file: str) -> None:
        if CURRENT_OS == "Linux" and shutil.which("strip") is not None:
            try:
                subprocess.run(["strip", "-g", so_file], check=True)
            except subprocess.CalledProcessError as e:
                print(f"WARNING: stripping '{so_file}' returned non-zero exit status ({e.returncode}), ignoring")
            except Exception as e:
                print(f"WARNING: An error occurred while stripping the symbols from '{so_file}', ignoring: {e}")

    @staticmethod
    def _should_strip_heap_gotter() -> bool:
        if BUILD_NATIVE_HEAP_GOTTER_TEST_SUPPORT:
            return False
        if COMPILE_MODE.lower() == "debug":
            return False
        return CURRENT_OS == "Linux"

    @staticmethod
    def _extract_and_strip_staged_debug_symbols(so_file: Path) -> t.Optional[Path]:
        """Extract debug symbols from a staged shared library and strip it in place.

        Mirrors ``scripts/extract_debug_symbols.create_and_strip_debug_symbols`` so
        shipping wheels match the linux/wheel CI path (_native and other .so files
        are stripped post-build; heap-gotter is stripped at staging time because it
        is built out-of-band from setuptools extensions).
        """
        objcopy: t.Optional[str] = shutil.which("objcopy")
        strip_bin: t.Optional[str] = shutil.which("strip")
        if not objcopy or not strip_bin:
            print("WARNING: objcopy/strip not found, skipping heap-gotter symbol stripping", flush=True)
            return None

        so_path: str = str(so_file)
        subprocess.run([objcopy, "--remove-section", ".llvmbc", so_path], check=False)
        debug_out: str = f"{so_path}.debug"
        try:
            subprocess.run([objcopy, "--only-keep-debug", so_path, debug_out], check=True)
            if not Path(debug_out).is_file() or Path(debug_out).stat().st_size == 0:
                print(f"WARNING: failed to create heap-gotter debug sidecar for {so_file}", flush=True)
                return None
            subprocess.run([strip_bin, "-g", so_path], check=True)
            subprocess.run([objcopy, "--add-gnu-debuglink", debug_out, so_path], check=True)
            return Path(debug_out)
        except subprocess.CalledProcessError as e:
            print(f"WARNING: failed to extract/strip heap-gotter debug symbols: {e}", flush=True)
            Path(debug_out).unlink(missing_ok=True)
            return None

    def build_extension(self, ext: Extension) -> None:
        if isinstance(ext, CMakeExtension):
            try:
                self.build_extension_cmake(ext)
            except subprocess.CalledProcessError as e:
                print(f"WARNING: Command '{e.cmd}' returned non-zero exit status {e.returncode}.")
                if ext.optional:
                    return
                raise
            except Exception as e:
                print(f"WARNING: An error occurred while building the CMake extension {ext.name}, {e}.")
                if ext.optional:
                    return
                raise
        else:
            # Skip compilation when the output .so is already newer than all
            # sources.  ext.sources contains the .c files (post-cythonize), so
            # if Cython regenerated a .c due to a .pxd or .pyx change the .c
            # will be newer and this guard will correctly let the build proceed.
            if self.INCREMENTAL:
                # get_ext_filename gives the package-relative path, e.g.
                # "ddtrace/profiling/collector/_lock.cpython-313-darwin.so"
                ext_inplace = Path(self.get_ext_filename(ext.name)).resolve()  # type: ignore[no-untyped-call]
                full_path = Path(self.get_ext_fullpath(ext.name))

                # Use the .pyx sources (not the generated .c files) for the
                # mtime comparison.  cythonize() touches the .c file during
                # the same process that restores the .so from ext_cache, so
                # they can have identical timestamps and newer_group would
                # incorrectly force a rebuild.  The .pyx files are stable
                # (committed to git) and only change when the developer edits
                # them.  Fall back to .c if no .pyx sibling exists.
                def _pyx_or_c(c: str) -> str:
                    p = Path(c)
                    pyx = p.with_suffix(".pyx")
                    return str(pyx.resolve()) if pyx.exists() else str(p.resolve())

                sources_for_check = [_pyx_or_c(s) for s in ext.sources]
                sources_for_check.extend(str(Path(_).resolve()) for _ in ext.depends)
                # Also include all .pxd files so declaration changes invalidate the cache.
                sources_for_check.extend(str(p.resolve()) for p in (HERE / "ddtrace").glob("**/*.pxd") if p.is_file())
                cached = _first_up_to_date([ext_inplace, full_path.resolve()], sources_for_check)
                if cached is not None:
                    print(f"skipping '{ext.name}' extension (up-to-date)")
                    full_path.parent.mkdir(parents=True, exist_ok=True)
                    if cached != full_path.resolve():
                        shutil.copy(cached, full_path)
                else:
                    super().build_extension(ext)
            else:
                super().build_extension(ext)

        if COMPILE_MODE.lower() in ("release", "minsizerel"):
            try:
                self.try_strip_symbols(self.get_ext_fullpath(ext.name))
            except Exception as e:
                print(f"WARNING: An error occurred while building the extension: {e}")

    @staticmethod
    def _base_cmake_args(build_type: t.Optional[str] = None) -> list[str]:
        """CMake arguments shared by every invocation: build type, download cache, sccache.

        Both ``_build_shared_dep`` and ``_get_common_cmake_args`` use this so the two
        call-sites stay in sync without duplicating the logic.
        """
        args = [
            f"-DCMAKE_BUILD_TYPE={build_type or COMPILE_MODE}",
            f"-DFETCHCONTENT_BASE_DIR={LibraryDownload.CACHE_DIR / '_cmake_deps'}",
        ]
        sccache_path = os.getenv("DD_SCCACHE_PATH")
        if sccache_path:
            args += [
                f"-DCMAKE_C_COMPILER={os.getenv('DD_CC_OLD', shutil.which('cc'))}",
                f"-DCMAKE_C_COMPILER_LAUNCHER={sccache_path}",
                f"-DCMAKE_CXX_COMPILER={os.getenv('DD_CXX_OLD', shutil.which('c++'))}",
                f"-DCMAKE_CXX_COMPILER_LAUNCHER={sccache_path}",
            ]
        return args

    def _get_common_cmake_args(
        self,
        source_dir: Path,
        build_dir: Path,
        output_dir: Path,
        extension_name: str,
        build_type: t.Optional[str] = None,
    ) -> list[str]:
        """Get common CMake arguments used by both libdd_wrapper and extensions."""
        # Use base_prefix (not prefix) to get the actual Python installation path even when in a venv
        # Resolve symlinks so CMake can find include/lib directories relative to the real installation
        python_root = Path(sys.base_prefix).resolve()

        cmake_args = self._base_cmake_args(build_type) + [
            f"-S{source_dir}",
            f"-B{build_dir}",
            f"-DPython3_ROOT_DIR={python_root}",
            f"-DPython3_EXECUTABLE={sys.executable}",
            f"-DPYTHON_EXECUTABLE={sys.executable}",
            f"-DLIB_INSTALL_DIR={output_dir}",
            f"-DEXTENSION_NAME={extension_name}",
            f"-DEXTENSION_SUFFIX={self.suffix}",
            f"-DNATIVE_EXTENSION_LOCATION={self.output_dir}",
            f"-DRUST_GENERATED_HEADERS_DIR={CARGO_TARGET_DIR / 'include'}",
            f"-DCMAKE_MODULE_PATH={HERE / 'cmake'}",
        ]
        # Pass DD_WRAPPER_DIR for ddup/stack/memalloc cmake builds to find libdd_wrapper
        if hasattr(self, "wrapper_output_dir"):
            cmake_args += [
                f"-DDD_WRAPPER_DIR={self.wrapper_output_dir}",
            ]

        # Forward the install path of every successfully pre-built shared dep so
        # each consuming extension's CMakeLists.txt can use find_package() instead
        # of running its own FetchContent build.
        built: set[str] = getattr(self, "_built_shared_deps", set())
        for dep in SHARED_DEPS:
            if dep.name in built:
                cmake_args += [f"-D{dep.cmake_var}={dep.install_dir}"]

        # Point FetchContent downloads at a persistent download cache so CMake
        # doesn't re-fetch from GitHub (e.g. abseil) on every build invocation.
        # Each extension gets its own subdirectory so parallel cmake builds
        # don't race on the same FetchContent state files.  Sources are still
        # cached on disk, so subsequent builds reuse them.
        # FETCHCONTENT_BASE_DIR defaults to a path inside the ephemeral cmake
        # build dir, so without this every build would re-download from GitHub.
        ext_cache_key = Path(
            extension_name
        ).stem  # e.g. "_native.cpython-314-darwin.so" -> "_native.cpython-314-darwin"
        cmake_args += [
            f"-DFETCHCONTENT_BASE_DIR={LibraryDownload.CACHE_DIR / '_cmake_deps' / ext_cache_key}",
        ]

        # Add sccache support if available
        sccache_path = os.getenv("DD_SCCACHE_PATH")
        if sccache_path:
            cmake_args += [
                f"-DCMAKE_C_COMPILER={os.getenv('DD_CC_OLD', shutil.which('cc'))}",
                f"-DCMAKE_C_COMPILER_LAUNCHER={sccache_path}",
                f"-DCMAKE_CXX_COMPILER={os.getenv('DD_CXX_OLD', shutil.which('c++'))}",
                f"-DCMAKE_CXX_COMPILER_LAUNCHER={sccache_path}",
            ]

        return cmake_args

    def build_extension_cmake(self, ext: "CMakeExtension") -> None:
        if self.INCREMENTAL:
            # DEV: Rudimentary incremental build support. We copy the logic from
            # setuptools' build_ext command, best effort.
            full_path = Path(self.get_ext_fullpath(ext.name))
            ext_path = Path(ext.source_dir, full_path.name)

            force = self.force

            if ext.dependencies:
                dependencies = [
                    str(d.resolve())
                    for dependency in ext.dependencies
                    for d in dependency.parent.glob(dependency.name + "*")
                    if d.is_file()
                ]
                if not dependencies:
                    # We expected some dependencies but none were found so we
                    # force the build to happen
                    force = True

            else:
                dependencies = []

            sources_for_check = [str(_.resolve()) for _ in ext.get_sources()] + dependencies
            cached = None if force else _first_up_to_date([ext_path.resolve(), full_path.resolve()], sources_for_check)
            if cached is not None:
                print(f"skipping '{ext.name}' CMake extension (up-to-date)")

                # We need to copy the binary where setuptools expects it
                full_path.parent.mkdir(parents=True, exist_ok=True)
                if cached != full_path.resolve():
                    shutil.copy(cached, full_path)

                return
            else:
                print(f"building '{ext.name}' CMake extension")

        # Define the build and output directories
        output_dir = Path(self.get_ext_fullpath(ext.name)).parent.resolve()
        extension_basename = Path(self.get_ext_fullpath(ext.name)).name

        # We derive the cmake build directory from the output directory, but put it in
        # a sibling directory to avoid polluting the final package
        cmake_build_dir = Path(self.build_lib.replace("lib.", "cmake."), ext.name).resolve()
        cmake_build_dir.mkdir(parents=True, exist_ok=True)

        # Which commands are passed to _every_ cmake invocation
        cmake_args = ext.cmake_args or []
        cmake_args += self._get_common_cmake_args(
            ext.source_dir, cmake_build_dir, output_dir, extension_basename, ext.build_type
        )

        if BUILD_PROFILING_NATIVE_TESTS and ext.name.startswith("ddtrace.internal.datadog.profiling."):
            cmake_args += ["-DBUILD_TESTING=ON"]
        else:
            cmake_args += ["-DBUILD_TESTING=OFF"]

        # If this is an inplace build, propagate this fact to CMake in case it's helpful
        # In particular, this is needed for build products which are not otherwise managed
        # by setuptools/distutils
        if IS_EDITABLE:
            # the INPLACE_LIB_INSTALL_DIR should be the source dir of the extension
            cmake_args.append(f"-DINPLACE_LIB_INSTALL_DIR={ext.source_dir}")

        # Arguments to the cmake --build command
        build_args = ext.build_args or []
        build_args += [f"--config {ext.build_type}"]
        if "CMAKE_BUILD_PARALLEL_LEVEL" not in os.environ:
            # CMAKE_BUILD_PARALLEL_LEVEL works across all generators
            # self.parallel is a Python 3 only way to set parallel jobs by hand
            # using -j in the build_ext call, not supported by pip or PyPA-build.
            # DEV: -j is supported in CMake 3.12+ only.
            if hasattr(self, "parallel") and self.parallel:
                build_args += [f"-j{self.parallel}"]

        # Arguments to cmake --install command
        install_args = ext.install_args or []
        install_args += [f"--config {ext.build_type}"]

        # platform/version-specific arguments--may go into cmake, build, or install as needed
        if CURRENT_OS == "Windows":
            arch = platform.machine().lower()
            if arch in ("amd64", "x86_64"):
                cmake_arch = "x64"
            elif arch in ("x86", "i386", "i686"):
                cmake_arch = "Win32"
            elif arch == "arm64":
                cmake_arch = "ARM64"
            else:
                raise RuntimeError(f"Unsupported architecture: {arch}")
            cmake_args += [f"-A{cmake_arch}"]
        if CURRENT_OS == "Darwin":
            # Cross-compile support for macOS - respect ARCHFLAGS if set
            # Darwin Universal2 should bundle both architectures
            # This is currently specific to IAST and requires cmakefile support
            archs = re.findall(r"-arch (\S+)", os.environ.get("ARCHFLAGS", ""))
            if archs:
                cmake_args += [
                    "-DBUILD_MACOS=ON",
                    "-DCMAKE_OSX_ARCHITECTURES={}".format(";".join(archs)),
                    # Set macOS SDK default deployment target to 10.14 for C++17 support (if unset, may default to 10.9)
                    "-DCMAKE_OSX_DEPLOYMENT_TARGET=10.14",
                ]

        if CURRENT_OS != "Windows" and FAST_BUILD and ext.build_type:
            cmake_args += [
                "-DCMAKE_C_FLAGS_%s=-O0" % ext.build_type.upper(),
                "-DCMAKE_CXX_FLAGS_%s=-O0" % ext.build_type.upper(),
            ]
        cmake_command = (
            Path(cmake.CMAKE_BIN_DIR) / "cmake"  # type: ignore[attr-defined]
        ).resolve()  # explicitly use the cmake provided by the cmake package
        subprocess.run([cmake_command, *cmake_args], cwd=cmake_build_dir, check=True)
        subprocess.run([cmake_command, "--build", ".", *build_args], cwd=cmake_build_dir, check=True)
        subprocess.run([cmake_command, "--install", ".", *install_args], cwd=cmake_build_dir, check=True)


class DebugMetadata:
    start_ns = 0
    enabled = "_DD_DEBUG_EXT" in os.environ
    metadata_file = os.getenv("_DD_DEBUG_EXT_FILE", "debug_ext_metadata.txt")
    build_times: dict[str, int] = {}
    shared_dep_times: dict[str, int] = {}  # dep.name → elapsed_ns
    download_times: dict[str, int] = {}
    phase_times: dict[str, int] = {}  # phase name → elapsed_ns

    @classmethod
    def dump_metadata(cls) -> None:
        if not cls.enabled or not cls.build_times:
            return

        total_ns = time.time_ns() - cls.start_ns
        total_s = total_ns / 1e9

        build_total_ns = sum(cls.build_times.values())
        build_total_s = build_total_ns / 1e9
        build_percent = (build_total_ns / total_ns) * 100.0

        with open(cls.metadata_file, "w") as f:
            f.write(f"Total time: {total_s:0.2f}s\n")
            f.write("Environment:\n")
            for n, v in [
                ("CARGO_BUILD_JOBS", os.getenv("CARGO_BUILD_JOBS", "unset")),
                ("CMAKE_BUILD_PARALLEL_LEVEL", os.getenv("CMAKE_BUILD_PARALLEL_LEVEL", "unset")),
                ("DD_COMPILE_MODE", COMPILE_MODE),
                ("DD_USE_SCCACHE", SCCACHE_COMPILE),
                ("DD_FAST_BUILD", FAST_BUILD),
                ("DD_CMAKE_INCREMENTAL_BUILD", CustomBuildExt.INCREMENTAL),
            ]:
                print(f"\t{n}: {v}", file=f)

            if cls.phase_times:
                phase_total_ns = sum(cls.phase_times.values())
                phase_total_s = phase_total_ns / 1e9
                phase_percent = (phase_total_ns / total_ns) * 100.0
                f.write("Build phase times:\n")
                f.write(f"\tTotal: {phase_total_s:0.2f}s ({phase_percent:0.2f}%)\n")
                for name, elapsed_ns in sorted(cls.phase_times.items(), key=lambda x: x[1], reverse=True):
                    elapsed_s = elapsed_ns / 1e9
                    pct = (elapsed_ns / total_ns) * 100.0
                    f.write(f"\t{name}: {elapsed_s:0.2f}s ({pct:0.2f}%)\n")

            f.write("Extension build times:\n")
            f.write(f"\tTotal: {build_total_s:0.2f}s ({build_percent:0.2f}%)\n")
            for ext, elapsed_ns in sorted(cls.build_times.items(), key=lambda x: x[1], reverse=True):
                elapsed_s = elapsed_ns / 1e9
                ext_percent = (elapsed_ns / total_ns) * 100.0
                f.write(f"\t{ext}: {elapsed_s:0.2f}s ({ext_percent:0.2f}%)\n")

            if cls.shared_dep_times:
                f.write("Shared dependency build times:\n")
                for name, elapsed_ns in sorted(cls.shared_dep_times.items(), key=lambda x: x[1], reverse=True):
                    elapsed_s = elapsed_ns / 1e9
                    dep_percent = (elapsed_ns / total_ns) * 100.0
                    f.write(f"\t{name}: {elapsed_s:0.2f}s ({dep_percent:0.2f}%)\n")

            if cls.download_times:
                download_total_ns = sum(cls.download_times.values())
                download_total_s = download_total_ns / 1e9
                download_percent = (download_total_ns / total_ns) * 100.0

                f.write("Artifact download times:\n")
                f.write(f"\tTotal: {download_total_s:0.2f}s ({download_percent:0.2f}%)\n")
                for n, elapsed_ns in sorted(cls.download_times.items(), key=lambda x: x[1], reverse=True):
                    elapsed_s = elapsed_ns / 1e9
                    ext_percent = (elapsed_ns / total_ns) * 100.0
                    f.write(f"\t{n}: {elapsed_s:0.2f}s ({ext_percent:0.2f}%)\n")


def debug_build_extension(fn: t.Callable[..., t.Any]) -> t.Callable[..., t.Any]:
    def wrapper(self: t.Any, ext: t.Any, *args: t.Any, **kwargs: t.Any) -> t.Any:
        start = time.time_ns()
        try:
            return fn(self, ext, *args, **kwargs)
        finally:
            DebugMetadata.build_times[ext.name] = time.time_ns() - start

    return wrapper


def debug_build_shared_dep(fn: t.Callable[..., t.Any]) -> t.Callable[..., t.Any]:
    def wrapper(self: t.Any, dep: t.Any, *args: t.Any, **kwargs: t.Any) -> t.Any:
        start = time.time_ns()
        try:
            return fn(self, dep, *args, **kwargs)
        finally:
            DebugMetadata.shared_dep_times[dep.name] = time.time_ns() - start

    return wrapper


@contextlib.contextmanager
def _time_phase(name: str) -> t.Iterator[None]:
    """Record elapsed time for a named build phase in DebugMetadata.phase_times."""
    start = time.time_ns()
    try:
        yield
    finally:
        DebugMetadata.phase_times[name] = DebugMetadata.phase_times.get(name, 0) + (time.time_ns() - start)


if DebugMetadata.enabled:
    DebugMetadata.start_ns = time.time_ns()
    CustomBuildExt.build_extension = (  # type: ignore[method-assign]
        debug_build_extension(CustomBuildExt.build_extension)
    )
    CustomBuildExt._build_shared_dep = (  # type: ignore[method-assign]
        debug_build_shared_dep(CustomBuildExt._build_shared_dep)
    )
    build_rust.build_extension = debug_build_extension(CustomBuildRust.build_extension)
    atexit.register(DebugMetadata.dump_metadata)


class CMakeExtension(Extension):
    def __init__(
        self,
        name: str,
        source_dir: Path = Path.cwd(),
        extra_source_dirs: list[Path] = [],
        cmake_args: list[str] = [],
        build_args: list[str] = [],
        install_args: list[str] = [],
        build_type: t.Optional[str] = None,
        optional: bool = True,  # By default, extensions are optional
        dependencies: list[Path] = [],
    ) -> None:
        super().__init__(name, sources=[])
        self.source_dir = source_dir
        self.extra_source_dirs = extra_source_dirs  # extra source dirs to include when computing extension hash
        self.cmake_args = cmake_args or []
        self.build_args = build_args or []
        self.install_args = install_args or []
        self.build_type = build_type or COMPILE_MODE
        self.optional = optional  # If True, cmake errors are ignored
        self.dependencies = dependencies

    def get_sources(self) -> list[Path]:
        """
        Returns the list of source files for this extension.
        This is used by the CustomBuildExt class to determine if the extension needs to be rebuilt.
        """

        # Collect all the source files within the source directory. We exclude
        # Python sources and anything that does not have a suffix (most likely
        # a binary file), or that has the same name as the extension binary.
        def is_valid_source(src: Path) -> bool:
            return (
                src.is_file()
                and bool(src.suffix)
                # Exclude compiled/generated artifacts that are not real sources:
                # .so/.dylib/.dll/.pyd — compiled native extensions (from co-located Cython exts)
                # .c — Cython-generated C files (present in shared source directories)
                # .py/.pyc/.pyi — Python sources and bytecode
                and src.suffix not in {".py", ".pyc", ".pyi", ".c", ".so", ".dylib", ".dll", ".pyd"}
            )

        return [
            src
            for source_dir in chain([self.source_dir], self.extra_source_dirs)
            for src in Path(source_dir).glob("**/*")
            if is_valid_source(src)
        ]


def check_rust_toolchain() -> None:
    try:
        rustc_res = subprocess.run(["rustc", "--version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        cargo_res = subprocess.run(["cargo", "--version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if rustc_res.returncode != 0:
            raise OSError("rustc required to build Rust extensions")
        if cargo_res.returncode != 0:
            raise OSError("cargo required to build Rust extensions")

        # Now check valid minimum versions.  These are hardcoded for now, but should be canonized in some other way
        rustc_ver = rustc_res.stdout.decode().split(" ")[1]
        cargo_ver = cargo_res.stdout.decode().split(" ")[1]
        minimum_version = tuple(map(int, RUST_MINIMUM_VERSION.split(".")))
        # Compare numeric components, preserving support for -nightly and -beta toolchains.
        if tuple(map(int, rustc_ver.split("-")[0].split("."))) < minimum_version:
            raise OSError(f"rustc version {RUST_MINIMUM_VERSION} or later required, {rustc_ver} found")
        if tuple(map(int, cargo_ver.split("-")[0].split("."))) < minimum_version:
            raise OSError(f"cargo version {RUST_MINIMUM_VERSION} or later required, {cargo_ver} found")
    except FileNotFoundError:
        raise OSError("Rust toolchain not found. Please install Rust from https://rustup.rs/")


# Before adding any extensions, check that system pre-requisites are satisfied
try:
    check_rust_toolchain()
except OSError as e:
    print(f"{e}")
    sys.exit(1)


if CURRENT_OS == "Windows":
    encoding_libraries = ["ws2_32"]
    extra_compile_args = []
    debug_compile_args = []
    fast_build_args = []
else:
    linux = CURRENT_OS == "Linux"
    encoding_libraries = []
    extra_compile_args = ["-DPy_BUILD_CORE"]
    fast_build_args = ["-O0"] if FAST_BUILD else []
    if COMPILE_MODE.lower() == "debug":
        if linux:
            debug_compile_args = ["-g", "-O0", "-Wall", "-Wextra", "-Wpedantic"]
        else:
            debug_compile_args = [
                "-g",
                "-O0",
                "-Wall",
                "-Wextra",
                "-Wpedantic",
                # Cython is not deprecation-proof
                "-Wno-deprecated-declarations",
            ]
    else:
        debug_compile_args = []


if not IS_PYSTON:
    ext_modules: list[t.Union[Extension, CythonExtension, RustExtension]] = [
        Extension(
            "ddtrace.internal.native._threads",
            sources=["ddtrace/internal/native/_threads.cpp"],
            extra_compile_args=(
                ["-std=c++20", "-Wall", "-Wextra"] + fast_build_args
                if CURRENT_OS != "Windows"
                else ["/std:c++20", "/MT"]
            ),
        ),
    ]

    if platform.system() not in ("Windows", ""):
        ext_modules.append(
            Extension(
                "ddtrace.internal.security._stacktrace",
                sources=[
                    "ddtrace/internal/security/_stacktrace.c",
                ],
                extra_compile_args=extra_compile_args + debug_compile_args + fast_build_args,
            )
        )
        ext_modules.append(
            Extension(
                "ddtrace.appsec._iast._ast.iastpatch",
                sources=[
                    "ddtrace/appsec/_iast/_ast/iastpatch.c",
                ],
                extra_compile_args=extra_compile_args + debug_compile_args + fast_build_args,
            )
        )
        ext_modules.append(
            CMakeExtension("ddtrace.appsec._iast._taint_tracking._native", source_dir=IAST_DIR, optional=False)
        )

    if CURRENT_OS in ("Linux", "Darwin") and is_64_bit_python() and sys.version_info < (3, 16):
        # Memory profiler now uses CMake to support Abseil dependency
        MEMALLOC_DIR = HERE / "ddtrace" / "profiling" / "collector"
        memalloc_cmake_args = []
        if os.environ.get("DD_PROFILING_MEMALLOC_ASSERT_ON_REENTRY", "0") not in ("0", ""):
            memalloc_cmake_args.append("-DMEMALLOC_ASSERT_ON_REENTRY=ON")
        ext_modules.append(
            CMakeExtension(
                "ddtrace.profiling.collector._memalloc",
                source_dir=MEMALLOC_DIR,
                cmake_args=memalloc_cmake_args,
                optional=False,
            )
        )

        ext_modules.append(
            CMakeExtension(
                "ddtrace.internal.datadog.profiling.ddup._ddup",
                source_dir=DDUP_DIR,
                extra_source_dirs=[
                    DDUP_DIR / ".." / "cmake",
                    DDUP_DIR / ".." / "dd_wrapper",
                ],
                optional=False,
            )
        )

        ext_modules.append(
            CMakeExtension(
                "ddtrace.internal.datadog.profiling.stack._stack",
                source_dir=STACK_DIR,
                extra_source_dirs=[
                    STACK_DIR / ".." / "cmake",
                    STACK_DIR / ".." / "dd_wrapper",
                ],
                optional=False,
            ),
        )

        # Links nothing from dd_wrapper: it only includes the header-only clock.hpp.
        GC_PAUSE_DIR = HERE / "ddtrace" / "internal" / "datadog" / "profiling" / "gc_pause"
        ext_modules.append(
            CMakeExtension(
                "ddtrace.internal.datadog.profiling.gc_pause._gc_pause",
                source_dir=GC_PAUSE_DIR,
                extra_source_dirs=[
                    GC_PAUSE_DIR / ".." / "cmake",
                    GC_PAUSE_DIR / ".." / "dd_wrapper" / "include",
                ],
                optional=False,
            ),
        )


else:
    ext_modules = []


cython_exts = []
if os.getenv("DD_CYTHONIZE", "1").lower() in ("1", "yes", "on", "true"):
    with _time_phase("cythonize"):
        _cython_sources = [
            CythonExtension(  # type: ignore[no-untyped-call]
                "ddtrace.internal._tagset",
                sources=["ddtrace/internal/_tagset.pyx"],
                language="c",
            ),
            # The msgpack headers live next to _msgpack, which moves to ddtrace-native with them.
            # _encoding's trace encoders also compile against them.
            Extension(
                "ddtrace.internal._encoding",
                ["ddtrace/internal/_encoding.pyx"],
                # cythonize() records pack.h but not the headers it #includes.
                depends=["ddtrace/internal/native/pack_template.h", "ddtrace/internal/native/sysdep.h"],
                include_dirs=[".", "ddtrace/internal/native"],
                libraries=encoding_libraries,
                define_macros=[(f"__{sys.byteorder.upper()}_ENDIAN__", "1")],
            ),
            Extension(
                "ddtrace.internal.native._msgpack",
                ["ddtrace/internal/native/_msgpack.pyx"],
                depends=["ddtrace/internal/native/pack_template.h", "ddtrace/internal/native/sysdep.h"],
                include_dirs=["."],
                libraries=encoding_libraries,
                define_macros=[(f"__{sys.byteorder.upper()}_ENDIAN__", "1")],
            ),
        ]

        if sys.version_info < (3, 16):
            _cython_sources += [
                CythonExtension(  # type: ignore[no-untyped-call]
                    "ddtrace.profiling._threading",
                    sources=["ddtrace/profiling/_threading.pyx"],
                    language="c",
                ),
                CythonExtension(  # type: ignore[no-untyped-call]
                    "ddtrace.profiling.collector._task",
                    sources=["ddtrace/profiling/collector/_task.pyx"],
                    language="c",
                ),
                CythonExtension(  # type: ignore[no-untyped-call]
                    "ddtrace.profiling.collector._exception",
                    sources=["ddtrace/profiling/collector/_exception.pyx"],
                    language="c",
                ),
                CythonExtension(  # type: ignore[no-untyped-call]
                    "ddtrace.profiling.collector._fast_sampling",
                    sources=["ddtrace/profiling/collector/_fast_sampling.pyx"],
                    language="c",
                ),
                CythonExtension(  # type: ignore[no-untyped-call]
                    "ddtrace.profiling.collector._sampler",
                    sources=["ddtrace/profiling/collector/_sampler.pyx"],
                    language="c",
                ),
                CythonExtension(  # type: ignore[no-untyped-call]
                    "ddtrace.profiling.collector._lock",
                    sources=["ddtrace/profiling/collector/_lock.pyx"],
                    language="c",
                ),
            ]
        cython_exts = cythonize(  # type: ignore[no-untyped-call]
            _cython_sources,
            compile_time_env={
                "PY_MAJOR_VERSION": sys.version_info.major,
                "PY_MINOR_VERSION": sys.version_info.minor,
                "PY_MICRO_VERSION": sys.version_info.micro,
                "PY_VERSION_HEX": sys.hexversion,
            },
            force=os.getenv("DD_SETUP_FORCE_CYTHONIZE", "0") == "1",
            annotate=os.getenv("_DD_CYTHON_ANNOTATE") == "1",
            compiler_directives={"language_level": "3"},
            cache=True,
        )

PACKAGE_NAME = f"ddtrace{WHEEL_FLAVOR}"
if PACKAGE_NAME != "ddtrace":
    subprocess.run(["sed", "-i", "-e", f's/^name = ".*"/name = "{PACKAGE_NAME}"/g', "pyproject.toml"])
print(f"INFO: building package '{PACKAGE_NAME}'")

interpose_sccache()
setup(
    name="ddtrace",
    packages=find_packages(
        exclude=[
            "tests*",
            "benchmarks*",
            "scripts*",
            # pybind11 vendor is a build-time dependency only; nothing in ddtrace imports it at runtime
            "ddtrace.appsec._iast._taint_tracking._vendor.pybind11*",
            # C++ test helpers, not needed at runtime
            "ddtrace.internal.datadog.profiling.ddup.test*",
        ]
    ),
    include_package_data=False,
    package_data={
        # Type stubs and markers for all packages
        "": ["*.pyi", "py.typed"],
        "ddtrace.appsec": ["rules.json"],
        "ddtrace.appsec._ddwaf": ["libddwaf/*/lib/libddwaf.*"],
        "ddtrace.appsec._iast._taint_tracking": ["_native/*.pyi"],
        "ddtrace.appsec.sca": ["_cve_data.json"],
        "ddtrace.internal": ["third-party.tar.gz"],
        "ddtrace.internal.datadog.profiling": (
            ["libdd_wrapper*.*"]
            + (["libdd_heap_gotter*.so", "libdd_heap_gotter*.dylib"] if BUILD_NATIVE_HEAP_GOTTER else [])
        ),
    },
    zip_safe=False,
    cmdclass={
        "build_ext": CustomBuildExt,
        "build_py": LibraryDownloader,
        "build_rust": CustomBuildRust,
        "clean": CleanLibraries,
        "ext_hashes": ExtensionHashes,
    },
    setup_requires=[
        "cython",
        "cmake>=3.24.2,<3.28",
        "setuptools-rust<2",
        "patchelf>=0.17.0.0; sys_platform == 'linux'",
    ],
    ext_modules=ext_modules + cython_exts,  # type: ignore[arg-type]
    distclass=PatchedDistribution,
)
