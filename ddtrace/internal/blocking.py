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


_SECTION = "blocking_section"


class BlockingSection:
    """Catch the BlockingException raised by its body, also from inside an exception group.

    After the body, block holds the configuration of the response to serve, or None if nothing was blocked. The section
    is no longer open at that point, neither for the code that serves the block nor for a background task that outlives
    the request. An enclosing section may still be: it then catches what they raise.

    A body that answers with the blocked response itself, rather than let the block propagate, sets is_served.
    """

    __slots__ = ("block", "is_open", "is_served", "_ctx", "_enclosing")

    def __init__(self, ctx: core.ExecutionContext[Any]) -> None:
        self.block: Optional[Block_config] = None
        self.is_open = False
        self.is_served = False
        self._ctx = ctx
        self._enclosing: Optional[BlockingSection] = None

    def __enter__(self) -> "BlockingSection":
        # It must stay open after this one, also when it was opened on the same context.
        self._enclosing = self._ctx.find_item(_SECTION)
        self._ctx.set_item(_SECTION, self)
        self.is_open = True
        return self

    def close(self) -> None:
        """Stop inviting blocks before the end of the body, once the response can no longer be replaced."""
        self.is_open = False

    def __exit__(
        self,
        _exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        _traceback: Optional[TracebackType],
    ) -> bool:
        self.is_open = False
        self._ctx.set_item(_SECTION, self._enclosing)
        if exc is not None:
            self.block = catch_block(exc)
        return self.block is not None


def current_section() -> Optional[BlockingSection]:
    """Return the innermost section that the current code runs in."""
    return core.find_item(_SECTION)  # type: ignore[no-any-return]


def in_blocking_section() -> bool:
    """Return whether a BlockingException raised now is caught and served as a blocked response."""
    section = current_section()
    return section is not None and section.is_open


def catch_block(exc: BaseException) -> Optional[Block_config]:
    """Return the block that an exception carries, or None if it must propagate."""
    blocking = find_exception(exc, BlockingException)
    if blocking is None:
        return None
    # A nested request can have been blocked rather than this one, so products have to be told.
    core.dispatch("request.blocked", (blocking.block_config,))
    return blocking.block_config
