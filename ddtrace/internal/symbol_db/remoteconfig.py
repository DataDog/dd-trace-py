import os
import sys
import typing as t

from ddtrace.internal._runtime_id import get_ancestor_runtime_id
from ddtrace.internal.forksafe import get_generation
from ddtrace.internal.forksafe import has_forked
from ddtrace.internal.ipc import SharedStringFile
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native import RemoteConfigProduct
from ddtrace.internal.remoteconfig import Payload
from ddtrace.internal.remoteconfig import RCCallback
from ddtrace.internal.remoteconfig.worker import remoteconfig_poller
from ddtrace.internal.symbol_db.symbols import SymbolDatabaseUploader


log = get_logger(__name__)

# Use a shared file to keep track of which PIDs have Symbol DB enabled. This way
# we can ensure that at most two processes are emitting symbols under a large
# range of scenarios.
shared_pid_file = SharedStringFile(f"{os.getppid()}-symdb-pids")

MAX_CHILD_UPLOADERS = 1  # max one child


if sys.platform == "win32":
    import _winapi

    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _STILL_ACTIVE = 259

    def _is_alive(pid: str) -> bool:
        # os.kill is not a liveness probe on Windows: signal 0 is CTRL_C_EVENT
        # and any other value terminates the process.
        try:
            handle = _winapi.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        except PermissionError:
            # The process exists but we are not allowed to query it.
            return True
        except (ValueError, OSError):
            return False
        try:
            # An exited process can still be opened while something holds a
            # handle to it, so check that it has not exited yet.
            return _winapi.GetExitCodeProcess(handle) == _STILL_ACTIVE
        finally:
            _winapi.CloseHandle(handle)

else:

    def _is_alive(pid: str) -> bool:
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            # The process exists but belongs to another user.
            return True
        except (ValueError, OSError):
            return False
        return True


class SymbolDatabaseCallback(RCCallback):
    """Remote config callback for symbol database management."""

    def __call__(self, payloads: t.Sequence[Payload]) -> None:
        """Process symbol database configuration payloads.

        Args:
            payloads: Sequence of configuration payloads to process
        """
        with shared_pid_file.lock_exclusive() as f:
            pid = str(os.getpid())
            # Nothing removes the PIDs of processes that have exited, such as
            # recycled workers or the processes of a previous run of the
            # application, so they would hold on to the uploader slots. Drop them.
            recorded = shared_pid_file.peekall_unlocked(f)
            pids = {p for p in recorded if _is_alive(p)}
            if len(pids) < len(recorded):
                shared_pid_file.clear_unlocked(f)
                for p in pids:
                    shared_pid_file.put_unlocked(f, p)
            if (
                get_generation() > 1
                or (get_ancestor_runtime_id() is not None and has_forked())
                # A process that already claimed a slot keeps it. Otherwise the
                # parent would give up its own slot to its first child on the
                # next delivery.
                or (pid not in pids and len(pids - {pid, str(os.getppid())}) >= MAX_CHILD_UPLOADERS)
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

            if pid not in pids:
                shared_pid_file.put_unlocked(f, pid)

        for payload in payloads:
            config = payload.content
            if not isinstance(config, dict):
                continue

            upload_symbols = config.get("upload_symbols")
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
