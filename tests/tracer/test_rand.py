from itertools import chain
import multiprocessing as mp
import os
import platform
import shutil
import subprocess
import sys

import pytest


try:
    from multiprocessing import SimpleQueue as MPQueue
except ImportError:
    from multiprocessing.queues import SimpleQueue as MPQueue

from queue import Queue
import threading
import time

from ddtrace._trace.span import Span
from ddtrace.internal.native import generate_128bit_trace_id
from ddtrace.internal.native import rand64bits


def test_random():
    m = set()
    for _ in range(0, 2**16):
        n = rand64bits()
        assert 0 <= n <= 2**64 - 1
        assert n not in m
        m.add(n)


def test_rand128bit():
    """This test ensures 128bit integers are generated with the following format:
    <32-bit unix seconds><32 bits of zero><64 random bits>
    """
    # This test validates the timestamp set in the trace id.
    # To avoid random test failures t1 and t2 are set to an interval of 2 at least seconds.
    t1 = int(time.time()) - 1
    val1 = generate_128bit_trace_id()
    val2 = generate_128bit_trace_id()
    t2 = int(time.time()) + 1

    val1_as_binary = format(val1, "b")
    rand_64bit1 = int(val1_as_binary[-64:], 2)
    zeros1 = int(val1_as_binary[-96:-64], 2)
    unix_time1 = int(val1_as_binary[:-96], 2)

    val2_as_binary = format(val2, "b")
    rand_64bit2 = int(val2_as_binary[-64:], 2)
    zeros2 = int(val2_as_binary[-96:-64], 2)
    unix_time2 = int(val2_as_binary[:-96], 2)

    # Assert that 64 lowest order bits of the 128 bit integers are random
    assert 0 <= rand_64bit1 <= 2**64 - 1
    assert 0 <= rand_64bit2 <= 2**64 - 1
    assert rand_64bit1 != rand_64bit2

    # Assert that bits 64 to 96 are zeros (from least significant to most)
    assert zeros1 == zeros2 == 0

    # Assert that the 32 most significant bits is unix time in seconds
    assert t1 <= unix_time1 <= t2
    assert t1 <= unix_time2 <= t2


@pytest.mark.subprocess(env={"PYTHONWARNINGS": "ignore::DeprecationWarning"})
def test_fork_no_pid_check():
    import os

    from ddtrace.internal.native import rand64bits
    from tests.tracer.test_rand import MPQueue

    q = MPQueue()
    pid = os.fork()

    # Generate random numbers in the parent and child processes after forking.
    # The child sends back their numbers to the parent where we check to see
    # if we get collisions or not.
    if pid > 0:
        # parent
        rns = {rand64bits() for _ in range(100)}
        child_rns = q.get()

        assert rns & child_rns == set()

    else:
        # child
        try:
            rngs = {rand64bits() for _ in range(100)}
            q.put(rngs)
        finally:
            # Kill the process so it doesn't continue running the rest of the
            # test suite in a separate process. Note we can't use sys.exit()
            # as it raises an exception that pytest will detect as an error.
            os._exit(0)


def _test_multiprocess_target(q):
    q.put([rand64bits() for _ in range(100)])


def test_multiprocess():
    q = MPQueue()

    ps = [mp.Process(target=_test_multiprocess_target, args=(q,)) for _ in range(30)]
    for p in ps:
        p.start()

    for p in ps:
        p.join(60)
        if p.exitcode != 0:
            return  # this can happen occasionally. ideally this test would `assert p.exitcode == 0`.

    ids_list = [rand64bits() for _ in range(1000)]
    ids = set(ids_list)
    assert len(ids_list) == len(ids), "Collisions found in ids"

    while not q.empty():
        child_ids_list = q.get()
        child_ids = set(child_ids_list)

        assert len(child_ids_list) == len(child_ids), "Collisions found in subprocess ids"

        assert ids & child_ids == set()
        ids = ids | child_ids  # accumulate the ids


def _test_threadsafe_target(q):
    # Generate a bunch of numbers to try to maximize the chance that
    # two threads will be calling rand64bits at the same time.
    rngs = [rand64bits() for _ in range(200000)]
    q.put(rngs)


def test_threadsafe():
    # Check that the PRNG is thread-safe.
    # This obviously won't guarantee thread safety, but it's something
    # at least.
    # To provide some validation of this method I wrote a slow, unsafe RNG:
    #
    # state = 4101842887655102017
    #
    # def bad_random():
    #     global state
    #     state ^= state >> 21
    #     state ^= state << 35
    #     state ^= state >> 4
    #     return state * 2685821657736338717
    #
    # which consistently fails this test.

    q = Queue()

    ts = [threading.Thread(target=_test_threadsafe_target, args=(q,)) for _ in range(5)]

    for t in ts:
        t.start()

    for t in ts:
        t.join()

    ids = set()

    while not q.empty():
        new_ids_list = q.get()

        new_ids = set(new_ids_list)
        assert len(new_ids) == len(new_ids_list), "Collision found in ids"
        assert ids & new_ids == set()
        ids = ids | new_ids

    assert len(ids) > 0  # pyright: ignore[reportUnknownArgumentType]


@pytest.mark.subprocess(env={"PYTHONWARNINGS": "ignore::DeprecationWarning"})
def test_tracer_usage_fork():
    from itertools import chain
    import os

    from tests.tracer.test_rand import MPQueue
    from tests.tracer.test_rand import _get_ids

    q = MPQueue()
    pid = os.fork()

    # Similar test to test_fork() above except we use the tracer API.
    # In this case we expect to never have collisions.
    if pid > 0:
        # parent
        parent_ids_list = list(chain.from_iterable(ids for ids in [_get_ids() for _ in range(100)]))
        parent_ids = set(parent_ids_list)
        assert len(parent_ids) == len(parent_ids_list), "Collisions found in parent process ids"

        child_ids_list = q.get()

        child_ids = set(child_ids_list)

        assert len(child_ids) == len(child_ids_list), "Collisions found in child process ids"
        assert parent_ids & child_ids == set()
    else:
        # child
        try:
            child_ids = list(chain.from_iterable(ids for ids in [_get_ids() for _ in range(100)]))
            q.put(child_ids)
        finally:
            # Kill the process so it doesn't continue running the rest of the
            # test suite in a separate process. Note we can't use sys.exit()
            # as it raises an exception that pytest will detect as an error.
            os._exit(0)


def _get_ids():
    # Don't use tracer.trace since we don't need to encode/flush these spans
    s = Span("s")
    return s.span_id, s.trace_id


_MICROVM_ENV = {"AWS_LAMBDA_MICROVM_IMAGE_ARN": "arn:aws:lambda:us-east-1::runtime:python3.12"}


@pytest.mark.subprocess(env=_MICROVM_ENV)
def test_microvm_produces_unique_ids():
    """AWS_LAMBDA_MICROVM_IMAGE_ARN set -> OsRng activated -> IDs must have high diversity."""
    from ddtrace.internal.native import rand64bits

    ids = {rand64bits() for _ in range(1000)}
    assert len(ids) > 990, f"Expected high ID diversity under OsRng, got {len(ids)} distinct IDs"


@pytest.mark.subprocess(env=_MICROVM_ENV)
def test_microvm_thread_safe():
    """With MicroVM detection active, concurrent trace ID generation must not collide."""
    from queue import Queue
    import threading

    from ddtrace._trace.span import Span

    def _generate(q):
        barrier.wait(timeout=5)
        q.put(Span("s").trace_id)

    barrier = threading.Barrier(10)
    q = Queue()
    threads = [threading.Thread(target=_generate, args=(q,)) for _ in range(10)]
    for t in threads:
        t.start()

    ids = [q.get(timeout=5) for _ in threads]

    for t in threads:
        t.join(timeout=1)
        assert not t.is_alive()

    assert len(set(ids)) == len(ids)


@pytest.mark.subprocess(env={**_MICROVM_ENV, "PYTHONWARNINGS": "ignore::DeprecationWarning"})
def test_microvm_fork_no_collisions():
    """With MicroVM detection active, parent and child must not share IDs after fork."""
    import os

    from ddtrace.internal.native import rand64bits
    from tests.tracer.test_rand import MPQueue

    q = MPQueue()
    pid = os.fork()

    if pid > 0:
        parent_ids = {rand64bits() for _ in range(100)}
        child_ids = q.get()
        assert parent_ids & child_ids == set(), "Collision between parent and child under OsRng"
    else:
        try:
            q.put({rand64bits() for _ in range(100)})
        finally:
            os._exit(0)


@pytest.mark.skipif(
    sys.platform != "linux" or platform.machine() not in ("x86_64", "aarch64"),
    reason="simulates a snapshot restore with the raw Linux clone syscall",
)
@pytest.mark.subprocess(env={"AWS_LAMBDA_INITIALIZATION_TYPE": "snap-start"})
def test_snapstart_restored_processes_do_not_share_ids():
    """Processes restored from the same SnapStart snapshot must not generate the same IDs.

    Regression test for #21050. A restore copies process memory, including the thread-local RNG
    state, and runs no fork handler. libc's fork() would run the native pthread_atfork handler that
    reseeds the RNG, so the test copies the process with the raw clone syscall instead, which runs
    no handler at all, and every copy starts from the same RNG state as on a restore.
    """
    import ctypes
    import os
    import platform
    import signal

    from ddtrace.internal.native import rand64bits

    # PyDLL keeps the GIL held across the call, so the copy resumes holding it.
    syscall = ctypes.PyDLL(None, use_errno=True).syscall
    syscall.restype = ctypes.c_long
    sys_clone = {"x86_64": 56, "aarch64": 220}[platform.machine()]
    # Seed this thread's RNG, so every copy inherits the same state.
    rand64bits()

    def restore():
        r, w = os.pipe()
        # clone(SIGCHLD) with no new stack and no flags is a plain fork without fork handlers; its
        # flags, stack, parent_tid, child_tid and tls arguments are in this order on x86_64, and
        # the last two are swapped on aarch64, which doesn't matter here as both are zero.
        pid = syscall(ctypes.c_long(sys_clone), ctypes.c_long(signal.SIGCHLD), *(ctypes.c_long(0),) * 4)
        assert pid >= 0, f"clone failed: errno {ctypes.get_errno()}"
        if pid == 0:
            # Only syscalls and objects allocated under the GIL until exit: the copy has just
            # this thread, and other threads may have held libc locks when it was made.
            os.write(w, str(rand64bits()).encode())
            os._exit(0)
        os.close(w)
        os.waitpid(pid, 0)
        value = os.read(r, 32)
        os.close(r)
        return value

    assert restore() != restore()


def _test_tracer_usage_multiprocess_target(q):
    ids_list = list(chain.from_iterable(ids for ids in [_get_ids() for _ in range(100)]))
    q.put(ids_list)


def test_tracer_usage_multiprocess():
    q = MPQueue()

    # Similar to test_multiprocess(), ensures that no collisions are
    # generated between parent and child processes while using
    # multiprocessing.

    # Note that we have to be wary of the size of the underlying
    # pipe in the queue: https://bugs.python.org/msg143081
    ps = [mp.Process(target=_test_tracer_usage_multiprocess_target, args=(q,)) for _ in range(3)]
    for p in ps:
        p.start()

    for p in ps:
        p.join(60)

    ids_list = list(chain.from_iterable(ids for ids in [_get_ids() for _ in range(100)]))
    ids = set(ids_list)
    assert len(ids) == len(ids_list), "Collisions found in ids"

    while not q.empty():
        child_ids_list = q.get()
        child_ids = set(child_ids_list)

        assert len(child_ids) == len(child_ids_list), "Collisions found in subprocess ids"

        assert ids & child_ids == set()
        ids = ids | child_ids  # accumulate the ids


@pytest.mark.subprocess(env={"PYTHONWARNINGS": "ignore::DeprecationWarning"})
def test_span_api_fork():
    from itertools import chain
    import os

    from ddtrace.trace import Span
    from tests.tracer.test_rand import MPQueue

    q = MPQueue()
    pid = os.fork()

    if pid > 0:
        # parent
        parent_ids_list = list(chain.from_iterable((s.span_id, s.trace_id) for s in [Span(None) for _ in range(100)]))
        parent_ids = set(parent_ids_list)
        assert len(parent_ids) == len(parent_ids_list), "Collisions found in parent process ids"

        child_ids_list = q.get()

        child_ids = set(child_ids_list)

        assert len(child_ids) == len(child_ids_list), "Collisions found in child process ids"
        assert parent_ids & child_ids == set()
    else:
        # child
        try:
            child_ids = list(chain.from_iterable((s.span_id, s.trace_id) for s in [Span(None) for _ in range(100)]))
            q.put(child_ids)
        finally:
            os._exit(0)


def test_uuid4_conforms_to_rfc_9562():
    import uuid

    from ddtrace.internal.native import uuid4

    values = [uuid4() for _ in range(4096)]
    assert len(set(values)) == len(values)

    ones = zeros = 0
    for value in values:
        parsed = uuid.UUID(value)
        # Canonical form: lowercase, hyphenated 8-4-4-4-12.
        assert value == str(parsed)
        assert parsed.version == 4
        assert parsed.variant == uuid.RFC_4122
        ones |= parsed.int
        zeros |= ~parsed.int & (2**128 - 1)

    # The version (bits 48-51) and variant (bits 64-65) fields are fixed;
    # every one of the other 122 bits is random, so it must take both values.
    fixed = (0xF << 76) | (0x3 << 62)
    assert ones | fixed == zeros | fixed == 2**128 - 1


@pytest.mark.subprocess(env={"PYTHONWARNINGS": "ignore::DeprecationWarning"})
def test_uuid4_differs_across_fork():
    import os

    from ddtrace.internal.native import uuid4

    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.write(w, "".join(uuid4() for _ in range(64)).encode())
        os._exit(0)
    os.close(w)
    os.waitpid(pid, 0)
    child = os.read(r, 64 * 36).decode()
    child_values = {child[i : i + 36] for i in range(0, len(child), 36)}
    parent_values = {uuid4() for _ in range(64)}
    assert len(child_values) == 64
    assert not child_values & parent_values


# Each scenario forks after the parent has drawn from the RNG, so a child that is not reseeded repeats the parent's
# values. The reseed is native (a pthread_atfork handler in rand.rs), so no forksafe hook may be registered for it.
_FORK_PRELUDE = """
import os

{imports}
from ddtrace.internal import forksafe
from ddtrace.internal.native import rand64bits
from ddtrace.internal.native import seed

assert not any(hook is seed for hook in forksafe._registry)


def fork_and_draw():
    rand64bits()
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.write(w, " ".join(str(rand64bits()) for _ in range(16)).encode())
        os._exit(0)
    os.close(w)
    os.waitpid(pid, 0)
    child_values = set(map(int, os.read(r, 4096).decode().split()))
    parent_values = {{rand64bits() for _ in range(16)}}
    assert len(child_values) == 16, child_values
    assert not child_values & parent_values
"""

_FORK_SCENARIOS = {
    "main-thread": """
fork_and_draw()
""",
    # Only the forking thread survives in the child, and its RNG is the one the handler must reseed.
    "thread": """
import threading

errors = []


def target():
    try:
        fork_and_draw()
    except BaseException as e:
        errors.append(e)


thread = threading.Thread(target=target)
thread.start()
thread.join()
assert not errors, errors
""",
    "multiprocessing": """
import multiprocessing


def child(queue):
    queue.put([rand64bits() for _ in range(16)])


context = multiprocessing.get_context("fork")
rand64bits()
queue = context.SimpleQueue()
processes = [context.Process(target=child, args=(queue,)) for _ in range(2)]
for process in processes:
    process.start()
children = [set(queue.get()) for _ in processes]
for process in processes:
    process.join()
    assert process.exitcode == 0, process.exitcode
parent_values = {rand64bits() for _ in range(16)}
assert all(len(values) == 16 for values in children), children
assert not children[0] & children[1]
assert not (children[0] | children[1]) & parent_values
""",
    # A C-level fork, as uWSGI makes: only pthread_atfork handlers run, no Python hook can.
    # PyDLL keeps the GIL across the call, so the forking thread still holds it in the child
    # and the child can keep executing Python, like a uWSGI worker does.
    "c-fork": """
import ctypes

libc = ctypes.PyDLL(None)
libc.fork.restype = ctypes.c_int

rand64bits()
r, w = os.pipe()
pid = libc.fork()
if pid == 0:
    os.write(w, " ".join(str(rand64bits()) for _ in range(16)).encode())
    os._exit(0)
os.close(w)
os.waitpid(pid, 0)
child_values = set(map(int, os.read(r, 4096).decode().split()))
parent_values = {rand64bits() for _ in range(16)}
assert len(child_values) == 16, child_values
assert not child_values & parent_values
""",
}


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires os.fork()")
@pytest.mark.parametrize("scenario", sorted(_FORK_SCENARIOS))
@pytest.mark.parametrize(
    "imports,ddtrace_run",
    [
        ("import ddtrace", False),
        ("import ddtrace.auto", False),
        ("import ddtrace.internal.native", False),
        ("", True),
    ],
    ids=["ddtrace", "ddtrace.auto", "ddtrace.internal.native", "ddtrace-run"],
)
def test_child_is_reseeded_after_fork(imports, ddtrace_run, scenario):
    """The child is reseeded however ddtrace is loaded, whichever thread forks, and on a
    C-level fork that bypasses os.register_at_fork, without a forksafe hook.
    """
    code = _FORK_PRELUDE.format(imports=imports) + _FORK_SCENARIOS[scenario] + 'print("OK")\n'
    command = [sys.executable, "-c", code]
    if ddtrace_run:
        executable = shutil.which("ddtrace-run", path=os.path.dirname(sys.executable))
        if executable is None:
            pytest.skip("ddtrace-run is not installed next to the interpreter")
        command = [executable] + command

    env = dict(os.environ, PYTHONWARNINGS="ignore::DeprecationWarning")
    # The reseed must come from the native handler, not from the OsRng path the MicroVM
    # environment variable would switch rand64bits() to.
    env.pop("AWS_LAMBDA_MICROVM_IMAGE_ARN", None)
    result = subprocess.run(command, capture_output=True, text=True, timeout=60, env=env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("OK"), result.stdout
