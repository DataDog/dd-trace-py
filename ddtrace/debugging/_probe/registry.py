from collections import defaultdict
from typing import Any
from typing import Optional
from typing import cast

from ddtrace.debugging._probe.model import BudgetMixin
from ddtrace.debugging._probe.model import Probe
from ddtrace.debugging._probe.model import ProbeLocationMixin
from ddtrace.debugging._probe.model import get_budget
from ddtrace.debugging._probe.status import ProbeStatusLogger
from ddtrace.internal import forksafe
from ddtrace.internal.logger import get_logger


logger = get_logger(__name__)


class ProbeRegistryEntry:
    __slots__ = (
        "probe",
        "installed",
        "emitting",
        "budget_exceeded",
        "error_type",
        "message",
    )

    def __init__(self, probe: Probe) -> None:
        self.probe = probe
        self.installed = False
        self.emitting = False
        self.budget_exceeded = False
        self.error_type: Optional[str] = None
        self.message: Optional[str] = None

    def set_installed(self) -> None:
        self.installed = True

    def set_emitting(self) -> None:
        self.emitting = True

    def set_error(self, error_type: str, message: str) -> None:
        self.error_type = error_type
        self.message = message

    def update(self, probe: Probe) -> None:
        self.probe.update(probe)
        # A new version starts with a full budget.
        self.budget_exceeded = False


def _get_probe_location(probe: Probe) -> Optional[str]:
    if isinstance(probe, ProbeLocationMixin):
        return probe.location()[0]
    else:
        raise ValueError(f"Unsupported probe type: {type(probe)}")


class ProbeRegistry(dict):  # type: ignore[type-arg]
    """Keep track of all the registered probes.

    New probes are also registered as pending, on a location basis, until they
    are processed (e.g. installed, generally by some import hook). Pending
    probes can be retrieved with the ``get_pending`` method.
    """

    def __init__(self, status_logger: ProbeStatusLogger, *args: Any, **kwargs: Any) -> None:
        """Initialize the probe registry."""
        super().__init__(*args, **kwargs)
        self.logger = status_logger

        # Used to keep track of probes pending installation
        self._pending: dict[str, list[Probe]] = defaultdict(list)
        # Used to move installed probes back to pending without scanning the
        # whole registry, since that happens on every module compilation
        self._installed: dict[str, list[Probe]] = defaultdict(list)

        # Taken inline with application code, which may fork while another
        # thread holds it, so it is replaced in a forked child.
        self._lock = forksafe.RLock()

    def register(self, *probes: Probe) -> None:
        """Register a probe."""
        with self._lock:
            for probe in probes:
                if probe in self:
                    # Already registered.
                    continue

                self[probe.probe_id] = ProbeRegistryEntry(probe)

                location = _get_probe_location(probe)
                if location is None:
                    self.set_error(
                        probe,
                        "UnresolvedLocation",
                        f"Unable to resolve location information for probe {probe.probe_id}",
                    )
                    continue

                self._pending[location].append(probe)

                self.logger.received(probe)

    def update(self, probe: Probe) -> None:  # type: ignore[override]
        with self._lock:
            if probe not in self:
                logger.error("Attempted to update unregistered probe %s", probe.probe_id)
                return

            self[probe.probe_id].update(probe)

            self.log_probe_status(probe)

    def set_installed(self, probe: Probe) -> None:
        """Set the installed flag for a probe."""
        with self._lock:
            entry = cast(ProbeRegistryEntry, self[probe.probe_id])
            if not entry.installed:
                entry.set_installed()
                if (location := _get_probe_location(entry.probe)) is not None:
                    self._installed[location].append(entry.probe)

            # No longer pending
            self._remove_pending(probe)

            self.logger.installed(probe)

    def _fired_entry(self, probe: Probe, version: int) -> Optional[ProbeRegistryEntry]:
        """The entry of the probe that fired at version, if it is still that. Must hold the lock.

        Probes are updated in place, so a probe may be at a newer version than
        the one it fired at, or removed and registered again, by the time its
        firing is reported. That firing says nothing about the current one.
        """
        entry = cast(Optional[ProbeRegistryEntry], self.get(probe.probe_id))
        if entry is None or entry.probe is not probe or probe.version != version:
            return None
        return entry

    def set_emitting(self, probe: Probe, version: int) -> None:
        """Set the emitting flag for a probe that emitted at version."""
        with self._lock:
            if (entry := self._fired_entry(probe, version)) is None:
                # The probe has likely been removed or updated by remote config
                # while it fired on another thread.
                logger.debug("Probe %s no longer registered emitted data", probe.probe_id)
                return

            # A probe that emits after spending its budget has capacity again.
            if not entry.emitting or entry.budget_exceeded:
                entry.set_emitting()
                entry.budget_exceeded = False
                self.logger.emitting(probe)

    def set_budget_exceeded(self, probe: Probe, version: int) -> None:
        """Set the budget exceeded flag for a probe that its budget turned a firing away for at version."""
        # Every firing of a probe that has spent its budget ends up here, so the
        # common case of the flag already set takes no lock.
        entry = cast(Optional[ProbeRegistryEntry], self.get(probe.probe_id))
        if entry is None or entry.budget_exceeded:
            return

        with self._lock:
            if (entry := self._fired_entry(probe, version)) is None or entry.budget_exceeded:
                return

            # A rolling window may have given capacity back since the firing was
            # turned away, so it is the budget now that tells.
            if (budget := get_budget(entry.probe)) is None or budget.has_capacity():
                return

            entry.budget_exceeded = True
            self.logger.budget_exceeded(entry.probe, budget)

    def reset_after_fork(self) -> None:
        """Reset the state that a forked child must not inherit.

        The child is a new SDK instance, so every probe starts with a full
        budget there.
        """
        with self._lock:
            for entry in self.values():
                if isinstance(probe := entry.probe, BudgetMixin):
                    probe.reset_budget()
                entry.budget_exceeded = False

    def set_error(self, probe: Probe, error_type: str, message: str) -> None:
        """Set the error message for a probe."""
        with self._lock:
            self[probe.probe_id].set_error(error_type, message)
            self.logger.error(probe, (error_type, message))

    def _log_probe_status_unlocked(self, entry: ProbeRegistryEntry) -> None:
        if entry.budget_exceeded and (budget := get_budget(entry.probe)) is not None:
            self.logger.budget_exceeded(entry.probe, budget)
        elif entry.emitting:
            self.logger.emitting(entry.probe)
        elif entry.installed:
            self.logger.installed(entry.probe)
        elif entry.error_type:
            assert entry.message is not None, entry  # nosec
            self.logger.error(entry.probe, error=(entry.error_type, entry.message))
        else:
            self.logger.received(entry.probe)

    def log_probe_status(self, probe: Probe) -> None:
        """Log the status of a probe using the status logger."""
        with self._lock:
            self._log_probe_status_unlocked(self[probe.probe_id])

    def log_probes_status(self) -> None:
        """Log the status of all the probes using the status logger."""
        with self._lock:
            for entry in self.values():
                self._log_probe_status_unlocked(entry)

    @staticmethod
    def _remove_located(probes_by_location: dict[str, list[Probe]], probe: Probe) -> None:
        if (location := _get_probe_location(probe)) is None:
            # If the probe has no location information, then it cannot be
            # tracked by location.
            return

        probes = probes_by_location.get(location)
        if probes is None:
            return
        try:
            # DEV: Note that this is O(n), which is fine with a conservative
            # number of probes.
            probes.remove(probe)
        except ValueError:
            # The probe wasn't tracked at this location
            pass
        if not probes:
            del probes_by_location[location]

    def _remove_pending(self, probe: Probe) -> None:
        self._remove_located(self._pending, probe)

    def has_probes(self, location: str) -> bool:
        for entry in self.values():
            if _get_probe_location(entry.probe) == location:
                return True
        return False

    def unregister(self, *probes: Probe) -> list[Probe]:
        """Unregister a collection of probes.

        This also ensures that any pending probes are removed if they haven't
        been processed yet.
        """
        unregistered_probes = []
        with self._lock:
            for probe in probes:
                try:
                    entry = self.pop(probe.probe_id)
                except KeyError:
                    # We don't seem to have the probe
                    logger.warning("Tried to unregister unregistered probe %s", probe.probe_id)
                else:
                    probe = entry.probe
                    self._remove_pending(probe)
                    self._remove_located(self._installed, probe)
                    unregistered_probes.append(probe)
        return unregistered_probes

    def get_pending(self, location: str) -> list[Probe]:
        """Get the currently pending probes by location."""
        return self._pending[location].copy()

    def reset_pending(self, location: str) -> list[Probe]:
        """Move any installed probes at the given location back to pending.

        Called whenever a module backing a location is compiled. If it is
        recompiled (e.g. via importlib.reload()), whatever function or code
        object an installed probe was previously attached to is orphaned and a
        fresh installation pass is required.

        Returns the probes that were moved, so that the caller can detach them
        from the orphaned objects.
        """
        with self._lock:
            if (installed := self._installed.pop(location, None)) is None:
                return []
            for probe in installed:
                entry = self[probe.probe_id]
                # The probe has to prove itself again on the new code
                entry.installed = entry.emitting = False
            self._pending[location].extend(installed)
            return installed

    def __contains__(self, probe: object) -> bool:
        """Check if a probe is in the registry."""
        assert isinstance(probe, Probe), probe  # nosec

        with self._lock:
            return super().__contains__(probe.probe_id)
