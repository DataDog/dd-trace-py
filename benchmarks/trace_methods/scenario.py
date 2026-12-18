import asyncio

import bm
import bm.utils as utils

from ddtrace.trace import tracer


class TraceMethods(bm.Scenario):
    """Per-call overhead of a method wrapped by trace_method()/DD_TRACE_METHODS."""

    call: str

    def run(self):
        import utils as target_module

        from ddtrace.internal.tracemethods import trace_method

        # pyperf invokes run() once per timed sample, so install the wrappers
        # exactly once. trace_method() on an already-imported module wraps
        # immediately (wrapt fires the hook for modules in sys.modules), which
        # is the same steady state DD_TRACE_METHODS reaches in production.
        if not hasattr(target_module.Service.handle, "__wrapped__"):
            trace_method("utils", "Service.handle")
            trace_method("utils", "Service.handle_async")

        # The wrappers must be installed, or the scenario measures nothing.
        assert hasattr(target_module.Service.handle, "__wrapped__")
        assert hasattr(target_module.Service.handle_async, "__wrapped__")
        assert not hasattr(target_module.Service.handle_plain, "__wrapped__")

        # Drop traces and telemetry events so the timed region never encodes
        # or performs agent I/O.
        utils.drop_traces(tracer)
        utils.drop_telemetry_events()

        service = target_module.Service()

        if self.call == "async":
            # One customer operation is one awaited call to a traced coroutine
            # method. The event loop is created in setup so its per-call cost
            # is the same on both sides of a comparison, and one run_until_complete
            # drives every awaited call, as a customer's running loop does.
            loop = asyncio.new_event_loop()
            call = service.handle_async

            async def _amain(n):
                for _ in range(n):
                    await call()

            def _(loops):
                loop.run_until_complete(_amain(loops))

            yield _
            loop.close()

        elif self.call == "sync":
            call = service.handle

            def _(loops):
                for _ in range(loops):
                    call()

        elif self.call == "plain":
            call = service.handle_plain

            def _(loops):
                for _ in range(loops):
                    call()

        else:
            raise ValueError("unknown call config: %r" % (self.call,))

        # Sync and plain have no loop to close, so their teardown is just the
        # generator ending.
        yield _
