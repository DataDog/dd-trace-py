import pytest


# err=None: forking with the lock-holding thread alive emits a DeprecationWarning on Python 3.12+.
@pytest.mark.subprocess(err=None)
def test_dogstatsd_client_reset_in_forked_child():
    """A forked child must not reuse the parent's socket, nor a lock that was held at fork time."""
    import os
    import threading

    from ddtrace.internal.dogstatsd import get_dogstatsd_client

    client = get_dogstatsd_client("udp://127.0.0.1:9")
    parent_socket = client.get_socket()
    held = threading.Event()
    release = threading.Event()

    def hold():
        with client._socket_lock:
            held.set()
            release.wait(10)

    thread = threading.Thread(target=hold)
    thread.start()
    held.wait(10)

    pid = os.fork()
    if pid == 0:
        ok = client.socket is None and client._socket_lock.acquire(timeout=2)
        os._exit(0 if ok else 1)

    _, status = os.waitpid(pid, 0)
    release.set()
    thread.join()

    assert status == 0
    assert client.socket is parent_socket
    assert parent_socket.fileno() != -1


@pytest.mark.subprocess()
def test_dogstatsd_client_reset_by_forksafe_child_hooks():
    """uWSGI workers skip os.register_at_fork and only run the forksafe child hooks."""
    from ddtrace.internal import forksafe
    from ddtrace.internal.dogstatsd import get_dogstatsd_client

    client = get_dogstatsd_client("udp://127.0.0.1:9")
    client.get_socket()

    forksafe.ddtrace_after_in_child()

    assert client.socket is None
