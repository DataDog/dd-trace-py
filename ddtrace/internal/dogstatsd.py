from typing import Optional
from urllib import parse
import weakref

from ddtrace.internal import forksafe
from ddtrace.vendor.dogstatsd import DogStatsd
from ddtrace.vendor.dogstatsd import base


_clients: "weakref.WeakSet[DogStatsd]" = weakref.WeakSet()


# Registered through forksafe so it also runs for uWSGI workers, which skip os.register_at_fork hooks.
@forksafe.register
def _reset_clients_after_fork() -> None:
    """Drop the sockets and lock inherited from the parent; each client reopens its socket on next use.

    A process manager can close the inherited descriptor in the child, after which its number is reused
    by an unrelated connection that the cached socket object would then write into.
    """
    for client in list(_clients):
        # Another thread may have held the lock at fork time.
        client._socket_lock = base.Lock()
        client.socket = None
        client.telemetry_socket = None


def get_dogstatsd_client(url: str, namespace: Optional[str] = None, tags: Optional[list[str]] = None) -> DogStatsd:
    # url can be either of the form `udp://<host>:<port>` or `unix://<path>`
    # also support without url scheme included
    if url.startswith("/"):
        url = "unix://" + url
    elif "://" not in url:
        url = "udp://" + url

    parsed = parse.urlparse(url)

    if parsed.scheme == "unix":
        client = DogStatsd(socket_path=parsed.path, namespace=namespace, constant_tags=tags)
    elif parsed.scheme == "udp":
        client = DogStatsd(
            host=parsed.hostname or "",
            port=base.DEFAULT_PORT if parsed.port is None else parsed.port,
            namespace=namespace,
            constant_tags=tags,
        )
    else:
        raise ValueError(f"Unknown scheme `{parsed.scheme}` for DogStatsD URL `{url}`")

    _clients.add(client)
    return client
