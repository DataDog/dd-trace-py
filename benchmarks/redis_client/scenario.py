"""Per-command overhead of the redis and valkey integrations.

The client talks to a stub connection that returns canned replies, so no server is needed and the
timed region contains the client's own encoding plus ddtrace's wrapper, span and tag work. Compare
an instrumented config against its ``uninstrumented-*`` counterpart for the tracing overhead.
"""

import asyncio
from collections.abc import Callable
from collections.abc import Generator
import importlib
import os
from typing import Any

import bm


def _stub_connection_classes(client: str) -> tuple[Any, Any]:
    """Return sync and asyncio connection classes that skip the socket and return a fixed reply."""
    sync_base = importlib.import_module(f"{client}.connection").Connection
    async_base = importlib.import_module(f"{client}.asyncio.connection").Connection

    class StubConnection(sync_base):  # type: ignore[misc,valid-type]
        reply: Any = b"OK"

        def connect(self, *args: Any, **kwargs: Any) -> None:
            pass

        def disconnect(self, *args: Any, **kwargs: Any) -> None:
            pass

        def can_read(self, *args: Any, **kwargs: Any) -> bool:
            return False

        def send_packed_command(self, *args: Any, **kwargs: Any) -> None:
            pass

        def read_response(self, *args: Any, **kwargs: Any) -> Any:
            return self.reply

    class AsyncStubConnection(async_base):  # type: ignore[misc,valid-type]
        reply: Any = b"OK"

        @property
        def is_connected(self) -> bool:
            return True

        async def connect(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def disconnect(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def can_read(self, *args: Any, **kwargs: Any) -> bool:
            return False

        async def can_read_destructive(self, *args: Any, **kwargs: Any) -> bool:
            return False

        async def send_packed_command(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def read_response(self, *args: Any, **kwargs: Any) -> Any:
            return self.reply

    return StubConnection, AsyncStubConnection


# The benchmark image provides bm; it is outside the repository's mypy import path.
class RedisClient(bm.Scenario):  # type: ignore[misc]
    client: str  # "redis" or "valkey"
    command: str  # "get", "set", "mget", "long-args" or "pipeline"
    size: int  # keys for mget, commands for pipeline, value bytes for long-args
    is_async: bool
    instrumented: bool
    resource_only_command: bool

    def run(self) -> Generator[Callable[[int], None], None, None]:
        # Keep product workers and transport I/O out of command timing on both revisions.
        os.environ["DD_INSTRUMENTATION_TELEMETRY_ENABLED"] = "false"
        os.environ["DD_REMOTE_CONFIGURATION_ENABLED"] = "false"

        from bm import utils

        from ddtrace import config
        from ddtrace import patch
        from ddtrace.trace import tracer

        utils.drop_telemetry_events()
        utils.drop_traces(tracer)

        if self.instrumented:
            # Patch before importing the client; patch() is idempotent across pyperf runs.
            patch(**{self.client: True})
            getattr(config, self.client).resource_only_command = self.resource_only_command

        module = importlib.import_module(self.client)
        asyncio_module = importlib.import_module(f"{self.client}.asyncio")
        client_class_name = "Redis" if self.client == "redis" else "Valkey"
        stub, async_stub = _stub_connection_classes(self.client)
        # Real clients always carry these, and the integrations turn them into connection tags.
        pool_kwargs = {"host": "localhost", "port": 6379, "db": 0}

        keys = [f"key:{i}" for i in range(self.size)] if self.command == "mget" else []
        value = "x" * self.size if self.command == "long-args" else "value"
        if self.command == "get":
            reply: Any = b"value"
        elif self.command == "mget":
            reply = [b"value"] * self.size
        else:
            reply = b"OK"
        stub.reply = reply
        async_stub.reply = reply

        if self.is_async:
            async_client = getattr(asyncio_module, client_class_name)(
                connection_pool=asyncio_module.ConnectionPool(connection_class=async_stub, **pool_kwargs)
            )
            loop = asyncio.new_event_loop()

            async def async_op() -> Any:
                if self.command == "pipeline":
                    pipe = async_client.pipeline(transaction=False)
                    for i in range(self.size):
                        pipe.set(f"key:{i}", value)
                    return await pipe.execute()
                if self.command == "get":
                    return await async_client.get("key")
                if self.command == "mget":
                    return await async_client.mget(keys)
                return await async_client.set("key", value)

            async def async_loop(loops: int) -> None:
                for _ in range(loops):
                    await async_op()

            loop.run_until_complete(async_op())

            def async_commands(loops: int) -> None:
                loop.run_until_complete(async_loop(loops))

            try:
                yield async_commands
            finally:
                loop.close()
            return

        sync_client = getattr(module, client_class_name)(
            connection_pool=module.ConnectionPool(connection_class=stub, **pool_kwargs)
        )

        def op() -> Any:
            if self.command == "pipeline":
                pipe = sync_client.pipeline(transaction=False)
                for i in range(self.size):
                    pipe.set(f"key:{i}", value)
                return pipe.execute()
            if self.command == "get":
                return sync_client.get("key")
            if self.command == "mget":
                return sync_client.mget(keys)
            return sync_client.set("key", value)

        # Prime the connection pool before timing.
        op()

        def commands(loops: int) -> None:
            for _ in range(loops):
                op()

        yield commands
