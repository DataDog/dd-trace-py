from collections.abc import Iterable  # noqa:F401
import os
from time import monotonic
from typing import TYPE_CHECKING
from typing import Optional  # noqa:F401

from ddtrace import config as ddconfig
from ddtrace.internal import agent
from ddtrace.internal import forksafe
from ddtrace.internal import periodic
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native_exceptions import is_recoverable_error
from ddtrace.internal.remoteconfig import RCCallback
from ddtrace.internal.remoteconfig.client import RemoteConfigClient
from ddtrace.internal.remoteconfig.client import config as rc_config
from ddtrace.internal.remoteconfig.constants import REMOTE_CONFIG_AGENT_ENDPOINT
from ddtrace.internal.service import ServiceStatus
from ddtrace.internal.settings._agentless import config as agentless_config
from ddtrace.internal.utils.time import StopWatch


if TYPE_CHECKING:
    from ddtrace.internal.native import RemoteConfigCapabilities
    from ddtrace.internal.native import RemoteConfigProduct
    from ddtrace.internal.remoteconfig._subscribers import RemoteConfigSubscriber


log = get_logger(__name__)


class RemoteConfigPoller(periodic.AwakeablePeriodicService):
    """Remote configuration worker.

    This implements a finite-state machine that allows checking the agent for
    the expected endpoint, which could be enabled after the client is started.
    """

    _enable = True
    _MAX_CONSECUTIVE_FAILURES = 3
    # Products are usually enabled in bursts, e.g. while the product manager
    # starts them on boot. A request waits until no new product has been
    # enabled for this long, so that a single one advertises the whole burst.
    # Products enabled later wake the poller up again and open a new window.
    _PRODUCT_COLLECTION_WINDOW = 0.1

    def __init__(self) -> None:
        super().__init__(interval=ddconfig._remote_config_poll_interval, no_wait_at_start=True, autorestart=False)
        self._client = RemoteConfigClient()
        # The interval between requests, which the poller shortens while it
        # collects the products enabled in a burst.
        self._poll_interval = self.interval
        self._products_enabled_at = self._last_request = 0.0
        # Agentless fetches go straight to the Remote Config backend, so there is
        # no agent to negotiate the v0.7/config endpoint with.
        self._state = self._online if self._client.agentless else self._agent_check
        self._parent_id = os.getpid()
        self._capabilities_map: dict[RemoteConfigCapabilities, RemoteConfigProduct] = dict()
        self._consecutive_failures = 0
        # Child-process consumer of the SHM (created at fork); None in the
        # single-process case, where the poller dispatches directly.
        self._subscriber: Optional[RemoteConfigSubscriber] = None
        self._before_fork_registered = False

    @staticmethod
    def agent_serves_remote_config() -> bool:
        """Whether the agent answers /info and advertises the Remote Config endpoint."""
        try:
            info = agent.info()
        except Exception:
            return False
        endpoints = (info or {}).get("endpoints") or []
        return REMOTE_CONFIG_AGENT_ENDPOINT in endpoints or ("/" + REMOTE_CONFIG_AGENT_ENDPOINT) in endpoints

    def _agent_check(self) -> None:
        if self.agent_serves_remote_config():
            log.debug("Remote Config Agent available; configuration polling resumes")
            self._state = self._online
            # Immediately query the agent for the remote config configuration
            self._online()
            return
        # Remote activation needs polling before LLMObs.enable() has run.
        if agentless_config.llmobs and self.switch_to_agentless():
            self._online()
            return
        log.debug(
            "Agent is down or Remote Config is not enabled in the Agent\n"
            "Check your Agent version, you need an Agent running on 7.39.1 version or above.\n"
            "Check Your Remote Config environment variables on your Agent:\n"
            "DD_REMOTE_CONFIGURATION_ENABLED=true\n"
            "See: https://docs.datadoghq.com/agent/guide/how_remote_config_works/\n"
            "Retrying Agent discovery in %.3fs",
            self.interval,
        )

    def _online(self) -> None:
        log.debug(
            "Remote Config poll attempt (sdk_env=%s, preceding failures=%d)", ddconfig.env, self._consecutive_failures
        )
        with StopWatch() as sw:
            succeeded = self._client.request()

        # The interval is the backend's to decide in agentless mode: it recommends
        # a cadence on every successful fetch and a backoff after a failed one.
        interval = self._client.refresh_interval()
        if interval is not None and interval != self._poll_interval:
            log.debug("Remote Config poll interval set to %.3fs by the backend", interval)
            self.interval = self._poll_interval = interval

        if not succeeded:
            self._consecutive_failures += 1
            log.debug(
                "Remote Config poll failed; retaining applied configuration; retrying in %.3fs",
                self.interval,
            )
            # Without an agent there is nothing to fall back to, so keep retrying
            # on the backoff the native client asked for.
            if self._consecutive_failures >= self._MAX_CONSECUTIVE_FAILURES and not self._client.agentless:
                self._state = self._agent_check
                self._consecutive_failures = 0
            return

        if self._consecutive_failures:
            log.debug("Remote Config delivery recovered after %d failed poll(s)", self._consecutive_failures)
        self._consecutive_failures = 0
        log.debug(
            "[%d][P: %d] Datadog Remote Config Poller sent request to %s in %.5fs",
            os.getpid(),
            os.getppid(),
            "the Remote Config intake" if self._client.agentless else self._client.agent_url,
            sw.elapsed(),
        )

    def periodic(self) -> None:
        # The thread ends for good if this raises, and the process then keeps the
        # configuration it last applied, including removed probes, until it
        # restarts. A Rust panic is not an Exception, so it is caught here too.
        try:
            self._poll()
        except BaseException as e:
            if not is_recoverable_error(e):
                raise
            log.error("[%d][P: %d] Remote Config poll cycle failed", os.getpid(), os.getppid(), exc_info=True)

    def _poll(self) -> None:
        now = monotonic()

        # Wait until no new product has been enabled for a while, so that a
        # single request advertises all the products enabled in a burst. The
        # thread does the waiting, so that stopping it does not have to wait.
        if (collecting := now - self._products_enabled_at) < self._PRODUCT_COLLECTION_WINDOW:
            self.interval = self._PRODUCT_COLLECTION_WINDOW - collecting
            return None
        self.interval = self._poll_interval

        # Run product housekeeping every cycle, before the fetch, so stale-state
        # timeouts still fire when the agent is down or a fetch fails.
        self._client.run_periodic()

        # A request without products cannot receive any configuration.
        if not self._client._enabled_products:
            return None

        # Products enabled while collecting wake the poller up again, but an
        # earlier request may already have advertised them.
        if self._products_enabled_at <= self._last_request and now - self._last_request < self._poll_interval:
            return None

        self._last_request = now
        return self._state()

    def enable(self) -> bool:
        # TODO: this is only temporary. DD_REMOTE_CONFIGURATION_ENABLED variable will be deprecated
        rc_env_enabled = ddconfig._remote_config_enabled
        if rc_env_enabled and self._enable:
            if self.status == ServiceStatus.RUNNING:
                return True

            if not self._before_fork_registered:
                # Initialize early to avoid race-conditions with forking operations.
                self._client.ensure_native()
                forksafe.register_before_fork(self._before_fork)
                self._before_fork_registered = True

            self.start()

            return True
        return False

    def switch_to_agentless(self) -> bool:
        if self._client.agentless:
            return True
        if not ddconfig._dd_api_key:
            log.debug("Cannot switch remote configuration to agentless mode: no Datadog API key found")
            return False

        if not self._client.switch_to_agentless():
            return False
        # There is no agent left to negotiate the v0.7/config endpoint with.
        self._state = self._online
        log.debug("Remote configuration switched to the intake")
        return True

    def _before_fork(self) -> None:
        """Origin hook: enable SHM before forking so children inherit the SHM."""
        if self._client._product_callbacks:
            self._client.enable_shared_memory()

    def _start_child_subscriber(self, reader) -> None:
        from ddtrace.internal.remoteconfig._subscribers import RemoteConfigSubscriber

        self._subscriber = RemoteConfigSubscriber(
            reader,
            self._client.dispatch_native_changes,
            "RemoteConfigChild",
            self._client.enabled_product_names,
        )
        self._subscriber.start()

    def _stop_child_subscriber(self, join: bool = False) -> None:
        if self._subscriber is not None:
            try:
                self._subscriber.stop()
                if join:
                    self._subscriber.join()
            except Exception:
                log.debug("error stopping remote config child subscriber", exc_info=True)
            self._subscriber = None

    def reset_at_fork(self) -> None:
        """Refresh client state after a fork.

        The child does not poll the agent (``_enable`` is cleared and the poller
        thread is not restarted in the child); instead it consumes the snapshots
        provided by the master process via shared memory.
        """
        self._enable = False
        log.debug("[%d][P: %d] Remote Config Poller fork. Refreshing state", os.getpid(), os.getppid())

        # Replace any inherited subscriber with one bound to a fresh reader over
        # the inherited shared-memory segment.
        self._stop_child_subscriber()
        if self._client._product_callbacks:
            reader = self._client.make_reader()
            if reader is not None:
                self._start_child_subscriber(reader)
                log.debug(
                    "[%d][P: %d] Started remote config child subscriber for products: %s",
                    os.getpid(),
                    os.getppid(),
                    list(self._client._product_callbacks.keys()),
                )

    def stop_subscriber(self, join: bool = False) -> None:
        """Stop the child-process subscriber thread (no-op in the master process)."""
        log.debug(
            "[%s][P: %s] Remote Config Poller. Stopping subscriber",
            os.getpid(),
            self._parent_id,
        )
        self._stop_child_subscriber(join=join)

    def disable(self, join: bool = False) -> None:
        self.stop_subscriber(join=join)
        self._client.reset_products()

        if self._before_fork_registered:
            forksafe.unregister_before_fork(self._before_fork)
            self._before_fork_registered = False

        if self.status == ServiceStatus.STOPPED:
            return

        self.stop(join=join)

    def _stop_service(self, *args, **kwargs) -> None:
        self.stop_subscriber()

        if self.status == ServiceStatus.STOPPED or self._worker is None:
            return

        super()._stop_service(*args, **kwargs)

    def update_product_callback(self, product: "RemoteConfigProduct", callback: RCCallback) -> bool:
        """Update the callback for a registered product.

        Some Products fork and restart their instances when application creates new process. In that case,
        we need to update the callback instance to ensure the instance of the child process receives correctly the
        Remote Configuration payloads.
        """
        return self._client.update_product_callback(product, callback)

    def register_callback(
        self,
        product: "RemoteConfigProduct",
        callback: RCCallback,
        capabilities: "Iterable[RemoteConfigCapabilities]" = [],
    ) -> None:
        """Register a product callback for remote configuration updates.

        Registration only registers the callback and capabilities. To include the
        product in client payloads (enable it), call enable_product() separately.

        Args:
            product: Product name (e.g., "ASM_FEATURES", "LIVE_DEBUGGING")
            callback: Callback function to invoke when payloads are received in child processes
            capabilities: list of capabilities to register for this product
        """
        try:
            # Enable if this is the first product being registered
            if not self._client._product_callbacks:
                self.enable()

            self._client.register_callback(product, callback)

            # Check for potential conflicts in capabilities
            for capability in capabilities:
                if self._capabilities_map.get(capability, product) != product:
                    log.error(
                        "Capability %s already registered for product %s, skipping registration",
                        capability,
                        self._capabilities_map[capability],
                    )
                    continue
                self._capabilities_map[capability] = product

            self._client.add_capabilities(capabilities)

        except Exception:
            log.debug("error starting the RCM client", exc_info=True)

    def update_capabilities(
        self,
        mask: "Iterable[RemoteConfigCapabilities]",
        capabilities: "Iterable[RemoteConfigCapabilities]",
    ) -> None:
        """Replace the advertised capabilities within ``mask`` by ``capabilities``.

        Unlike register/add, this can *clear* capabilities, so a product (e.g. ASM)
        can shrink the set it advertises when it is deactivated at runtime.
        """
        self._client.update_capabilities(mask, capabilities)

    def enable_product(self, product: "RemoteConfigProduct") -> None:
        """Enable a product to be included in client payloads.

        When a product is enabled, it will be added to the 'products' list
        in payloads sent to the agent, indicating that this client wants
        to receive configurations for this product. The poller is woken up to
        request it right away, once no new product has been enabled for a short
        while, so that a single request advertises all the products enabled in a
        burst.

        Args:
            product: Product name to enable
        """
        if product in self._client._enabled_products:
            return
        self._client.enable_product(product)
        self._products_enabled_at = monotonic()
        # Forked children do not poll (reset_at_fork clears _enable).
        if self._enable:
            self.awake()

    def disable_product(self, product: "RemoteConfigProduct") -> None:
        """Disable a product, removing it from client payloads.

        The product's callback remains registered and can still receive
        configurations, but the client will not request configurations
        for this product from the agent.

        Args:
            product: Product name to disable
        """
        self._client.disable_product(product)

    def unregister_callback(self, product: "RemoteConfigProduct") -> None:
        """Unregister a product callback.

        This removes the callback but does not disable the product. To also
        disable the product, call disable_product() separately.

        Args:
            product: Product name to unregister
        """
        if rc_config.skip_shutdown:
            # If we are asked to skip shutdown, then we likely don't want to
            # unregister any of the products, because this is generally done
            # when the application is shutting down.
            return

        try:
            self._client.unregister_product(product)

            # Disable if no products remain registered
            if not self._client._product_callbacks:
                self.disable()
        except Exception:
            log.debug("error unregistering from RCM client", exc_info=True)

    def get_registered(self, product: "RemoteConfigProduct") -> Optional[RCCallback]:
        """Get the registered callback for a product."""
        return self._client._product_callbacks.get(product)

    def __enter__(self) -> "RemoteConfigPoller":
        self.enable()
        return self

    def __exit__(self, *args) -> None:
        self.disable(join=True)


remoteconfig_poller = RemoteConfigPoller()
