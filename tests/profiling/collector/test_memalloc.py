from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
from types import FrameType
from typing import TYPE_CHECKING
from typing import Any
from typing import Optional
from typing import Union

import pytest

from ddtrace.profiling.collector import memalloc
from tests.profiling.collector import pprof_utils
from tests.subprocesstest import PythonProcess


if TYPE_CHECKING:
    # We need the pyright: ignore because pprof_pb2 does not exist as a real module, only as a pyi.
    pass  # pyright: ignore[reportMissingModuleSource]


PY_315_OR_ABOVE: bool = sys.version_info[:2] >= (3, 15)
PY_313_OR_ABOVE = sys.version_info[:2] >= (3, 13)

# Minimum heap-space value at which a live sample attributed to
# one() is considered as an actual, un-freed one() result object
# rather than a CPython-internal allocation.
# The number is chosen to be in the middle of what would be too
# low and too high to allow some margin against false positives
# and negatives.


def _allocate_1k() -> list[object]:
    return [object() for _ in range(1000)]


# one, two, three, and four exist to give us distinct things
# we can find in the profile without depending on something
# like the line number at which an allocation happens.
# On Python 3.13+ bytearray's buffer is PYMEM_DOMAIN_MEM. These helpers still
# use (None,) * N there so sample-count / tracemalloc tests keep a stable
# OBJ-sized vehicle; MEM coverage for bytearray is test_bytearray_tracked_on_py313.
def one(size: int) -> Union[tuple[None, ...], bytearray]:
    return (None,) * size if PY_313_OR_ABOVE else bytearray(size)


def two(size: int) -> Union[tuple[None, ...], bytearray]:
    return (None,) * size if PY_313_OR_ABOVE else bytearray(size)


def three(size: int) -> Union[tuple[None, ...], bytearray]:
    return (None,) * size if PY_313_OR_ABOVE else bytearray(size)


def four(size: int) -> Union[tuple[None, ...], bytearray]:
    return (None,) * size if PY_313_OR_ABOVE else bytearray(size)


# The sampling-sequence tests below allocate once from each of _PROBE_SITE_COUNT functions and
# compare which of them got sampled. Each allocation is about R * ln(2) bytes, so it is sampled with
# probability about 1/2, and two independent samplers pick the same set of sites with probability
# about 2**-64. The sample size is large relative to the bytes the test harness allocates around
# the probe (e.g. in fork hooks), so a sampler that replays another one's sequence picks the same set.
_PROBE_SITE_COUNT = 64


_OPERATOR_NEW_FAILURE_SHIM_SOURCE = """
#include <cstdlib>
#include <new>

// Only fail allocations of at least this size: they cover the traceback and sample buffers, but not
// a heap-tracker map node, so the uncaught map insert is never the one that fails.
static const std::size_t min_failing_size = 64;
static bool operator_new_fails = false;
static int operator_new_failures = 0;

extern "C" void set_operator_new_fails(int fails) { operator_new_fails = fails != 0; }
extern "C" int get_operator_new_failures() { return operator_new_failures; }

void* operator new(std::size_t size)
{
    if (operator_new_fails && size >= min_failing_size) {
        ++operator_new_failures;
        throw std::bad_alloc();
    }
    if (void* ptr = std::malloc(size == 0 ? 1 : size)) {
        return ptr;
    }
    throw std::bad_alloc();
}
"""


def _compile_operator_new_failure_shim(tmp_path: Path) -> Path:
    source = tmp_path / "operator_new_shim.cpp"
    shim = tmp_path / "operator_new_shim.so"
    source.write_text(_OPERATOR_NEW_FAILURE_SHIM_SOURCE)
    compiled = subprocess.run(
        ["g++", "-shared", "-fPIC", "-O1", "-o", str(shim), str(source)], capture_output=True, text=True, timeout=120
    )
    if compiled.returncode != 0:
        pytest.fail(f"Could not compile the operator new shim: {compiled.stderr}")
    return shim


def _heap_tracker_failed_drops(pprof_prefix: str, pid: int) -> int:
    """Read heap_tracker_failed_drops from the newest internal metadata a child process uploaded."""
    files = pprof_utils.get_internal_metadata_files(f"{pprof_prefix}.{pid}")
    if not files:
        pytest.fail(f"No internal metadata was uploaded under {pprof_prefix}")
    with open(files[-1]) as fp:
        return int(json.load(fp)["heap_tracker_failed_drops"])


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="LD_PRELOAD operator new shim is Linux only")
@pytest.mark.skipif(not shutil.which("g++"), reason="g++ required to compile the operator new shim")
def test_memalloc_survives_bad_alloc_in_allocator_hook(tmp_path: Path, python_process: PythonProcess) -> None:
    shim = _compile_operator_new_failure_shim(tmp_path)

    pprof_prefix = str(tmp_path / "profile")
    code = """
import ctypes
import os

from ddtrace.internal.datadog.profiling import ddup
from ddtrace.profiling.collector import _memalloc

ddup.config(service="test", output_filename=os.environ["PPROF_PREFIX"])
ddup.start()
shim = ctypes.CDLL(os.environ["LD_PRELOAD"])
_memalloc.start(64, 1, False)
shim.set_operator_new_fails(1)
objects = [object() for _ in range(100)]
shim.set_operator_new_fails(0)
_memalloc.heap()  # export the heap tracker's stats
_memalloc.stop()
ddup.upload()
print(shim.get_operator_new_failures(), len(objects))
"""
    result = python_process(code, env={**os.environ, "LD_PRELOAD": str(shim), "PPROF_PREFIX": pprof_prefix})

    result.check_returncode()
    failures, allocated = map(int, result.stdout.split())
    assert failures > 0, "The heap tracker never called operator new while it was failing"
    assert allocated == 100
    # Each failed sample attempt is abandoned and counted once.
    assert _heap_tracker_failed_drops(pprof_prefix, result.pid) == failures


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="LD_PRELOAD operator new shim is Linux only")
@pytest.mark.skipif(not shutil.which("g++"), reason="g++ required to compile the operator new shim")
def test_memalloc_resets_sampling_after_bad_alloc(tmp_path: Path, python_process: PythonProcess) -> None:
    shim = _compile_operator_new_failure_shim(tmp_path)

    # Each 1 MiB allocation crosses the 256 KiB sampling threshold, and building its sample fails.
    # The small objects that follow add up to far less than the threshold, so they are only sampled
    # if a failed sample leaves the sampler armed.
    pprof_prefix = str(tmp_path / "profile")
    code = """
import ctypes
import os

from ddtrace.internal.datadog.profiling import ddup
from ddtrace.profiling.collector import _memalloc

ddup.config(service="test", output_filename=os.environ["PPROF_PREFIX"])
ddup.start()
shim = ctypes.CDLL(os.environ["LD_PRELOAD"])
_memalloc.start(64, 256 * 1024, False)
shim.set_operator_new_fails(1)
large = [bytes(1 << 20) for _ in range(8)]
small = [object() for _ in range(2000)]
shim.set_operator_new_fails(0)
_memalloc.heap()  # export the heap tracker's stats
_memalloc.stop()
ddup.upload()
print(shim.get_operator_new_failures())
"""
    result = python_process(code, env={**os.environ, "LD_PRELOAD": str(shim), "PPROF_PREFIX": pprof_prefix})

    result.check_returncode()
    failures = int(result.stdout)
    assert 0 < failures < 200, f"{failures} sample attempts failed for 8 large and 2000 small allocations"
    assert _heap_tracker_failed_drops(pprof_prefix, result.pid) == failures


@pytest.mark.subprocess(err=None)
def test_m_free_disables_tracking_deterministic() -> None:
    """Deterministic regression for the m_free fix.

    Forcing module collection from Python is unreliable: importlib machinery,
    __spec__, __loader__, and parent-package attributes all hold back-references
    that survive gc.collect(), so m_free never fires through the GC path in a
    unit test context.

    Instead we use _test_invoke_module_free() and _test_m_free_registered(),
    test hooks compiled unconditionally into the extension, to invoke and verify
    the cleanup path directly.
    """
    import pytest

    from ddtrace.profiling.collector import _memalloc

    _memalloc.start(64, 1, False)

    # hooks are active before we invoke module_free.
    _memalloc.heap()  # must not raise

    # Verify that m_free is actually registered in module_def. Calling
    # _test_invoke_module_free() directly tests the cleanup logic but not the
    # registration at line 543 of _memalloc.cpp.
    assert _memalloc._test_m_free_registered(), (
        "module_def.m_free is not set to memalloc_module_free — "
        "the finalizer is not registered and CPython will never call it"
    )

    # Directly invoke the module-free cleanup (same logic CPython calls on
    # module deallocation during interpreter shutdown).
    _memalloc._test_invoke_module_free()

    # Post-condition: memalloc_enabled must be false. The hooks were on top, so they are uninstalled.
    with pytest.raises(RuntimeError, match="not started"):
        _memalloc.heap()

    # Allocations must not crash.
    _ = ["post-free alloc" + str(i) for i in range(500)]


# Runs the start/stop steps given as arguments, then allocates and reports what saw the allocations.
_ALLOCATOR_CHAIN_SCENARIO = """
import ctypes
import os
import resource
import sys
import tracemalloc

from ddtrace.internal.datadog.profiling import ddup
from ddtrace.profiling.collector import _memalloc

resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # no core dump if the child crashes
ddup.config(service="test", output_filename=os.environ["PPROF_PREFIX"])
ddup.start()
steps = {
    "memalloc.start": lambda: _memalloc.start(32, 1024, True),
    "memalloc.stop": _memalloc.stop,
    "tracemalloc.start": tracemalloc.start,
    "tracemalloc.stop": tracemalloc.stop,
    "pymem.setup-debug-hooks": ctypes.pythonapi.PyMem_SetupDebugHooks,
    "allocate": lambda: (bytes(1000), bytearray(1000), [None] * 1000),
}
for step in sys.argv[1:]:
    steps[step]()


def allocate_after_scenario():
    # bytearray and list item arrays also exercise the MEM domain on 3.12+.
    return [(bytes(200), bytearray(100), [None] * 10) for _ in range(10_000)]


traced = tracemalloc.get_traced_memory()[0]
objects = allocate_after_scenario()
traced = tracemalloc.get_traced_memory()[0] - traced
if not _memalloc.is_started():
    _memalloc.start(32, 1024, True)  # a new heap tracker, which must not have seen the objects
_memalloc.heap()
ddup.upload()
print(traced)
"""


@pytest.mark.parametrize(
    "steps,tracemalloc_traces,memalloc_samples",
    (
        pytest.param("tracemalloc.start memalloc.start", True, True, id="tracemalloc-first"),
        pytest.param("memalloc.start tracemalloc.start", True, True, id="memalloc-first"),
        pytest.param("memalloc.start tracemalloc.start tracemalloc.stop", False, True, id="tracemalloc-stopped-on-top"),
        pytest.param("memalloc.start tracemalloc.start memalloc.stop", True, False, id="memalloc-stopped-under"),
        # The restart doesn't install the hooks over tracemalloc, which still forwards to them.
        pytest.param(
            "memalloc.start tracemalloc.start memalloc.stop memalloc.start", True, True, id="memalloc-restarted-under"
        ),
        # tracemalloc.stop() reinstalls the stopped memalloc hooks it saved, which must keep forwarding allocations, and
        # the restart must not save them as the allocator to forward to.
        pytest.param(
            "memalloc.start tracemalloc.start memalloc.stop tracemalloc.stop allocate memalloc.start",
            False,
            True,
            id="tracemalloc-stopped-while-memalloc-stopped",
        ),
        # tracemalloc.stop() restores the allocator from before tracemalloc.start(), which drops the memalloc
        # hooks installed on top of tracemalloc's.
        pytest.param("tracemalloc.start memalloc.start tracemalloc.stop", False, False, id="tracemalloc-stopped-under"),
        # The restart doesn't install the dropped hooks again, since it can't tell them from hooks still called by
        # an allocator installed on top of them, so memalloc samples nothing until the process restarts.
        pytest.param(
            "tracemalloc.start memalloc.start tracemalloc.stop memalloc.stop memalloc.start",
            False,
            False,
            id="memalloc-restarted-after-tracemalloc-stopped-under",
        ),
        # PyMem_SetupDebugHooks() wraps the current allocator unless the debug hooks of PYTHONMALLOC=debug are on top.
        pytest.param(
            "memalloc.start memalloc.stop pymem.setup-debug-hooks",
            False,
            False,
            id="debug-hooks-set-up-after-memalloc-stopped",
        ),
    ),
)
def test_allocator_chain_start_stop_orderings(
    steps: str,
    tracemalloc_traces: bool,
    memalloc_samples: bool,
    tmp_path: Path,
    python_process: PythonProcess,
) -> None:
    env = {**os.environ, "PPROF_PREFIX": str(tmp_path / "profile")}
    if "pymem.setup-debug-hooks" in steps:
        env["PYTHONMALLOC"] = "debug"

    result = python_process(_ALLOCATOR_CHAIN_SCENARIO, args=tuple(steps.split()), env=env, timeout=60)

    assert result.returncode == 0, f"the process exited with {result.returncode}: {result.stderr[-2000:]!r}"
    traced = int(result.stdout)
    assert (traced >= 200 * 10_000) == tracemalloc_traces, f"tracemalloc traced {traced} bytes"
    profile = pprof_utils.parse_newest_profile(f"{env['PPROF_PREFIX']}.{result.pid}", assert_samples=False)
    heap_samples = pprof_utils.get_samples_with_value_type(profile, "heap-space")
    sampled = len(pprof_utils.get_samples_with_function(profile, heap_samples, "allocate_after_scenario"))
    assert (sampled > 0) == memalloc_samples, f"memalloc sampled {sampled} live allocations"


@pytest.mark.parametrize("heap_sample_size", (0, 512 * 1024, 1024 * 1024, 2048 * 1024, 4096 * 1024))
def test_memalloc_speed(benchmark: Any, heap_sample_size: int) -> None:
    if heap_sample_size:
        with memalloc.MemoryCollector(heap_sample_size=heap_sample_size):
            benchmark(_allocate_1k)
    else:
        benchmark(_allocate_1k)


def test_heap_sample_size_max_draws_full_range_targets() -> None:
    """With heap_sample_size=UINT32_MAX, sampling targets have that mean and are not truncated to 32 bits."""
    from ddtrace.profiling.collector import _memalloc

    heap_sample_size = 2**32 - 1
    with memalloc.MemoryCollector(heap_sample_size=heap_sample_size):
        # Fixed seeds make the draws deterministic. About 37% of geometric gaps exceed their mean.
        targets = [_memalloc._test_heap_next_sample_size(seed) for seed in range(1000)]

    assert min(targets) >= 1
    assert max(targets) > heap_sample_size
    assert 0.5 * heap_sample_size <= sum(targets) / len(targets) <= 1.5 * heap_sample_size


@pytest.mark.parametrize("size", [100, 2839, 4500])
def test_heap_live_count_is_unbiased(size: int) -> None:
    """Summed heap-live-samples of sampled allocations estimate their count divided by the sampling probability."""
    from ddtrace.profiling.collector import _memalloc

    heap_sample_size = 4096
    draws = 1_000_000
    with memalloc.MemoryCollector(heap_sample_size=heap_sample_size):
        # A fixed seed makes the draws deterministic.
        total = _memalloc._test_heap_live_count_sum(size, 0, draws)

    expected = draws / (1.0 - (1.0 - 1.0 / heap_sample_size) ** size)
    # Rounding has a standard deviation of at most 0.5 * sqrt(draws), under 0.04% of expected. Truncating
    # the weights would undercount by about 1% for size 100, 33% for 4500 and 50% for 2839.
    assert abs(total - expected) <= 0.002 * expected, f"Expected about {expected:.0f}, got {total}"


def _allocate_at_depth(depth: int, held: list[bytearray]) -> int:
    """Recurse `depth` times, allocate, and return how many Python frames were on the stack at the leaf."""
    if depth > 0:
        return _allocate_at_depth(depth - 1, held)
    for _ in range(200):
        held.append(bytearray(512))
    frame_count: int = 0
    frame: Optional[FrameType] = sys._getframe()
    while frame is not None:
        frame_count += 1
        frame = frame.f_back
    return frame_count


# ---------------------------------------------------------------------------
# PYMEM_DOMAIN_MEM tests
# ---------------------------------------------------------------------------

# Computed at import, so _make_mem_domain_object leaves no live allocations (such as
# struct's format cache) under its frame once its result is freed.
_PTR_SIZE: int = struct.calcsize("P")


def _make_mem_domain_object(size_bytes: int) -> object:
    """Return an object whose primary allocation goes through PYMEM_DOMAIN_MEM.

    On Python 3.13 and 3.14, bytearray stores its buffer with PyMem_Malloc
    (PYMEM_DOMAIN_MEM). Python 3.15 stores that buffer in a bytes object
    (PYMEM_DOMAIN_OBJ; CPython gh-139871), so bytearray is no longer a
    MEM-domain vehicle. On 3.12 and 3.15+, PyList_New calls PyMem_Calloc
    (PYMEM_DOMAIN_MEM) for the ob_item pointer array, so [None] * N produces a
    dominant MEM allocation of N * sizeof(void*) bytes (the list header itself
    goes through PYMEM_DOMAIN_OBJ).
    """
    if PY_313_OR_ABOVE and not PY_315_OR_ABOVE:
        return bytearray(size_bytes)
    # PyList_New calls PyMem_Calloc (PYMEM_DOMAIN_MEM) for the ob_item pointer
    # array; N pointers × sizeof(void*) bytes → size_bytes total.  Using
    # _PTR_SIZE so this stays correct on 32-bit builds where pointers
    # are 4 bytes.  The list header (PyListObject) goes through PYMEM_DOMAIN_OBJ
    # and is negligible in size.
    n_ptrs: int = size_bytes // _PTR_SIZE
    return [None] * n_ptrs


# ---------------------------------------------------------------------------
# "allocator domain" label tests
# ---------------------------------------------------------------------------

# Key and values emitted by Datadog::Sample::push_allocator_domain. Kept as
# literals here so the test fails if the exported names ever change; downstream
# tooling filters profiles on exactly these strings.
