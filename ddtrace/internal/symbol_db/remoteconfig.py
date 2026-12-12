import hashlib
import os
import sys
import typing as t

from ddtrace import config
from ddtrace.internal import forksafe
from ddtrace.internal._runtime_id import get_ancestor_runtime_id
from ddtrace.internal.constants import DEFAULT_SERVICE_NAME
from ddtrace.internal.forksafe import get_generation
from ddtrace.internal.forksafe import has_forked
from ddtrace.internal.ipc import TMPDIR
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native import RemoteConfigProduct
from ddtrace.internal.remoteconfig import Payload
from ddtrace.internal.remoteconfig import RCCallback
from ddtrace.internal.remoteconfig.worker import remoteconfig_poller
from ddtrace.internal.symbol_db.symbols import SymbolDatabaseUploader


log = get_logger(__name__)

# Each uploader holds an OS lock on a slot file for as long as it lives. The OS
# releases the lock when the process exits, so the slot of a recycled worker, or
# of a previous run of the application, is free again, whatever its PID has been
# reused for. There is one slot for the parent and one for its fork children, so
# at most two processes upload symbols under a large range of scenarios.
#
# Slots are per service, env and version, since those identify the symbols that
# are uploaded. Processes that share a parent but run different applications,
# like the Python agents and workers that a native parent such as Ray's raylet
# spawns, would otherwise compete for the same slots.
_SLOT_PREFIX: t.Optional[str] = str(TMPDIR / f"{os.getppid()}-symdb") if TMPDIR is not None else None

# The descriptor of the slot file this process holds the lock on. It must stay
# open, and the file must not be opened again by this process: closing any
# descriptor of the file releases a POSIX record lock.
_held_slot: t.Optional[int] = None
_held_slot_lock = forksafe.Lock()


if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> None:
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _slot_path(prefix: str, role: str) -> str:
    # Hashed because service names need not be valid file names. surrogatepass
    # because values read from the environment can hold surrogate-escaped bytes.
    key = hashlib.sha256(
        "\x00".join((config.service or DEFAULT_SERVICE_NAME, config.env or "", config.version or "")).encode(
            errors="surrogatepass"
        )
    ).hexdigest()[:16]
    return f"{prefix}-{key}-{role}-slot"


def _claim_slot() -> bool:
    """Return whether this process holds, or now takes, its uploader slot."""
    global _held_slot

    with _held_slot_lock:
        if _held_slot is not None:
            return True

        if _SLOT_PREFIX is None:
            # No temp dir: nothing to coordinate with, as when the shared file
            # was unavailable.
            return True

        path = _slot_path(_SLOT_PREFIX, "parent" if get_generation() == 0 else "child")
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
        except OSError:
            log.debug("Cannot open Symbol DB slot file %s", path, exc_info=True)
            return True

        try:
            _try_lock(fd)
        except OSError:
            # Another live process holds the slot.
            os.close(fd)
            return False

        _held_slot = fd
        return True


@forksafe.register
def _forget_inherited_slot() -> None:
    # Record locks are not inherited across fork, so the child does not hold the
    # parent's slot. Closing the inherited descriptor does not release the
    # parent's lock, since locks belong to the process.
    global _held_slot

    if _held_slot is not None:
        try:
            os.close(_held_slot)
        except OSError:
            pass
        _held_slot = None


class SymbolDatabaseCallback(RCCallback):
    """Remote config callback for symbol database management."""

    def __call__(self, payloads: t.Sequence[Payload]) -> None:
        """Process symbol database configuration payloads.

        Args:
            payloads: Sequence of configuration payloads to process
        """
        if (
            get_generation() > 1
            or (get_ancestor_runtime_id() is not None and has_forked())
            # Claimed last, so that a process rejected for another reason does
            # not take a slot.
            or not _claim_slot()
        ):
            log.debug("[PID %d] SymDB: Disabling Symbol DB in child process", os.getpid())
            # We assume that forking is being used for spawning child worker
            # processes. Therefore, we avoid uploading the same symbols from each
            # child process. We restrict the enablement of Symbol DB to just the
            # parent process and the first fork child.
            remoteconfig_poller.unregister_callback(RemoteConfigProduct.LiveDebuggingSymbolDb)
            remoteconfig_poller.disable_product(RemoteConfigProduct.LiveDebuggingSymbolDb)

            if SymbolDatabaseUploader.is_installed():
                SymbolDatabaseUploader.uninstall()

            return

        for payload in payloads:
            content = payload.content
            if not isinstance(content, dict):
                continue

            upload_symbols = content.get("upload_symbols")
            if upload_symbols is None:
                continue

            if upload_symbols:
                log.debug("[PID %d] SymDB: Symbol DB RCM enablement signal received", os.getpid())
                if not SymbolDatabaseUploader.is_installed():
                    try:
                        SymbolDatabaseUploader.install()
                        log.debug("[PID %d] SymDB: Symbol DB uploader installed", os.getpid())
                    except Exception:
                        log.error("[PID %d] SymDB: Failed to install Symbol DB uploader", os.getpid(), exc_info=True)
                        remoteconfig_poller.unregister_callback(RemoteConfigProduct.LiveDebuggingSymbolDb)
                        remoteconfig_poller.disable_product(RemoteConfigProduct.LiveDebuggingSymbolDb)
                else:
                    SymbolDatabaseUploader.update()
            else:
                log.debug("[PID %d] SymDB: Symbol DB RCM shutdown signal received", os.getpid())
                if SymbolDatabaseUploader.is_installed():
                    try:
                        SymbolDatabaseUploader.uninstall()
                        log.debug("[PID %d] SymDB: Symbol DB uploader uninstalled", os.getpid())
                    except Exception:
                        log.error("[PID %d] SymDB: Failed to uninstall Symbol DB uploader", os.getpid(), exc_info=True)
                        remoteconfig_poller.unregister_callback(RemoteConfigProduct.LiveDebuggingSymbolDb)
                        remoteconfig_poller.disable_product(RemoteConfigProduct.LiveDebuggingSymbolDb)
            break


# Keep the old name for compatibility but mark as deprecated
_rc_callback = SymbolDatabaseCallback()
