import asyncio
import contextvars
import sys

import pytest

from ddtrace.appsec._utils import Block_config
from ddtrace.internal import core
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.blocking import BlockingSection
from ddtrace.internal.blocking import current_section
from ddtrace.internal.blocking import in_blocking_section


def test_section_catches_the_block_and_exposes_it():
    block = Block_config(status_code=429)
    with core.context_with_data("request") as ctx:
        section = BlockingSection(ctx)
        assert not in_blocking_section()
        with section:
            assert in_blocking_section()
            with core.context_with_data("nested"):
                assert in_blocking_section()
                raise BlockingException(block, "rasp", "lfi", "/etc/passwd")
        assert section.block is block
        # Serving the block must not raise another one.
        assert not in_blocking_section()


@pytest.mark.skipif(sys.version_info < (3, 11), reason="BaseExceptionGroup requires Python 3.11+")
def test_section_catches_a_block_nested_in_exception_groups():
    block = Block_config()
    with core.context_with_data("request") as ctx:
        with BlockingSection(ctx) as section:
            inner = BaseExceptionGroup("inner", [ValueError(), BlockingException(block)])  # noqa: F821
            raise BaseExceptionGroup("outer", [inner])  # noqa: F821
        assert section.block is block


@pytest.mark.parametrize("error", [ValueError, StopIteration, asyncio.CancelledError, KeyboardInterrupt])
def test_section_propagates_other_exceptions(error):
    with core.context_with_data("request") as ctx:
        section = BlockingSection(ctx)
        with pytest.raises(error):
            with section:
                raise error()
        assert section.block is None
        assert not in_blocking_section()


def test_products_are_told_about_the_block():
    block = Block_config()
    told = []
    core.on("request.blocked", told.append)
    try:
        with core.context_with_data("request") as ctx, BlockingSection(ctx):
            raise BlockingException(block)
        with core.context_with_data("request") as ctx, BlockingSection(ctx):
            pass
    finally:
        core.reset_listeners("request.blocked", told.append)
    assert told == [block]


def test_closed_section_still_catches():
    """Exploit prevention raises without asking, so a section that stops inviting blocks still has to catch them."""
    with core.context_with_data("request") as ctx:
        with BlockingSection(ctx) as section:
            section.close()
            assert not in_blocking_section()
            raise BlockingException(Block_config())
        assert section.block is not None


def test_nested_section_restores_the_enclosing_one():
    with core.context_with_data("outer") as outer, BlockingSection(outer):
        with core.context_with_data("inner") as inner:
            with BlockingSection(inner) as section:
                section.close()
                assert not in_blocking_section()
            assert in_blocking_section()
        with BlockingSection(outer):
            pass
        assert in_blocking_section()


def test_current_section_is_the_innermost_one():
    assert current_section() is None
    with core.context_with_data("outer") as outer, BlockingSection(outer) as section:
        with core.context_with_data("inner") as inner:
            with BlockingSection(inner) as nested:
                assert current_section() is nested
            assert current_section() is section
        assert current_section() is section


def test_task_outliving_the_section_is_not_in_it():
    seen = []

    async def main():
        release = asyncio.Event()

        async def background():
            seen.append(in_blocking_section())
            await release.wait()
            seen.append(in_blocking_section())

        with core.context_with_data("request") as ctx:
            with BlockingSection(ctx):
                task = asyncio.create_task(background())
                await asyncio.sleep(0)
        release.set()
        await task

    contextvars.Context().run(asyncio.run, main())
    assert seen == [True, False]


def test_blocking_exception_message_holds_no_details():
    exc = BlockingException(Block_config(), "rasp", "sql_injection", "SELECT secret")
    assert str(exc) == "Request blocked"
