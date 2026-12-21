"""Target module for the trace_methods benchmark.

Imitates a customer service class whose methods are listed in
DD_TRACE_METHODS (e.g. ``DD_TRACE_METHODS=utils:Service.handle,Service.handle_async``).
The traced bodies are trivial so the measured time is the wrapper and span
overhead, not the customer's own work. ``handle_plain`` is never traced and
serves as the control config.
"""


class Service:
    def handle(self):
        return 1

    async def handle_async(self):
        return 1

    def handle_plain(self):
        return 1
