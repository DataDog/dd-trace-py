"""Contract between the integrations and the products that can block a request.

An integration runs the application inside a BlockingSection. A product that wants to block raises BlockingException
there, knowing that the section catches it, and the integration serves the block instead of the application's response.
"""

from types import TracebackType
from typing import Any
from typing import Optional

from ddtrace.internal import core
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal._exceptions import find_exception
from ddtrace.internal.utils import Block_config


_SECTION_OPEN = "blocking_section_open"


class BlockingSection:
    """Catch the BlockingException raised by its body, also from inside an exception group.

    After the body, block holds the configuration of the response to serve, or None if nothing was blocked. The section
    is no longer open at that point, neither for the code that serves the block nor for a background task that outlives
    the request. An enclosing section may still be: it then catches what they raise.
    """

    __slots__ = ("block", "_ctx", "_previous")

    def __init__(self, ctx: core.ExecutionContext[Any]) -> None:
        self.block: Optional[Block_config] = None
        self._ctx = ctx
        self._previous: Optional[bool] = None

    def __enter__(self) -> "BlockingSection":
        # The context can already be in a section, which must stay open after this one.
        self._previous = self._ctx.get_item(_SECTION_OPEN)
        self._ctx.set_item(_SECTION_OPEN, True)
        return self

    def close(self) -> None:
        """Stop inviting blocks before the end of the body, once the response can no longer be replaced."""
        self._ctx.set_item(_SECTION_OPEN, False)

    def __exit__(
        self,
        _exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        _traceback: Optional[TracebackType],
    ) -> bool:
        if self._previous is None:
            self._ctx.discard_local_item(_SECTION_OPEN)
        else:
            self._ctx.set_item(_SECTION_OPEN, self._previous)
        blocking = find_exception(exc, BlockingException) if exc is not None else None
        if blocking is None:
            return False
        self.block = blocking.block_config
        # A nested request can have been blocked rather than this one, so products have to be told.
        core.dispatch("request.blocked", (self.block,))
        return True


def in_blocking_section() -> bool:
    """Return whether a BlockingException raised now is caught and served as a blocked response."""
    return bool(core.find_item(_SECTION_OPEN))
